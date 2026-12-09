# M2 decisions

## Spike: gVisor vs. what M1 relies on (2026-12-09)
**Setup:**
- gVisor `release-20261130.0`, arm64, in the Lima VM (Docker 29.10.1).
- Containers started with M1's exact flags under `runsc`, compared against `runc` in the same VM.
- The scripts were throwaway; the findings are below.

| What M1 relies on | runc | runsc (gVisor) | Decision |
|---|---|---|---|
| Proof of runtime from inside | normal kernel | `uname -r` = `4.19.0-gvisor`; `dmesg` not readable by uid 1000 | The gVisor proof test checks `uname -r` |
| Caps, `NoNewPrivs`, uid, read-only root | as configured | same | No change |
| tmpfs `uid=`/`gid=`/`mode=`/`size=` | honoured | honoured (64 MiB cap stops at 64 MiB) | No change |
| cgroup files inside | v2 (`memory.max`, `pids.max`, `memory.events`) | v1-style (`memory/memory.limit_in_bytes`); no v2 files, no `memory.events` | Limits are checked from outside via `docker inspect`; in-sandbox checks branch per runtime |
| Network | lo only, no routes | no `/sys/class/net`; empty route table; connect → `ENETUNREACH` | Network test uses `/proc/net` (present in both) |
| `setsid` + `kill -9 -PGID`; `wait $!` → 137 | works | works | No change |
| Keeper vs. stray signals | survives | survives | No change |
| **Process limit** (`--pids-limit`) | enforced inside; a fork bomb gets "Cannot fork" | Counts **gVisor's own host threads**: an idle sandbox already uses ~33, and each process adds ~3. Not enforced inside (`pids.max` = `max`). Hitting it **crashes the sandbox** (exit 2), even at 1024 | **runsc: in-sandbox limit = `--ulimit nproc=<pids>`** (enforced by gVisor's own kernel; the bomb gets "Cannot fork" and the sandbox survives); host `pids_limit` = `128 + 4 × pids`, a budget for gVisor's own threads. **runc: unchanged**, and never `nproc` (on runc it counts all of uid 1000's processes across every sandbox on the host) |
| **New exec during a fork bomb** | starts (M1 raised the pids limit) | **fails** ("try again") under the `nproc` limit, so M1's kill exec can't start | **Kill fallback = `docker kill -s USR1`.** Init forwards it to the keeper, which kills every registered exec group using builtins only (nothing new forks). Works on both runtimes. It replaces M1's `update_container` pids raise |
| **Out of memory** | the process is killed (137), `memory.events` `oom_kill` +1, sandbox keeps running | **the whole sandbox dies** (exit 137); the exec fails with a gVisor RPC EOF, exit 128 | Exec returns `killed:"oom"`, and the dead sandbox is removed (afterwards `not_found`). Recovery is SPEC §11 (new sandbox from a snapshot) |
| **Docker's OOM signal under gVisor** | reliable | **lost about 1 in 8** (sequential, 1/8 runs) and **about 1 in 3** with two at once (4/12). The `OOMKilled` flag and the `oom` event fail together. gVisor's own shim (`io.containerd.runsc.v1`) was no better (1/8 and 6/12, and exit 128 instead of 137) | **Decided with you:** under runsc, a SIGKILL death during an exec counts as OOM. Under runc, the flag or the `oom` event is required |
| **Threads under the process limit** | — | gVisor's `RLIMIT_NPROC` counts **threads**: with `nproc=64`, a Python thread pool stopped at 60 new threads ("can't start new thread"), and the sandbox survived. The 60 threads added about 1 host thread, not 60 | The host pids budget (`128 + 4 × pids`) also holds for many-threaded programs; no change |
| **Loopback** | `network_mode=none` gives `lo` | with M1's extra `NetworkDisabled`, gVisor has **no loopback** (binding 127.0.0.1 fails) | Dropped `NetworkDisabled`; `network_mode=none` alone gives loopback only on both runtimes (ADR 0010). The test now checks loopback works |
| Sandbox crash for another reason | — | — | Exec returns `backend_error` ("sandbox died during exec"), and the sandbox is removed |

**Found along the way (not gVisor-specific):** Docker mounts tmpfs `noexec` by default, so M1's `/workspace` and `/tmp` are already `noexec` under both runtimes (`./script.sh` fails; `sh script.sh` and `python x.py` work). Left as is for M2: it's extra hardening, and the workspace design is ADR 0005 (M3). Recorded in [followups.md](followups.md).

## Made while building
| Decision | Why |
|---|---|
| Pinned gVisor (`20261130.0`), with both arches' SHA-512 values checked into `dev/gvisor/install-runsc.sh`; one script for the VM and CI | The checksums live in the repo, not fetched from the same bucket; one place to upgrade |
| The Lima VM builds on Lima's Ubuntu LTS image and does its own Docker setup, not the stock Docker template | The stock template mounts your home folder; ours mounts nothing |
| `RUNTIME=runsc` on macOS points `DOCKER_HOST` at the VM; on Linux it uses local Docker | Same commands on the Mac and in CI |
| The Lima VM installs Docker with `get.docker.com` (unpinned) | Dev-only VM; gVisor, the part under test, is pinned. CI uses the runner's Docker |

