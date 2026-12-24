# 0002. sandboxd API: transport, Docker client and contracts

Status: accepted
Date: 2026-12-08

## Context
The Python orchestrator drives sandboxes through `sandboxd` (SPEC §5, §6.1). The interface must be:
- **Safe to retry:** the orchestrator retries after timeouts and crashes (SPEC §11), so a retried create must not leak a second sandbox.
- **Local-only:** the daemon controls containers on the host and must never be reachable from the network or from inside a sandbox (SPEC §10).
- **Easy to call from Python** with sync and async clients, and easy to poke at with `curl` while debugging.
- **Stable:** error codes are part of the contract, because the orchestrator branches on them (e.g. `not_found` → restart the step in a new sandbox).

Three sub-decisions: the wire protocol, the transport, and how the daemon talks to Docker.

## Options

### Wire protocol
1. **HTTP/JSON (axum)**: pros: curl-debuggable, trivial in Python (httpx), streaming possible later via chunked responses. Cons: no generated schema, so types are duplicated in Rust and Python. Switch cost: moderate (the client is small).
2. **gRPC (tonic)**: pros: generated typed clients, bidirectional streaming for exec. Cons: protobuf toolchain in two languages, harder to debug by hand, overkill for ~8 endpoints.

### Transport
1. **Unix socket (default)**: access controlled by filesystem permissions (socket mode 0600); unreachable from the network; no token to manage.
2. **Loopback TCP + bearer token**: needed when the client can't share a filesystem (e.g. an orchestrator in another container). The daemon refuses to bind anything except a loopback address.

### Docker client
1. **bollard (Docker Engine API in Rust)**: typed, async, no process spawn per call, structured errors (HTTP status from the engine). Cons: lags the newest API fields a little.
2. **Shelling out to the `docker` CLI**: simplest to write, but a process spawn per call (adds tens of ms to every exec), stringly-typed errors parsed from stderr, and an argument-injection surface.

## Decision
- **HTTP/JSON under `/v1`**, served by axum.
- **Unix socket by default** (`/tmp/asbx/sandboxd.sock`, mode 0600). **Loopback TCP is opt-in** and requires `ASBX_TOKEN` (bearer auth); non-loopback binds are refused at startup.
- **bollard** for Docker. Exec latency is on the hot path of every agent tool call, and typed errors map cleanly onto our error codes.

### Endpoints in M1
| Method | Path | Request → Response |
|---|---|---|
| POST | `/v1/sandboxes` | `{image, limits{cpus, mem_mb, pids, disk_mb}, network:"none", ttl_s, labels}` → `201 {id, source:"cold", start_ms, runtime}` |
| POST | `/v1/sandboxes/{id}/exec` | `{cmd[], cwd?, env?, timeout_s, stdin?, max_output_bytes}` → `{exit_code, stdout, stderr, truncated, duration_ms, killed: null\|"timeout"\|"oom"}` |
| GET | `/v1/sandboxes/{id}/files?path=` | → raw bytes (`application/octet-stream`) |
| PUT | `/v1/sandboxes/{id}/files?path=` | raw bytes → `204` |
| DELETE | `/v1/sandboxes/{id}` | → `204`, also when it is already gone (idempotent) |
| GET | `/health` | → `{status, version, runtime, isolated, docker}` |

Snapshot, lease, pool and metrics endpoints arrive in M3 and M9. `network` only accepts `"none"` (ADR 0010).

### Error contract
Every error is `{"code": "...", "message": "..."}`. Codes are stable; messages are not.

| Code | HTTP | When |
|---|---|---|
| `invalid_request` | 400 | malformed JSON, bad field values, Idempotency-Key reused with a different body |
| `invalid_path` | 400 | path or cwd outside the workspace: `..`, absolute, NUL, symlink escape |
| `unauthorized` | 401 | missing or wrong bearer token (TCP mode only) |
| `not_found` | 404 | unknown or destroyed sandbox, or a missing file on GET |
| `image_not_found` | 404 | the requested image isn't present locally (sandboxd never pulls implicitly; pulling would distort start latency and hide multi-GB downloads) |
| `limit_exceeded` | 413 / 422 | requested limits above the configured maximums; a file larger than `max_file_bytes` |
| `capacity` | 503 | host capacity reached (enforced from M3) |
| `backend_error` | 502 | Docker unreachable or an unexpected engine error |

