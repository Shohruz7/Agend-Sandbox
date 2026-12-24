//! sandboxd: creates, limits and destroys isolated sandboxes over a small HTTP API.
//!
//! M1 scope: Docker backend (runc), exec with timeouts/OOM/output caps, confined file API,
//! idempotent create. Pools, snapshots and the lease reaper arrive in M3.

pub mod api;
pub mod backend;
pub mod config;
pub mod error;
pub mod lease;
pub mod limits;
pub mod metrics;
pub mod output;
pub mod paths;
pub mod pool;
pub mod snapshot;
pub mod state;

/// Label put on every container sandboxd manages, used by the reaper and by tests
/// to prove nothing leaked (SPEC §6.5).
pub const MANAGED_LABEL: &str = "asbx.managed";

/// Label naming the sandboxd instance that owns a sandbox (ADR 0011, M3 amendment).
pub const INSTANCE_LABEL: &str = "asbx.instance";

/// Crate version, reported by `/health`.
pub fn version() -> &'static str {
    env!("CARGO_PKG_VERSION")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn version_is_set() {
        assert!(!version().is_empty());
    }
}
