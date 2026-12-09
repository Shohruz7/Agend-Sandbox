# M3 follow-ups

## Known limits (M3a)
- **A sandbox that dies during an exec** (gVisor OOM) is removed from Docker but stays in the table until its lease ends or it's deleted. It holds its capacity for at most one TTL.
- **The idempotency cache** can return the id of a sandbox reaped in the last 10 minutes; the next call gets `not_found`, and the step restarts as for any lost sandbox.
- **Heartbeat shutdown** in the sync client waits for a renewal in flight, up to the HTTP timeout.

## For later milestones
- **M10:** a host thread budget in capacity (`128 + 4 × pids` under gVisor), checked on the bench host.
- **M9:** export `reaped.lease`, `reaped.orphan` and capacity as Prometheus metrics.
