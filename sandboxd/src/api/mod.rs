//! HTTP API under `/v1` (SPEC §6.1, ADR 0002). Every error is `{code, message}` JSON.

pub mod types;

use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use axum::extract::rejection::{BytesRejection, JsonRejection, PathRejection, QueryRejection};
use axum::extract::{DefaultBodyLimit, FromRequest, Path, Query, Request, State};
use axum::http::{header, HeaderMap, StatusCode};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use bytes::Bytes;
use serde::de::DeserializeOwned;
use serde::Serialize;
use serde_json::{json, Value};

use crate::backend::{ExecResult, SandboxInfo};
use crate::config::Listen;
use crate::error::{Error, Result};
use crate::lease::{Begin, Cost};
use crate::paths;
use crate::state::{validate_key, AppState};
use types::{CreateRequest, ExecRequest, FileQuery, LeaseRequest};

/// Build the router. Bearer auth is enforced only in TCP mode.
pub fn router(state: Arc<AppState>) -> Router {
    // Room for a max-size file plus JSON overhead (exec stdin is capped separately).
    let body_limit = state.cfg.max_file_bytes.saturating_mul(2) + 64 * 1024;
    let tcp_token = match state.cfg.listen {
        Listen::Tcp(_) => state.cfg.token.clone(),
        Listen::Unix(_) => None,
    };
    let router = Router::new()
        .route("/health", get(health))
        .route("/v1/sandboxes", post(create))
        .route("/v1/sandboxes/{id}", axum::routing::delete(destroy))
        .route("/v1/sandboxes/{id}/exec", post(exec))
        .route("/v1/sandboxes/{id}/lease", post(lease))
        .route("/v1/pool", get(pool_stats))
        .route("/metrics", get(metrics))
        .route("/v1/sandboxes/{id}/snapshot", post(snapshot))
        .route("/v1/snapshots/{id}", axum::routing::delete(delete_snapshot))
        .route("/v1/sandboxes/{id}/files", get(read_file).put(write_file))
        .fallback(|| async { Error::NotFound("no such endpoint".into()) })
        .layer(DefaultBodyLimit::max(body_limit))
        .with_state(state);
    match tcp_token {
        Some(token) => router.layer(middleware::from_fn_with_state(Arc::new(token), auth)),
        None => router,
    }
}

/// The router of the metrics listener (ADR 0013): `/metrics` and nothing else.
pub fn metrics_router(state: Arc<AppState>) -> Router {
    Router::new()
        .route("/metrics", get(metrics))
        .fallback(|| async { Error::NotFound("no such endpoint".into()) })
        .with_state(state)
}

async fn metrics(State(st): State<Arc<AppState>>) -> Result<Response> {
    let body = crate::metrics::render(&st)
        .await
        .map_err(|e| Error::Backend(format!("metrics: {e}")))?;
    Ok(([(header::CONTENT_TYPE, crate::metrics::CONTENT_TYPE)], body).into_response())
}

async fn auth(State(token): State<Arc<String>>, req: Request, next: Next) -> Response {
    let presented = req
        .headers()
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.strip_prefix("Bearer "))
        .unwrap_or("");
    if constant_time_eq(presented.as_bytes(), token.as_bytes()) {
        next.run(req).await
    } else {
        Error::Unauthorized.into_response()
    }
}

/// Compare without an early exit on the first differing byte.
fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

/// JSON body extractor whose rejections are our typed errors.
pub struct ApiJson<T>(pub T);

impl<T: DeserializeOwned, S: Send + Sync> FromRequest<S> for ApiJson<T> {
    type Rejection = Error;

    async fn from_request(req: Request, state: &S) -> Result<Self> {
        match Json::<T>::from_request(req, state).await {
            Ok(Json(v)) => Ok(ApiJson(v)),
            Err(JsonRejection::BytesRejection(r)) => Err(bytes_rejection(r)),
            Err(r) => Err(Error::InvalidRequest(r.body_text())),
        }
    }
}

fn bytes_rejection(r: BytesRejection) -> Error {
    if r.status() == StatusCode::PAYLOAD_TOO_LARGE {
        Error::TooLarge("request body is too large".into())
    } else {
        Error::InvalidRequest(r.body_text())
    }
}

fn path_id(p: std::result::Result<Path<String>, PathRejection>) -> Result<String> {
    p.map(|Path(id)| id)
        .map_err(|r| Error::InvalidRequest(r.body_text()))
}

fn file_query(q: std::result::Result<Query<FileQuery>, QueryRejection>) -> Result<String> {
    let Query(q) = q.map_err(|r| Error::InvalidRequest(r.body_text()))?;
    paths::confine_file(&q.path)
}

/// Run a backend operation on its own task, so it finishes (and cleans up) even if the
/// client disconnects and axum drops the handler future.
async fn detached<T, F>(fut: F) -> Result<T>
where
    T: Send + 'static,
    F: std::future::Future<Output = Result<T>> + Send + 'static,
{
    tokio::spawn(fut)
        .await
        .map_err(|e| Error::Backend(format!("internal task failed: {e}")))?
}

async fn health(State(st): State<Arc<AppState>>) -> Json<Value> {
    let docker_ok = st.backend.ping().await.is_ok();
    // If sandboxd started before Docker, the runtime was never checked: check it here too,
    // so /health can't say ok while every create would fail.
    let runtime_ok = docker_ok && st.backend.check_runtime().await.is_ok();
    // Same for reconciliation: while leftovers can't be removed, every create fails. Only the
    // first probe tries it inline; after a failure the reaper retries in the background, so
    // a stuck leftover never makes probes slow.
    if runtime_ok && !st.reconcile_attempted() {
        let _ = st.ensure_reconciled().await;
    }
    let reconciled = runtime_ok && st.reconciled();
    let runtime = st.backend.runtime();
    Json(json!({
        "status": if reconciled { "ok" } else { "degraded" },
        "version": crate::version(),
        "runtime": runtime.as_str(),
        "runtime_available": runtime_ok,
        "workspace": st.cfg.workspace.as_str(),
        "isolated": runtime.isolated(),
        "docker": if docker_ok { "ok" } else { "unreachable" },
        "instance": st.cfg.instance,
        "reconciled": reconciled,
        "sandboxes": st.registry.stats(),
        "reaped": {
            "lease": st.reaped_lease.load(Ordering::Relaxed),
            "orphan": st.reaped_orphan.load(Ordering::Relaxed),
        },
    }))
}

async fn create(
    State(st): State<Arc<AppState>>,
    headers: HeaderMap,
    body: std::result::Result<ApiJson<CreateRequest>, Error>,
) -> Result<(StatusCode, Json<SandboxInfo>)> {
    let ApiJson(req) = body?;
    let spec = req.to_spec(&st.cfg)?;
    let from_snapshot = req.from_snapshot.clone();
    if let Some(sid) = &from_snapshot {
        // Before any sandbox exists: an unknown snapshot costs nothing.
        if !st.snapshots.exists(sid).await? {
            return Err(Error::NotFound(format!("snapshot {sid:?} not found")));
        }
    }
    let key = match headers.get("idempotency-key") {
        Some(v) => {
            let k = v
                .to_str()
                .map_err(|_| Error::InvalidRequest("Idempotency-Key must be ASCII".into()))?;
            validate_key(k)?;
            Some(k.to_string())
        }
        None => None,
    };
    // The whole create, including the idempotency bookkeeping, runs detached: if the client
    // times out and hyper drops this handler, the result still lands in the cache, so the
    // retry with the same key gets this sandbox instead of creating (and leaking) another.
    let shared = st.clone();
    let info = detached(async move {
        // Leftovers of an earlier process go first, so they never count as ours.
        shared.ensure_reconciled().await?;
        let st = shared.clone();
        let make = move || async move {
            let t0 = Instant::now();
            let ttl = Duration::from_secs(spec.ttl_s);
            let info = make_sandbox(&st, spec).await?;
            if let Some(sid) = &from_snapshot {
                // The restore can take up to its timeout: the lease must outlast it, and the
                // caller's TTL starts only when the sandbox is handed out.
                let _ = st.registry.renew(
                    &info.id,
                    crate::snapshot::TIMEOUT + ttl,
                    Instant::now(),
                );
                let restored = match crate::snapshot::restore(&st, &info.id, sid).await {
                    Ok(()) => st
                        .registry
                        .renew(&info.id, ttl, Instant::now())
                        .map(|_| ()),
                    Err(e) => Err(e),
                };
                // A sandbox whose restore failed is never handed out.
                if let Err(e) = restored {
                    tracing::warn!(id = %info.id, snapshot = %sid, error = %e, "restore failed; destroying the sandbox");
                    if st.registry.begin_destroy(&info.id) == crate::lease::Begin::Started {
                        let _ = crate::lease::finish_destroy(&st, &info.id).await;
                    }
                    return Err(e);
                }
            }
            // Inside `make`, so an idempotent replay isn't counted twice.
            st.metrics.sandbox_started(&info, t0.elapsed());
            Ok(info)
        };
        match key {
            Some(k) => shared.idempotency.get_or_create(&k, &req, make).await,
            None => make().await,
        }
    })
    .await?;
    if st.backend.runtime().isolated() {
        tracing::info!(id = %info.id, start_ms = info.start_ms, runtime = info.runtime, "sandbox created");
    } else {
        tracing::warn!(id = %info.id, start_ms = info.start_ms, runtime = info.runtime, "sandbox created on runc: NOT ISOLATED");
    }
    Ok((StatusCode::CREATED, Json(info)))
}

/// A sandbox from a matching warm pool, else a cold one; in the table either way.
async fn make_sandbox(
    st: &Arc<AppState>,
    spec: crate::backend::SandboxSpec,
) -> Result<SandboxInfo> {
    let ttl = Duration::from_secs(spec.ttl_s);
    // A warm pool for exactly this image and limits serves it if it can.
    let pool = st.pools.find(&spec.image, &spec.limits).cloned();
    if let Some(pool) = &pool {
        if let Some(info) = crate::pool::claim(st, pool, ttl, spec.labels.clone()).await {
            return Ok(info);
        }
    }
    // Cold. Capacity is held from before the container exists until it's destroyed, so
    // concurrent creates can't overshoot. A failed create drops the reservation.
    let keep = pool.as_ref().map(|p| p.spec.key.clone());
    let reservation =
        reserve_or_evict(st, Cost::of(&spec.limits, &st.cfg), keep.as_deref()).await?;
    let info = st.backend.create(spec).await?;
    st.registry
        .commit(reservation, info.id.clone(), ttl, Instant::now());
    Ok(info)
}

