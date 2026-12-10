//! The live table, leases and capacity (SPEC §6.5, ADR 0011).
//!
//! sandboxd only touches sandboxes in this table. Each claimed sandbox has a lease that the
//! owner renews with `POST /v1/sandboxes/{id}/lease`; the reaper destroys entries whose lease
//! ran out. Warm-pool entries (M3b) live here too, owned by the daemon and without a lease
//! until claimed. The table also does capacity accounting: a create first takes a
//! [`Reservation`], so two concurrent creates can't both get the last slot, and a sandbox
//! keeps its share until Docker has really removed it.
//!
//! **One destroy at a time per sandbox.** `DELETE`, the reaper, the shutdown drain and pool
//! eviction all go through [`Registry::begin_destroy`] / [`Registry::take_expired`], which
//! hand a sandbox to exactly one destroyer. A failed destroy goes back to the reaper
//! ([`Registry::destroy_failed`]), which retries it until Docker confirms it's gone.
//!
//! Time is passed in (`now`) so the logic is testable without sleeping.

use std::collections::{BTreeMap, HashMap};
use std::sync::atomic::Ordering;
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use serde::Serialize;
use tokio::task::JoinSet;

use crate::error::{Error, Result};
use crate::state::AppState;

/// How long one destroy may take before the reaper gives up on it for this tick. Bollard's
/// own timeout is 120 s; one hung call must not stall reaping for everyone.
pub const DESTROY_TIMEOUT: Duration = Duration::from_secs(30);

/// Host capacity limits (config `capacity_sandboxes`, `capacity_mem_mb`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Capacity {
    pub sandboxes: u64,
    pub mem_mb: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum State {
    /// Claimed by a client; reachable through the API while its lease is valid.
    Live,
    /// An idle warm-pool entry of the named pool: owned by the daemon, no lease, not
    /// reachable through the API until claimed.
    Pooled(String),
    /// Being destroyed, or waiting for the reaper to retry. Not reachable, but it keeps its
    /// capacity until the container is really gone, so the host is never over-committed.
    Destroying { why: Why, in_flight: bool },
}

/// Why a sandbox is being destroyed.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Why {
    /// Its lease ran out (counted as reaped).
    Lease,
    /// `DELETE`, shutdown, pool eviction, or the container was found gone.
    Delete,
}

/// A sandbox the reaper must destroy.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Due {
    pub id: String,
    pub why: Why,
}

/// What [`Registry::begin_destroy`] decided.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Begin {
    /// Not in the table: nothing of ours to destroy.
    NotOurs,
    /// The caller now owns the destroy and must call `remove` or `destroy_failed`.
    Started,
    /// Someone else is destroying it right now.
    InFlight,
}

#[derive(Debug, Clone)]
struct Entry {
    expires: Instant,
    mem_mb: u64,
    state: State,
    /// Caller labels of a claimed pool sandbox (its Docker labels can't change).
    labels: BTreeMap<String, String>,
}

#[derive(Debug, Default)]
struct Inner {
    entries: HashMap<String, Entry>,
    /// Slots and memory held by entries plus reservations for creates in flight.
    used_sandboxes: u64,
    used_mem_mb: u64,
    /// Set at shutdown: no new reservations.
    closed: bool,
}

impl Inner {
    fn release(&mut self, mem_mb: u64) {
        self.used_sandboxes = self.used_sandboxes.saturating_sub(1);
        self.used_mem_mb = self.used_mem_mb.saturating_sub(mem_mb);
    }
}

/// Counters for `/health` and `GET /v1/pool`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub struct Stats {
    /// Claimed sandboxes reachable through the API.
    pub live: u64,
    /// Idle warm-pool entries.
    pub pooled: u64,
    /// Slots in use: live, pooled, being destroyed, and creates in flight.
    pub used: u64,
    pub mem_mb_reserved: u64,
    pub capacity_sandboxes: u64,
    pub capacity_mem_mb: u64,
}

/// Capacity held for a create in flight. Released when dropped, unless committed.
#[derive(Debug)]
#[must_use = "dropping a reservation releases it"]
pub struct Reservation {
    mem_mb: u64,
    inner: Arc<Mutex<Inner>>,
    committed: bool,
}

