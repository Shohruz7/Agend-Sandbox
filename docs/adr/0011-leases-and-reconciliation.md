# 0011. Leases and reconciliation for leak-free cleanup

Status: accepted
Date: 2026-12-08

## Context
Sandboxes are expensive (memory, pids, disk) and the system is designed to be killed at any moment: chaos runs SIGKILL orchestrator workers, sandbox containers and sandboxd itself (SPEC §12.4). "Zero leaked sandboxes" is a test assertion and a resume claim (SPEC §2 bullet B). So cleanup can't depend on anyone shutting down cleanly. Three kinds of owner can disappear:

1. **The orchestrator** (worker crash or hang): it never calls `DELETE`.
2. **sandboxd itself**: its in-memory table is lost, and the containers it created live on.
3. **A sandbox container** dies on its own (OOM, killed): the daemon's table points at nothing.

M1 needs only the labels. The reaper, heartbeats and reconciliation are built in M3, but the label design has to be right from the first container created.

## Options
1. **Explicit delete only**: the client always destroys what it creates. Simple, but any crash leaks. Rejected outright.
2. **Container labels + startup reconciliation, no TTL**: sandboxd destroys unknown managed containers when it starts. Covers sandboxd crashes, but a dead orchestrator leaks sandboxes until the next daemon restart.
3. **TTL leases with heartbeat renewal + reaper + startup reconciliation**: every sandbox has a lease that the orchestrator renews. A reaper destroys expired ones, and startup reconciliation destroys anything not in the live table. Covers all three failure kinds.
4. **Lease state in an external store** (SQLite or Redis shared with the orchestrator): survives sandboxd restarts with leases intact, but adds a dependency and a second source of truth. Switch cost from 3 is moderate.

## Decision
**Option 3, with the Docker labels as the durable record.**

### Labels (implemented in M1)
Every container sandboxd creates carries:

| Label | Value | Purpose |
|---|---|---|
| `asbx.managed` | `true` | Marks containers sandboxd owns. Reconciliation and leak assertions filter on it. Nothing without it is ever touched. |
| `asbx.ttl_s` | lease TTL in seconds (default 120) | Lease length, renewed by heartbeat |
| `asbx.expires_at` | unix seconds at creation + ttl | Initial expiry; lets a fresh daemon judge an orphan without a table |
| `asbx.runtime` | `runc` / `runsc` | Isolation status visible from `docker ps` and in results |

Caller labels are namespaced as `asbx.user.<key>`, so callers can't spoof `asbx.managed` or the lease labels.

### Behaviour (M3)
- **Lease:** `POST /v1/sandboxes/{id}/lease` extends the expiry to now + ttl. The live expiry lives in the daemon's in-memory table, because labels are immutable after creation; the label holds only the initial value.
- **Reaper:** a background task scans the live table every few seconds and destroys sandboxes past their expiry, counting `asbx_reaped_total{reason="lease"}`.
- **Startup reconciliation:** before serving requests, sandboxd lists every container with `asbx.managed=true` and destroys **all** of them, since a freshly started daemon has an empty live table by definition. Counted as `asbx_reaped_total{reason="orphan"}`. The orchestrator treats the resulting `not_found` as "restart the step from the last snapshot" (SPEC §11).
- **Vanished containers:** if Docker reports a sandbox gone, the daemon drops it from the table and returns `not_found`.

### Amendment 2026-12-09 (M3: instance scoping, pool, capacity, volumes) — proposed
The SPEC's rule (§6.5) stands: at startup sandboxd destroys every managed sandbox that isn't in its live table, and a fresh daemon's table is empty. This amendment narrows *whose* sandboxes that means, and covers what M3 adds.
- **Instance scoping.** Every container and volume also carries `asbx.instance=<name>` (config, default `default`). Reconciliation and the reaper only touch their own instance; nothing without `asbx.managed=true` and the matching instance is ever touched.
  - Why: tests and benches start many daemons against one Docker. Without this, each daemon's startup would destroy the others' sandboxes.
  - Tests use a unique instance each. Production runs one daemon per host with the default.
- **Pool entries** are owned by the daemon, not a client: they carry `asbx.pool=<key>` and no lease until claimed. On claim the lease starts and the caller's labels go into the live table only, because Docker labels can't change. A graceful shutdown drains the pools; after a crash, reconciliation removes them like any other sandbox.
- **Capacity.** `max_sandboxes` and `max_mem_mb` count claimed sandboxes and pool entries. Before refusing a create (`capacity`), sandboxd destroys an idle pool entry of another pool key if that makes room.
- **Workspace volumes** (ADR 0005) carry the same labels as their container, are removed with it, and are part of reconciliation and every leak check. Reconciliation removes containers first, then volumes.
- **Reaping during an exec.** The reaper destroys through the normal `destroy`, so a running exec gets `backend_error` "destroyed while this command was running" (ADR 0002, M2 amendment), and later calls get `not_found`. Only `POST /lease` renews a lease; a running exec doesn't.

## Consequences
- Easier: no leak path survives a crash of any single component; the chaos benchmark's "zero containers with the managed label" check is meaningful; tests can scope leak checks by an `asbx.user.test` label.
- Harder: a long-running step must heartbeat (the orchestrator renews leases in the background); a slow or paused orchestrator loses its sandbox once the TTL passes, which turns into a step restart, never a leak.
- Harder: a sandboxd restart kills every in-flight sandbox, even healthy ones. That's accepted: it's simple, and the workflow already restarts steps from snapshots.
- Revisit if: sandboxd restarts become frequent enough that killing everything wastes real money; then adopt option 4 and re-adopt orphans whose lease is still valid.

## Interview angle
- **Q: How do you guarantee no sandbox leaks, even if sandboxd itself crashes?**
  A: Every container is labelled `asbx.managed=true` at creation, so Docker itself is the durable record. On startup the daemon lists that label and destroys everything, because a fresh process owns nothing. While running, TTL leases plus a reaper clean up after a dead orchestrator. Chaos tests assert zero labelled containers after every run.
- **Q: Why not re-adopt orphaned containers after a restart instead of destroying them?**
  A: Their process state is unknown: an exec may have died halfway and the workspace may be inconsistent. The workflow already treats a lost sandbox as "restart the step from the last snapshot", so destroying is simpler and always correct. Re-adoption is an optimization I'd add only if restarts were frequent.
- **Q: Why a heartbeat lease rather than a fixed sandbox lifetime?**
  A: Step lengths vary a lot: a test suite can run for minutes, a planner turn for seconds. A fixed lifetime is either too short (killing healthy work) or too long (holding resources after a crash). A heartbeat ties lifetime to the liveness of the owner, so cleanup after a crash takes at most one TTL.
