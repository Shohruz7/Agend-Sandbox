//! Warm pools (SPEC §6.4, ADR 0011 M3 amendment).
//!
//! A pool keeps idle, **paused** sandboxes of one `(image, limits)` ready. A create with the
//! same image and resolved limits claims one (unpause, lease, caller labels in the table):
//! `source: "pool"`. Claimed sandboxes are destroyed after use like any other and never
//! return to the pool, so nothing is shared between two claims. Pool entries live in the
//! live table as `Pooled` entries: they count toward capacity, have no lease, and are not
//! reachable through the API until claimed.
//!
//! A background refiller tops each pool up to its goal (`target`, raised by misses up to
//! `max`, falling back after 30 s without a miss) within capacity. It never evicts; a
//! create that hits capacity may evict an idle entry of another pool.

use std::collections::BTreeMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde::Serialize;
use tokio::sync::Notify;

use crate::backend::{SandboxInfo, SandboxSpec};
use crate::config::Config;
use crate::error::Error;
use crate::lease::{finish_destroy, Begin, Cost};
use crate::limits::{Limits, LimitsRequest};
use crate::state::AppState;

/// Docker label naming the pool of an idle entry (ADR 0011 M3 amendment).
pub const POOL_LABEL: &str = "asbx.pool";

/// Without a miss for this long, a grown pool falls back to its target.
pub const GOAL_DECAY: Duration = Duration::from_secs(30);
/// The refiller's tick when nothing wakes it.
const REFILL_TICK: Duration = Duration::from_secs(1);
const BACKOFF_MIN: Duration = Duration::from_secs(1);
const BACKOFF_MAX: Duration = Duration::from_secs(30);
/// An unpause slower than this counts as a broken entry (bollard's own timeout is 120 s).
const UNPAUSE_TIMEOUT: Duration = Duration::from_secs(10);

/// One configured pool.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct PoolSpec {
    /// Image plus resolved limits; also the `asbx.pool` label value.
    pub key: String,
    pub image: String,
    pub limits: Limits,
    /// Idle entries to keep ready.
    pub target: u64,
    /// Never more than this many idle plus being created.
    pub max: u64,
}

pub fn pool_key(image: &str, l: &Limits) -> String {
    format!(
        "{image}|cpus={}|mem_mb={}|pids={}|disk_mb={}",
        l.cpus, l.mem_mb, l.pids, l.disk_mb
    )
}

/// Parse `image=<img>,target=N,max=M[,cpus=..,mem_mb=..,pids=..,disk_mb=..]`. Limits are
/// resolved and checked exactly like a create request's.
pub fn parse_spec(s: &str, cfg: &Config) -> std::result::Result<PoolSpec, String> {
    let mut image = None;
    let (mut target, mut max) = (None, None);
    let mut req = LimitsRequest::default();
    for part in s.split(',').map(str::trim).filter(|p| !p.is_empty()) {
        let (k, v) = part
            .split_once('=')
            .ok_or_else(|| format!("pool {s:?}: expected key=value, got {part:?}"))?;
        let num = |v: &str| {
            v.parse::<u64>()
                .map_err(|_| format!("pool {s:?}: {k} must be a whole number, got {v:?}"))
        };
        match k {
            "image" if !v.is_empty() => image = Some(v.to_string()),
            "target" => target = Some(num(v)?),
            "max" => max = Some(num(v)?),
            "mem_mb" => req.mem_mb = Some(num(v)?),
            "pids" => req.pids = Some(num(v)?),
            "disk_mb" => req.disk_mb = Some(num(v)?),
            "cpus" => {
                req.cpus = Some(
                    v.parse::<f64>()
                        .map_err(|_| format!("pool {s:?}: cpus must be a number, got {v:?}"))?,
                )
            }
            _ => return Err(format!("pool {s:?}: unknown or empty key {k:?}")),
        }
    }
    let image = image.ok_or_else(|| format!("pool {s:?}: image is required"))?;
    let target = target.ok_or_else(|| format!("pool {s:?}: target is required"))?;
    let max = max.unwrap_or(target);
    if target == 0 || target > max {
        return Err(format!("pool {s:?}: need 0 < target <= max"));
    }
    let limits = req.resolve(cfg).map_err(|e| format!("pool {s:?}: {e}"))?;
    Ok(PoolSpec {
        key: pool_key(&image, &limits),
        image,
        limits,
        target,
        max,
    })
}