impl Drop for Reservation {
    fn drop(&mut self) {
        if !self.committed {
            lock(&self.inner).release(self.mem_mb);
        }
    }
}

fn lock(m: &Mutex<Inner>) -> MutexGuard<'_, Inner> {
    m.lock().unwrap_or_else(|p| p.into_inner())
}

/// The live table.
#[derive(Debug)]
pub struct Registry {
    cap: Capacity,
    inner: Arc<Mutex<Inner>>,
}

impl Registry {
    pub fn new(cap: Capacity) -> Self {
        Self {
            cap,
            inner: Arc::new(Mutex::new(Inner::default())),
        }
    }

    /// Hold one slot and `mem_mb` for a create, or fail with `capacity`.
    pub fn reserve(&self, mem_mb: u64) -> Result<Reservation> {
        let mut g = lock(&self.inner);
        if g.closed {
            return Err(Error::Capacity("sandboxd is shutting down".into()));
        }
        self.check_fits(&g, mem_mb)?;
        g.used_sandboxes += 1;
        g.used_mem_mb += mem_mb;
        Ok(self.reservation(mem_mb))
    }

    fn check_fits(&self, g: &Inner, mem_mb: u64) -> Result<()> {
        // Can never fit, even on an empty host: not a retryable `capacity`.
        if mem_mb > self.cap.mem_mb {
            return Err(Error::LimitExceeded(format!(
                "mem_mb={mem_mb} is above this host's total capacity of {} MiB",
                self.cap.mem_mb
            )));
        }
        if g.used_sandboxes + 1 > self.cap.sandboxes {
            return Err(Error::Capacity(format!(
                "host is at capacity: {} of {} sandboxes in use",
                g.used_sandboxes, self.cap.sandboxes
            )));
        }
        if g.used_mem_mb + mem_mb > self.cap.mem_mb {
            return Err(Error::Capacity(format!(
                "host is at capacity: {} MiB of {} MiB reserved, {mem_mb} MiB requested",
                g.used_mem_mb, self.cap.mem_mb
            )));
        }
        Ok(())
    }

    fn reservation(&self, mem_mb: u64) -> Reservation {
        Reservation {
            mem_mb,
            inner: self.inner.clone(),
            committed: false,
        }
    }

    /// Stop handing out reservations (shutdown).
    pub fn close(&self) {
        lock(&self.inner).closed = true;
    }

    fn insert(&self, mut r: Reservation, id: String, entry: Entry) {
        let mut g = lock(&self.inner);
        r.committed = true;
        // Ids are random; a duplicate would double-count. Keep the books right anyway.
        if let Some(old) = g.entries.insert(id, entry) {
            g.release(old.mem_mb);
        }
    }

    /// Turn a reservation into a live sandbox whose lease ends at `now + ttl`.
    pub fn commit(&self, r: Reservation, id: String, ttl: Duration, now: Instant) {
        let mem_mb = r.mem_mb;
        self.insert(
            r,
            id,
            Entry {
                expires: now + ttl,
                mem_mb,
                state: State::Live,
                labels: BTreeMap::new(),
            },
        );
    }

    /// Turn a reservation into an idle entry of warm pool `pool`.
    pub fn commit_pooled(&self, r: Reservation, id: String, pool: &str, now: Instant) {
        let mem_mb = r.mem_mb;
        self.insert(
            r,
            id,
            Entry {
                expires: now,
                mem_mb,
                state: State::Pooled(pool.to_string()),
                labels: BTreeMap::new(),
            },
        );
    }

    /// Hand the oldest idle entry of pool `pool` to a client: it becomes live with a lease
    /// ending at `now + ttl`. Atomic, so two concurrent claims never get the same entry.
    pub fn claim_any(
        &self,
        pool: &str,
        ttl: Duration,
        labels: BTreeMap<String, String>,
        now: Instant,
    ) -> Option<String> {
        let mut g = lock(&self.inner);
        let id = g
            .entries
            .iter()
            .filter(|(_, e)| matches!(&e.state, State::Pooled(p) if p == pool))
            .map(|(id, e)| (e.expires, id.clone()))
            .min()?
            .1;
        let e = g.entries.get_mut(&id)?;
        e.state = State::Live;
        e.expires = now + ttl;
        e.labels = labels;
        Some(id)
    }

