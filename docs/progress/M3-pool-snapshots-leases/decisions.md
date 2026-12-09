# M3 decisions

## Before code
- **ADR 0005** (workspace storage and snapshots), from a spike under runc and runsc: the spike's table is in the ADR itself.
- **ADR 0011 M3 amendment:** reconciliation and the reaper are scoped by an `asbx.instance` label, so many daemons (tests, benches) can share one Docker.

## Made while building (M3a)
| Decision | Why |
|---|---|
| Capacity flags are `--capacity-sandboxes` / `--capacity-mem-mb` | `max_mem_mb` already means the per-request ceiling |
| `ttl_s` above the maximum on `/lease` is `limit_exceeded`, as on create | One rule for both; the task file said `invalid_request` and was corrected |
| An expired lease can't be renewed (`not_found`), even before the reaper runs | Otherwise a late heartbeat could race the reaper; the reaper owns anything expired |
| `DELETE` of an id not in the table is a `204` no-op, with no Docker call | A daemon must never remove another instance's sandbox. In M1 it removed any container with a sandbox-id name |
| A sandbox keeps its capacity until Docker has actually removed it | So the host is never over-committed while a destroy is slow or failing; the reaper retries failed destroys |
| A running exec doesn't renew the lease | ADR 0011: the owner heartbeats. A long `pytest` is covered by the client's background heartbeat |
| Reconciliation also requires a sandbox-id container name | A container that merely copies our labels is never removed (tested) |
| Python `sandbox()` heartbeats by default; its first renewal learns the TTL the daemon applied | Scoped sandboxes should survive long steps without callers knowing about leases |
| Every test and bench daemon runs on its own instance | With a shared instance, one daemon's startup would destroy another's sandboxes |