/// Parse every configured pool and check they fit together.
pub fn parse_all(cfg: &Config) -> std::result::Result<Vec<PoolSpec>, String> {
    let mut specs: Vec<PoolSpec> = Vec::new();
    for s in &cfg.pools {
        let p = parse_spec(s, cfg)?;
        if specs.iter().any(|q| q.key == p.key) {
            return Err(format!(
                "two pools for the same image and limits: {}",
                p.key
            ));
        }
        specs.push(p);
    }
    let slots: u64 = specs.iter().map(|p| p.max).sum();
    let total = |f: fn(Cost) -> u64| -> u64 {
        specs
            .iter()
            .map(|p| p.max * f(Cost::of(&p.limits, cfg)))
            .sum()
    };
    let (mem, disk, threads) = (
        total(|c| c.mem_mb),
        total(|c| c.disk_mb),
        total(|c| c.threads),
    );
    if slots > cfg.capacity_sandboxes
        || mem > cfg.capacity_mem_mb
        || disk > cfg.capacity_disk_mb
        || threads > cfg.capacity_threads
    {
        return Err(format!(
            "pools at max size ({slots} sandboxes, {mem} MiB memory, {disk} MiB disk, \
             {threads} threads) exceed capacity ({}, {}, {}, {})",
            cfg.capacity_sandboxes, cfg.capacity_mem_mb, cfg.capacity_disk_mb, cfg.capacity_threads
        ));
    }
    Ok(specs)
}

#[derive(Debug)]
struct Dynamic {
    goal: u64,
    last_miss: Option<Instant>,
    below_goal_since: Option<Instant>,
    last_refill_ms: Option<u64>,
    backoff: Duration,
    backoff_until: Option<Instant>,
}

/// One pool's counters and refill state. Its idle entries live in the live table.
#[derive(Debug)]
pub struct Pool {
    pub spec: PoolSpec,
    creating: AtomicU64,
    hits: AtomicU64,
    misses: AtomicU64,
    broken: AtomicU64,
    refill_errors: AtomicU64,
    dynamic: Mutex<Dynamic>,
}

/// `GET /v1/pool`, per pool.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct PoolStats {
    pub key: String,
    pub image: String,
    pub limits: Limits,
    pub target: u64,
    pub max: u64,
    /// Current refill goal: `target`, raised by misses up to `max`.
    pub goal: u64,
    pub ready: u64,
    pub creating: u64,
    /// Creates served from the pool.
    pub hits: u64,
    /// Matching creates that found the pool empty and started cold.
    pub misses: u64,
    /// Entries that failed to unpause and were destroyed instead.
    pub broken: u64,
    pub refill_errors: u64,
    pub last_refill_ms: Option<u64>,
    /// How long the pool has been below its goal (0 when it's full): the refill lag.
    pub below_goal_ms: u64,
}

impl Pool {
    fn new(spec: PoolSpec) -> Self {
        Self {
            dynamic: Mutex::new(Dynamic {
                goal: spec.target,
                last_miss: None,
                below_goal_since: None,
                last_refill_ms: None,
                backoff: BACKOFF_MIN,
                backoff_until: None,
            }),
            spec,
            creating: AtomicU64::new(0),
            hits: AtomicU64::new(0),
            misses: AtomicU64::new(0),
            broken: AtomicU64::new(0),
            refill_errors: AtomicU64::new(0),
        }
    }

    fn dynamic(&self) -> std::sync::MutexGuard<'_, Dynamic> {
        self.dynamic.lock().unwrap_or_else(|p| p.into_inner())
    }

    /// Tests: pretend the last miss was `by` ago.
    #[cfg(test)]
    pub fn age_last_miss(&self, by: Duration) {
        let mut d = self.dynamic();
        d.last_miss = d.last_miss.map(|t| t - by);
    }

    fn miss(&self, now: Instant) {
        self.misses.fetch_add(1, Ordering::Relaxed);
        let mut d = self.dynamic();
        d.goal = (d.goal + 1).min(self.spec.max);
        d.last_miss = Some(now);
    }

    fn stats(&self, ready: u64, now: Instant) -> PoolStats {
        let d = self.dynamic();
        PoolStats {
            key: self.spec.key.clone(),
            image: self.spec.image.clone(),
            limits: self.spec.limits,
            target: self.spec.target,
            max: self.spec.max,
            goal: d.goal,
            ready,
            creating: self.creating.load(Ordering::Relaxed),
            hits: self.hits.load(Ordering::Relaxed),
            misses: self.misses.load(Ordering::Relaxed),
            broken: self.broken.load(Ordering::Relaxed),
            refill_errors: self.refill_errors.load(Ordering::Relaxed),
            last_refill_ms: d.last_refill_ms,
            below_goal_ms: d
                .below_goal_since
                .map_or(0, |t| now.duration_since(t).as_millis() as u64),
        }
    }
}