    /// Idle entries of pool `pool`.
    pub fn pooled(&self, pool: &str) -> u64 {
        lock(&self.inner)
            .entries
            .values()
            .filter(|e| matches!(&e.state, State::Pooled(p) if p == pool))
            .count() as u64
    }

    /// Take up to `n` idle entries of pool `pool` (newest first) for destroying: the pool
    /// shrinks back to its goal. Each is handed over like `begin_destroy`.
    pub fn take_pooled(&self, pool: &str, n: usize) -> Vec<String> {
        let mut g = lock(&self.inner);
        let mut idle: Vec<(Instant, String)> = g
            .entries
            .iter()
            .filter(|(_, e)| matches!(&e.state, State::Pooled(p) if p == pool))
            .map(|(id, e)| (e.expires, id.clone()))
            .collect();
        idle.sort();
        let out: Vec<String> = idle.into_iter().rev().take(n).map(|(_, id)| id).collect();
        for id in &out {
            if let Some(e) = g.entries.get_mut(id) {
                e.state = State::Destroying {
                    why: Why::Delete,
                    in_flight: true,
                };
            }
        }
        out
    }

    /// Whether `id` is a live sandbox of this daemon with a valid lease.
    pub fn contains(&self, id: &str, now: Instant) -> bool {
        lock(&self.inner)
            .entries
            .get(id)
            .is_some_and(|e| e.state == State::Live && now < e.expires)
    }

    /// Caller labels of a claimed sandbox (pool sandboxes keep them only here).
    pub fn labels(&self, id: &str) -> Option<BTreeMap<String, String>> {
        lock(&self.inner).entries.get(id).map(|e| e.labels.clone())
    }

    /// Extend a lease to `now + ttl`. An unknown, destroyed or already expired sandbox is
    /// `not_found`: an expired lease can't be revived, the reaper owns it.
    pub fn renew(&self, id: &str, ttl: Duration, now: Instant) -> Result<Instant> {
        let mut g = lock(&self.inner);
        match g.entries.get_mut(id) {
            Some(e) if e.state == State::Live && now < e.expires => {
                e.expires = now + ttl;
                Ok(e.expires)
            }
            _ => Err(not_found(id)),
        }
    }

    /// Take over destroying `id`. On [`Begin::Started`] the caller must finish with
    /// [`Registry::remove`] (container gone) or [`Registry::destroy_failed`].
    pub fn begin_destroy(&self, id: &str) -> Begin {
        let mut g = lock(&self.inner);
        let Some(e) = g.entries.get_mut(id) else {
            return Begin::NotOurs;
        };
        match e.state {
            State::Destroying {
                in_flight: true, ..
            } => Begin::InFlight,
            State::Destroying { why, .. } => {
                e.state = State::Destroying {
                    why,
                    in_flight: true,
                };
                Begin::Started
            }
            State::Live | State::Pooled(_) => {
                e.state = State::Destroying {
                    why: Why::Delete,
                    in_flight: true,
                };
                Begin::Started
            }
        }
    }

    /// A destroy didn't complete: give the entry back to the reaper, which retries it.
    pub fn destroy_failed(&self, id: &str) {
        if let Some(e) = lock(&self.inner).entries.get_mut(id) {
            if let State::Destroying { why, .. } = e.state {
                e.state = State::Destroying {
                    why,
                    in_flight: false,
                };
            }
        }
    }

    /// The container looks gone (Docker says so during an exec). Hide the sandbox and let
    /// the reaper confirm the removal before its capacity is freed.
    pub fn mark_gone(&self, id: &str) {
        if let Some(e) = lock(&self.inner).entries.get_mut(id) {
            if matches!(e.state, State::Live | State::Pooled(_)) {
                e.state = State::Destroying {
                    why: Why::Delete,
                    in_flight: false,
                };
            }
        }
    }

    /// Forget `id` and free its capacity. Call only once its container is gone.
    pub fn remove(&self, id: &str) -> bool {
        let mut g = lock(&self.inner);
        match g.entries.remove(id) {
            Some(e) => {
                g.release(e.mem_mb);
                true
            }
            None => false,
        }
    }