/// `POST /v1/sandboxes/{id}/snapshot`: store the workspace as a content-addressed snapshot.
async fn snapshot(
    State(st): State<Arc<AppState>>,
    id: std::result::Result<Path<String>, PathRejection>,
) -> Result<(StatusCode, Json<crate::snapshot::SnapshotInfo>)> {
    let id = path_id(id)?;
    st.ensure_live(&id)?;
    let shared = st.clone();
    let info = detached(async move {
        let r = crate::snapshot::capture(&shared, &id).await;
        if matches!(r, Err(Error::NotFound(_) | Error::SandboxDied(_))) {
            shared.registry.mark_gone(&id);
        }
        r
    })
    .await?;
    Ok((StatusCode::CREATED, Json(info)))
}

/// `DELETE /v1/snapshots/{id}`: idempotent.
async fn delete_snapshot(
    State(st): State<Arc<AppState>>,
    id: std::result::Result<Path<String>, PathRejection>,
) -> Result<StatusCode> {
    let id = path_id(id)?;
    st.snapshots.delete(&id).await?;
    Ok(StatusCode::NO_CONTENT)
}

async fn exec(
    State(st): State<Arc<AppState>>,
    id: std::result::Result<Path<String>, PathRejection>,
    body: std::result::Result<ApiJson<ExecRequest>, Error>,
) -> Result<Json<ExecResult>> {
    let id = path_id(id)?;
    let ApiJson(req) = body?;
    let spec = req.to_spec(&st.cfg)?;
    st.ensure_live(&id)?;
    let shared = st.clone();
    let result = detached(async move {
        let r = shared.backend.exec(&id, spec).await;
        // The container is gone or dying: hide the sandbox at once, and let the reaper
        // confirm the removal before its capacity is freed (it retries until Docker says so).
        let gone = match &r {
            Ok(res) => res.sandbox_gone,
            Err(Error::NotFound(_) | Error::SandboxDied(_)) => true,
            Err(_) => false,
        };
        if gone {
            shared.registry.mark_gone(&id);
        }
        // Counted here so it counts even if the client has gone.
        if let Ok(res) = &r {
            shared
                .metrics
                .exec_finished(shared.backend.runtime().as_str(), res);
        }
        r
    })
    .await?;
    Ok(Json(result))
}

/// `POST /v1/sandboxes/{id}/lease` response.
#[derive(Debug, Serialize)]
struct LeaseInfo {
    id: String,
    ttl_s: u64,
    /// Unix seconds when the lease ends unless renewed again.
    expires_at: u64,
}

/// Renew a lease: the heartbeat that keeps a sandbox alive (ADR 0011). The body
/// (`{ttl_s}`) is optional.
async fn lease(
    State(st): State<Arc<AppState>>,
    id: std::result::Result<Path<String>, PathRejection>,
    body: std::result::Result<Bytes, BytesRejection>,
) -> Result<Json<LeaseInfo>> {
    let id = path_id(id)?;
    let body = body.map_err(bytes_rejection)?;
    let req: LeaseRequest = if body.iter().all(u8::is_ascii_whitespace) {
        LeaseRequest::default()
    } else {
        serde_json::from_slice(&body)
            .map_err(|e| Error::InvalidRequest(format!("invalid lease body: {e}")))?
    };
    let ttl_s = req.ttl_s(&st.cfg)?;
    st.registry
        .renew(&id, Duration::from_secs(ttl_s), Instant::now())?;
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    Ok(Json(LeaseInfo {
        id,
        ttl_s,
        expires_at: now + ttl_s,
    }))
}

async fn read_file(
    State(st): State<Arc<AppState>>,
    id: std::result::Result<Path<String>, PathRejection>,
    q: std::result::Result<Query<FileQuery>, QueryRejection>,
) -> Result<Response> {
    let id = path_id(id)?;
    let rel = file_query(q)?;
    st.ensure_live(&id)?;
    let max = st.cfg.max_file_bytes;
    let backend = st.backend.clone();
    let data = detached(async move { backend.read_file(&id, &rel, max).await }).await?;
    Ok(([(header::CONTENT_TYPE, "application/octet-stream")], data).into_response())
}

async fn write_file(
    State(st): State<Arc<AppState>>,
    id: std::result::Result<Path<String>, PathRejection>,
    q: std::result::Result<Query<FileQuery>, QueryRejection>,
    body: std::result::Result<Bytes, BytesRejection>,
) -> Result<StatusCode> {
    let id = path_id(id)?;
    let rel = file_query(q)?;
    let data = body.map_err(bytes_rejection)?;
    if data.len() > st.cfg.max_file_bytes {
        return Err(Error::TooLarge(format!(
            "file is larger than the {}-byte limit",
            st.cfg.max_file_bytes
        )));
    }
    st.ensure_live(&id)?;
    let backend = st.backend.clone();
    detached(async move { backend.write_file(&id, &rel, data).await }).await?;
    Ok(StatusCode::NO_CONTENT)
}

/// Reserve capacity for a cold create. At capacity, evict idle pool entries of other pools
/// (oldest first), but only if that makes room (ADR 0011 M3 amendment).
async fn reserve_or_evict(
    st: &Arc<AppState>,
    cost: Cost,
    keep: Option<&str>,
) -> Result<crate::lease::Reservation> {
    loop {
        let refused = match st.registry.reserve(cost) {
            Err(Error::Capacity(m)) => m,
            other => return other,
        };
        let victims = match st.registry.plan_eviction(cost, keep) {
            Some(v) if !v.is_empty() => v,
            _ => return Err(Error::Capacity(refused)),
        };
        tracing::info!(?victims, "at capacity: evicting idle pool entries");
        let mut set = tokio::task::JoinSet::new();
        for id in victims.clone() {
            let st = st.clone();
            set.spawn(async move {
                let r =
                    tokio::time::timeout(crate::lease::DESTROY_TIMEOUT, st.backend.destroy(&id))
                        .await;
                (id, matches!(r, Ok(Ok(()))))
            });
        }
        let mut gone = Vec::new();
        while let Some(Ok((id, ok))) = set.join_next().await {
            if ok {
                gone.push(id);
            } else {
                st.registry.destroy_failed(&id); // the reaper retries it
            }
        }
        st.pools.wake();
        if gone.len() < victims.len() {
            for id in &gone {
                st.registry.remove(id);
            }
            return Err(Error::Capacity(refused));
        }
        match st.registry.swap(&gone, cost) {
            Err(Error::Capacity(_)) => continue, // something else took the room: plan again
            other => return other,
        }
    }
}

/// `GET /v1/pool`: warm-pool and capacity counters.
async fn pool_stats(State(st): State<Arc<AppState>>) -> Json<Value> {
    Json(json!({
        "pools": st.pools.stats(&st),
        "sandboxes": st.registry.stats(),
        "reaped": {
            "lease": st.reaped_lease.load(std::sync::atomic::Ordering::Relaxed),
            "orphan": st.reaped_orphan.load(std::sync::atomic::Ordering::Relaxed),
        },
    }))
}

