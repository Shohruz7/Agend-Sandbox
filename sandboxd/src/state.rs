//! Shared daemon state and the Idempotency-Key cache (ADR 0002).

use std::collections::HashMap;
use std::future::Future;
use std::sync::atomic::{AtomicBool, AtomicU64};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use tokio::sync::OnceCell;

use crate::api::types::CreateRequest;
use crate::backend::{Backend, SandboxInfo};
use crate::config::Config;
use crate::error::{Error, Result};
use crate::lease::{Capacity, Registry};

pub struct AppState {
    pub backend: Arc<dyn Backend>,
    pub cfg: Arc<Config>,
    pub idempotency: IdempotencyCache,
    /// The live table: leases and capacity (ADR 0011).
    pub registry: Registry,
    /// Sandboxes destroyed because their lease ran out.
    pub reaped_lease: AtomicU64,
    /// Sandboxes of this instance left over from an earlier process, destroyed at startup.
    pub reaped_orphan: AtomicU64,
    /// Warm pools (SPEC §6.4).
    pub pools: crate::pool::Pools,
    /// Content-addressed workspace snapshots (ADR 0005).
    pub snapshots: crate::snapshot::Store,
    /// Latencies and exec kills for `/metrics` (ADR 0013).
    pub metrics: crate::metrics::Metrics,
    /// Set once startup reconciliation has run (ADR 0011).
    reconciled: OnceCell<()>,
    reconcile_attempted: AtomicBool,
}

impl AppState {
    pub fn new(backend: Arc<dyn Backend>, cfg: Arc<Config>) -> Self {
        let ttl = Duration::from_secs(cfg.idempotency_ttl_s);
        let registry = Registry::new(Capacity {
            sandboxes: cfg.capacity_sandboxes,
            mem_mb: cfg.capacity_mem_mb,
            disk_mb: cfg.capacity_disk_mb,
            threads: cfg.capacity_threads,
        });
        let pools = crate::pool::Pools::from_config(&cfg);
        let snapshots = crate::snapshot::Store::new(cfg.snapshot_dir(), cfg.max_snapshot_store_mb);
        Self {
            snapshots,
            metrics: Default::default(),
            backend,
            cfg,
            idempotency: IdempotencyCache::new(ttl),
            registry,
            reaped_lease: AtomicU64::new(0),
            reaped_orphan: AtomicU64::new(0),
            pools,
            reconciled: OnceCell::new(),
            reconcile_attempted: AtomicBool::new(false),
        }
    }

    /// Run startup reconciliation once: destroy every sandbox of this instance that an
    /// earlier process left behind. A fresh daemon's table is empty, so all of them are
    /// orphans (ADR 0011). Called before serving, and lazily before the first create if
    /// Docker was down at startup. A failure is retried on the next call.
    pub async fn ensure_reconciled(&self) -> Result<()> {
        self.reconcile_attempted
            .store(true, std::sync::atomic::Ordering::Relaxed);
        self.reconciled
            .get_or_try_init(|| async {
                let r = self.backend.reconcile().await?;
                let n = r.removed;
                self.reaped_orphan
                    .fetch_add(n as u64, std::sync::atomic::Ordering::Relaxed);
                if !r.failed.is_empty() {
                    // Not done: an orphan still holds resources. Every create (and /health)
                    // retries until it's gone.
                    return Err(Error::Backend(format!(
                        "reconciliation: could not remove {} leftover sandbox(es) of this instance: {}",
                        r.failed.len(),
                        r.failed.join(", ")
                    )));
                }
                if n > 0 {
                    tracing::warn!(
                        destroyed = n,
                        instance = %self.cfg.instance,
                        "reconciliation: destroyed sandboxes left by an earlier process"
                    );
                } else {
                    tracing::info!(instance = %self.cfg.instance, "reconciliation: nothing to clean up");
                }
                Ok(())
            })
            .await
            .map(|_| ())
    }

    /// Whether startup reconciliation has completed.
    pub fn reconciled(&self) -> bool {
        self.reconciled.initialized()
    }

    /// Whether reconciliation has been tried at least once (it may have failed).
    pub fn reconcile_attempted(&self) -> bool {
        self.reconcile_attempted
            .load(std::sync::atomic::Ordering::Relaxed)
    }

    /// `not_found` unless `id` is a live sandbox of this daemon with a valid lease. Nothing
    /// outside the table is ever passed to the backend: not other instances' sandboxes, not
    /// reaped ones.
    pub fn ensure_live(&self, id: &str) -> Result<()> {
        if self.registry.contains(id, Instant::now()) {
            Ok(())
        } else {
            Err(Error::NotFound(format!("sandbox {id:?} not found")))
        }
    }
}

struct Slot {
    request: CreateRequest,
    created: Instant,
    result: Arc<OnceCell<SandboxInfo>>,
}

/// Remembers `Idempotency-Key → sandbox` so a retried create returns the same sandbox.
///
/// - Concurrent requests with the same key wait for the first one.
/// - A failed create is not cached: the next request with that key tries again.
/// - The same key with a different body is rejected.
/// - In-memory only; lost on restart (startup reconciliation, M3, removes the orphans).
pub struct IdempotencyCache {
    ttl: Duration,
    slots: Mutex<HashMap<String, Slot>>,
}