/// Every pool of this daemon.
#[derive(Debug, Default)]
pub struct Pools {
    pools: Vec<Arc<Pool>>,
    wake: Notify,
}

impl Pools {
    /// Pools from a validated config (`Config::validate` parses them first).
    pub fn from_config(cfg: &Config) -> Self {
        let specs = parse_all(cfg).expect("pools are checked by Config::validate");
        Self {
            pools: specs.into_iter().map(|s| Arc::new(Pool::new(s))).collect(),
            wake: Notify::new(),
        }
    }

    /// The pool serving exactly this image and resolved limits.
    pub fn find(&self, image: &str, limits: &Limits) -> Option<&Arc<Pool>> {
        self.pools
            .iter()
            .find(|p| p.spec.image == image && p.spec.limits == *limits)
    }

    pub fn is_empty(&self) -> bool {
        self.pools.is_empty()
    }

    /// Ask the refiller to look now (after a claim, eviction or destroy).
    pub fn wake(&self) {
        self.wake.notify_one();
    }

    pub fn stats(&self, st: &AppState) -> Vec<PoolStats> {
        let now = Instant::now();
        self.pools
            .iter()
            .map(|p| p.stats(st.registry.pooled(&p.spec.key), now))
            .collect()
    }
}

/// Serve a create from `pool`: claim the oldest idle entry and unpause it. An entry that
/// won't unpause is destroyed in the background and the next one is tried. `None` is a miss:
/// the caller creates cold.
pub async fn claim(
    st: &Arc<AppState>,
    pool: &Arc<Pool>,
    ttl: Duration,
    labels: BTreeMap<String, String>,
) -> Option<SandboxInfo> {
    let t0 = Instant::now();
    loop {
        let Some(id) = st
            .registry
            .claim_any(&pool.spec.key, ttl, labels.clone(), Instant::now())
        else {
            pool.miss(Instant::now());
            st.pools.wake();
            return None;
        };
        st.pools.wake(); // one fewer idle entry: refill
        let unpaused = match tokio::time::timeout(UNPAUSE_TIMEOUT, st.backend.unpause(&id)).await {
            Ok(r) => r,
            Err(_) => Err(Error::Backend(format!(
                "unpause took longer than {UNPAUSE_TIMEOUT:?}"
            ))),
        };
        match unpaused {
            Ok(()) => {
                pool.hits.fetch_add(1, Ordering::Relaxed);
                return Some(SandboxInfo {
                    id,
                    source: "pool",
                    start_ms: t0.elapsed().as_millis() as u64,
                    runtime: st.backend.runtime().as_str(),
                });
            }
            Err(e) => {
                pool.broken.fetch_add(1, Ordering::Relaxed);
                tracing::warn!(%id, pool = %pool.spec.key, error = %e, "pool entry won't unpause; destroying it");
                // Inline, so its slot is free before the next entry or a cold create: at
                // capacity, the fall-through needs it. On failure the reaper retries.
                if st.registry.begin_destroy(&id) == Begin::Started {
                    let _ = finish_destroy(st, &id).await;
                }
            }
        }
    }
}

