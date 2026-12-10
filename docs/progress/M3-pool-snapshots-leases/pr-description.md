# PR: M3 warm pool, snapshots, leases

## Summary
sandboxd now owns the whole life of a sandbox:
- **Leases:** a sandbox lives only while its owner renews its lease, a reaper removes the rest, and a restarted daemon cleans up what a crashed one left (scoped to its own instance).
- **Capacity:** creates past the host's limits are refused.
- **Warm pools:** creates are served from pools of paused, ready sandboxes.
- **Workspace volumes:** each workspace is its own XFS-quota volume (on disk, exec allowed, hard size cap).
- **Snapshots:** a workspace can be stored as a content-addressed snapshot and restored into a new sandbox.

E3 start latency (dev machines, `docs/benchmarks.md`): warm-pool gVisor p50 10.9 ms against 135.0 ms cold gVisor at concurrency 1, on the same Lima VM. Pool hits alone: p50 9.7 ms. Hit rate 0.667, limited by refill under a back-to-back loop.

## Changes
- **ADRs:**
  - 0005 (workspace storage and snapshots) accepted, with an M3c "as built" amendment.
  - 0011 amended for M3 (instance-scoped reconciliation, pools, volumes).
  - 0002 amended for M3a, M3b and M3c.
- **Live table** (`sandboxd/src/lease.rs`): every owned sandbox with its lease, state and share of capacity. Nothing outside it reaches Docker. Capacity is held until Docker confirms a removal.
- **Leases and reaper:** `POST /v1/sandboxes/{id}/lease`; the reaper destroys expired sandboxes and retries failed destroys.
- **Reconciliation:** an `asbx.instance` label plus a per-instance lock file. At startup a daemon removes only its own instance's leftovers: containers, workspace volumes, helper containers. A failed reconciliation is retried in the background.
- **Capacity:** `--capacity-sandboxes` and `--capacity-mem-mb`, giving `capacity` (503). A cold create evicts idle entries of other pools, but only if that makes room.
- **Warm pools** (`sandboxd/src/pool.rs`, `--pool`):
  - paused entries, claimed on an exact image-and-limits match;
  - a background refiller that grows each pool on misses and decays it back;
  - broken entries are destroyed inline;
  - `GET /v1/pool`.
  - Under gVisor, destroy thaws a paused sandbox first, because Docker can't kill a paused gVisor sandbox.
- **Workspace volumes** (`--workspace volume`, the default):
  - a Docker `local` volume per sandbox with `size=<disk_mb>m`;
  - a uid-1000 `w/` subdirectory, made through a never-started helper container, is what's mounted at `/workspace`;
  - sandboxd refuses to start on a Docker without XFS quotas;
  - `--workspace tmpfs` is an explicit opt-in (Docker Desktop).
- **Snapshots** (`sandboxd/src/snapshot.rs`):
  - `POST /v1/sandboxes/{id}/snapshot`, `from_snapshot` on create, `DELETE /v1/snapshots/{id}`;
  - capture is deterministic pax `tar` inside the sandbox, hashed (sha256 is the id) and zstd-compressed on the host;
  - restore is `tar -x` inside the new sandbox, and the hash is checked again;
  - store limit `--max-snapshot-store-mb`.
- **New dependencies:** `sha2` and `zstd`, each with its reason in `sandboxd/Cargo.toml`.
- **Python client:** `lease()`, background heartbeat in `sandbox()`, `pool_stats()`, `snapshot()`, `delete_snapshot()`, `from_snapshot=`.
- **Bench:**
  - `sandbox_start.py --pool --concurrency N`, with hit rate and creates per second;
  - `escape_report.py --source pool`;
  - results record the workspace mode.
- **Dev and CI:**
  - the Lima VM gets a 20 GiB XFS disk for Docker's volumes;
  - CI and the nightly mount an XFS loop file (`dev/xfs/setup-docker-volumes-xfs.sh`);
  - the pooled escape suite runs in both CI jobs and the nightly;
  - the leak checks include volumes.