This extends the SPEC §6.1 list with `invalid_request`, `unauthorized` and `image_not_found`.

### Idempotency
`POST /v1/sandboxes` accepts an `Idempotency-Key` header.
- The same key with the same body returns the original response (the same sandbox id), including for concurrent requests: the second waits for the first.
- The same key with a different body → `invalid_request`.
- Keys are kept in memory with a TTL (default 10 min) and are lost if sandboxd restarts. That's acceptable, because startup reconciliation (ADR 0011, M3) destroys any sandbox the new process doesn't know about.

### Exec contract
- **The environment is built from scratch:** fixed `PATH`, `HOME=/tmp`, `LANG=C.UTF-8`, plus the request's `env`. The host environment is **never** passed through; this is how keys stay out of sandboxes.
- **`cwd`** is relative to `/workspace` and confined like file paths.
- **Timeout:** the command runs as the leader of its own process group (`setsid`). On timeout sandboxd kills the **whole group** with SIGKILL and returns `killed:"timeout"`.
- **OOM:** a SIGKILL exit (137) that coincides with an increase in the cgroup's `oom_kill` counter, or a container killed for OOM, returns `killed:"oom"`.
- **Output:** stdout and stderr are each capped at `max_output_bytes`. When over the cap, the agent gets the head and the tail joined by a `…[truncated N bytes]…` marker, and `truncated: true`. The daemon never buffers more than the cap.
- **Image requirements:** the image must provide `sh`, `setsid`, `kill`, `sleep`, `cat`, `realpath` and `mkdir`. Debian/Ubuntu-based images, including the SWE-bench images, do.

### File contract and path confinement
- **Lexical check in sandboxd:** reject empty paths, NUL, absolute paths and any `..` component.
- **Symlink check inside the sandbox:** resolve with `realpath -m` and reject anything that doesn't land under `/workspace/`.
- **I/O runs inside the sandbox as the sandbox user.** Even a time-of-check/time-of-use race (a process swapping a symlink between the check and the read) can only reach files that sandbox could already read itself. It can never reach the host. Recorded, accepted.
- **Size cap:** files are capped at `max_file_bytes` (default 10 MiB) in both directions.

### Workspace storage (interim, until ADR 0005)
The writable areas are tmpfs mounts:
- `/workspace` (`size=disk_mb`, owned by the sandbox uid, `nosuid`)
- `/tmp` (`size=tmp_mb`, `nosuid,nodev`)

This works with any image, needs no chown step, keeps create at a single container, and gives a hard disk cap. The trade-off: tmpfs pages are charged to the container's memory cgroup, so a full workspace counts toward `mem_mb`. ADR 0005 (M3, snapshots and disk limits) revisits this.

### Amendment 2026-12-09 (M1 review; behaviour clarified, no decision reversed)
Clarifies the exec contract above to match the implementation:
- **Environment:** the image's own `ENV` (including its `PATH`, which SWE-bench conda images rely on), plus `HOME=/tmp`, `LANG=C.UTF-8` and the request's `env`. The **host** environment is never passed through. There is no fixed `PATH`.
- **`cwd`:** lexically confined like file paths. Symlinks inside the workspace are followed. That's harmless, because the command runs as the sandbox user inside its own container, the same as `cd` inside the command. A missing `cwd` makes the wrapper exit `126`.
- **Exec bookkeeping** (pidfiles, OOM markers) lives on a private 1 MiB tmpfs at `/run/asbx`, so a full `/tmp` can't break the timeout kill.
- **OOM attribution is per exec.** The wrapper compares the cgroup `oom_kill` counter before and after the command.
- **If the timeout kill fails** even after briefly raising the pids limit, exec returns `backend_error` ("destroy this sandbox") instead of `killed:"timeout"`.
- **The sandbox keeper** ignores stray signals. A sandbox found stopped on exec is removed and reported as `not_found`.
- **Clients send an Idempotency-Key with every create** (auto-generated if the caller has none). The server runs the whole idempotent create on a detached task, so a client timeout can't cause a duplicate.
- **Image requirements** add `stat` and `dirname`, used by the file API.