/// One refill pass over every pool: settle goals, trim extra idle entries, and start creates
/// for the deficit within `max` and capacity. Creates run in the background.
pub fn refill_once(st: &Arc<AppState>) {
    let now = Instant::now();
    for pool in &st.pools.pools {
        // `creating` first: a create finishing in between is then counted twice (one create
        // short this pass), never zero times (one create too many, over `max`).
        let creating = pool.creating.load(Ordering::SeqCst);
        let ready = st.registry.pooled(&pool.spec.key);
        let (goal, backing_off) = {
            let mut d = pool.dynamic();
            if d.goal > pool.spec.target
                && d.last_miss
                    .is_none_or(|t| now.duration_since(t) >= GOAL_DECAY)
            {
                d.goal = pool.spec.target;
            }
            if ready < d.goal {
                d.below_goal_since.get_or_insert(now);
            } else {
                d.below_goal_since = None;
            }
            (d.goal, d.backoff_until.is_some_and(|t| now < t))
        };
        if ready > goal {
            for id in st
                .registry
                .take_pooled(&pool.spec.key, (ready - goal) as usize)
            {
                let st = st.clone();
                tokio::spawn(async move {
                    let _ = finish_destroy(&st, &id).await;
                });
            }
            continue;
        }
        if backing_off {
            continue;
        }
        let room = pool.spec.max.saturating_sub(ready + creating);
        let want = goal.saturating_sub(ready + creating).min(room);
        for _ in 0..want {
            // Reserve before counting it as creating; refill never evicts.
            let Ok(reservation) = st.registry.reserve(Cost::of(&pool.spec.limits, &st.cfg)) else {
                break;
            };
            pool.creating.fetch_add(1, Ordering::SeqCst);
            let (st, pool) = (st.clone(), pool.clone());
            tokio::spawn(async move {
                let t0 = Instant::now();
                let r = create_entry(&st, &pool.spec).await;
                let mut d = pool.dynamic();
                match r {
                    Ok(id) => {
                        // Commit before it stops counting as `creating` (see above).
                        st.registry
                            .commit_pooled(reservation, id, &pool.spec.key, Instant::now());
                        pool.creating.fetch_sub(1, Ordering::SeqCst);
                        d.last_refill_ms = Some(t0.elapsed().as_millis() as u64);
                        d.backoff = BACKOFF_MIN;
                    }
                    Err(e) => {
                        match e {
                            // The container exists but wouldn't pause: it goes into the table
                            // and is destroyed from there, so its capacity stays held until
                            // Docker confirms (the reaper retries a failed destroy).
                            EntryError::Unpaused(ref id, _) => {
                                st.registry.commit_pooled(
                                    reservation,
                                    id.clone(),
                                    &pool.spec.key,
                                    Instant::now(),
                                );
                                if st.registry.begin_destroy(id) == Begin::Started {
                                    let (st, id) = (st.clone(), id.clone());
                                    tokio::spawn(async move {
                                        let _ = finish_destroy(&st, &id).await;
                                    });
                                }
                            }
                            EntryError::Create(_) => drop(reservation),
                        }
                        pool.creating.fetch_sub(1, Ordering::SeqCst);
                        let e = e.error();
                        pool.refill_errors.fetch_add(1, Ordering::Relaxed);
                        d.backoff_until = Some(Instant::now() + d.backoff);
                        tracing::warn!(pool = %pool.spec.key, error = %e, backoff = ?d.backoff, "pool refill failed");
                        d.backoff = (d.backoff * 2).min(BACKOFF_MAX);
                    }
                }
                drop(d);
                st.pools.wake();
            });
        }
    }
}

enum EntryError {
    /// No container was made.
    Create(Error),
    /// The container exists but couldn't be paused; the caller must destroy it.
    Unpaused(String, Error),
}

impl EntryError {
    fn error(&self) -> &Error {
        match self {
            EntryError::Create(e) | EntryError::Unpaused(_, e) => e,
        }
    }
}

/// Create one paused pool entry.
async fn create_entry(st: &AppState, spec: &PoolSpec) -> std::result::Result<String, EntryError> {
    let info = st
        .backend
        .create(SandboxSpec {
            image: spec.image.clone(),
            limits: spec.limits,
            ttl_s: 0,
            labels: BTreeMap::new(),
            pool: Some(spec.key.clone()),
        })
        .await
        .map_err(EntryError::Create)?;
    if let Err(e) = st.backend.pause(&info.id).await {
        return Err(EntryError::Unpaused(
            info.id,
            Error::Backend(format!("pause pool entry: {e}")),
        ));
    }
    Ok(info.id)
}

