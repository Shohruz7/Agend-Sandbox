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

## M3a review fixes
| Decision | Why |
|---|---|
| One destroyer per sandbox (`begin_destroy` / `take_expired` mark it in flight); Docker's `409` isn't "gone" | The reaper re-destroying a sandbox under a running `DELETE` freed capacity early and could lose a failed removal for good |
| A sandbox that died during an exec, or that Docker reports gone, is hidden at once and freed when the reaper confirms | A heartbeat could otherwise hold a dead sandbox's capacity for the whole step |
| Per-instance lock file (`--lock-dir`), and a live socket is never replaced | A second daemon on the same instance would reconcile away the first one's sandboxes |
| `capacity_mem_mb >= max_mem_mb` at startup; a request that can never fit is `limit_exceeded` | `capacity` means "retry later"; it must never be permanent |
| Reconciliation tries every leftover; `/health` is `degraded` until it succeeds | One stuck container made every create fail while `/health` said ok |
| Heartbeat renewals time out after `min(client timeout, ttl/3)`; `destroy` always runs | A hung renewal could cost a short-TTL sandbox; an unexpected heartbeat error skipped `destroy` |

## Made while building (M3b)
| Decision | Why |
|---|---|
| Idle pool entries are entries of the live table (`Pooled`), not a separate list | One source of truth for capacity, eviction, drain and claims; a claim is one atomic table update |
| A pool matches on image **and resolved limits**; different limits are a cold create, not a miss | A pool sandbox must be indistinguishable from a cold one with the same request |
| Pool `start_ms` is claim → unpause | It's the time the caller waited inside sandboxd; cold `start_ms` is create → start |
| `max` bounds idle + being created; misses grow the goal up to `max`, 30 s without a miss shrinks it back | Bursts get a bigger pool without a pool staying large forever |
| Refill never evicts; a cold create may evict other pools' idle entries | A real request beats a speculative one; refill fighting eviction would thrash |
| Under gVisor, destroy unpauses before `rm -f` | Docker can't kill a paused gVisor sandbox: `rm -f` waited 10 s and failed ("PID is zombie"); unpause + `rm -f` takes about 0.1 s. Found by the gVisor pool tests; a test now bounds idle-entry destroys at 5 s |
| Escape suite pool mode via `ASBX_TEST_SOURCE=pool`; every create must be a pool hit or the test fails | Proves each attack ran in a claimed pool sandbox, not a silent cold fallback |

## M3b review fixes
| Decision | Why |
|---|---|
| Shutdown always drains, and the drain waits for open reservations | A refill being created had no table entry yet; skipping the drain left its container behind |
| A refill commits before it stops counting as `creating`; `refill_once` reads `creating` before `ready` | Otherwise a pass in between saw one entry too few and went over `max` |
| Eviction is planned under the table lock and happens only if it makes room | It used to destroy every other pool's idle entry and then refuse anyway |
| A broken entry is destroyed inline; unpause has a 10 s limit | At capacity, the fall-through needed the broken entry's slot; a hung unpause held a create for 2 minutes |
| An entry that won't pause goes into the table and is destroyed from there | Its capacity stays held until Docker confirms, like any destroy |
| `/health` reconciles inline only on the first probe; the reaper retries | A stuck leftover made every probe slow |
| The harness's leak check also lists the instance's containers, minus idle pool entries | A pool-claimed sandbox carries no caller label, so label-scoped checks can't see it |
| Pool-mode escape suite runs under runc in CI too | The destroy path differs by runtime (gVisor thaws first) |

## M3c (workspace volumes, snapshots)
| Decision | Why |
|---|---|
| The volumes filesystem is mounted `prjquota,nosuid`, without `nodev` | Docker's quota control needs its `backingFsBlockDev` device node; with `nodev` every quota volume fails. Sandboxes can't make device nodes (no `CAP_MKNOD`) |
| `w/` subdirectory made by a tar upload through a never-started helper container | The volume root is root's; nothing runs as root, and the sandbox can't replace its own mount point. Hand-built tar header: no tar crate for one entry |
| The quota check runs with the runtime check (at startup; on the first create if Docker was down then) | Same pattern as the gVisor check: a misconfigured host is refused, never silently uncapped |
| `make test` picks `WORKSPACE=tmpfs` only for runc on macOS | Docker Desktop has no XFS quotas; every other setup tests the default |
| Snapshot tar is deterministic pax (no atime/ctime, fixed header names) | GNU's default format loses sub-second mtimes; plain pax puts the PID and atime in headers, so ids would never repeat |
| A snapshot is committed only after both the in-sandbox `tar` and the store succeed | A capture that fails at the end must not keep a prefix, and must not delete an identical snapshot already stored |
| Restore re-checks the sha256 on the host | A corrupt or swapped store file fails the create instead of producing a silently wrong workspace |
| A gVisor "Wrote only N of M bytes" counts as `limit_exceeded` | gVisor reports a full quota to tar as a short write, not ENOSPC |
| Default snapshot dir is per instance | `used` bytes are counted per daemon; two daemons sharing a store would miscount |
| New dependencies: `sha2`, `zstd` | Reasons in `sandboxd/Cargo.toml`: ids must be computed by the host, not the sandbox; zstd is faster and smaller than gzip |

### M3c review fixes
| Decision | Why |
|---|---|
| A restoring sandbox's lease covers the restore timeout plus its TTL, then is reset to the TTL | A restore longer than the TTL was reaped mid-restore; a slow one returned a sandbox about to expire |
| The Python client gives `create(from_snapshot=...)` the snapshot timeout (600 s) | A restore over 30 s timed out client-side and left an unowned sandbox until its TTL ran out |
| Failed-create cleanups go on a queue the reaper retries | They're in no table, so before this only a restart would remove them |
| A failed or timed-out restore aborts its stdin feed | Stops the host-side decompression at once |
| Only `tar: ...` lines decide `limit_exceeded` | A member name could contain "No space left on device" |
| A capture identical to a stored snapshot dedupes even when the store is full | The write is bounded by the whole store; `commit` checks the real room |
| The helper mounts the volume with `no_copy` | Nothing from the image's `/v` lands in the fresh volume |

### Verified (2026-12-09, this Mac)
- `make test`: runc on Docker Desktop (tmpfs), runc in the VM (volume), runsc in the VM (volume): all pass, no leaked containers, volumes or snapshot directories.
- `make escape`: 12/12 in runsc and runc-volume (cold and pool) and runc-tmpfs (cold).