### Amendment 2026-12-09 (M2: gVisor as the default runtime)
Runtime-specific behaviour found by the M2 spike (`docs/progress/M2-isolation/decisions.md`). The API is unchanged; this records what its results mean under each runtime.
- **Process limit (`limits.pids`).**
  - runc: the container's pids cgroup.
  - runsc: `RLIMIT_NPROC`, enforced by gVisor's own kernel, so a fork bomb gets "Cannot fork" and the sandbox survives. The host pids limit is a budget for gVisor's own threads (`128 + 4 × pids`); Docker's pids limit isn't applied inside gVisor, and hitting it crashes the sandbox.
- **Timeout kill fallback (both runtimes).**
  - **When:** only when the kill exec can't start because no new process can be created ("try again", or an exec that never ran), or the group outlives the kill loop. Docker API errors and timeouts are not escalated.
  - **What:** sandboxd sends `USR1` to the sandbox's keeper, which kills **every** running exec's process group with shell builtins only, so other execs running in that sandbox at that moment are killed too.
  - **Bounds:** each kill attempt is bounded at 5 s, and the fallback with its confirmation at 5 s.
  - This replaces M1's temporary pids-limit raise, which gVisor ignores.
- **A sandbox that dies during an exec is removed,** and later calls get `not_found`. A command that ended by a signal (exit ≥ 128), or without an exit code, prompts a liveness check: a trivial exec. Only if the sandbox doesn't answer does sandboxd wait (up to 2 s) for Docker to show it stopped. The exec returns:
  - `killed:"oom"` with `exit_code: null` when it died out of memory;
  - otherwise `backend_error` ("sandbox … died during exec").
- **Out of memory.**
  - runc kills the process, and attribution is per exec, as in M1.
  - **gVisor OOM-kills the whole sandbox.** Docker loses the OOM notification for about 1 in 8 of these (about 1 in 3 when several happen at once). So under runsc, **any SIGKILL death of the sandbox during an exec is reported as `killed:"oom"`** (decided 2026-12-09). The only other causes are code inside the sandbox killing its own keeper, or an operator's `docker kill`, and the sandbox is gone in every case. sandboxd's own `destroy` (and the M3 reaper, which goes through it) is excluded: an exec interrupted by it gets `backend_error` "destroyed while this command was running".
- **Network.** `network_mode=none` only; no `NetworkDisabled`. Under gVisor that flag also removes loopback. Both runtimes now give loopback and nothing else (ADR 0010).
- **Inside the sandbox.**
  - Under gVisor `uname -r` ends in `-gvisor`.
  - gVisor's cgroup files use the v1 layout (`/sys/fs/cgroup/memory/memory.limit_in_bytes`) and it has no `/sys/class/net`.
  - Tests branch on these; clients shouldn't rely on either.