/// Run [`refill_once`] whenever woken, and at least every second, until aborted.
pub fn spawn_refiller(st: Arc<AppState>) -> tokio::task::JoinHandle<()> {
    tokio::spawn(async move {
        if st.pools.is_empty() {
            return;
        }
        loop {
            // Leftovers of an earlier process go first, so they never count as ours.
            if st.reconciled() {
                refill_once(&st);
            } else if let Err(e) = st.ensure_reconciled().await {
                tracing::debug!(error = %e, "pool refill waits for reconciliation");
            }
            tokio::select! {
                () = st.pools.wake.notified() => {}
                () = tokio::time::sleep(REFILL_TICK) => {}
            }
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_a_pool_and_resolves_its_limits_like_a_create() {
        let cfg = Config::default();
        let p =
            parse_spec("image=python:3.12-slim,target=2,max=4,mem_mb=512", &cfg).expect("parse");
        assert_eq!(
            (p.image.as_str(), p.target, p.max),
            ("python:3.12-slim", 2, 4)
        );
        assert_eq!(p.limits.mem_mb, 512);
        assert_eq!(p.limits.cpus, cfg.default_cpus, "defaults fill the rest");
        assert_eq!(p.key, pool_key("python:3.12-slim", &p.limits));
        assert_eq!(
            parse_spec(" image=img , target=1 ", &cfg)
                .expect("max defaults")
                .max,
            1
        );
    }

    #[test]
    fn rejects_bad_pools() {
        let cfg = Config::default();
        for bad in [
            "target=1",
            "image=img",
            "image=img,target=0",
            "image=img,target=3,max=2",
            "image=img,target=x",
            "image=img,target=1,colour=blue",
            "image=img,target=1,mem_mb=1",
            "image=,target=1",
            "image=img,target=1,nonsense",
        ] {
            assert!(parse_spec(bad, &cfg).is_err(), "{bad} accepted");
        }
        let over = format!("image=img,target=1,mem_mb={}", cfg.max_mem_mb + 1);
        assert!(parse_spec(&over, &cfg)
            .expect_err("rejected")
            .contains("maximum"));
    }

    #[test]
    fn pools_at_max_must_fit_disk_and_threads() {
        // Two default sandboxes: 2 x 1024 MiB of disk, 2 x 1152 threads under gVisor.
        for (disk, threads, ok) in [(2048, 2304, true), (2047, 2304, false), (2048, 2303, false)] {
            let cfg = Config {
                capacity_disk_mb: disk,
                capacity_threads: threads,
                pools: vec!["image=a,target=1,max=2".into()],
                ..Config::default()
            };
            assert_eq!(parse_all(&cfg).is_ok(), ok, "{disk} {threads}");
        }
    }

    #[test]
    fn pools_must_be_distinct_and_fit_capacity() {
        let dup = Config {
            pools: vec!["image=img,target=1".into(), "image=img,target=2".into()],
            ..Config::default()
        };
        assert!(parse_all(&dup)
            .expect_err("rejected")
            .contains("same image"));
        let big = Config {
            capacity_sandboxes: 4,
            pools: vec![
                "image=a,target=2,max=3".into(),
                "image=b,target=1,max=2".into(),
            ],
            ..Config::default()
        };
        assert!(parse_all(&big)
            .expect_err("rejected")
            .contains("exceed capacity"));
        let ok = Config {
            pools: vec![
                "image=a,target=1".into(),
                "image=a,target=1,mem_mb=512".into(),
            ],
            ..Config::default()
        };
        assert_eq!(parse_all(&ok).expect("distinct limits").len(), 2);
    }

    #[test]
    fn find_matches_image_and_resolved_limits_exactly() {
        let cfg = Config {
            pools: vec!["image=img,target=1".into()],
            ..Config::default()
        };
        let pools = Pools::from_config(&cfg);
        let defaults = LimitsRequest::default().resolve(&cfg).expect("defaults");
        assert!(pools.find("img", &defaults).is_some());
        assert!(pools.find("other", &defaults).is_none());
        let bigger = Limits {
            mem_mb: defaults.mem_mb * 2,
            ..defaults
        };
        assert!(pools.find("img", &bigger).is_none());
    }

    #[test]
    fn misses_grow_the_goal_up_to_max() {
        let cfg = Config::default();
        let pool = Pool::new(parse_spec("image=img,target=1,max=3", &cfg).expect("parse"));
        let now = Instant::now();
        for _ in 0..5 {
            pool.miss(now);
        }
        let s = pool.stats(0, now);
        assert_eq!((s.goal, s.misses), (3, 5));
    }
}
