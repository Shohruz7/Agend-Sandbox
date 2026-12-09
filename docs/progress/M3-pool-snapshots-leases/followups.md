# M3 follow-ups

## Known limits (M3a)
- **The idempotency cache** can return the id of a sandbox reaped in the last 10 minutes; the next call gets `not_found`, and the step restarts as for any lost sandbox.
- **Heartbeat shutdown** in the sync client waits for a renewal in flight, up to one heartbeat interval (renewals time out after `min(client timeout, ttl/3)`).
- **The lock file** only guards one host: two daemons of the same instance on different hosts sharing one Docker daemon aren't detected (not a supported setup; ADR 0011 says one daemon per host).

## For later milestones
- **M10:** a host thread budget in capacity (`128 + 4 × pids` under gVisor), checked on the bench host.
- **M9:** export `reaped.lease`, `reaped.orphan` and capacity as Prometheus metrics.