    /// Ids the reaper must destroy now: live entries whose lease ended, plus destroys that
    /// failed or were handed back. Each returned id is marked in flight; ids someone else is
    /// destroying right now are skipped.
    pub fn take_expired(&self, now: Instant) -> Vec<Due> {
        let mut g = lock(&self.inner);
        let mut due: Vec<(Instant, Due)> = Vec::new();
        for (id, e) in g.entries.iter_mut() {
            let why = match e.state {
                State::Live if now >= e.expires => Why::Lease,
                State::Destroying {
                    why,
                    in_flight: false,
                } => why,
                _ => continue,
            };
            e.state = State::Destroying {
                why,
                in_flight: true,
            };
            due.push((
                e.expires,
                Due {
                    id: id.clone(),
                    why,
                },
            ));
        }
        due.sort_by(|a, b| (a.0, &a.1.id).cmp(&(b.0, &b.1.id)));
        due.into_iter().map(|(_, d)| d).collect()
    }

    /// Idle pool entries to evict so that a create of `mem_mb` fits: the oldest first, never
    /// of pool `keep` (the request's own), and only as many as needed. `None` (and nothing
    /// touched) if evicting every candidate still wouldn't make room. The chosen entries are
    /// handed to the caller as destroys (`begin_destroy` semantics).
    pub fn plan_eviction(&self, mem_mb: u64, keep: Option<&str>) -> Option<Vec<String>> {
        let mut g = lock(&self.inner);
        let mut slots = (g.used_sandboxes + 1).saturating_sub(self.cap.sandboxes);
        let mut mem = (g.used_mem_mb + mem_mb).saturating_sub(self.cap.mem_mb);
        let mut idle: Vec<(Instant, String, u64)> = g
            .entries
            .iter()
            .filter_map(|(id, e)| match &e.state {
                State::Pooled(p) if Some(p.as_str()) != keep => {
                    Some((e.expires, id.clone(), e.mem_mb))
                }
                _ => None,
            })
            .collect();
        idle.sort();
        let mut chosen = Vec::new();
        for (_, id, m) in idle {
            if slots == 0 && mem == 0 {
                break;
            }
            slots = slots.saturating_sub(1);
            mem = mem.saturating_sub(m);
            chosen.push(id);
        }
        if slots > 0 || mem > 0 {
            return None;
        }
        for id in &chosen {
            if let Some(e) = g.entries.get_mut(id) {
                e.state = State::Destroying {
                    why: Why::Delete,
                    in_flight: true,
                };
            }
        }
        Some(chosen)
    }

    /// Atomically forget destroyed entries and reserve for a create in their place, so a
    /// background refill can't take the freed room in between.
    pub fn swap(&self, removed: &[String], mem_mb: u64) -> Result<Reservation> {
        let mut g = lock(&self.inner);
        for id in removed {
            if let Some(e) = g.entries.remove(id) {
                g.release(e.mem_mb);
            }
        }
        if g.closed {
            return Err(Error::Capacity("sandboxd is shutting down".into()));
        }
        self.check_fits(&g, mem_mb)?;
        g.used_sandboxes += 1;
        g.used_mem_mb += mem_mb;
        Ok(self.reservation(mem_mb))
    }

    /// Like `begin_destroy`, for `DELETE`: an idle pool entry isn't reachable through the
    /// API, so it's `NotOurs` there.
    pub fn begin_delete(&self, id: &str) -> Begin {
        if self.is_pooled(id) {
            return Begin::NotOurs;
        }
        self.begin_destroy(id)
    }

    fn is_pooled(&self, id: &str) -> bool {
        lock(&self.inner)
            .entries
            .get(id)
            .is_some_and(|e| matches!(e.state, State::Pooled(_)))
    }

    /// Ids of idle pool entries (leak checks).
    pub fn pooled_ids(&self) -> Vec<String> {
        lock(&self.inner)
            .entries
            .iter()
            .filter(|(_, e)| matches!(e.state, State::Pooled(_)))
            .map(|(id, _)| id.clone())
            .collect()
    }

    /// Every id in the table, for the shutdown drain.
    pub fn all(&self) -> Vec<String> {
        lock(&self.inner).entries.keys().cloned().collect()
    }

