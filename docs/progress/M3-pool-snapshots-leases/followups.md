# M3 follow-ups

## Known limits (M3a)
- **The idempotency cache** can return the id of a sandbox reaped in the last 10 minutes; the next call gets `not_found`, and the step restarts as for any lost sandbox.
- **Heartbeat shutdown** in the sync client waits for a renewal in flight, up to one heartbeat interval (renewals time out after `min(client timeout, ttl/3)`).
- **The lock file** only guards one host: two daemons of the same instance on different hosts sharing one Docker daemon aren't detected (not a supported setup; ADR 0011 says one daemon per host).

- **Pool images match by exact string, and idle entries never expire:** after a `docker pull` of the same tag, a pool keeps serving the old image until its entries are claimed or the daemon restarts. A max idle age is a possible later addition.
- **Refills in flight hold capacity** and aren't evictable; on a full host a real request can get `capacity` while a refill is being created.
- **Pool claims are FIFO** (oldest idle entry first). No health check beyond the unpause: an entry whose keeper died while paused fails on its first exec, like any dead sandbox.
- **E3 rows** for M3 need the full benchmark runs (1,000 creates × concurrency 1 and 16 × cold runc, cold runsc, pool runsc). Dev-machine numbers only; the bench host is M10.

## Known limits (M3c)
- **Snapshots need GNU tar** in the image (`--sort`, pax options). Debian, Ubuntu and the SWE-bench images have it; busybox images don't, and their snapshots fail with `backend_error`.
- **One store per daemon:** two daemons pointed at the same `--snapshot-dir` would each count only their own writes against the limit.
- **No snapshot GC by reference** (M5) and no S3 store (M10). `DELETE` is the only way space comes back.
- **Snapshot and restore latency** aren't measured yet (E3, M10).

## For later milestones
- **M10:** a host thread budget in capacity (`128 + 4 × pids` under gVisor), checked on the bench host.
- **M9:** export `reaped.lease`, `reaped.orphan` and capacity as Prometheus metrics.