## Review fixes (M2a)
| Finding | Fix |
|---|---|
| USR1 fallback fired on any kill failure, killing every exec on a Docker hiccup | Escalates only when the kill exec can't start (spike: runsc says "try again" or returns 128 with no output) or the group outlives the loop |
| A timeout kill could hold a request open for minutes | Each kill attempt bounded at 5 s; the fallback plus confirmation at 5 s |
| `destroy` during an exec counted as OOM under gVisor | sandboxd remembers ids it is destroying (30 s); an exec interrupted by it gets `backend_error` "destroyed while this command was running" |
| A sandbox death showed up late as a plain exit 137 (both runtimes, found by the new tests) | After a signal exit, a trivial exec checks the sandbox still answers; only if not, wait up to 2 s for Docker to show the death |
| runc OOM read the sticky `OOMKilled` flag | runc uses only an `oom` event since this exec started |
| `/health` said ok when Docker lacked the runtime | `/health` checks the runtime: `runtime_available`, and `degraded` if missing (Python client updated) |
| `RUNTIME=runsc make test` passed with the VM down (all tests skipped) | The Makefile sets `ASBX_REQUIRE_DOCKER=1` for runsc |
| Bench daemon refused to start on Docker Desktop | `bench/sandbox_start.py --runtime` (default from `RUNTIME`), passed to sandboxd |
| New paths untested | Tests: SIGKILL and exit 128 in a live sandbox are not OOM; keeper restarts its `sleep`; USR1 with no execs and during an exec; non-SIGKILL death is `backend_error`; destroy during an exec; exact process limits read back per runtime |
| Keeper's `sleep` died from `kill -USR1 -1` | `sleep` now ignores USR1. Known limit, in the code comment: restarting `sleep` at the process limit can end the keeper |
| Install script: partial installs looked complete; restarted Docker every run | Checks every installed part and installs `runsc` last; registers and restarts Docker only when needed; HTTPS-only curl |

## M2b
**Spike before the suite (both runtimes):**
- `su` is setuid-root in the image. Run as uid 1000 it starts, but stays at uid 1000 (`NoNewPrivs 1`).
- Writable directories: `/workspace`, `/tmp`, `/run/asbx`, `/dev/shm` (+ `/dev/mqueue` on runc).
- `/proc/sys` writes fail: EROFS on runc. On gVisor, existing sysctls give EACCES, and some (`core_pattern`, `panic`, `drop_caches`) don't exist at all.
- No sockets in the sandbox.
- Docker's stats hold a 4-process hog to `--cpus`.

| Decision | Why |
|---|---|
| `/dev/shm` stays writable, capped explicitly at 64 MiB (`shm_size`) | Python `multiprocessing` needs it; the cap was Docker's default, so now it's pinned and read back |
| Contained = test passed **and** evidence recorded | A test that passes without exercising the attack can't count |
| Evidence via `$ASBX_ESCAPE_EVIDENCE` (JSON lines from the tests), joined by `bench/escape_report.py` | Tests stay plain `cargo test`; only the script writes results files |
| CPU measured from Docker's stats (cumulative CPU time over 5 s) | Same source on both runtimes, outside the sandbox's control |
| The host canary records `canary_same_host` | It only proves something when Docker runs on the test's host (CI and nightly), not via the Lima VM |
| Nightly uploads its report as an artifact; committed results come from deliberate local runs | CI never writes to the repo |
| `make escape` runs through the report script with `--no-write` | One code path for the summary and the file |

**Bugs the suite found:**

| Bug | Fix |
|---|---|
| Under gVisor, a persistent fork bomb's timeout kill failed: Docker put "OCI runtime exec failed … try again" on the exec's stdout, and the kill classifier only treated exit 128 as "can't start" when stdout was empty | `classify_kill()` (pure, unit-tested) also recognises the runtime's error on stdout |
| Flaky gVisor OOM tests (3 of 6 runs): M2a's liveness probe went through the exec setup path, which removes a stopped sandbox, so the OOM exit code was gone before it was read | The probe talks to Docker directly and never removes anything (8/8 runs green afterwards) |

## Review fixes (M2b)
| Finding | Fix |
|---|---|
| `other_sandbox_procs` could pass if the marker had already exited | The marker lives 120 s; B must see it before and after A's scan |
| `host_paths` could pass on a partial scan | The scan must finish: an end marker is required, and the exec must be neither killed nor truncated |
| The mount allowlist accepted anything under `/proc`, `/dev` or `/sys` | Rules check both the mount point and the filesystem type; a unit test rejects host binds anywhere |
| `memory_hog` relied on the SIGKILL-counts-as-OOM rule under gVisor | The hog grows in 8 MiB steps and must stop at or below the limit |
| CPU window used client wall time | Docker's own formula, with host CPU time as the window |
| `/proc/sys` row overstated gVisor | Sysctls that exist on both runtimes must be refused; absent ones are recorded as absent |
| Evidence lines could interleave | One `write(2)` per record; the report treats torn or foreign lines as missing evidence |
| Nightly artifact could include the committed results | Report goes to `$RUNNER_TEMP`; only that file is uploaded; missing file fails the job |
| Nightly can't be dispatched before merge | It also runs on PRs that change it or the report script |
| No suite timeout | 20 min; on timeout the report records what finished |
| `bench/` not linted | `make lint` runs ruff and `mypy --strict` on it |

**Accepted as is:**
- **Both CI jobs run the escape suite twice,** once in `make test` and once in `make escape` for the summary line. That costs about 15 s per job.
- **`find` can't enter mode-0700 directories,** so a socket hidden there wouldn't show up. The agent can't enter them either; the test asserts `/root` isn't listable.

