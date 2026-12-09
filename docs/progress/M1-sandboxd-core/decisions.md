# M1 decisions

## Accepted ADRs
- **0001 Sandbox technology:** Docker with the runtime as a config value. runc for dev (logged as NOT ISOLATED), runsc (gVisor) as the default from M2, Firecracker as the stretch goal. A `Backend` trait keeps Docker out of the handlers.
- **0002 sandboxd API:** HTTP/JSON, unix socket by default (mode 0600), loopback TCP + bearer token as an opt-in, bollard for Docker. Adds the error codes `invalid_request`, `unauthorized` and `image_not_found`. No implicit image pulls. tmpfs workspace as an interim choice.
- **0011 Leases:** every container carries `asbx.managed=true`, `asbx.ttl_s`, `asbx.expires_at` and `asbx.runtime`. Caller labels are namespaced `asbx.user.*`. The reaper and startup reconciliation are M3.

## Made while building (within the ADRs)
| Decision | Why |
|---|---|
| Sandbox id = `asbx-<32 hex>` = container name; any other id never reaches Docker | The API can't be used to exec into or delete containers sandboxd didn't create |
| PID 1 = docker-init + `sleep infinity`; image entrypoint bypassed | Reaps zombies after group kills; works with any image |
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
