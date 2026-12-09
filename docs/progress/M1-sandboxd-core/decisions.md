# M1 decisions

## Accepted ADRs
- **0001 Sandbox technology:** Docker with the runtime as a config value. runc for dev (logged as NOT ISOLATED), runsc (gVisor) as the default from M2, Firecracker as the stretch goal. A `Backend` trait keeps Docker out of the handlers.
- **0002 sandboxd API:** HTTP/JSON, unix socket by default (mode 0600, in a 0700 directory), loopback TCP + bearer token as an opt-in, bollard for Docker. Adds the error codes `invalid_request`, `unauthorized` and `image_not_found`. No implicit image pulls. tmpfs workspace as an interim choice. A dated **amendment** (2026-12-09) brings the exec contract in line with the code.
- **0011 Leases:** every container carries `asbx.managed=true`, `asbx.ttl_s`, `asbx.expires_at` and `asbx.runtime`. Caller labels are namespaced `asbx.user.*`. The reaper and startup reconciliation are M3.

## Made while building (within the ADRs)
| Decision | Why |
|---|---|
| Sandbox id = `asbx-<32 hex>` = container name; any other id never reaches Docker | The API can't be used to exec into or delete containers sandboxd didn't create |
| PID 1 = docker-init + a keeper shell that ignores stray signals; image entrypoint bypassed | Reaps zombies after group kills; `pkill sleep` or `kill 1` from agent code doesn't stop the sandbox; works with any image |
| Container env is only `HOME=/tmp`, `LANG=C.UTF-8` (plus the image's own env) | Host env never enters; `PATH` is left to the image (SWE-bench images rely on it) |
| Backend work runs on detached tokio tasks | A client disconnect can't cancel an exec halfway and skip the timeout kill |
| `exit_code` is `null` when unknown (e.g. still exiting after a kill) | Better than inventing a number |
| Exec `cwd` is workspace-relative; a missing cwd → exit 126 | Same confinement rule as file paths |
| Idempotency: failures aren't cached; same key + different body → `invalid_request` | A retry after a failed create can succeed; misuse is loud |

## What the spikes showed (checked before writing Rust)
1. **tmpfs `uid=`/`gid=` options work** under Docker: a non-root user can write `/workspace` while `/` stays read-only.
2. **`setsid -w` is unsafe here.** The exec process is already a group leader, so `setsid` forks, and `-w` then reports a signal death as "did not exit normally" with the wrong code (an OOM wouldn't be 137). The fix: the wrapper backgrounds `setsid` and `wait`s, which gives a correct `128+signal`.
3. **dash's `kill` rejects `--`**, so the group kill is `kill -9 -PGID`.
4. **dash gives background jobs `/dev/null` as stdin**, so the wrapper passes stdin through fd 3.
5. **The cgroup v2 `memory.events` `oom_kill` counter** is readable inside the container and increments on OOM. Docker's `State.OOMKilled` is sticky, so it's only a fallback.
6. **Docker Desktop's kernel adds tunnel devices** (`sit0`, `gre0`, …) to every network namespace. The network test asserts "no routes, nothing up except lo", not "only lo exists".

## Review fixes
The `reviewer` subagent reviewed the branch. Every finding below is fixed, with a test.

| Finding | Fix | Test |
|---|---|---|
| **Blocking:** a client timeout during an idempotent create could cancel the cache init, so the retry made a second sandbox and the first leaked | The whole idempotent create runs on a detached task | `api::tests::idempotent_retry_after_client_timeout_reuses_the_sandbox` |
| **Blocking:** p50/p99 missing from PROGRESS.md | Docs written (this folder) | n/a |
| Stream error left the command running | Kill the group before returning the error | (code path) |
| Timeout kill could fail silently: fork bomb out of pids, full `/tmp`, pidfile race | Pidfile on a private `/run/asbx` tmpfs; builtins-only kill loop; temporary pids headroom; a failure → `backend_error` | `limits.rs::fork_bomb_is_contained_and_sandbox_destroyable` (now asserts the kill and the recovery), `limits.rs::timeout_kill_works_with_tmp_full` |
| OOM attributed from a stale per-sandbox counter | Counter compared before and after, per exec, inside the wrapper | `limits.rs::oom_attribution_is_per_exec` |
| Exit code race on `inspect_exec` | Poll while it still says "running" (10 × 20 ms) | (code path) |
| Agent code could stop the container; the stopped container leaked | Signal-ignoring keeper; a stopped sandbox is removed on exec | `lifecycle.rs::sandbox_survives_stray_signals_and_is_removed_if_killed` |
| Socket dir in `/tmp` not checked | Created 0700; group/world-writable dirs refused | manual check (refusal message verified) |
| ADR 0002 said "fixed PATH" | ADR amended: the image's ENV, never the host's | n/a |
| Python client leaked on a create timeout | Auto Idempotency-Key + one retry with the same key | `test_client.py::test_create_retries_once_with_the_same_key_after_transport_error` |
| Nits | FIFO writes refused; stdin delivery checked; ids percent-encoded; explicit exec timeout; round-trip cleanup in `finally`; harness respects `ASBX_REQUIRE_DOCKER`; unused dev-dep removed | `files.rs::missing_files_and_directories`, `test_client.py` |

Not changed: wrapper exit codes 125/126 can still collide with the command's own codes (documented in the ADR amendment; revisit if the orchestrator needs to tell them apart).
