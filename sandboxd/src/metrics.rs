//! Prometheus metrics (SPEC §9, ADR 0013), written as OpenMetrics text.
//!
//! Only latencies and exec kills are recorded as they happen. Everything else is read at
//! scrape time from the state that already counts it. Labels never carry a sandbox id,
//! command or path.

use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use prometheus_client::encoding::text::{encode_eof, encode_registry};
use prometheus_client::metrics::counter::Counter;
use prometheus_client::metrics::family::Family;
use prometheus_client::metrics::gauge::Gauge;
use prometheus_client::metrics::histogram::{exponential_buckets, Histogram};
use prometheus_client::registry::Registry;

use crate::backend::{ExecResult, Killed, SandboxInfo};
use crate::state::AppState;

pub const CONTENT_TYPE: &str = "application/openmetrics-text; version=1.0.0; charset=utf-8";

type Labels = Vec<(&'static str, &'static str)>;
type KeyLabels = Vec<(&'static str, String)>;

/// 5 ms to about 40 s.
fn start_buckets() -> Histogram {
    Histogram::new(exponential_buckets(0.005, 2.0, 14))
}

/// 10 ms to about 22 minutes.
fn exec_buckets() -> Histogram {
    Histogram::new(exponential_buckets(0.01, 2.0, 18))
}

pub struct Metrics {
    registry: Registry,
    start: Family<Labels, Histogram, fn() -> Histogram>,
    exec: Family<Labels, Histogram, fn() -> Histogram>,
    killed: Family<Labels, Counter>,
}

impl Default for Metrics {
    fn default() -> Self {
        let mut registry = Registry::default();
        let start: Family<Labels, Histogram, fn() -> Histogram> =
            Family::new_with_constructor(start_buckets);
        let exec: Family<Labels, Histogram, fn() -> Histogram> =
            Family::new_with_constructor(exec_buckets);
        let killed = Family::<Labels, Counter>::default();
        registry.register(
            "asbx_sandbox_start_seconds",
            "Time to hand out a sandbox",
            start.clone(),
        );
        registry.register("asbx_exec_seconds", "Exec wall time", exec.clone());
        registry.register(
            "asbx_exec_killed",
            "Execs killed by a limit",
            killed.clone(),
        );
        // Both series exist from the start, so a rate over them is 0, not missing.
        for reason in ["timeout", "oom"] {
            let _ = killed.get_or_create(&vec![("reason", reason)]);
        }
        Self {
            registry,
            start,
            exec,
            killed,
        }
    }
}

impl Metrics {
    /// `took` includes a snapshot restore, which `start_ms` doesn't.
    pub fn sandbox_started(&self, info: &SandboxInfo, took: Duration) {
        self.start
            .get_or_create(&vec![("source", info.source), ("runtime", info.runtime)])
            .observe(took.as_secs_f64());
    }

    pub fn exec_finished(&self, runtime: &'static str, result: &ExecResult) {
        self.exec
            .get_or_create(&vec![("runtime", runtime)])
            .observe(result.duration_ms as f64 / 1000.0);
        let reason = match result.killed {
            Some(Killed::Timeout) => "timeout",
            Some(Killed::Oom) => "oom",
            None => return,
        };
        self.killed.get_or_create(&vec![("reason", reason)]).inc();
    }
}

/// The whole `/metrics` body.
pub async fn render(st: &AppState) -> Result<String, std::fmt::Error> {
    let mut now = Registry::default();
    let gauge = |now: &mut Registry, name: &str, help: &str, value: u64| {
        let g: Gauge = Gauge::default();
        g.set(i64::try_from(value).unwrap_or(i64::MAX));
        now.register(name, help, g);
    };

    let runtime = st.backend.runtime();
    let info = Family::<Labels, Gauge>::default();
    info.get_or_create(&vec![
        ("runtime", runtime.as_str()),
        (
            "isolated",
            if runtime.isolated() { "true" } else { "false" },
        ),
    ])
    .set(1);
    now.register(
        "asbx_runtime_info",
        "Sandbox runtime; isolated=false means runc",
        info,
    );

    let s = st.registry.stats();
    for (name, help, value) in [
        ("asbx_active_sandboxes", "Claimed sandboxes", s.live),
        (
            "asbx_capacity_sandboxes_used",
            "Sandbox slots in use",
            s.used,
        ),
        (
            "asbx_capacity_sandboxes_max",
            "Sandbox slots",
            s.capacity_sandboxes,
        ),
        (
            "asbx_capacity_mem_reserved_bytes",
            "Memory reserved by sandboxes",
            s.mem_mb_reserved.saturating_mul(1024 * 1024),
        ),
        (
            "asbx_capacity_mem_max_bytes",
            "Memory sandboxes may reserve",
            s.capacity_mem_mb.saturating_mul(1024 * 1024),
        ),
    ] {
        gauge(&mut now, name, help, value);
    }
    // Absent, not zero, if the store can't be read.
    match st.snapshots.open().await {
        Ok(()) => gauge(
            &mut now,
            "asbx_snapshot_bytes",
            "Size of the snapshot store",
            st.snapshots.used_bytes(),
        ),
        Err(e) => tracing::warn!(error = %e, "metrics: snapshot store unreadable"),
    }

    let size = Family::<KeyLabels, Gauge>::default();
    let lag = Family::<KeyLabels, Gauge<f64, AtomicU64>>::default();
    let (mut hits, mut misses) = (0, 0);
    for p in st.pools.stats(st) {
        let key = vec![("key", p.key)];
        size.get_or_create(&key)
            .set(i64::try_from(p.ready).unwrap_or(i64::MAX));
        lag.get_or_create(&key).set(p.below_goal_ms as f64 / 1000.0);
        hits += p.hits;
        misses += p.misses;
    }
    now.register("asbx_pool_size", "Idle warm-pool sandboxes", size);
    now.register(
        "asbx_pool_refill_lag_seconds",
        "How long a pool has been below its goal",
        lag,
    );

    let claims = Family::<Labels, Counter>::default();
    claims.get_or_create(&vec![("result", "hit")]).inc_by(hits);
    claims
        .get_or_create(&vec![("result", "miss")])
        .inc_by(misses);
    now.register("asbx_pool_claims", "Creates that matched a pool", claims);

    let reaped = Family::<Labels, Counter>::default();
    for (reason, n) in [("lease", &st.reaped_lease), ("orphan", &st.reaped_orphan)] {
        reaped
            .get_or_create(&vec![("reason", reason)])
            .inc_by(n.load(Ordering::Relaxed));
    }
    now.register("asbx_reaped", "Sandboxes destroyed by sandboxd", reaped);

    let mut out = String::new();
    encode_registry(&mut out, &st.metrics.registry)?;
    encode_registry(&mut out, &now)?;
    encode_eof(&mut out)?;
    Ok(out)
}
