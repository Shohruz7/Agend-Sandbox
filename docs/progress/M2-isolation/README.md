# M2: Isolation

**Status:** done (wrapped 2026-12-09). PR #2 is ready for review; CI and the first nightly run are green.
- **M2a** (gVisor default): done.
- **M2b** (escape suite): done. 12/12 attacks contained under both runtimes; see E5 in `docs/benchmarks.md`.

Branch `task/M2-isolation` · task file `docs/tasks/M2.md`

sandboxd now runs sandboxes under gVisor (`runsc`) by default and refuses to start without it. Every M1 test passes under both gVisor and runc. Where gVisor behaves differently (process limit, out of memory, loopback), the code or the ADRs now say so.

| File | What's in it |
|---|---|
| [decisions.md](decisions.md) | Spike findings (gVisor vs. runc) and the decisions they forced |
| [acceptance.md](acceptance.md) | M2 acceptance criteria → evidence |
| [followups.md](followups.md) | Known limits and later work |
| [pr-description.md](pr-description.md) | PR #2 description |

## How to run it
```bash
make vm-up                      # Lima VM with Docker + pinned gVisor (first run: a few minutes)
RUNTIME=runsc make test         # full suite under gVisor, from the Mac
make test                       # full suite under runc on Docker Desktop (RUNTIME=runc default)
make escape                     # escape suite, prints N/N contained (add RUNTIME=runsc for gVisor)
make escape-report RUNTIME=runsc  # same, and writes bench/results/escape-runsc-<date>-<sha>.json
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

## What changed (M2b)
- **Escape suite** (`sandboxd/tests/escape/`): 12 attacks, each with a positive control and recorded evidence. The fork bomb and memory hog also check that a **neighbour sandbox** stays responsive.
- **`bench/escape_report.py`** prints `N/N contained` and writes the results file. It runs through `make escape` and `make escape-report`, and is unit-tested.
- **`nightly.yml`** runs the suite under gVisor daily and uploads the report as an artifact.
- **`/dev/shm`** is capped explicitly at 64 MiB.
- **Two real bugs the suite found,** both fixed:
  - **The emergency kill never fired under gVisor** for a persistent fork bomb: Docker puts the "can't start" error on stdout, which the classifier didn't read.
  - **The M2a liveness check could remove a dead sandbox before its OOM was read,** which made OOM reporting flaky (3 of 6 runs).

## Numbers
- **Tests:**
  - 107 Rust (70 unit, 24 Docker integration, 12 escape attacks + 1 mount-rule unit test) and 34 Python (24 orchestrator unit, 3 round trip, 7 escape-report unit).
  - All pass under runc (Docker Desktop) and under runsc (Lima VM, arm64). Under runsc, the "refuses to start without gVisor" test skips, since gVisor is installed there.
  - 0 leaked containers on either.
- No performance numbers in M2. gVisor start and exec overhead are E3 rows measured on the bench host (M3/M10).
