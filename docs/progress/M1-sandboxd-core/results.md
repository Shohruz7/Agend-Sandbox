# M1 results: cold sandbox start

Source: `bench/results/sandbox-start-20261209-9e137b1.json` (commit `9e137b1`, clean tree). Command: `make bench NAME=sandbox_start`.

**Setup:**
- Runtime: runc, **not isolated**.
- Host: Apple M5, Docker Desktop 29.10.1 (arm64, cgroup v2).
- Image: `python:3.12-slim`, sandboxd default limits.
- Load: closed loop at concurrency 1, create → destroy.
- Runs: 3, each with 10 warmup + 200 measured creates.

| Metric (median run) | p50 | p90 | p99 | max |
|---|---|---|---|---|
| Create, client-side (ms) | 199.6 | 234.8 | 271.0 | 292.4 |
| Create, server `start_ms` | 198.0 | 233.2 | 269.0 | 291.0 |
| Destroy, client-side (ms) | 68.8 | 83.4 | 125.5 | 159.4 |

**Spread across the 3 runs:**
- Create p50: 174.4 to 209.0 ms.
- Create p99: 230.0 to 382.1 ms.

**Leaked sandboxes:** 0.

**How to read these numbers:**
- This is the dev baseline: runc on a laptop VM. It is **not** the SPEC §12.3 resume row, which needs gVisor (M2), the warm pool (M3) and the x86 bench host.
- Client and server p50 differ by 1.6 ms (199.6 vs 198.0), so the HTTP and client overhead is small next to the Docker container create and start.
