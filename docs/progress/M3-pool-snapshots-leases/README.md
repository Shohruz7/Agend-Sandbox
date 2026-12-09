# M3: Warm pool, snapshots, leases

**Status:** in progress.
- **M3a** (leases, reaper, reconciliation, capacity): done, under review.
- **M3b** (warm pool, E3 start latency): next.
- **M3c** (workspace volumes, snapshots): after M3b.

Branch `task/M3-pool-snapshots-leases` · task file `docs/tasks/M3.md` · ADRs 0005, 0011 (M3 amendment), 0002 (M3a amendment)

| File | What's in it |
|---|---|
| [decisions.md](decisions.md) | The ADR 0005 spike and decisions made while building |
| [followups.md](followups.md) | Known limits and later work |

## What changed (M3a)
- **Live table** (`sandboxd/src/lease.rs`): every sandbox this daemon owns, with its lease and its share of host capacity. Nothing outside it ever reaches Docker.
- **Leases:** `POST /v1/sandboxes/{id}/lease` renews; the reaper destroys sandboxes whose lease ran out (`reaped.lease` in `/health`).
- **Startup reconciliation:** each daemon has an instance name (`asbx.instance`) and, before serving, removes what an earlier process of the same instance left (`reaped.orphan`). Other instances are never touched.
- **Capacity:** `create` gets `capacity` (503) beyond `--capacity-sandboxes` or `--capacity-mem-mb`.
- **Graceful shutdown** destroys every live sandbox.
- **Python client:** `lease()`, and `sandbox()` renews the lease in the background by default.

## How to see it
```bash
cargo run -p sandboxd -- --runtime runc --reaper-interval-ms 500 &
curl -s --unix-socket /tmp/asbx/sandboxd.sock -XPOST localhost/v1/sandboxes \
  -H 'content-type: application/json' -d '{"image":"python:3.12-slim","ttl_s":5}'
docker ps --filter label=asbx.managed=true   # gone about 5 s later
curl -s --unix-socket /tmp/asbx/sandboxd.sock localhost/health   # reaped.lease = 1
```