## How it was tested
- `make lint` is clean.
- **`make test` in three setups**, all passing with no leaked containers, volumes or snapshot directories:
  - runc on Docker Desktop (tmpfs workspace);
  - runc in the Lima VM (volume workspace);
  - runsc in the Lima VM (volume workspace).
- **Test counts:** 204 Rust tests (139 unit, 65 Docker integration including the escape suite), 45 orchestrator Python tests and 7 bench tests. Tests skip by design where the setup doesn't apply: "refuses without gVisor" where gVisor is installed, "refuses without XFS quotas" where quotas exist, and the workspace memory test except on a real XFS disk (CI's is a loop file).
- **`make escape`:** 12/12 contained in each setup, with cold and pooled sandboxes.
- **ADR 0005's open memory check passed:** a 128 MiB sandbox wrote a 256 MiB workspace file and read it back under runc and gVisor without being OOM-killed.
- **Reviewer subagent** on each part (M3a, M3b, M3c): no blocking findings left; should-fix items fixed or recorded in `followups.md` (disk isn't part of capacity yet).
- **Wrap re-run (2026-12-10, after the E3 runs):** `make lint` and `make test` again under runc (Docker Desktop) and runsc (Lima VM): all passing, nothing leaked. Acceptance → evidence: `docs/progress/M3-pool-snapshots-leases/acceptance.md`.
- **CI on this PR:** all three jobs passed (runc, gVisor, nightly escape under gVisor). The XFS loop-file step mounted `/var/lib/docker/volumes` with `prjquota` on GitHub's runners; the escape suite was 12/12 cold and pool under both runtimes; no leaked containers or volumes.

## Acceptance criteria
- [x] Unrenewed sandbox destroyed within ttl plus one reaper interval; a renewed one outlives several TTLs
- [x] Lease of an unknown or reaped sandbox gives `not_found`; `ttl_s` over the max gives `limit_exceeded`
- [x] SIGKILL plus restart leaves nothing of that instance; another instance's sandbox survives
- [x] Capacity refusal with no container created; destroy frees room; another pool's idle entry is evicted first
- [x] Pool hit returns `source:"pool"` and passes the hardening read-back; a non-match is cold
- [x] Background refill to target within max and capacity; a broken entry falls through
- [x] Concurrent claims never share an entry; claims share nothing
- [x] Writes past `disk_mb` fail on the cold, pool and restore paths under runc and runsc; volume mode without XFS quotas refuses to start
- [x] A workspace file larger than `mem_mb` doesn't get the sandbox killed
- [x] Workspace files can be executed; `/tmp` stays `noexec`
- [x] Snapshot round trip of files, modes, symlinks and empty dirs; identical content gives the same id
- [x] A hostile archive (`..`, absolute paths, symlinks out) can't write outside the workspace
- [x] Escape suite 12/12 under both runtimes, pooled sandboxes included; every new test asserts no leaks
- [x] Python client covers the new endpoints; the heartbeat keeps a sandbox past its TTL
- [x] E3 start-latency results committed and cited (six files, `bench/results/sandbox-start-*-20261210-768040b.json`)
- [x] ADR 0005 accepted; ADRs 0011 and 0002 amended
- [x] `make lint` and `make test` pass in CI

## Review closely
1. **Capacity bookkeeping** in `sandboxd/src/lease.rs` and `pool.rs`. A slot is held by a reservation, a table entry or a destroy in progress. Check each hand-off between them: refill, pause failure, broken entry, eviction, drain.
2. **Volume lifecycle** in `sandboxd/src/backend/docker.rs`: `create_workspace`, `remove` and `reconcile_impl` (helpers, volumes, quota-check volumes).
3. **Snapshot integrity** in `sandboxd/src/snapshot.rs`: commit only after both sides succeed, the hash check on restore, and the store limit under concurrent captures. The tar flags and error mapping are in `capture_impl` and `restore_impl`.
4. **The XFS setup script** `dev/xfs/setup-docker-volumes-xfs.sh`: it formats only blank or XFS devices, and leaves off `nodev` deliberately (ADR 0005 amendment).

🤖 Generated with [Claude Code](https://claude.com/claude-code)
