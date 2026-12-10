# M3 follow-ups

## Known limits (M3a)
- **The idempotency cache** can return the id of a sandbox reaped in the last 10 minutes; the next call gets `not_found`, and the step restarts as for any lost sandbox.
- **Heartbeat shutdown** in the sync client waits for a renewal in flight, up to one heartbeat interval (renewals time out after `min(client timeout, ttl/3)`).
- **The lock file** only guards one host: two daemons of the same instance on different hosts sharing one Docker daemon aren't detected (not a supported setup; ADR 0011 says one daemon per host).

- **Pool images match by exact string, and idle entries never expire:** after a `docker pull` of the same tag, a pool keeps serving the old image until its entries are claimed or the daemon restarts. A max idle age is a possible later addition.
- **Refills in flight hold capacity** and aren't evictable; on a full host a real request can get `capacity` while a refill is being created.
- **Pool claims are FIFO** (oldest idle entry first). No health check beyond the unpause: an entry whose keeper died while paused fails on its first exec, like any dead sandbox.
- **E3 start latency** is measured on dev machines only (two different VMs, so runc and gVisor rows aren't comparable). The bench host (M10) runs both runtimes on one machine.
- **Warm-pool refill can't keep up with a back-to-back closed loop:** hit rate 0.667 at concurrency 1 (target 1, max 2) and 0.78 at 16 on the 4-CPU VM. Worth measuring with think time between creates, and sizing `max` from it, on the bench host.

## Known limits (M3c)
- **Snapshots need GNU tar** in the image (`--sort`, pax options). Debian, Ubuntu and the SWE-bench images have it; busybox images don't, and their snapshots fail with `backend_error`.
- **One store per daemon:** two daemons pointed at the same `--snapshot-dir` would each count only their own writes against the limit.
- **Disk is not in capacity:** per-sandbox quotas can sum past the volumes filesystem (8 GiB in CI, 20 GiB on Lima); then sandboxes hit `ENOSPC` below their `disk_mb` and Docker's volume metadata can't be written. M10: `capacity_disk_mb` (or `statvfs`) in the reservation.
- **Default store and lock dirs are under `/tmp`:** another local user could pre-create `/tmp/asbx`. Hash checks stop content substitution, not reading. The bench host should set `--snapshot-dir` and `--lock-dir` to private paths (M10).
- **The no-quota refusal path** is tested only where Docker lacks quotas (Docker Desktop), so CI never runs it.
- **The workspace memory test** runs only on a real XFS disk (`ASBX_REAL_XFS=1`, set on the Mac); CI's loop-file XFS would measure the loop device.
- **No snapshot GC by reference** (M5) and no S3 store (M10). `DELETE` is the only way space comes back.
- **Snapshot and restore latency** aren't measured yet (E3, M10).

## For later milestones
- **M10:** a host thread budget in capacity (`128 + 4 × pids` under gVisor), checked on the bench host.
- **M9:** export `reaped.lease`, `reaped.orphan` and capacity as Prometheus metrics.
