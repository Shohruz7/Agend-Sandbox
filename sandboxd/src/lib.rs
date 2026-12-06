//! sandboxd: creates, pools, snapshots, limits and reaps isolated sandboxes.
//!
//! Scaffold only. M1 (`docs/tasks/M1.md`) builds the API and the Docker backend.

/// Label put on every container sandboxd manages, used by the reaper and by tests
/// to prove nothing leaked (SPEC §6.5).
pub const MANAGED_LABEL: &str = "asbx.managed";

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