    pub fn stats(&self) -> Stats {
        let g = lock(&self.inner);
        let count =
            |f: &dyn Fn(&State) -> bool| g.entries.values().filter(|e| f(&e.state)).count() as u64;
        Stats {
            live: count(&|s| *s == State::Live),
            pooled: count(&|s| matches!(s, State::Pooled(_))),
            used: g.used_sandboxes,
            mem_mb_reserved: g.used_mem_mb,
            capacity_sandboxes: self.cap.sandboxes,
            capacity_mem_mb: self.cap.mem_mb,
        }
    }
}

fn not_found(id: &str) -> Error {
    Error::NotFound(format!("sandbox {id:?} not found"))
}

/// Destroy `id`, which the caller owns through `begin_destroy` or `take_expired`, and settle
/// the table: removed when Docker confirms, handed back to the reaper otherwise. Bounded by
/// [`DESTROY_TIMEOUT`].
pub async fn finish_destroy(st: &AppState, id: &str) -> Result<()> {
    let r = match tokio::time::timeout(DESTROY_TIMEOUT, st.backend.destroy(id)).await {
        Ok(r) => r,
        Err(_) => Err(Error::Backend(format!(
            "destroying sandbox {id} took longer than {DESTROY_TIMEOUT:?}; it will be retried"
        ))),
    };
    match &r {
        Ok(()) => {
            st.registry.remove(id);
        }
        Err(_) => st.registry.destroy_failed(id),
    }
    r
}

/// One reaper pass: destroy every expired sandbox (and retry destroys that failed before).
/// Returns how many sandboxes were reaped for an expired lease.
pub async fn reap_once(st: &Arc<AppState>) -> u64 {
    // A reconciliation that failed (a leftover that wouldn't go) is retried here, in the
    // background, rather than by health probes.
    if st.reconcile_attempted() && !st.reconciled() {
        if let Err(e) = st.ensure_reconciled().await {
            tracing::warn!(error = %e, "reconciliation retry failed");
        }
    }
    if let Err(e) = st.backend.retry_cleanup().await {
        tracing::warn!(error = %e, "cleanup retry failed");
    }
    let due = st.registry.take_expired(Instant::now());
    let mut set = JoinSet::new();
    for d in due {
        let st = st.clone();
        set.spawn(async move {
            let r = finish_destroy(&st, &d.id).await;
            (d, r)
        });
    }
    let mut reaped = 0;
    while let Some(joined) = set.join_next().await {
        let Ok((d, r)) = joined else { continue };
        match r {
            Ok(()) if d.why == Why::Lease => {
                st.reaped_lease.fetch_add(1, Ordering::Relaxed);
                reaped += 1;
                tracing::warn!(id = %d.id, "lease expired: sandbox destroyed");
            }
            Ok(()) => {}
            Err(e) => {
                tracing::warn!(id = %d.id, error = %e, "reaper: destroy failed; retrying next tick")
            }
        }
    }
    reaped
}

/// Run [`reap_once`] every `reaper_interval_ms` until the task is aborted.
pub fn spawn_reaper(st: Arc<AppState>) -> tokio::task::JoinHandle<()> {
    tokio::spawn(async move {
        let mut tick =
            tokio::time::interval(Duration::from_millis(st.cfg.reaper_interval_ms.max(1)));
        tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        loop {
            tick.tick().await;
            reap_once(&st).await;
        }
    })
}