impl IdempotencyCache {
    pub fn new(ttl: Duration) -> Self {
        Self {
            ttl,
            slots: Mutex::new(HashMap::new()),
        }
    }

    pub async fn get_or_create<F, Fut>(
        &self,
        key: &str,
        request: &CreateRequest,
        create: F,
    ) -> Result<SandboxInfo>
    where
        F: FnOnce() -> Fut,
        Fut: Future<Output = Result<SandboxInfo>>,
    {
        let cell = {
            let mut slots = self.slots.lock().unwrap_or_else(|p| p.into_inner());
            let now = Instant::now();
            slots.retain(|_, s| now.duration_since(s.created) < self.ttl);
            match slots.get(key) {
                Some(s) if s.request != *request => {
                    return Err(Error::InvalidRequest(
                        "Idempotency-Key was already used with a different request body".into(),
                    ))
                }
                Some(s) => s.result.clone(),
                None => {
                    let cell = Arc::new(OnceCell::new());
                    slots.insert(
                        key.to_string(),
                        Slot {
                            request: request.clone(),
                            created: now,
                            result: cell.clone(),
                        },
                    );
                    cell
                }
            }
        };
        cell.get_or_try_init(create).await.cloned()
    }

    /// Number of remembered keys (for tests and, later, metrics).
    pub fn len(&self) -> usize {
        self.slots.lock().unwrap_or_else(|p| p.into_inner()).len()
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }
}

/// Validate an `Idempotency-Key` header value: 1–255 visible ASCII characters.
pub fn validate_key(key: &str) -> Result<()> {
    if key.is_empty() || key.len() > 255 || !key.bytes().all(|b| b.is_ascii_graphic()) {
        return Err(Error::InvalidRequest(
            "Idempotency-Key must be 1-255 visible ASCII characters".into(),
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};

    fn req(image: &str) -> CreateRequest {
        serde_json::from_value(serde_json::json!({ "image": image })).expect("valid request")
    }

    fn info(id: &str) -> SandboxInfo {
        SandboxInfo {
            id: id.into(),
            source: "cold",
            start_ms: 1,
            runtime: "runc",
        }
    }

    #[tokio::test]
    async fn same_key_returns_same_sandbox_and_creates_once() {
        let cache = IdempotencyCache::new(Duration::from_secs(60));
        let calls = AtomicUsize::new(0);
        let make = || async {
            let n = calls.fetch_add(1, Ordering::SeqCst);
            Ok(info(&format!("sb{n}")))
        };
        let a = cache
            .get_or_create("k", &req("img"), make)
            .await
            .expect("a");
        let b = cache
            .get_or_create("k", &req("img"), make)
            .await
            .expect("b");
        assert_eq!(a, b);
        assert_eq!(calls.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn concurrent_same_key_waits_for_first() {
        let cache = Arc::new(IdempotencyCache::new(Duration::from_secs(60)));
        let calls = Arc::new(AtomicUsize::new(0));
        let mut tasks = Vec::new();
        for _ in 0..8 {
            let (cache, calls) = (cache.clone(), calls.clone());
            tasks.push(tokio::spawn(async move {
                cache
                    .get_or_create("k", &req("img"), || async move {
                        tokio::time::sleep(Duration::from_millis(50)).await;
                        let n = calls.fetch_add(1, Ordering::SeqCst);
                        Ok(info(&format!("sb{n}")))
                    })
                    .await
            }));
        }
        let mut ids = Vec::new();
        for t in tasks {
            ids.push(t.await.expect("join").expect("ok").id);
        }
        assert!(ids.iter().all(|id| id == "sb0"), "{ids:?}");
        assert_eq!(calls.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn different_body_with_same_key_is_rejected() {
        let cache = IdempotencyCache::new(Duration::from_secs(60));
        cache
            .get_or_create("k", &req("a"), || async { Ok(info("x")) })
            .await
            .expect("first");
        let err = cache
            .get_or_create("k", &req("b"), || async { Ok(info("y")) })
            .await
            .expect_err("conflict");
        assert_eq!(err.code(), "invalid_request");
    }

    #[tokio::test]
    async fn failures_are_not_cached() {
        let cache = IdempotencyCache::new(Duration::from_secs(60));
        let err = cache
            .get_or_create("k", &req("a"), || async {
                Err(Error::Backend("docker down".into()))
            })
            .await
            .expect_err("fails");
        assert_eq!(err.code(), "backend_error");
        let ok = cache
            .get_or_create("k", &req("a"), || async { Ok(info("x")) })
            .await
            .expect("retry succeeds");
        assert_eq!(ok.id, "x");
    }

    #[tokio::test]
    async fn keys_expire_after_ttl() {
        let cache = IdempotencyCache::new(Duration::from_millis(20));
        cache
            .get_or_create("k", &req("a"), || async { Ok(info("x")) })
            .await
            .expect("first");
        tokio::time::sleep(Duration::from_millis(40)).await;
        let again = cache
            .get_or_create("k", &req("a"), || async { Ok(info("y")) })
            .await
            .expect("second");
        assert_eq!(again.id, "y");
        assert_eq!(cache.len(), 1);
    }

    #[test]
    fn key_validation() {
        assert!(validate_key("retry-123_abc").is_ok());
        assert!(validate_key("").is_err());
        assert!(validate_key("has space").is_err());
        assert!(validate_key(&"k".repeat(256)).is_err());
    }
}
