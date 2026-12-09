# M2: Isolation

**Status:**
- **M2a** (gVisor default): done. CI is green on draft PR #2, with gVisor running on GitHub's x86 runners.
- **M2b** (escape suite): next.

Branch `task/M2-isolation` · task file `docs/tasks/M2.md`

sandboxd now runs sandboxes under gVisor (`runsc`) by default and refuses to start without it. Every M1 test passes under both gVisor and runc. Where gVisor behaves differently (process limit, out of memory, loopback), the code or the ADRs now say so.

| File | What's in it |
|---|---|
| [decisions.md](decisions.md) | Spike findings (gVisor vs. runc) and the decisions they forced |
| [acceptance.md](acceptance.md) | M2 acceptance criteria → evidence |
| [followups.md](followups.md) | Known limits and later work |

## How to run it
```bash
make vm-up                      # Lima VM with Docker + pinned gVisor (first run: a few minutes)
RUNTIME=runsc make test         # full suite under gVisor, from the Mac
make test                       # full suite under runc on Docker Desktop (RUNTIME=runc default)
make vm-down                    # stop the VM (make vm-delete removes it)
```
Running `cargo run -p sandboxd` on the Mac with no flags exits with "runtime \"runsc\" is not registered". Pass `--runtime runc` for Docker Desktop, or point `DOCKER_HOST` at the VM to run on gVisor.

## What changed (M2a)
- **Runtime:**
  - `runsc` is the default.
  - sandboxd checks at startup that Docker has the runtime, and refuses to start otherwise.
  - Tests choose the runtime with `RUNTIME=…`.
- **Limits under gVisor:** the process limit is enforced inside gVisor's kernel (`nproc`), and Docker's pids limit becomes a budget for gVisor's own threads.
- **Timeout kill fallback:** if a kill can't even start because the process limit is used up, `docker kill -s USR1` tells the sandbox's keeper to kill every exec, using shell builtins only. This works under both runtimes.
- **A sandbox that dies during an exec** is detected and removed. Out of memory is reported as `killed:"oom"`; anything else as `backend_error`.
- **Network:** loopback only, on both runtimes. M1 had an extra flag that removed loopback under gVisor.
- **Tests:**
  - security flags read back from Docker
  - a check from inside the sandbox that it really is gVisor
  - the network test can no longer pass without testing anything
- **Review fixes:** see [decisions.md](decisions.md#review-fixes-m2a). The emergency kill now fires only when a kill can't start, kills are time-bounded, `destroy` during an exec isn't counted as OOM, and `/health` reports a missing runtime.
- **CI:** a `test-gvisor` job runs the full suite under gVisor on x86, and the actions are bumped off Node 20.

## Numbers
- **Tests:**
  - 93 Rust (69 unit, 24 Docker integration) and 27 Python (24 unit, 3 round trip).
  - All pass under runc (Docker Desktop) and under runsc (Lima VM, arm64). Under runsc, the "refuses to start without gVisor" test skips, since gVisor is installed there.
  - 0 leaked containers on either.
- No performance numbers in M2. gVisor start and exec overhead are E3 rows measured on the bench host (M3/M10).
