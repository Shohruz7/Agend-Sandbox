# M1 results: cold sandbox start

**Current number:** `bench/results/sandbox-start-20261209-4974ec9.json` (commit `4974ec9`, clean tree). Command: `make bench NAME=sandbox_start`.

**Setup:**
- Runtime: runc, **not isolated**.
- Host: Apple M5, Docker Desktop 29.10.1 (arm64, cgroup v2).
- Image: `python:3.12-slim`, sandboxd default limits.
- Load: closed loop at concurrency 1, create → destroy.
- Runs: 3, each with 10 warmup + 200 measured creates.

| Metric (median run) | p50 | p90 | p99 | max |
|---|---|---|---|---|
| Create, client-side (ms) | 175.9 | 191.7 | 210.6 | 222.4 |
| Create, server `start_ms` | 174.0 | 190.1 | 209.1 | 221.0 |
| Destroy, client-side (ms) | 61.2 | 69.2 | 77.2 | 83.7 |

**Spread across the 3 runs:**
- Create p50: 174.1 to 175.9 ms.
- Create p99: 208.2 to 222.2 ms.

**Leaked sandboxes:** 0.

## Earlier run (superseded, kept for the record)
- **File:** `bench/results/sandbox-start-20261209-9e137b1.json`, measured before the review fixes changed the container entrypoint (keeper) and added the `/run/asbx` tmpfs.
- **Median run:** p50 199.6 ms, p99 271.0 ms.
- **Spread:** p50 from 174.4 to 209.0 ms across the 3 runs, so the two files overlap. Don't read the difference as a speed-up from the fixes.

## How to read these numbers
- This is the dev baseline: runc on a laptop VM. It is **not** the SPEC §12.3 resume row, which needs gVisor (M2), the warm pool (M3) and the x86 bench host.
- Client and server p50 differ by 1.9 ms (175.9 vs 174.0), so the HTTP and client overhead is small next to the Docker container create and start.