### Amendment 2026-12-09 (M3a: leases, capacity, the live table)
Implements ADR 0011 and its M3 amendment. New and changed behaviour:
- **`POST /v1/sandboxes/{id}/lease`**: body `{ttl_s?}` (optional; an empty body uses the default TTL) → `200 {id, ttl_s, expires_at}`, with `expires_at` in unix seconds. `ttl_s` is checked like on create: `0` is `invalid_request`, above `max_ttl_s` is `limit_exceeded`. An unknown, destroyed or **already expired** lease is `not_found`: an expired lease can't be revived. Only this call renews a lease.
- **The live table gates every call.** `exec`, the file API and `lease` return `not_found` for any id that isn't a live sandbox of this daemon with a valid lease, without asking Docker. `DELETE` of an id **not in this daemon's table** is a `204` no-op (an expired but not yet reaped sandbox is still in the table, and `DELETE` really destroys it). So one daemon can never touch another instance's sandboxes.
- **One destroyer at a time.** `DELETE`, the reaper and the shutdown drain hand each sandbox to exactly one destroyer; a second `DELETE` while one is running returns `204` at once. Docker's `409` "removal in progress" is not treated as gone. A failed or timed-out destroy (30 s) goes back to the reaper, which retries until Docker confirms the container is gone.
- **A container Docker reports gone, or a sandbox that died during an exec** (OOM-death under gVisor, `backend_error` death), is hidden at once (`not_found`, and its lease can't be renewed); its capacity is freed when the reaper confirms the removal.
- **`capacity` (503) is enforced:** `create` reserves one slot and `mem_mb` against `capacity_sandboxes` / `capacity_mem_mb` before the container exists. Startup refuses a `capacity_mem_mb` below `max_mem_mb`, so an allowed request always fits an empty host; `capacity` therefore always means "retry later". A sandbox keeps its share until Docker has actually removed it; a failed destroy keeps it until the reaper's retry succeeds.
- **Reaper:** every `reaper_interval_ms` (default 2 s) it destroys expired sandboxes through the normal destroy path, so an exec running at that moment gets `backend_error` "destroyed while this command was running".
- **One daemon per instance per host:** sandboxd takes an exclusive lock on `<lock_dir>/instance-<name>.lock` (`--lock-dir`, default `/tmp/asbx`) before reconciling, and refuses to start if it's held. It also refuses to replace a unix socket another process is listening on.
- **Startup reconciliation** runs before serving (or before the first create if Docker was down) and only removes containers with `asbx.managed=true`, this daemon's `asbx.instance` label **and** a sandbox-id name. It tries every leftover; if any can't be removed, creates fail with `backend_error` naming them and `/health` reports `degraded` until a retry succeeds.
- **Graceful shutdown** (SIGTERM, ctrl-c): once the server has stopped (which first waits for in-flight requests, an exec up to its own timeout), new creates are refused and every sandbox in the table is destroyed, bounded at 10 s.
- **`/health`** adds `instance`, `reconciled`, `sandboxes {live, pooled, used, mem_mb_reserved, capacity_sandboxes, capacity_mem_mb}` and `reaped {lease, orphan}`. `reconciled` is false while the runtime check fails too. Only the first probe runs reconciliation inline; after a failure the reaper retries it every tick, so a stuck leftover never slows probes.
- **New config:** `--instance` / `ASBX_INSTANCE` (default `default`, `[a-z0-9-]{1,63}`), `--capacity-sandboxes` (32), `--capacity-mem-mb` (32768), `--reaper-interval-ms` (2000), `--lock-dir` (`/tmp/asbx`).

### Amendment 2026-12-09 (M3b: warm pools)
Implements the pool parts of ADR 0011's M3 amendment.
- **Config:** `--pool image=<img>,target=N,max=M[,cpus=..,mem_mb=..,pids=..,disk_mb=..]`, repeatable (`ASBX_POOLS`, pools separated by `;`). Limits are resolved and checked like a create request's. A pool's key is the image plus its resolved limits; two pools can't share a key, and all pools at `max` must fit capacity.
- **`POST /v1/sandboxes`** with exactly a pool's image and resolved limits claims that pool's oldest idle entry: unpaused, given the request's lease, caller labels kept in the table only. The response is `source: "pool"` with `start_ms` measured from the claim to the unpause. An entry that won't unpause is destroyed and the next one tried; with none left it's a miss and a cold create (`source: "cold"`). Same request contract, same errors.
- **Idle entries** are paused containers labelled `asbx.pool=<key>` (no caller or lease labels). They count toward capacity, have no lease and aren't reachable through the API. A claimed sandbox never returns to the pool.
- **Refill** runs in the background: each pool is topped up to its goal (`target`; each miss raises it by one up to `max`; after 30 s without a miss it falls back and extra idle entries are destroyed). Refill stays within `max` and capacity and never evicts; failures back off from 1 s to 30 s.
- **Capacity:** a cold create that would get `capacity` first evicts idle entries of other pools, oldest first, and only as many as make room; if evicting all of them wouldn't, nothing is evicted. A refill still in flight holds its reservation and isn't evictable.
- **`DELETE`** of an idle entry's id is a `204` no-op: idle entries aren't reachable through the API.
- **A broken entry** (won't unpause within 10 s) is destroyed before the next entry or the cold create is tried, so its slot is free even on a full host. An entry that won't pause stays in the table, holding capacity, until it's removed.
- **`GET /v1/pool`** → `{pools: [{key, image, limits, target, max, goal, ready, creating, hits, misses, broken, refill_errors, last_refill_ms, below_goal_ms}], sandboxes, reaped}`.
- **Graceful shutdown** also destroys idle entries and refills still being created; reconciliation removes a crashed daemon's entries (same instance label).
- **Matching is exact:** `python:3.12-slim` and `docker.io/library/python:3.12-slim` are different images to the pool, and idle entries have no maximum age, so after a `docker pull` of the same tag they keep serving the old image until claimed or the daemon restarts.
- **Destroy under gVisor thaws first:** Docker can't kill a paused gVisor sandbox (`rm -f` waits 10 s, then fails with "PID is zombie"), so sandboxd unpauses before removing under runsc (about 0.1 s).

### Amendment 2026-12-09 (M3c: workspace volumes and snapshots, ADR 0005)
- **`POST /v1/sandboxes/{id}/snapshot`** → `201 {snapshot_id, size_bytes, tar_bytes}`. `snapshot_id` is the lowercase hex sha256 of the workspace tar, so the same files give the same id; `size_bytes` is the stored (zstd) size. `not_found` for a sandbox this daemon doesn't own; `capacity` when the store is full; `backend_error` if `tar` fails in the sandbox (nothing is kept).
- **`POST /v1/sandboxes`** accepts `from_snapshot: <snapshot_id>`. An unknown id gives `not_found` and makes no sandbox; a malformed one `invalid_request`. The new sandbox (pool or cold) has the snapshot extracted into its workspace before the response; `limit_exceeded` if it doesn't fit `disk_mb`, `backend_error` for a corrupt or unextractable snapshot. A sandbox whose restore failed is destroyed, never returned. Idempotency covers the whole create, restore included.
- **`DELETE /v1/snapshots/{snapshot_id}`** → `204`, idempotent; `invalid_request` for a malformed id.
- **`/health`** adds `workspace: "volume" | "tmpfs"`.
- **Workspace storage** follows ADR 0005; the interim tmpfs workspace above is now `--workspace tmpfs`, an explicit opt-in.

## Consequences
- Easier: `curl --unix-socket` debugging; a ~300-line Python client; retries are safe; errors are branchable.
- Harder: request and response types are written twice (Rust serde, Python dataclasses). The Python round-trip test guards against drift.
- Harder: exec is request/response, with no streaming output to the agent while a command runs. That's fine for tool calls; revisit if agents need live logs.
- Revisit if: a remote orchestrator is needed (then mTLS instead of a bearer token); exec streaming becomes necessary; the tmpfs workspace's memory accounting hurts real SWE-bench repos.

## Interview angle
- **Q: Why a unix socket instead of TCP?**
  A: Access control comes from filesystem permissions for free, and the daemon simply isn't on the network. A sandbox with `network=none` and no socket mount has no path to it at all. TCP is opt-in for split deployments, loopback-only and token-protected.
- **Q: How do you make create safe to retry?**
  A: An `Idempotency-Key` header. The daemon remembers key → result, so a retry after a client-side timeout returns the same sandbox instead of creating a second one. Concurrent duplicates wait on the first. Keys are lost on restart, but startup reconciliation destroys anything the daemon doesn't track, so the worst case is a re-create, never a leak.
- **Q: How do you stop a file read from escaping the workspace?**
  A: Two layers. A lexical check rejects `..`, absolute paths and NUL. Then the path is resolved with `realpath` inside the sandbox, which catches symlink escapes. The read itself happens inside the container as the unprivileged user, so even a symlink race can only reach what that sandbox could already read. The host filesystem is never on the path.

### Amendment 2026-12-23 (M10a: disk and threads in capacity)

- **A create also reserves `disk_mb` and host threads** against `--capacity-disk-mb` / `ASBX_CAPACITY_DISK_MB` (32768) and `--capacity-threads` / `ASBX_CAPACITY_THREADS` (65536). Like memory: `capacity` when full, `limit_exceeded` if it could never fit, idle pool entries are evicted only if that makes room, and all pools at `max` must fit.
- **Threads** are the sandbox's host pids limit: `pids` under runc, `128 + 4 × pids` under runsc. It is a ceiling, not measured use, so under gVisor the default admits at most 56 sandboxes of default size.
- **Disk** counts only with volume workspaces (a tmpfs workspace is inside `mem_mb`). The default is a fixed number, not the volumes filesystem's size: on a smaller filesystem the operator must lower it.
- **Startup refuses** a value too small for one sandbox of the largest allowed size.
- **`/health` and `GET /v1/pool`** add `disk_mb_reserved`, `threads_reserved`, `capacity_disk_mb`, `capacity_threads`.