/// Graceful shutdown: refuse new creates, then destroy everything in the table (claimed
/// sandboxes and pool entries), including creates that commit while this runs. Gives up
/// after `limit`; anything left is removed by the next start's reconciliation (ADR 0011).
/// Returns how many sandboxes were destroyed.
pub async fn drain(st: &Arc<AppState>, limit: Duration) -> usize {
    st.registry.close();
    let deadline = Instant::now() + limit;
    let mut done = 0;
    while Instant::now() < deadline {
        let mut set = JoinSet::new();
        for id in st.registry.all() {
            if st.registry.begin_destroy(&id) == Begin::Started {
                let st = st.clone();
                set.spawn(async move { finish_destroy(&st, &id).await.is_ok() });
            }
        }
        let left = deadline.saturating_duration_since(Instant::now());
        let _ = tokio::time::timeout(left, async {
            while let Some(r) = set.join_next().await {
                if matches!(r, Ok(true)) {
                    done += 1;
                }
            }
        })
        .await;
        // Done once nothing is held: no entries, and no create still holding a reservation.
        if st.registry.stats().used == 0 {
            break;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    done
}

#[cfg(test)]
mod tests {
    use super::*;

    const CAP: Capacity = Capacity {
        sandboxes: 2,
        mem_mb: 1000,
    };
    const TTL: Duration = Duration::from_secs(10);

    fn ids(due: Vec<Due>) -> Vec<String> {
        due.into_iter().map(|d| d.id).collect()
    }

    fn live(reg: &Registry, id: &str, mem: u64, now: Instant) {
        let r = reg.reserve(mem).expect("reserve");
        reg.commit(r, id.into(), TTL, now);
    }

    #[test]
    fn reservation_is_released_unless_committed() {
        let reg = Registry::new(CAP);
        let r = reg.reserve(400).expect("reserve");
        assert_eq!(reg.stats().used, 1);
        assert_eq!(reg.stats().mem_mb_reserved, 400);
        drop(r);
        assert_eq!((reg.stats().used, reg.stats().mem_mb_reserved), (0, 0));

        let now = Instant::now();
        live(&reg, "a", 400, now);
        assert_eq!((reg.stats().live, reg.stats().mem_mb_reserved), (1, 400));
    }

    #[test]
    fn count_and_memory_limits_are_enforced() {
        let reg = Registry::new(CAP);
        let now = Instant::now();
        live(&reg, "a", 100, now);
        let held = reg.reserve(100).expect("second slot");
        let e = reg.reserve(100).expect_err("third slot");
        assert_eq!(e.code(), "capacity");
        drop(held);

        let e = reg.reserve(901).expect_err("memory");
        assert_eq!(e.code(), "capacity");
        assert_eq!(
            reg.reserve(1001).expect_err("never fits").code(),
            "limit_exceeded",
            "a request that can't fit even on an empty host isn't retryable"
        );
        assert!(e.to_string().contains("MiB"), "{e}");
        assert!(reg.reserve(900).is_ok(), "exactly at the limit fits");
    }

    #[test]
    fn concurrent_reservations_never_exceed_capacity() {
        let reg = Arc::new(Registry::new(Capacity {
            sandboxes: 5,
            mem_mb: 1_000_000,
        }));
        let got: Vec<_> = (0..32)
            .map(|_| {
                let reg = reg.clone();
                std::thread::spawn(move || reg.reserve(1).ok())
            })
            .collect::<Vec<_>>()
            .into_iter()
            .map(|h| h.join().expect("thread"))
            .collect();
        let held: Vec<_> = got.into_iter().flatten().collect();
        assert_eq!(held.len(), 5);
        assert_eq!(reg.stats().used, 5);
        drop(held);
        assert_eq!(reg.stats().used, 0);
    }

    #[test]
    fn closed_registry_refuses_reservations() {
        let reg = Registry::new(CAP);
        reg.close();
        assert_eq!(reg.reserve(1).expect_err("closed").code(), "capacity");
    }

    #[test]
    fn renew_extends_a_valid_lease_only() {
        let reg = Registry::new(CAP);
        let t0 = Instant::now();
        live(&reg, "a", 1, t0);

        let new = reg
            .renew("a", Duration::from_secs(30), t0 + Duration::from_secs(5))
            .expect("renew");
        assert_eq!(new, t0 + Duration::from_secs(35));
        assert!(reg.contains("a", t0 + Duration::from_secs(34)));
        assert!(!reg.contains("a", t0 + Duration::from_secs(35)));

        assert_eq!(
            reg.renew("nope", TTL, t0).expect_err("unknown").code(),
            "not_found"
        );
        let late = t0 + Duration::from_secs(36);
        assert_eq!(
            reg.renew("a", TTL, late).expect_err("expired").code(),
            "not_found",
            "an expired lease can't be revived"
        );
    }

    #[test]
    fn take_expired_marks_and_keeps_capacity_until_removed() {
        let reg = Registry::new(CAP);
        let t0 = Instant::now();
        live(&reg, "late", 100, t0 + Duration::from_secs(1));
        live(&reg, "early", 200, t0);

        assert!(reg.take_expired(t0 + Duration::from_secs(9)).is_empty());
        let got = ids(reg.take_expired(t0 + Duration::from_secs(20)));
        assert_eq!(got, vec!["early", "late"], "oldest first");
        assert!(!reg.contains("early", t0));
        assert_eq!(reg.stats().live, 0);
        assert_eq!(
            reg.stats().used,
            2,
            "capacity held until the container is gone"
        );
        assert!(
            reg.take_expired(t0 + Duration::from_secs(21)).is_empty(),
            "in-flight destroys are not handed out twice"
        );

        assert!(reg.remove("early"));
        reg.destroy_failed("late");
        assert_eq!(
            reg.take_expired(t0 + Duration::from_secs(22)),
            vec![Due {
                id: "late".into(),
                why: Why::Lease
            }],
            "a failed destroy is retried, still counted as a lease expiry"
        );
        assert!(reg.remove("late"));
        assert_eq!((reg.stats().used, reg.stats().mem_mb_reserved), (0, 0));
        assert!(!reg.remove("late"), "remove is idempotent");
    }

    #[test]
    fn one_destroyer_at_a_time() {
        let reg = Registry::new(CAP);
        let t0 = Instant::now();
        live(&reg, "a", 300, t0);
        assert_eq!(reg.begin_destroy("a"), Begin::Started);
        assert!(!reg.contains("a", t0));
        assert_eq!(
            reg.renew("a", TTL, t0).expect_err("gone").code(),
            "not_found"
        );
        assert_eq!(reg.begin_destroy("a"), Begin::InFlight, "a second DELETE");
        assert!(
            reg.take_expired(t0 + Duration::from_secs(60)).is_empty(),
            "the reaper doesn't race a DELETE in flight"
        );
        assert_eq!(reg.stats().mem_mb_reserved, 300);
        assert_eq!(reg.begin_destroy("unknown"), Begin::NotOurs);

        // The DELETE failed: the reaper takes over.
        reg.destroy_failed("a");
        assert_eq!(
            reg.take_expired(t0 + Duration::from_secs(60)),
            vec![Due {
                id: "a".into(),
                why: Why::Delete
            }],
            "a failed DELETE is retried, not counted as a reap"
        );
    }

    #[test]
    fn mark_gone_hides_and_hands_to_the_reaper() {
        let reg = Registry::new(CAP);
        let t0 = Instant::now();
        live(&reg, "a", 100, t0);
        reg.mark_gone("a");
        assert!(!reg.contains("a", t0));
        assert_eq!(reg.stats().used, 1, "freed only once the reaper confirms");
        assert_eq!(ids(reg.take_expired(t0)), vec!["a"]);
    }

    #[test]
    fn pool_entries_claim_and_evict() {
        let reg = Registry::new(Capacity {
            sandboxes: 3,
            mem_mb: 1000,
        });
        let t0 = Instant::now();
        reg.commit_pooled(reg.reserve(100).expect("r"), "p1".into(), "py", t0);
        reg.commit_pooled(
            reg.reserve(100).expect("r"),
            "p2".into(),
            "node",
            t0 + Duration::from_secs(1),
        );
        let s = reg.stats();
        assert_eq!((s.live, s.pooled, s.used), (0, 2, 2));
        assert!(
            !reg.contains("p1", t0),
            "idle pool entries aren't reachable"
        );
        assert!(
            reg.take_expired(t0 + Duration::from_secs(999)).is_empty(),
            "no lease"
        );

        assert_eq!((reg.pooled("py"), reg.pooled("node")), (1, 1));
        let labels = BTreeMap::from([("test".to_string(), "x".to_string())]);
        assert_eq!(
            reg.claim_any("py", TTL, labels.clone(), t0).as_deref(),
            Some("p1")
        );
        assert_eq!(
            reg.claim_any("py", TTL, labels.clone(), t0),
            None,
            "claimed once"
        );
        assert_eq!(reg.pooled("py"), 0);
        assert!(reg.contains("p1", t0));
        assert_eq!(reg.labels("p1"), Some(labels));

        // Capacity 3: the next create fits without eviction, so nothing is chosen.
        assert_eq!(reg.plan_eviction(100, None), Some(vec![]));
        let held = reg.reserve(100).expect("third slot");
        assert_eq!(
            reg.plan_eviction(100, Some("node")),
            None,
            "never the request's own pool"
        );
        assert_eq!(
            reg.plan_eviction(100, Some("py")),
            Some(vec!["p2".to_string()])
        );
        drop(held);
        assert_eq!(
            reg.claim_any("node", TTL, BTreeMap::new(), t0),
            None,
            "evicted entries can't be claimed"
        );
        let r = reg
            .swap(&["p2".to_string()], 800)
            .expect("room after eviction");
        assert_eq!(reg.stats().used, 2, "one freed, one reserved, atomically");
        drop(r);
    }

    #[test]
    fn concurrent_claims_never_share_an_entry() {
        let reg = Arc::new(Registry::new(Capacity {
            sandboxes: 100,
            mem_mb: 100_000,
        }));
        let t0 = Instant::now();
        for i in 0..10 {
            reg.commit_pooled(reg.reserve(1).expect("r"), format!("p{i}"), "py", t0);
        }
        let got: Vec<String> = (0..32)
            .map(|_| {
                let reg = reg.clone();
                std::thread::spawn(move || reg.claim_any("py", TTL, BTreeMap::new(), t0))
            })
            .collect::<Vec<_>>()
            .into_iter()
            .filter_map(|h| h.join().expect("thread"))
            .collect();
        let unique: std::collections::HashSet<_> = got.iter().collect();
        assert_eq!((got.len(), unique.len()), (10, 10));
    }

    #[test]
    fn eviction_is_planned_only_if_it_makes_room() {
        // Reviewer's case: 900 MiB live, two idle 50 MiB entries; 200 MiB can't fit even
        // after evicting both, so nothing is evicted.
        let reg = Registry::new(Capacity {
            sandboxes: 10,
            mem_mb: 1000,
        });
        let t0 = Instant::now();
        live(&reg, "big", 900, t0);
        for (i, t) in [(1, 1), (2, 2)] {
            let at = t0 + Duration::from_secs(t);
            reg.commit_pooled(reg.reserve(50).expect("r"), format!("a{i}"), "a", at);
        }
        assert_eq!(reg.plan_eviction(200, None), None);
        assert_eq!(reg.stats().pooled, 2, "nothing touched");
        // 900 + 2 x 50 fills 1000 MiB. 40 MiB needs one entry evicted (frees 50): the oldest.
        assert_eq!(reg.plan_eviction(40, None), Some(vec!["a1".to_string()]));
        assert_eq!(reg.stats().pooled, 1);
    }

    #[test]
    fn delete_never_reaches_an_idle_pool_entry() {
        let reg = Registry::new(CAP);
        let t0 = Instant::now();
        reg.commit_pooled(reg.reserve(1).expect("r"), "p".into(), "py", t0);
        assert_eq!(reg.begin_delete("p"), Begin::NotOurs);
        assert_eq!(reg.pooled_ids(), vec!["p".to_string()]);
        assert_eq!(
            reg.begin_destroy("p"),
            Begin::Started,
            "the daemon itself can"
        );
    }

    #[test]
    fn take_pooled_trims_newest_first() {
        let reg = Registry::new(Capacity {
            sandboxes: 10,
            mem_mb: 1000,
        });
        let t0 = Instant::now();
        for i in 0..3u64 {
            let t = t0 + Duration::from_secs(i);
            reg.commit_pooled(reg.reserve(1).expect("r"), format!("p{i}"), "py", t);
        }
        assert_eq!(reg.take_pooled("py", 2), vec!["p2", "p1"]);
        assert_eq!(reg.pooled("py"), 1);
        assert_eq!(reg.stats().used, 3, "held until destroyed");
    }

    #[test]
    fn swap_still_respects_capacity() {
        let reg = Registry::new(Capacity {
            sandboxes: 2,
            mem_mb: 300,
        });
        let t0 = Instant::now();
        reg.commit_pooled(reg.reserve(100).expect("r"), "p".into(), "py", t0);
        live(&reg, "a", 200, t0);
        assert_eq!(reg.plan_eviction(100, None), Some(vec!["p".to_string()]));
        assert_eq!(
            reg.swap(&["p".to_string()], 101)
                .expect_err("too big")
                .code(),
            "capacity"
        );
        assert_eq!(reg.stats().used, 1, "the evicted entry is still freed");
    }
}
