# PR: M1 sandboxd core

## Summary
This PR adds `sandboxd`, a Rust daemon that runs agent code in hardened, resource-limited Docker containers (runc for now; gVisor comes in M2). It exposes a small HTTP API over a unix socket. The PR also adds a typed Python client, a cold-start benchmark, CI, and the Claude Code plumbing.

## Changes
- **ADRs 0001, 0002 and 0011** are accepted. 0002 has a dated amendment that matches the implementation.
- **`sandboxd`:**
  - Endpoints: create, exec, file get/put, destroy, health.
  - Limits: cpus, memory with swap equal to memory, pids, disk via tmpfs.
  - Hardening: non-root user, cap-drop ALL, no-new-privileges, read-only root, no network.
  - Exec kills the whole process group on timeout, detects OOM per exec, and caps output with head and tail kept.
  - Path confinement covers `..`, absolute paths and symlinks.
  - Create is idempotent via `Idempotency-Key`.
- **`agentsandbox.client`:** sync and async clients with typed results and one exception per error code. Every create sends an idempotency key and retries once.
- **`bench/sandbox_start.py`:** writes `bench/results/sandbox-start-*.json`.
- **Plumbing:** `.github/workflows/ci.yml` and `.claude/` (hooks, skills, reviewer and test-writer subagents).

## How it was tested
- `make lint && ASBX_REQUIRE_DOCKER=1 make test`: 82 Rust tests (63 unit, 19 Docker integration) and 26 Python tests. All pass, with 0 leaked containers.
- Manual `curl --unix-socket` smoke test against the release binary.
- Cold start (runc, M5 Mac, 3 × 200): p50 175.9 ms, p99 210.6 ms (`bench/results/sandbox-start-20261209-4974ec9.json`).

## Acceptance criteria
All met. Each criterion is mapped to its test in `docs/progress/M1-sandboxd-core/acceptance.md`. CI itself runs for the first time on this PR.

## Review closely
1. **The exec wrapper and the kill path** in `sandboxd/src/backend/docker.rs` (`EXEC_WRAPPER`, `KILL_GROUP`, `kill_group`). It is shell inside the sandbox, and correctness depends on process groups and the cgroup counters.
2. **The idempotent create** in `sandboxd/src/api/mod.rs::create` and `state.rs`: why everything runs on a detached task.
3. **The hardening flags** in `sandboxd/src/limits.rs::host_config`: every isolation-relevant setting is there.
