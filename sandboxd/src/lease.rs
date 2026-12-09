//! The live table, leases and capacity (SPEC §6.5, ADR 0011).
//!
//! sandboxd only touches sandboxes in this table. Each entry has a lease that the owner
//! renews with `POST /v1/sandboxes/{id}/lease`; the reaper destroys entries whose lease ran
//! out. The table also does capacity accounting: a create first takes a [`Reservation`], so
//! two concurrent creates can't both get the last slot.
//!
//! Time is passed in (`now`) so the logic is testable without sleeping.

use std::collections::HashMap;
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use serde::Serialize;

use crate::error::{Error, Result};

/// Host capacity limits (config `capacity_sandboxes`, `capacity_mem_mb`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Capacity {
    pub sandboxes: u64,
    pub mem_mb: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum State {
    /// In use; reachable through the API while its lease is valid.
    Live,
    /// Being destroyed (lease expired, or `DELETE`). Not reachable, but still holds its
    /// capacity until the container is really gone, so the host is never over-committed.
    Destroying,
}

#[derive(Debug, Clone)]
struct Entry {
    expires: Instant,
    mem_mb: u64,
    state: State,
}

#[derive(Debug, Default)]
struct Inner {
    entries: HashMap<String, Entry>,
    /// Slots and memory held by entries plus reservations for creates in flight.
    used_sandboxes: u64,
    used_mem_mb: u64,
}

impl Inner {
    fn release(&mut self, mem_mb: u64) {
        self.used_sandboxes = self.used_sandboxes.saturating_sub(1);
        self.used_mem_mb = self.used_mem_mb.saturating_sub(mem_mb);
    }
}

/// Counters for `/health`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub struct Stats {
    /// Sandboxes reachable through the API.
    pub live: u64,
    /// Slots in use: live, being destroyed, and creates in flight.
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

/// The live table. Cheap to share: clone the `Arc` around it.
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
        g.used_sandboxes += 1;
        g.used_mem_mb += mem_mb;
        Ok(Reservation {
            mem_mb,
            inner: self.inner.clone(),
            committed: false,
        })
    }

    /// Turn a reservation into a live sandbox whose lease ends at `now + ttl`.
    pub fn commit(&self, mut r: Reservation, id: String, ttl: Duration, now: Instant) {
        let mut g = lock(&self.inner);
        r.committed = true;
        let previous = g.entries.insert(
            id,
            Entry {
                expires: now + ttl,
                mem_mb: r.mem_mb,
                state: State::Live,
            },
        );
        // Ids are random; a duplicate would double-count. Keep the books right anyway.
        if let Some(old) = previous {
            g.release(old.mem_mb);
        }
    }

    /// Whether `id` is a live sandbox of this daemon with a valid lease.
    pub fn contains(&self, id: &str, now: Instant) -> bool {
        lock(&self.inner)
            .entries
            .get(id)
            .is_some_and(|e| e.state == State::Live && now < e.expires)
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

    /// Mark `id` as being destroyed. Returns false if it isn't in the table (then there is
    /// nothing of ours to destroy). It keeps its capacity until [`Registry::remove`].
    pub fn begin_destroy(&self, id: &str) -> bool {
        let mut g = lock(&self.inner);
        match g.entries.get_mut(id) {
            Some(e) => {
                e.state = State::Destroying;
                true
            }
            None => false,
        }
    }

    /// Forget `id` and free its capacity. Call once its container is gone.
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

    /// Ids the reaper must destroy: live entries whose lease ended (now marked as being
    /// destroyed) plus entries whose earlier destroy hasn't finished or failed.
    pub fn take_expired(&self, now: Instant) -> Vec<String> {
        let mut g = lock(&self.inner);
        let mut ids: Vec<(Instant, String)> = g
            .entries
            .iter_mut()
            .filter_map(|(id, e)| {
                if e.state == State::Live && now >= e.expires {
                    e.state = State::Destroying;
                }
                (e.state == State::Destroying).then(|| (e.expires, id.clone()))
            })
            .collect();
        ids.sort();
        ids.into_iter().map(|(_, id)| id).collect()
    }

    /// Every id in the table, for the shutdown drain.
    pub fn all(&self) -> Vec<String> {
        lock(&self.inner).entries.keys().cloned().collect()
    }

    pub fn stats(&self) -> Stats {
        let g = lock(&self.inner);
        Stats {
            live: g
                .entries
                .values()
                .filter(|e| e.state == State::Live)
                .count() as u64,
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

#[cfg(test)]
mod tests {
    use super::*;

    const CAP: Capacity = Capacity {
        sandboxes: 2,
        mem_mb: 1000,
    };
    const TTL: Duration = Duration::from_secs(10);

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
        let ids = reg.take_expired(t0 + Duration::from_secs(20));
        assert_eq!(
            ids,
            vec!["early".to_string(), "late".to_string()],
            "oldest first"
        );
        assert!(!reg.contains("early", t0));
        assert_eq!(reg.stats().live, 0);
        assert_eq!(
            reg.stats().used,
            2,
            "capacity held until the container is gone"
        );

        // A destroy that failed is returned again on the next tick.
        assert!(reg.remove("early"));
        assert_eq!(reg.take_expired(t0 + Duration::from_secs(21)), vec!["late"]);
        assert!(reg.remove("late"));
        assert_eq!((reg.stats().used, reg.stats().mem_mb_reserved), (0, 0));
        assert!(!reg.remove("late"), "remove is idempotent");
    }

    #[test]
    fn begin_destroy_hides_the_sandbox_but_holds_capacity() {
        let reg = Registry::new(CAP);
        let t0 = Instant::now();
        live(&reg, "a", 300, t0);
        assert!(reg.begin_destroy("a"));
        assert!(!reg.contains("a", t0));
        assert_eq!(
            reg.renew("a", TTL, t0).expect_err("gone").code(),
            "not_found"
        );
        assert_eq!(reg.stats().mem_mb_reserved, 300);
        assert!(!reg.begin_destroy("unknown"));
        // Not yet removed (e.g. the destroy failed): the reaper retries it.
        assert_eq!(reg.take_expired(t0), vec!["a"]);
    }
}