async fn destroy(
    State(st): State<Arc<AppState>>,
    id: std::result::Result<Path<String>, PathRejection>,
) -> Result<StatusCode> {
    let id = path_id(id)?;
    match st.registry.begin_delete(&id) {
        // Not in this daemon's table (or an idle pool entry, which the API can't reach) (already gone, or another instance's): idempotent
        // success, and the backend is never asked to touch it.
        Begin::NotOurs => return Ok(StatusCode::NO_CONTENT),
        // The reaper (or another DELETE) is destroying it right now; if that fails, the
        // reaper retries. Either way it's on its way out.
        Begin::InFlight => return Ok(StatusCode::NO_CONTENT),
        Begin::Started => {}
    }
    let shared = st.clone();
    let log_id = id.clone();
    // On failure the entry goes back to the reaper, which retries until Docker confirms.
    detached(async move { crate::lease::finish_destroy(&shared, &id).await }).await?;
    tracing::info!(id = %log_id, "sandbox destroyed");
    Ok(StatusCode::NO_CONTENT)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::backend::{Backend, BoxFut, ExecSpec, SandboxSpec};
    use crate::config::{Config, Runtime};
    use axum::body::Body;
    use std::sync::Mutex;
    use tower::ServiceExt;

    /// In-memory backend: lets the HTTP layer be tested without Docker.
    #[derive(Default)]
    struct FakeBackend {
        created: Mutex<Vec<SandboxSpec>>,
        files: Mutex<std::collections::HashMap<String, Bytes>>,
        /// Simulated create latency (slow image, gVisor).
        create_delay: std::time::Duration,
        /// Simulate Docker without the configured runtime.
        runtime_missing: bool,
        /// Simulate Docker failing every create.
        fail_create: bool,
        /// Simulate a destroy that fails (Docker error).
        fail_destroy: std::sync::atomic::AtomicBool,
        execs: std::sync::atomic::AtomicUsize,
        destroyed: Mutex<Vec<String>>,
        destroy_calls: std::sync::atomic::AtomicUsize,
        /// Simulated slow removal (gVisor).
        destroy_delay: std::time::Duration,
        /// Leftover sandboxes `reconcile` reports.
        orphans: usize,
        /// How many reconcile attempts fail on one leftover that won't go away.
        stuck_orphans: usize,
        reconciles: std::sync::atomic::AtomicUsize,
        paused: Mutex<std::collections::HashSet<String>>,
        /// Ids whose unpause fails (a broken pool entry).
        broken: Mutex<std::collections::HashSet<String>>,
        /// Simulate Docker failing every pause.
        fail_pause: bool,
        /// Each sandbox's workspace, as the tar `capture` streams (default `ws-<id>`).
        workspaces: Mutex<std::collections::HashMap<String, Vec<u8>>>,
        /// Simulate `tar -x` failing (a bad archive) on restore.
        fail_restore: bool,
        /// Simulate `tar -c` failing partway, after sending some bytes.
        fail_capture: bool,
        /// Simulated slow restore (a big snapshot).
        restore_delay: std::time::Duration,
        cleanup_retries: std::sync::atomic::AtomicUsize,
    }

    impl Backend for FakeBackend {
        fn runtime(&self) -> Runtime {
            Runtime::Runc
        }
        fn check_runtime(&self) -> BoxFut<'_, ()> {
            let missing = self.runtime_missing;
            Box::pin(async move {
                if missing {
                    Err(Error::Backend("runtime \"runsc\" is not registered".into()))
                } else {
                    Ok(())
                }
            })
        }
        fn ping(&self) -> BoxFut<'_, ()> {
            Box::pin(async { Ok(()) })
        }
        fn create(&self, spec: SandboxSpec) -> BoxFut<'_, SandboxInfo> {
            Box::pin(async move {
                tokio::time::sleep(self.create_delay).await;
                if self.fail_create {
                    return Err(Error::Backend("create container: boom".into()));
                }
                let mut c = self.created.lock().expect("lock");
                c.push(spec);
                Ok(SandboxInfo {
                    id: format!("asbx-{:032x}", c.len()),
                    source: "cold",
                    start_ms: 1,
                    runtime: "runc",
                })
            })
        }
        fn exec<'a>(&'a self, _id: &'a str, spec: ExecSpec) -> BoxFut<'a, ExecResult> {
            Box::pin(async move {
                self.execs.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                if spec.cmd == ["vanish"] {
                    return Err(Error::NotFound("container is gone".into()));
                }
                if spec.cmd == ["die"] {
                    return Err(Error::SandboxDied("sandbox died during exec".into()));
                }
                Ok(ExecResult {
                    exit_code: if spec.cmd == ["oom"] { None } else { Some(0) },
                    stdout: spec.cmd.join(" "),
                    stderr: String::new(),
                    truncated: false,
                    duration_ms: 0,
                    killed: match spec.cmd.first().map(String::as_str) {
                        Some("oom") => Some(crate::backend::Killed::Oom),
                        Some("hang") => Some(crate::backend::Killed::Timeout),
                        _ => None,
                    },
                    sandbox_gone: spec.cmd == ["oom"],
                })
            })
        }
        fn read_file<'a>(&'a self, _id: &'a str, rel: &'a str, _m: usize) -> BoxFut<'a, Bytes> {
            Box::pin(async move {
                self.files
                    .lock()
                    .expect("lock")
                    .get(rel)
                    .cloned()
                    .ok_or_else(|| Error::NotFound("no file".into()))
            })
        }
        fn write_file<'a>(&'a self, _id: &'a str, rel: &'a str, data: Bytes) -> BoxFut<'a, ()> {
            Box::pin(async move {
                self.files.lock().expect("lock").insert(rel.into(), data);
                Ok(())
            })
        }
        fn capture<'a>(
            &'a self,
            id: &'a str,
            sink: tokio::sync::mpsc::Sender<Bytes>,
        ) -> BoxFut<'a, ()> {
            Box::pin(async move {
                let tar = self
                    .workspaces
                    .lock()
                    .expect("lock")
                    .get(id)
                    .cloned()
                    .unwrap_or_else(|| format!("ws-{id}").into_bytes());
                let (a, b) = tar.split_at(tar.len() / 2);
                let _ = sink.send(Bytes::copy_from_slice(a)).await;
                let _ = sink.send(Bytes::copy_from_slice(b)).await;
                // tar can fail after writing everything (e.g. a file vanished mid-read).
                if self.fail_capture {
                    return Err(Error::Backend("snapshot: tar exited Some(1)".into()));
                }
                Ok(())
            })
        }
        fn restore<'a>(
            &'a self,
            id: &'a str,
            mut source: tokio::sync::mpsc::Receiver<Bytes>,
        ) -> BoxFut<'a, ()> {
            Box::pin(async move {
                tokio::time::sleep(self.restore_delay).await;
                let mut got = Vec::new();
                while let Some(c) = source.recv().await {
                    got.extend_from_slice(&c);
                }
                if self.fail_restore {
                    return Err(Error::Backend("restore: tar exited Some(2)".into()));
                }
                self.workspaces
                    .lock()
                    .expect("lock")
                    .insert(id.to_string(), got);
                Ok(())
            })
        }
        fn retry_cleanup(&self) -> BoxFut<'_, ()> {
            Box::pin(async move {
                self.cleanup_retries
                    .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                Ok(())
            })
        }
        fn reconcile(&self) -> BoxFut<'_, crate::backend::Reconciled> {
            Box::pin(async move {
                let n = self
                    .reconciles
                    .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                Ok(crate::backend::Reconciled {
                    removed: self.orphans,
                    // The first `stuck_orphans` attempts can't remove one leftover.
                    failed: if n < self.stuck_orphans {
                        vec!["asbx-stuck".into()]
                    } else {
                        vec![]
                    },
                })
            })
        }
        fn destroy<'a>(&'a self, id: &'a str) -> BoxFut<'a, ()> {
            Box::pin(async move {
                self.destroy_calls
                    .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                tokio::time::sleep(self.destroy_delay).await;
                if self.fail_destroy.load(std::sync::atomic::Ordering::SeqCst) {
                    return Err(Error::Backend("remove container: boom".into()));
                }
                self.destroyed.lock().expect("lock").push(id.to_string());
                Ok(())
            })
        }
        fn pause<'a>(&'a self, id: &'a str) -> BoxFut<'a, ()> {
            Box::pin(async move {
                if self.fail_pause {
                    return Err(Error::Backend("pause container: boom".into()));
                }
                self.paused.lock().expect("lock").insert(id.to_string());
                Ok(())
            })
        }
        fn unpause<'a>(&'a self, id: &'a str) -> BoxFut<'a, ()> {
            Box::pin(async move {
                if self.broken.lock().expect("lock").contains(id) {
                    return Err(Error::NotFound(format!("sandbox {id:?} not found")));
                }
                self.paused.lock().expect("lock").remove(id);
                Ok(())
            })
        }
    }

    fn app_with(cfg: Config) -> (Router, Arc<FakeBackend>) {
        let (app, fake, _) = app_state(cfg, FakeBackend::default());
        (app, fake)
    }

    fn app_state(mut cfg: Config, fake: FakeBackend) -> (Router, Arc<FakeBackend>, Arc<AppState>) {
        // Never the shared default store: each test its own (created only if it snapshots).
        if cfg.snapshot_dir.is_none() {
            cfg.snapshot_dir = Some(
                std::env::temp_dir().join(format!("asbx-unit-{}", uuid::Uuid::new_v4().simple())),
            );
        }
        let fake = Arc::new(fake);
        let st = Arc::new(AppState::new(fake.clone(), Arc::new(cfg)));
        (router(st.clone()), fake, st)
    }

    fn pooled_cfg(pools: &[&str]) -> Config {
        Config {
            pools: pools.iter().map(|s| s.to_string()).collect(),
            ..Config::default()
        }
    }

    /// Run one refill pass and wait for its background creates.
    async fn refill(st: &Arc<AppState>) {
        crate::pool::refill_once(st);
        for _ in 0..200 {
            if st.pools.stats(st).iter().all(|p| p.creating == 0) {
                return;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        panic!("refill did not finish");
    }

    async fn create_body(app: &Router, body: Value) -> Value {
        let (s, b) = call(app, post_json("/v1/sandboxes", body)).await;
        assert_eq!(s, StatusCode::CREATED, "{}", String::from_utf8_lossy(&b));
        serde_json::from_slice(&b).expect("json")
    }

    /// Create a sandbox through the API and return its id.
    async fn create_id(app: &Router, body: Value) -> String {
        let (s, b) = call(app, post_json("/v1/sandboxes", body)).await;
        assert_eq!(s, StatusCode::CREATED, "{}", String::from_utf8_lossy(&b));
        let v: Value = serde_json::from_slice(&b).expect("json");
        v["id"].as_str().expect("id").to_string()
    }

    fn delete(uri: &str) -> axum::http::Request<Body> {
        axum::http::Request::delete(uri)
            .body(Body::empty())
            .expect("request")
    }

    fn app() -> (Router, Arc<FakeBackend>) {
        app_with(Config::default())
    }

    async fn call(app: &Router, req: axum::http::Request<Body>) -> (StatusCode, Bytes) {
        let resp = app.clone().oneshot(req).await.expect("infallible");
        let status = resp.status();
        let body = axum::body::to_bytes(resp.into_body(), usize::MAX)
            .await
            .expect("body");
        (status, body)
    }

    fn post_json(uri: &str, v: Value) -> axum::http::Request<Body> {
        axum::http::Request::post(uri)
            .header(header::CONTENT_TYPE, "application/json")
            .body(Body::from(v.to_string()))
            .expect("request")
    }

    fn code(body: &Bytes) -> String {
        let v: Value = serde_json::from_slice(body).expect("json error body");
        v["code"].as_str().unwrap_or_default().to_string()
    }

    #[tokio::test]
    async fn create_returns_201_with_id() {
        let (app, _) = app();
        let (s, b) = call(&app, post_json("/v1/sandboxes", json!({"image": "img"}))).await;
        assert_eq!(s, StatusCode::CREATED);
        let v: Value = serde_json::from_slice(&b).expect("json");
        assert!(v["id"].as_str().expect("id").starts_with("asbx-"));
        assert_eq!(v["source"], "cold");
    }

    #[tokio::test]
    async fn malformed_json_is_invalid_request() {
        let (app, _) = app();
        let req = axum::http::Request::post("/v1/sandboxes")
            .header(header::CONTENT_TYPE, "application/json")
            .body(Body::from("{not json"))
            .expect("request");
        let (s, b) = call(&app, req).await;
        assert_eq!(s, StatusCode::BAD_REQUEST);
        assert_eq!(code(&b), "invalid_request");
    }

    #[tokio::test]
    async fn idempotency_key_over_http_returns_same_sandbox() {
        let (app, fake) = app();
        let mk = || {
            axum::http::Request::post("/v1/sandboxes")
                .header(header::CONTENT_TYPE, "application/json")
                .header("Idempotency-Key", "retry-1")
                .body(Body::from(json!({"image": "img"}).to_string()))
                .expect("request")
        };
        let (_, a) = call(&app, mk()).await;
        let (_, b) = call(&app, mk()).await;
        assert_eq!(a, b);
        assert_eq!(fake.created.lock().expect("lock").len(), 1);
    }

    #[tokio::test]
    async fn health_is_degraded_when_the_runtime_is_missing() {
        let fake = Arc::new(FakeBackend {
            runtime_missing: true,
            ..FakeBackend::default()
        });
        let app = router(Arc::new(AppState::new(fake, Arc::new(Config::default()))));
        let req = axum::http::Request::get("/health")
            .body(Body::empty())
            .expect("request");
        let (s, body) = call(&app, req).await;
        assert_eq!(s, StatusCode::OK);
        let v: Value = serde_json::from_slice(&body).expect("json");
        assert_eq!(v["status"], "degraded");
        assert_eq!(v["runtime_available"], false);
        assert_eq!(v["docker"], "ok");
    }

    #[tokio::test]
    async fn idempotent_retry_after_client_timeout_reuses_the_sandbox() {
        // Regression: the first request is dropped mid-create (client timeout). The create
        // must still complete and be remembered, so the retry gets the same sandbox.
        let fake = Arc::new(FakeBackend {
            create_delay: std::time::Duration::from_millis(300),
            ..FakeBackend::default()
        });
        let st = Arc::new(AppState::new(fake.clone(), Arc::new(Config::default())));
        let app = router(st);
        let mk = || {
            axum::http::Request::post("/v1/sandboxes")
                .header(header::CONTENT_TYPE, "application/json")
                .header("Idempotency-Key", "slow-1")
                .body(Body::from(json!({"image": "img"}).to_string()))
                .expect("request")
        };
        let dropped = tokio::time::timeout(
            std::time::Duration::from_millis(50),
            app.clone().oneshot(mk()),
        )
        .await;
        assert!(dropped.is_err(), "first request should have been cut off");
        let (s, body) = call(&app, mk()).await;
        assert_eq!(s, StatusCode::CREATED);
        let v: Value = serde_json::from_slice(&body).expect("json");
        assert_eq!(v["id"], format!("asbx-{:032x}", 1));
        assert_eq!(fake.created.lock().expect("lock").len(), 1, "created twice");
    }

    #[tokio::test]
    async fn file_paths_are_confined_before_reaching_backend() {
        let (app, _) = app();
        for path in ["../etc/passwd", "/etc/passwd", "a/../../x", ""] {
            let uri = format!(
                "/v1/sandboxes/asbx-{:032x}/files?path={}",
                1,
                path.replace('/', "%2F")
            );
            let req = axum::http::Request::get(&uri)
                .body(Body::empty())
                .expect("request");
            let (s, b) = call(&app, req).await;
            assert_eq!(s, StatusCode::BAD_REQUEST, "{path}");
            assert_eq!(code(&b), "invalid_path", "{path}");
        }
    }

    #[tokio::test]
    async fn file_round_trip_through_http() {
        let (app, _) = app();
        let id = create_id(&app, json!({"image": "img"})).await;
        let uri = format!("/v1/sandboxes/{id}/files?path=dir%2Fa.txt");
        let put = axum::http::Request::put(&uri)
            .body(Body::from("hello"))
            .expect("request");
        assert_eq!(call(&app, put).await.0, StatusCode::NO_CONTENT);
        let get = axum::http::Request::get(&uri)
            .body(Body::empty())
            .expect("request");
        let (s, b) = call(&app, get).await;
        assert_eq!(s, StatusCode::OK);
        assert_eq!(&b[..], b"hello");
    }

    #[tokio::test]
    async fn oversized_file_is_limit_exceeded() {
        let cfg = Config {
            max_file_bytes: 8,
            ..Config::default()
        };
        let (app, _) = app_with(cfg);
        let uri = format!("/v1/sandboxes/asbx-{:032x}/files?path=a", 1);
        let req = axum::http::Request::put(&uri)
            .body(Body::from(vec![b'x'; 9]))
            .expect("request");
        let (s, b) = call(&app, req).await;
        assert_eq!(s, StatusCode::PAYLOAD_TOO_LARGE);
        assert_eq!(code(&b), "limit_exceeded");
    }

    #[tokio::test]
    async fn lease_renews_and_reports_expiry() {
        let (app, _) = app();
        let id = create_id(&app, json!({"image": "img", "ttl_s": 5})).await;
        let uri = format!("/v1/sandboxes/{id}/lease");
        let (s, b) = call(&app, post_json(&uri, json!({"ttl_s": 60}))).await;
        assert_eq!(s, StatusCode::OK, "{}", String::from_utf8_lossy(&b));
        let v: Value = serde_json::from_slice(&b).expect("json");
        assert_eq!(v["id"], id.as_str());
        assert_eq!(v["ttl_s"], 60);
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("clock")
            .as_secs();
        let exp = v["expires_at"].as_u64().expect("expires_at");
        assert!((now + 59..=now + 61).contains(&exp), "{exp} vs {now}");

        // An empty body renews by the default TTL.
        let req = axum::http::Request::post(&uri)
            .body(Body::empty())
            .expect("request");
        let (s, b) = call(&app, req).await;
        assert_eq!(s, StatusCode::OK);
        let v: Value = serde_json::from_slice(&b).expect("json");
        assert_eq!(v["ttl_s"], Config::default().default_ttl_s);
    }

    #[tokio::test]
    async fn lease_errors_are_typed() {
        let (app, _) = app();
        let unknown = format!("/v1/sandboxes/asbx-{:032x}/lease", 99);
        let (s, b) = call(&app, post_json(&unknown, json!({}))).await;
        assert_eq!((s, code(&b).as_str()), (StatusCode::NOT_FOUND, "not_found"));

        let id = create_id(&app, json!({"image": "img"})).await;
        let uri = format!("/v1/sandboxes/{id}/lease");
        let max = Config::default().max_ttl_s;
        for (body, want) in [
            (json!({"ttl_s": max + 1}), "limit_exceeded"),
            (json!({"ttl_s": 0}), "invalid_request"),
            (json!({"ttl": 5}), "invalid_request"),
        ] {
            let (_, b) = call(&app, post_json(&uri, body.clone())).await;
            assert_eq!(code(&b), want, "{body}");
        }
        let garbage = axum::http::Request::post(&uri)
            .body(Body::from("{nope"))
            .expect("request");
        assert_eq!(code(&call(&app, garbage).await.1), "invalid_request");

        assert_eq!(
            call(&app, delete(&format!("/v1/sandboxes/{id}"))).await.0,
            StatusCode::NO_CONTENT
        );
        let (s, _) = call(&app, post_json(&uri, json!({}))).await;
        assert_eq!(
            s,
            StatusCode::NOT_FOUND,
            "a destroyed sandbox can't be renewed"
        );
    }

    #[tokio::test]
    async fn unknown_ids_never_reach_the_backend() {
        let (app, fake) = app();
        let id = format!("asbx-{:032x}", 42);
        let (s, b) = call(
            &app,
            post_json(
                &format!("/v1/sandboxes/{id}/exec"),
                json!({"cmd": ["true"]}),
            ),
        )
        .await;
        assert_eq!((s, code(&b).as_str()), (StatusCode::NOT_FOUND, "not_found"));
        let get = axum::http::Request::get(format!("/v1/sandboxes/{id}/files?path=a"))
            .body(Body::empty())
            .expect("request");
        assert_eq!(call(&app, get).await.0, StatusCode::NOT_FOUND);
        // Destroying a sandbox that isn't ours is an idempotent no-op.
        assert_eq!(
            call(&app, delete(&format!("/v1/sandboxes/{id}"))).await.0,
            StatusCode::NO_CONTENT
        );
        assert_eq!(fake.execs.load(std::sync::atomic::Ordering::SeqCst), 0);
        assert!(fake.destroyed.lock().expect("lock").is_empty());
    }

    #[tokio::test]
    async fn a_vanished_container_is_forgotten() {
        let (app, fake, st) = app_state(Config::default(), FakeBackend::default());
        let id = create_id(&app, json!({"image": "img"})).await;
        let exec = format!("/v1/sandboxes/{id}/exec");
        let (s, _) = call(&app, post_json(&exec, json!({"cmd": ["vanish"]}))).await;
        assert_eq!(s, StatusCode::NOT_FOUND);
        assert_eq!(st.registry.stats().live, 0, "hidden at once");
        assert_eq!(
            st.registry.stats().used,
            1,
            "capacity held until Docker confirms"
        );
        let (s, _) = call(&app, post_json(&exec, json!({"cmd": ["true"]}))).await;
        assert_eq!(s, StatusCode::NOT_FOUND);
        assert_eq!(
            fake.execs.load(std::sync::atomic::Ordering::SeqCst),
            1,
            "second call fails fast"
        );
        // The reaper confirms the removal and frees the slot; it isn't a lease expiry.
        assert_eq!(crate::lease::reap_once(&st).await, 0);
        assert_eq!(st.registry.stats().used, 0);
        assert_eq!(*fake.destroyed.lock().expect("lock"), vec![id]);
    }

    #[tokio::test]
    async fn a_sandbox_that_died_during_exec_is_handed_to_the_reaper() {
        let (app, _, st) = app_state(Config::default(), FakeBackend::default());
        for cmd in ["die", "oom"] {
            let id = create_id(&app, json!({"image": "img"})).await;
            let exec = format!("/v1/sandboxes/{id}/exec");
            call(&app, post_json(&exec, json!({"cmd": [cmd]}))).await;
            assert_eq!(
                st.registry.stats().live,
                0,
                "{cmd}: dead sandbox still live"
            );
            assert_eq!(
                call(
                    &app,
                    post_json(&format!("/v1/sandboxes/{id}/lease"), json!({}))
                )
                .await
                .0,
                StatusCode::NOT_FOUND,
                "{cmd}: a heartbeat can't keep a dead sandbox's capacity"
            );
            crate::lease::reap_once(&st).await;
            assert_eq!(st.registry.stats().used, 0, "{cmd}");
        }
    }

    #[tokio::test]
    async fn the_reaper_never_races_a_delete_in_flight() {
        let fake = FakeBackend {
            destroy_delay: Duration::from_millis(300),
            ..FakeBackend::default()
        };
        let (app, fake, st) = app_state(Config::default(), fake);
        let id = create_id(&app, json!({"image": "img", "ttl_s": 1})).await;
        tokio::time::sleep(Duration::from_millis(1100)).await; // lease expired, not reaped
        let del = {
            let app = app.clone();
            let uri = format!("/v1/sandboxes/{id}");
            tokio::spawn(async move { call(&app, delete(&uri)).await.0 })
        };
        tokio::time::sleep(Duration::from_millis(50)).await; // DELETE is now in flight
        assert_eq!(
            crate::lease::reap_once(&st).await,
            0,
            "nothing for the reaper"
        );
        assert_eq!(st.registry.stats().used, 1, "held while the DELETE runs");
        // A second DELETE while the first runs: 204, no second removal.
        assert_eq!(
            call(&app, delete(&format!("/v1/sandboxes/{id}"))).await.0,
            StatusCode::NO_CONTENT
        );
        assert_eq!(del.await.expect("join"), StatusCode::NO_CONTENT);
        assert_eq!(
            fake.destroy_calls.load(std::sync::atomic::Ordering::SeqCst),
            1
        );
        assert_eq!(st.registry.stats().used, 0);
    }

    #[tokio::test]
    async fn capacity_is_enforced_and_freed_by_destroy() {
        let cfg = Config {
            capacity_sandboxes: 2,
            capacity_mem_mb: 3000,
            ..Config::default()
        };
        let (app, fake, st) = app_state(cfg, FakeBackend::default());
        let a = create_id(&app, json!({"image": "img", "limits": {"mem_mb": 1024}})).await;
        let _b = create_id(&app, json!({"image": "img", "limits": {"mem_mb": 1024}})).await;
        let (s, b) = call(
            &app,
            post_json(
                "/v1/sandboxes",
                json!({"image": "img", "limits": {"mem_mb": 16}}),
            ),
        )
        .await;
        assert_eq!(
            (s, code(&b).as_str()),
            (StatusCode::SERVICE_UNAVAILABLE, "capacity")
        );
        assert_eq!(
            fake.created.lock().expect("lock").len(),
            2,
            "no container for a refused create"
        );

        assert_eq!(
            call(&app, delete(&format!("/v1/sandboxes/{a}"))).await.0,
            StatusCode::NO_CONTENT
        );
        // Memory: 1024 used, 3000 max, so 2048 fits but 2049 doesn't.
        let (s, b) = call(
            &app,
            post_json(
                "/v1/sandboxes",
                json!({"image": "img", "limits": {"mem_mb": 2049}}),
            ),
        )
        .await;
        assert_eq!(
            (s, code(&b).as_str()),
            (StatusCode::SERVICE_UNAVAILABLE, "capacity")
        );
        create_id(&app, json!({"image": "img", "limits": {"mem_mb": 1976}})).await;
        assert_eq!(st.registry.stats().mem_mb_reserved, 3000);
    }

    #[tokio::test]
    async fn failed_create_releases_its_reservation() {
        let fake = FakeBackend {
            fail_create: true,
            ..FakeBackend::default()
        };
        let (app, _, st) = app_state(Config::default(), fake);
        let (s, b) = call(&app, post_json("/v1/sandboxes", json!({"image": "img"}))).await;
        assert_eq!(
            (s, code(&b).as_str()),
            (StatusCode::BAD_GATEWAY, "backend_error")
        );
        assert_eq!(st.registry.stats().used, 0);
        assert_eq!(st.registry.stats().mem_mb_reserved, 0);
    }

    #[tokio::test]
    async fn idempotent_retry_reserves_once() {
        let (app, fake, st) = app_state(Config::default(), FakeBackend::default());
        for _ in 0..3 {
            let req = axum::http::Request::post("/v1/sandboxes")
                .header(header::CONTENT_TYPE, "application/json")
                .header("idempotency-key", "k1")
                .body(Body::from(json!({"image": "img"}).to_string()))
                .expect("request");
            assert_eq!(call(&app, req).await.0, StatusCode::CREATED);
        }
        assert_eq!(fake.created.lock().expect("lock").len(), 1);
        assert_eq!(st.registry.stats().used, 1);
    }

    #[tokio::test]
    async fn failed_destroy_keeps_capacity_until_retried() {
        let (app, fake, st) = app_state(Config::default(), FakeBackend::default());
        let id = create_id(&app, json!({"image": "img"})).await;
        fake.fail_destroy
            .store(true, std::sync::atomic::Ordering::SeqCst);
        let (s, b) = call(&app, delete(&format!("/v1/sandboxes/{id}"))).await;
        assert_eq!(
            (s, code(&b).as_str()),
            (StatusCode::BAD_GATEWAY, "backend_error")
        );
        let stats = st.registry.stats();
        assert_eq!(
            (stats.live, stats.used),
            (0, 1),
            "hidden, but still holding capacity"
        );
        assert_eq!(
            st.registry.take_expired(Instant::now()),
            vec![crate::lease::Due {
                id,
                why: crate::lease::Why::Delete
            }],
            "the reaper retries it"
        );
    }

    #[tokio::test]
    async fn health_reports_instance_capacity_and_reaping() {
        let cfg = Config {
            instance: "unit-1".into(),
            ..Config::default()
        };
        let (app, _) = app_with(cfg);
        create_id(&app, json!({"image": "img", "limits": {"mem_mb": 512}})).await;
        let req = axum::http::Request::get("/health")
            .body(Body::empty())
            .expect("request");
        let (_, b) = call(&app, req).await;
        let v: Value = serde_json::from_slice(&b).expect("json");
        assert_eq!(v["instance"], "unit-1");
        assert_eq!(v["sandboxes"]["live"], 1);
        assert_eq!(v["sandboxes"]["mem_mb_reserved"], 512);
        assert_eq!(v["sandboxes"]["capacity_sandboxes"], 32);
        assert_eq!(v["sandboxes"]["disk_mb_reserved"], 1024);
        assert_eq!(v["sandboxes"]["threads_reserved"], 1152);
        assert_eq!(v["sandboxes"]["capacity_disk_mb"], 32768);
        assert_eq!(v["sandboxes"]["capacity_threads"], 65536);
        assert_eq!(v["reaped"]["lease"], 0);
        assert_eq!(v["reaped"]["orphan"], 0);
    }

    #[tokio::test]
    async fn reaper_destroys_expired_sandboxes_and_counts_them() {
        let (app, fake, st) = app_state(Config::default(), FakeBackend::default());
        let id = create_id(&app, json!({"image": "img", "ttl_s": 1})).await;
        assert_eq!(crate::lease::reap_once(&st).await, 0, "not expired yet");
        tokio::time::sleep(Duration::from_millis(1100)).await;
        assert_eq!(crate::lease::reap_once(&st).await, 1);
        assert_eq!(*fake.destroyed.lock().expect("lock"), vec![id.clone()]);
        assert_eq!(st.registry.stats().used, 0);
        let (s, _) = call(
            &app,
            post_json(
                &format!("/v1/sandboxes/{id}/exec"),
                json!({"cmd": ["true"]}),
            ),
        )
        .await;
        assert_eq!(s, StatusCode::NOT_FOUND);
        let req = axum::http::Request::get("/health")
            .body(Body::empty())
            .expect("request");
        let v: Value = serde_json::from_slice(&call(&app, req).await.1).expect("json");
        assert_eq!(v["reaped"]["lease"], 1);
    }

    #[tokio::test]
    async fn renewal_keeps_a_sandbox_past_its_first_ttl() {
        let (app, _, st) = app_state(Config::default(), FakeBackend::default());
        let id = create_id(&app, json!({"image": "img", "ttl_s": 2})).await;
        let lease = format!("/v1/sandboxes/{id}/lease");
        for _ in 0..4 {
            tokio::time::sleep(Duration::from_millis(600)).await;
            assert_eq!(
                call(&app, post_json(&lease, json!({"ttl_s": 2}))).await.0,
                StatusCode::OK
            );
            assert_eq!(crate::lease::reap_once(&st).await, 0);
        }
        let (s, _) = call(
            &app,
            post_json(
                &format!("/v1/sandboxes/{id}/exec"),
                json!({"cmd": ["true"]}),
            ),
        )
        .await;
        assert_eq!(s, StatusCode::OK, "alive after 2.4 s on a 2 s lease");
    }

    #[tokio::test]
    async fn reaper_retries_a_failed_destroy() {
        let (app, fake, st) = app_state(Config::default(), FakeBackend::default());
        create_id(&app, json!({"image": "img", "ttl_s": 1})).await;
        fake.fail_destroy
            .store(true, std::sync::atomic::Ordering::SeqCst);
        tokio::time::sleep(Duration::from_millis(1100)).await;
        assert_eq!(crate::lease::reap_once(&st).await, 0);
        assert_eq!(
            st.registry.stats().used,
            1,
            "capacity held while the destroy fails"
        );
        fake.fail_destroy
            .store(false, std::sync::atomic::Ordering::SeqCst);
        assert_eq!(crate::lease::reap_once(&st).await, 1);
        assert_eq!(st.registry.stats().used, 0);
    }

    #[tokio::test]
    async fn drain_destroys_everything_in_the_table() {
        let (app, fake, st) = app_state(Config::default(), FakeBackend::default());
        for _ in 0..3 {
            create_id(&app, json!({"image": "img"})).await;
        }
        assert_eq!(crate::lease::drain(&st, Duration::from_secs(5)).await, 3);
        assert_eq!(fake.destroyed.lock().expect("lock").len(), 3);
        assert_eq!(st.registry.stats().used, 0);
    }

    #[tokio::test]
    async fn reconciliation_runs_once_before_the_first_create() {
        let fake = FakeBackend {
            orphans: 3,
            ..FakeBackend::default()
        };
        let (app, fake, st) = app_state(Config::default(), fake);
        assert!(!st.reconciled());
        for _ in 0..2 {
            create_id(&app, json!({"image": "img"})).await;
        }
        assert_eq!(fake.reconciles.load(std::sync::atomic::Ordering::SeqCst), 1);
        let req = axum::http::Request::get("/health")
            .body(Body::empty())
            .expect("request");
        let v: Value = serde_json::from_slice(&call(&app, req).await.1).expect("json");
        assert_eq!(v["reconciled"], true);
        assert_eq!(v["reaped"]["orphan"], 3);
    }

    #[tokio::test]
    async fn a_stuck_leftover_blocks_creates_and_degrades_health_until_removed() {
        let fake = FakeBackend {
            stuck_orphans: 3,
            ..FakeBackend::default()
        };
        let (app, fake, st) = app_state(Config::default(), fake);
        let attempts = || fake.reconciles.load(std::sync::atomic::Ordering::SeqCst);
        let health = || {
            let app = app.clone();
            async move {
                let req = axum::http::Request::get("/health")
                    .body(Body::empty())
                    .expect("request");
                serde_json::from_slice::<Value>(&call(&app, req).await.1).expect("json")
            }
        };
        let v = health().await; // attempt 1 fails
        assert_eq!(
            (v["status"].as_str(), v["reconciled"].as_bool()),
            (Some("degraded"), Some(false))
        );
        assert_eq!(health().await["status"], "degraded");
        assert_eq!(attempts(), 1, "later probes don't retry inline");
        crate::lease::reap_once(&st).await; // attempt 2: the reaper retries
        assert_eq!(attempts(), 2);
        let (s, b) = call(&app, post_json("/v1/sandboxes", json!({"image": "img"}))).await; // attempt 3
        assert_eq!(
            (s, code(&b).as_str()),
            (StatusCode::BAD_GATEWAY, "backend_error")
        );
        assert!(String::from_utf8_lossy(&b).contains("asbx-stuck"));
        assert!(fake.created.lock().expect("lock").is_empty());
        create_id(&app, json!({"image": "img"})).await; // attempt 4 succeeds
        assert!(st.reconciled());
        assert_eq!(health().await["status"], "ok");
        assert_eq!(attempts(), 4);
    }

    #[tokio::test]
    async fn a_pool_hit_claims_a_paused_entry_and_refill_tops_it_up() {
        let (app, fake, st) = app_state(
            pooled_cfg(&["image=img,target=2,max=3"]),
            FakeBackend::default(),
        );
        refill(&st).await;
        let entries: Vec<String> = (1..=2).map(|i| format!("asbx-{i:032x}")).collect();
        assert_eq!(st.registry.pooled(&st.pools.stats(&st)[0].key), 2);
        assert!(fake
            .created
            .lock()
            .expect("lock")
            .iter()
            .all(|s| s.pool.is_some() && s.labels.is_empty()));
        for id in &entries {
            assert!(
                fake.paused.lock().expect("lock").contains(id),
                "{id} not paused"
            );
            let (s, _) = call(
                &app,
                post_json(
                    &format!("/v1/sandboxes/{id}/exec"),
                    json!({"cmd": ["true"]}),
                ),
            )
            .await;
            assert_eq!(s, StatusCode::NOT_FOUND, "idle entries aren't reachable");
        }

        let v = create_body(
            &app,
            json!({"image": "img", "labels": {"step": "s1"}, "ttl_s": 60}),
        )
        .await;
        assert_eq!(v["source"], "pool");
        let id = v["id"].as_str().expect("id").to_string();
        assert!(entries.contains(&id));
        assert!(
            !fake.paused.lock().expect("lock").contains(&id),
            "claimed entry was unpaused"
        );
        assert_eq!(
            st.registry.labels(&id).expect("labels")["step"],
            "s1",
            "caller labels live in the table"
        );
        let (s, _) = call(
            &app,
            post_json(
                &format!("/v1/sandboxes/{id}/exec"),
                json!({"cmd": ["true"]}),
            ),
        )
        .await;
        assert_eq!(s, StatusCode::OK);

        // Different limits: not this pool, a cold create, and not a miss.
        let v = create_body(&app, json!({"image": "img", "limits": {"mem_mb": 512}})).await;
        assert_eq!(v["source"], "cold");

        let req = axum::http::Request::get("/v1/pool")
            .body(Body::empty())
            .expect("request");
        let p: Value = serde_json::from_slice(&call(&app, req).await.1).expect("json");
        let p0 = &p["pools"][0];
        assert_eq!(
            (
                p0["ready"].as_u64(),
                p0["hits"].as_u64(),
                p0["misses"].as_u64()
            ),
            (Some(1), Some(1), Some(0))
        );
        assert_eq!(p["sandboxes"]["pooled"], 1);
        assert_eq!(p["sandboxes"]["live"], 2);

        refill(&st).await;
        assert_eq!(st.pools.stats(&st)[0].ready, 2, "topped back up to target");
        assert!(st.pools.stats(&st)[0].last_refill_ms.is_some());
    }

    #[tokio::test]
    async fn an_empty_pool_is_a_miss_and_grows_its_goal_up_to_max() {
        let (app, _, st) = app_state(
            pooled_cfg(&["image=img,target=1,max=2"]),
            FakeBackend::default(),
        );
        for _ in 0..3 {
            assert_eq!(
                create_body(&app, json!({"image": "img"})).await["source"],
                "cold"
            );
        }
        let p = &st.pools.stats(&st)[0];
        assert_eq!((p.misses, p.goal), (3, 2));
        refill(&st).await;
        assert_eq!(st.pools.stats(&st)[0].ready, 2, "never over max");
    }

    #[tokio::test]
    async fn a_broken_entry_is_destroyed_and_the_create_falls_through() {
        let (app, fake, st) = app_state(
            pooled_cfg(&["image=img,target=2,max=2"]),
            FakeBackend::default(),
        );
        refill(&st).await;
        let entries: Vec<String> = (1..=2).map(|i| format!("asbx-{i:032x}")).collect();
        fake.broken
            .lock()
            .expect("lock")
            .extend(entries.iter().cloned());
        let v = create_body(&app, json!({"image": "img"})).await;
        assert_eq!(v["source"], "cold", "fell through to a working sandbox");
        assert!(!entries.contains(&v["id"].as_str().expect("id").to_string()));
        let p = &st.pools.stats(&st)[0];
        assert_eq!((p.broken, p.misses, p.hits), (2, 1, 0));
        for _ in 0..100 {
            if fake.destroyed.lock().expect("lock").len() == 2 {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        let mut gone = fake.destroyed.lock().expect("lock").clone();
        gone.sort();
        assert_eq!(gone, entries, "broken entries destroyed");
        assert_eq!(st.registry.stats().used, 1, "their capacity freed");
    }

    #[tokio::test]
    async fn at_capacity_a_create_evicts_idle_entries_of_other_pools() {
        let cfg = Config {
            capacity_sandboxes: 2,
            ..pooled_cfg(&["image=a,target=2,max=2"])
        };
        let (app, fake, st) = app_state(cfg, FakeBackend::default());
        refill(&st).await;
        assert_eq!(st.registry.stats().used, 2);
        let v = create_body(&app, json!({"image": "b"})).await;
        assert_eq!(v["source"], "cold");
        assert_eq!(
            *fake.destroyed.lock().expect("lock"),
            vec![format!("asbx-{:032x}", 1)],
            "oldest evicted"
        );
        assert_eq!(st.registry.stats().used, 2);

        refill(&st).await;
        assert_eq!(
            st.pools.stats(&st)[0].ready,
            1,
            "refill never evicts or overshoots capacity"
        );
        assert_eq!(
            create_body(&app, json!({"image": "a"})).await["source"],
            "pool"
        );
        let (s, b) = call(&app, post_json("/v1/sandboxes", json!({"image": "c"}))).await;
        assert_eq!(
            (s, code(&b).as_str()),
            (StatusCode::SERVICE_UNAVAILABLE, "capacity"),
            "nothing left to evict"
        );
    }

    #[tokio::test]
    async fn concurrent_creates_never_share_a_pool_entry() {
        let (app, _, st) = app_state(
            pooled_cfg(&["image=img,target=4,max=4"]),
            FakeBackend::default(),
        );
        refill(&st).await;
        let tasks: Vec<_> = (0..8)
            .map(|_| {
                let app = app.clone();
                tokio::spawn(async move { create_body(&app, json!({"image": "img"})).await })
            })
            .collect();
        let mut ids = std::collections::HashSet::new();
        let mut hits = 0;
        for t in tasks {
            let v = t.await.expect("join");
            hits += usize::from(v["source"] == "pool");
            assert!(
                ids.insert(v["id"].as_str().expect("id").to_string()),
                "shared: {v}"
            );
        }
        assert_eq!(hits, 4);
        assert_eq!(st.registry.stats().live, 8);
    }

    async fn wait_for(what: &str, mut cond: impl FnMut() -> bool) {
        for _ in 0..300 {
            if cond() {
                return;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        panic!("timed out waiting for {what}");
    }

    async fn snapshot_of(app: &Router, id: &str) -> (StatusCode, Value) {
        let (s, b) = call(
            app,
            axum::http::Request::post(format!("/v1/sandboxes/{id}/snapshot"))
                .body(Body::empty())
                .expect("request"),
        )
        .await;
        (s, serde_json::from_slice(&b).unwrap_or(Value::Null))
    }

    #[tokio::test]
    async fn snapshot_and_restore_round_trip_by_content() {
        let (app, fake, _st) = app_state(Config::default(), FakeBackend::default());
        let a = create_id(&app, json!({"image": "img"})).await;
        fake.workspaces
            .lock()
            .expect("lock")
            .insert(a.clone(), b"the files".to_vec());
        let (s, v) = snapshot_of(&app, &a).await;
        assert_eq!(s, StatusCode::CREATED, "{v}");
        let sid = v["snapshot_id"].as_str().expect("id").to_string();
        assert_eq!(v["tar_bytes"], 9);
        assert!(crate::snapshot::is_snapshot_id(&sid));
        // Same content, same id.
        let (_, v2) = snapshot_of(&app, &a).await;
        assert_eq!(v2["snapshot_id"], sid.as_str());
        // Restore into a new sandbox.
        let b = create_id(&app, json!({"image": "img", "from_snapshot": sid})).await;
        assert_eq!(
            fake.workspaces
                .lock()
                .expect("lock")
                .get(&b)
                .map(Vec::as_slice),
            Some(&b"the files"[..])
        );
    }

    #[tokio::test]
    async fn a_restore_longer_than_the_ttl_is_not_reaped_and_the_ttl_starts_after_it() {
        let fake = FakeBackend {
            restore_delay: Duration::from_millis(1500),
            ..FakeBackend::default()
        };
        let (app, _, st) = app_state(Config::default(), fake);
        let a = create_id(&app, json!({"image": "img"})).await;
        let sid = snapshot_of(&app, &a).await.1["snapshot_id"]
            .as_str()
            .expect("id")
            .to_string();
        // The reaper runs throughout the restore.
        let reaper = {
            let st = st.clone();
            tokio::spawn(async move {
                loop {
                    crate::lease::reap_once(&st).await;
                    tokio::time::sleep(Duration::from_millis(50)).await;
                }
            })
        };
        let (s, b) = call(
            &app,
            post_json(
                "/v1/sandboxes",
                json!({"image": "img", "ttl_s": 1, "from_snapshot": sid}),
            ),
        )
        .await;
        assert_eq!(s, StatusCode::CREATED, "{}", String::from_utf8_lossy(&b));
        let id = serde_json::from_slice::<Value>(&b).expect("json")["id"]
            .as_str()
            .expect("id")
            .to_string();
        let now = Instant::now();
        assert!(
            st.registry.contains(&id, now + Duration::from_millis(800)),
            "a full TTL left"
        );
        assert!(
            !st.registry.contains(&id, now + Duration::from_millis(1100)),
            "and only the TTL"
        );
        reaper.abort();
    }

    #[tokio::test]
    async fn the_reaper_retries_failed_create_cleanups() {
        let (_, fake, st) = app_state(Config::default(), FakeBackend::default());
        crate::lease::reap_once(&st).await;
        crate::lease::reap_once(&st).await;
        assert_eq!(
            fake.cleanup_retries
                .load(std::sync::atomic::Ordering::SeqCst),
            2
        );
    }

    #[tokio::test]
    async fn an_unknown_snapshot_creates_nothing() {
        let (app, fake, st) = app_state(Config::default(), FakeBackend::default());
        let (s, b) = call(
            &app,
            post_json(
                "/v1/sandboxes",
                json!({"image": "img", "from_snapshot": "0".repeat(64)}),
            ),
        )
        .await;
        assert_eq!((s, code(&b).as_str()), (StatusCode::NOT_FOUND, "not_found"));
        let (s, b) = call(
            &app,
            post_json(
                "/v1/sandboxes",
                json!({"image": "img", "from_snapshot": "../../etc"}),
            ),
        )
        .await;
        assert_eq!(
            (s, code(&b).as_str()),
            (StatusCode::BAD_REQUEST, "invalid_request")
        );
        assert!(fake.created.lock().expect("lock").is_empty());
        assert_eq!(st.registry.stats().used, 0);
    }

    #[tokio::test]
    async fn a_failed_restore_destroys_the_new_sandbox() {
        let fake = FakeBackend {
            fail_restore: true,
            ..FakeBackend::default()
        };
        let (app, fake, st) = app_state(Config::default(), fake);
        let a = create_id(&app, json!({"image": "img"})).await;
        let sid = snapshot_of(&app, &a).await.1["snapshot_id"]
            .as_str()
            .expect("id")
            .to_string();
        let (s, b) = call(
            &app,
            post_json(
                "/v1/sandboxes",
                json!({"image": "img", "from_snapshot": sid}),
            ),
        )
        .await;
        assert_eq!(
            (s, code(&b).as_str()),
            (StatusCode::BAD_GATEWAY, "backend_error")
        );
        let created = fake.created.lock().expect("lock").len();
        assert_eq!(created, 2, "the restore target was created");
        assert_eq!(
            fake.destroyed.lock().expect("lock").len(),
            1,
            "and destroyed, never handed out"
        );
        assert_eq!(
            st.registry.stats().used,
            1,
            "only the first sandbox holds capacity"
        );
    }

    #[tokio::test]
    async fn a_failed_capture_keeps_nothing() {
        let fake = FakeBackend {
            fail_capture: true,
            ..FakeBackend::default()
        };
        let (app, _, st) = app_state(Config::default(), fake);
        let a = create_id(&app, json!({"image": "img"})).await;
        let (s, v) = snapshot_of(&app, &a).await;
        assert_eq!(s, StatusCode::BAD_GATEWAY, "{v}");
        assert_eq!(st.snapshots.used_bytes(), 0);
        let dir = st.cfg.snapshot_dir();
        let left: Vec<_> = std::fs::read_dir(&dir).expect("dir").collect();
        assert!(left.is_empty(), "{left:?}");
    }

    #[tokio::test]
    async fn a_capture_never_deletes_an_identical_stored_snapshot() {
        // Store the content first, then a capture of the same bytes that fails in the
        // sandbox after sending all of them: the stored snapshot must survive.
        let (app, fake, st) = app_state(Config::default(), FakeBackend::default());
        let a = create_id(&app, json!({"image": "img"})).await;
        let sid = snapshot_of(&app, &a).await.1["snapshot_id"]
            .as_str()
            .expect("id")
            .to_string();
        let fake2 = FakeBackend {
            fail_capture: true,
            ..FakeBackend::default()
        };
        fake2.workspaces.lock().expect("lock").insert(
            a.clone(),
            fake.workspaces
                .lock()
                .expect("lock")
                .get(&a)
                .cloned()
                .unwrap_or_else(|| format!("ws-{a}").into_bytes()),
        );
        // A second daemon state on the same store directory, whose capture of the very same
        // bytes fails at the end.
        let st2 = Arc::new(AppState::new(Arc::new(fake2), st.cfg.clone()));
        assert!(crate::snapshot::capture(&st2, &a).await.is_err());
        assert!(st.snapshots.exists(&sid).await.expect("exists"));
    }

    #[tokio::test]
    async fn snapshot_store_full_is_capacity_and_delete_frees_it() {
        let cfg = Config {
            max_snapshot_store_mb: 1,
            ..Config::default()
        };
        let (app, fake, _st) = app_state(cfg, FakeBackend::default());
        let a = create_id(&app, json!({"image": "img"})).await;
        // 2 MiB of incompressible bytes: more than the 1 MiB store.
        let mut x = 0x9e37_79b9_7f4a_7c15u64;
        let noise: Vec<u8> = (0..2 * 1024 * 1024)
            .map(|_| {
                x ^= x << 13;
                x ^= x >> 7;
                x ^= x << 17;
                x as u8
            })
            .collect();
        fake.workspaces
            .lock()
            .expect("lock")
            .insert(a.clone(), noise);
        let (s, v) = snapshot_of(&app, &a).await;
        assert_eq!(
            (s, v["code"].as_str()),
            (StatusCode::SERVICE_UNAVAILABLE, Some("capacity"))
        );
        fake.workspaces
            .lock()
            .expect("lock")
            .insert(a.clone(), b"small".to_vec());
        let (s, v) = snapshot_of(&app, &a).await;
        assert_eq!(s, StatusCode::CREATED, "{v}");
        let sid = v["snapshot_id"].as_str().expect("id");
        for _ in 0..2 {
            let (s, _) = call(&app, delete(&format!("/v1/snapshots/{sid}"))).await;
            assert_eq!(s, StatusCode::NO_CONTENT, "idempotent");
        }
        let (s, b) = call(&app, delete("/v1/snapshots/nope")).await;
        assert_eq!(
            (s, code(&b).as_str()),
            (StatusCode::BAD_REQUEST, "invalid_request")
        );
    }

    #[tokio::test]
    async fn snapshot_of_an_unknown_sandbox_is_not_found() {
        let (app, _, _) = app_state(Config::default(), FakeBackend::default());
        let (s, v) = snapshot_of(&app, &format!("asbx-{:032x}", 7)).await;
        assert_eq!(
            (s, v["code"].as_str()),
            (StatusCode::NOT_FOUND, Some("not_found"))
        );
    }

    #[tokio::test]
    async fn drain_destroys_a_refill_still_in_flight() {
        let fake = FakeBackend {
            create_delay: Duration::from_millis(200),
            ..FakeBackend::default()
        };
        let (_, fake, st) = app_state(pooled_cfg(&["image=img,target=1,max=1"]), fake);
        crate::pool::refill_once(&st); // creating: a reservation, no table entry yet
        assert_eq!((st.registry.stats().used, st.registry.all().len()), (1, 0));
        assert_eq!(crate::lease::drain(&st, Duration::from_secs(5)).await, 1);
        assert_eq!(
            fake.destroyed.lock().expect("lock").len(),
            1,
            "its container is gone"
        );
        assert_eq!(st.registry.stats().used, 0);
    }

    #[tokio::test]
    async fn the_background_refiller_keeps_pools_at_target() {
        let (app, _, st) = app_state(
            pooled_cfg(&["image=img,target=2,max=2"]),
            FakeBackend::default(),
        );
        let refiller = crate::pool::spawn_refiller(st.clone());
        let ready = || st.pools.stats(&st)[0].ready;
        wait_for("initial fill", || ready() == 2).await;
        assert!(st.reconciled(), "the refiller reconciles first");
        assert_eq!(
            create_body(&app, json!({"image": "img"})).await["source"],
            "pool"
        );
        wait_for("refill after a claim", || ready() == 2).await;
        tokio::time::sleep(Duration::from_millis(100)).await;
        assert_eq!(st.registry.stats().pooled, 2, "never over target");
        refiller.abort();
    }

    #[tokio::test]
    async fn a_failing_refill_backs_off() {
        let fake = FakeBackend {
            fail_create: true,
            ..FakeBackend::default()
        };
        let (_, _, st) = app_state(pooled_cfg(&["image=img,target=1,max=1"]), fake);
        refill(&st).await;
        assert_eq!(st.pools.stats(&st)[0].refill_errors, 1);
        assert_eq!(
            st.registry.stats().used,
            0,
            "the failed create's reservation is released"
        );
        refill(&st).await;
        assert_eq!(
            st.pools.stats(&st)[0].refill_errors,
            1,
            "backing off: no retry yet"
        );
    }

    #[tokio::test]
    async fn a_grown_pool_decays_back_to_target_and_trims() {
        let (app, fake, st) = app_state(
            pooled_cfg(&["image=img,target=1,max=3"]),
            FakeBackend::default(),
        );
        for _ in 0..2 {
            create_body(&app, json!({"image": "img"})).await; // misses: goal 3
        }
        refill(&st).await;
        assert_eq!(
            (st.pools.stats(&st)[0].goal, st.pools.stats(&st)[0].ready),
            (3, 3)
        );
        let defaults = crate::limits::LimitsRequest::default()
            .resolve(&st.cfg)
            .expect("defaults");
        let pool = st.pools.find("img", &defaults).expect("pool").clone();
        pool.age_last_miss(crate::pool::GOAL_DECAY);
        crate::pool::refill_once(&st);
        wait_for("trim", || fake.destroyed.lock().expect("lock").len() == 2).await;
        let p = &st.pools.stats(&st)[0];
        assert_eq!((p.goal, p.ready), (1, 1));
    }

    #[tokio::test]
    async fn an_entry_that_wont_pause_keeps_its_capacity_until_removed() {
        let fake = FakeBackend {
            fail_pause: true,
            ..FakeBackend::default()
        };
        fake.fail_destroy
            .store(true, std::sync::atomic::Ordering::SeqCst);
        let (_, fake, st) = app_state(pooled_cfg(&["image=img,target=1,max=1"]), fake);
        refill(&st).await;
        wait_for("destroy attempt", || {
            fake.destroy_calls.load(std::sync::atomic::Ordering::SeqCst) >= 1
        })
        .await;
        tokio::time::sleep(Duration::from_millis(20)).await;
        let s = st.registry.stats();
        assert_eq!((s.used, s.pooled), (1, 0), "held, not claimable");
        fake.fail_destroy
            .store(false, std::sync::atomic::Ordering::SeqCst);
        crate::lease::reap_once(&st).await;
        assert_eq!(st.registry.stats().used, 0, "freed once Docker confirms");
    }

    #[tokio::test]
    async fn a_broken_entry_falls_through_even_at_capacity() {
        let cfg = Config {
            capacity_sandboxes: 2,
            ..pooled_cfg(&["image=img,target=2,max=2"])
        };
        let (app, fake, st) = app_state(cfg, FakeBackend::default());
        refill(&st).await;
        assert_eq!(st.registry.stats().used, 2);
        let entries: Vec<String> = (1..=2).map(|i| format!("asbx-{i:032x}")).collect();
        fake.broken.lock().expect("lock").extend(entries);
        let v = create_body(&app, json!({"image": "img"})).await;
        assert_eq!(
            v["source"], "cold",
            "the broken entries' slots were freed first"
        );
        assert_eq!(st.registry.stats().used, 1);
    }

    #[tokio::test]
    async fn delete_of_an_idle_pool_entry_is_a_no_op() {
        let (app, fake, st) = app_state(
            pooled_cfg(&["image=img,target=1,max=1"]),
            FakeBackend::default(),
        );
        refill(&st).await;
        let id = format!("asbx-{:032x}", 1);
        assert_eq!(
            call(&app, delete(&format!("/v1/sandboxes/{id}"))).await.0,
            StatusCode::NO_CONTENT
        );
        assert!(fake.destroyed.lock().expect("lock").is_empty());
        assert_eq!(st.registry.stats().pooled, 1);
    }

    #[tokio::test]
    async fn drain_destroys_pool_entries_too() {
        let (_, fake, st) = app_state(
            pooled_cfg(&["image=img,target=3,max=3"]),
            FakeBackend::default(),
        );
        refill(&st).await;
        assert_eq!(crate::lease::drain(&st, Duration::from_secs(5)).await, 3);
        assert_eq!(fake.destroyed.lock().expect("lock").len(), 3);
        assert_eq!(st.registry.stats().used, 0);
        crate::pool::refill_once(&st);
        assert_eq!(
            st.registry.stats().used,
            0,
            "no refill after shutdown began"
        );
    }

    #[tokio::test]
    async fn unknown_route_is_typed_not_found() {
        let (app, _) = app();
        let req = axum::http::Request::get("/v2/nope")
            .body(Body::empty())
            .expect("request");
        let (s, b) = call(&app, req).await;
        assert_eq!(s, StatusCode::NOT_FOUND);
        assert_eq!(code(&b), "not_found");
    }

    #[tokio::test]
    async fn tcp_mode_requires_bearer_token() {
        let cfg = Config {
            listen: Listen::parse("tcp://127.0.0.1:7070").expect("valid"),
            token: Some("0123456789abcdef".into()),
            ..Config::default()
        };
        let (app, _) = app_with(cfg);
        let get = |auth: Option<&str>| {
            let mut b = axum::http::Request::get("/health");
            if let Some(a) = auth {
                b = b.header(header::AUTHORIZATION, a);
            }
            b.body(Body::empty()).expect("request")
        };
        let (s, b) = call(&app, get(None)).await;
        assert_eq!(s, StatusCode::UNAUTHORIZED);
        assert_eq!(code(&b), "unauthorized");
        assert_eq!(
            call(&app, get(Some("Bearer wrong-token-000000"))).await.0,
            StatusCode::UNAUTHORIZED
        );
        assert_eq!(
            call(&app, get(Some("Bearer 0123456789abcdef"))).await.0,
            StatusCode::OK
        );
    }

    #[tokio::test]
    async fn unix_mode_needs_no_token() {
        let (app, _) = app();
        let req = axum::http::Request::get("/health")
            .body(Body::empty())
            .expect("request");
        let (s, b) = call(&app, req).await;
        assert_eq!(s, StatusCode::OK);
        let v: Value = serde_json::from_slice(&b).expect("json");
        assert_eq!(v["runtime"], "runc");
        assert_eq!(v["isolated"], false);
    }

    #[test]
    fn constant_time_eq_works() {
        assert!(constant_time_eq(b"abc", b"abc"));
        assert!(!constant_time_eq(b"abc", b"abd"));
        assert!(!constant_time_eq(b"abc", b"abcd"));
    }

    async fn scrape(app: &Router) -> String {
        let req = axum::http::Request::get("/metrics")
            .body(Body::empty())
            .expect("request");
        let (s, b) = call(app, req).await;
        assert_eq!(s, StatusCode::OK);
        String::from_utf8(b.to_vec()).expect("utf8")
    }

    #[track_caller]
    fn has(text: &str, line: &str) {
        assert!(text.lines().any(|l| l == line), "no {line:?} in:\n{text}");
    }

    #[tokio::test]
    async fn metrics_count_starts_claims_kills_and_snapshots() {
        let cfg = pooled_cfg(&["image=warm,target=1"]);
        let (app, _, st) = app_state(cfg, FakeBackend::default());
        has(
            &scrape(&app).await,
            "asbx_exec_killed_total{reason=\"oom\"} 0",
        );

        let cold = create_id(&app, json!({"image": "img"})).await;
        create_id(&app, json!({"image": "warm"})).await; // empty pool: a miss
        refill(&st).await;
        create_id(&app, json!({"image": "warm"})).await; // a hit
        let (s, snap) = snapshot_of(&app, &cold).await;
        assert_eq!(s, StatusCode::CREATED, "{snap}");
        for cmd in ["true", "hang", "oom"] {
            let uri = format!("/v1/sandboxes/{cold}/exec");
            let (s, _) = call(&app, post_json(&uri, json!({"cmd": [cmd]}))).await;
            assert_eq!(s, StatusCode::OK);
        }

        let text = scrape(&app).await;
        for line in [
            "asbx_runtime_info{runtime=\"runc\",isolated=\"false\"} 1",
            "asbx_sandbox_start_seconds_count{source=\"cold\",runtime=\"runc\"} 2",
            "asbx_sandbox_start_seconds_count{source=\"pool\",runtime=\"runc\"} 1",
            "asbx_exec_seconds_count{runtime=\"runc\"} 3",
            "asbx_exec_killed_total{reason=\"oom\"} 1",
            "asbx_exec_killed_total{reason=\"timeout\"} 1",
            "asbx_pool_claims_total{result=\"hit\"} 1",
            "asbx_pool_claims_total{result=\"miss\"} 1",
            "asbx_active_sandboxes 2", // the OOM took the first one
            "asbx_reaped_total{reason=\"lease\"} 0",
        ] {
            has(&text, line);
        }
        assert!(text.ends_with("# EOF\n"), "{text}");
        assert!(!text.contains(&cold), "a sandbox id in a label:\n{text}");
        // The list the dashboard test reads is exactly what is exported.
        let mut names: Vec<&str> = text
            .lines()
            .filter_map(|l| l.strip_prefix("# TYPE "))
            .collect();
        names.sort_unstable();
        let listed = include_str!("../../../observability/sandboxd-metrics.txt");
        assert_eq!(names, listed.lines().collect::<Vec<_>>());
        let bytes = st.snapshots.used_bytes();
        assert!(bytes > 0);
        has(&text, &format!("asbx_snapshot_bytes {bytes}"));
    }

    #[tokio::test]
    async fn an_idempotent_replay_is_one_start() {
        let (app, _) = app();
        for _ in 0..2 {
            let mut req = post_json("/v1/sandboxes", json!({"image": "img"}));
            req.headers_mut()
                .insert("Idempotency-Key", "once".parse().expect("header"));
            assert_eq!(call(&app, req).await.0, StatusCode::CREATED);
        }
        has(
            &scrape(&app).await,
            "asbx_sandbox_start_seconds_count{source=\"cold\",runtime=\"runc\"} 1",
        );
    }

    #[tokio::test]
    async fn metrics_count_lease_and_orphan_reaps() {
        let fake = FakeBackend {
            orphans: 2,
            ..FakeBackend::default()
        };
        let (app, _, st) = app_state(Config::default(), fake);
        create_id(&app, json!({"image": "img", "ttl_s": 1})).await;
        tokio::time::sleep(Duration::from_millis(1100)).await;
        assert_eq!(crate::lease::reap_once(&st).await, 1);
        let text = scrape(&app).await;
        has(&text, "asbx_reaped_total{reason=\"lease\"} 1");
        has(&text, "asbx_reaped_total{reason=\"orphan\"} 2");
    }

    #[tokio::test]
    async fn tcp_mode_needs_the_token_for_metrics_and_the_metrics_router_serves_nothing_else() {
        let cfg = Config {
            listen: crate::config::Listen::Tcp("127.0.0.1:0".parse().expect("addr")),
            token: Some("0123456789abcdef".into()),
            ..Config::default()
        };
        let (app, _, st) = app_state(cfg, FakeBackend::default());
        let get = |uri: &str| {
            axum::http::Request::get(uri)
                .body(Body::empty())
                .expect("request")
        };
        assert_eq!(
            call(&app, get("/metrics")).await.0,
            StatusCode::UNAUTHORIZED
        );
        let only = metrics_router(st);
        assert_eq!(call(&only, get("/metrics")).await.0, StatusCode::OK);
        for uri in ["/health", "/v1/pool", "/v1/sandboxes"] {
            assert_eq!(
                call(&only, get(uri)).await.0,
                StatusCode::NOT_FOUND,
                "{uri}"
            );
        }
    }
}
