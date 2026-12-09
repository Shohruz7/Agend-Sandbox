# PR: M2 isolation (gVisor default + escape suite)

## Summary
sandboxd now runs every sandbox under gVisor (`runsc`) by default and refuses to start if Docker lacks it; runc needs an explicit `--runtime runc` and is logged as not isolated. A 12-attack escape suite (SPEC §6.2) runs through the real API and is contained 12/12 under both runtimes, on the Mac (Lima VM) and on GitHub's x86 runners. A nightly workflow re-runs it under gVisor.

## Changes
- **ADRs:** 0010 (no network in sandboxes, ever) accepted. Dated M2 amendments to 0001 (gVisor default, pinned `release-20261130.0`, where gVisor runs) and 0002 (how gVisor differs: process limit, OOM, emergency kill, loopback).
- **Runtime:** `runsc` default; startup check against `docker info`; `/health` reports `runtime_available`.
- **Limits under gVisor:** process limit via `ulimit nproc`; Docker's pids limit becomes `128 + 4 × pids` for gVisor's own threads. `/dev/shm` pinned at 64 MiB.
- **Kill and death handling** (`backend/docker.rs`):
  - `classify_kill` escalates to `docker kill -s USR1` only when a kill exec can't start; the keeper then kills every exec group with shell builtins.
  - A sandbox that dies during an exec is detected and removed. Under gVisor a SIGKILL death counts as OOM (Docker loses about 1 in 8 gVisor OOM signals); a destroy during an exec is never reported as OOM.
- **Network:** `network_mode=none` only (loopback stays under both runtimes).
- **Escape suite** (`sandboxd/tests/escape/`): 12 attacks, each with a positive control and recorded evidence; fork bomb and memory hog also check a neighbour sandbox stays responsive.
- **`bench/escape_report.py`:** `make escape` prints `N/N contained`; `make escape-report` writes `bench/results/escape-<runtime>-<date>-<sha>.json`.
- **Dev and CI:** `dev/lima/gvisor.yaml` + `make vm-up`; pinned, checksummed `runsc` installer; `test-gvisor` CI job; `nightly.yml`; actions moved off Node 20.

## How it was tested
- `make lint` clean.
- `make test` under runc (Docker Desktop) and under runsc (Lima VM, arm64): 107 Rust tests (70 unit, 24 Docker integration, 12 escape attacks + 1 mount-rule unit test) and 34 Python tests. All pass; under runsc the "refuses to start without gVisor" test skips by design. 0 leaked containers on either host.
- CI on this PR: `lint-and-test` (runc) and `test-gvisor` (runsc, x86) green; escape 12/12 in both.
- Nightly (run 48335424530): 12/12 under gVisor on x86, host canary on the same host (`canary_same_host: true`).
- Results files: `bench/results/escape-runc-20261209-bcf1ae2.json`, `escape-runsc-20261209-bcf1ae2.json`, cited in `docs/benchmarks.md` E5.

## Acceptance criteria
- [x] Defaults to `runsc`; unknown runtime exits naming it and the available ones
- [x] In-sandbox proof of gVisor (`uname -r` ends in `-gvisor`, and not under runc)
- [x] Hardening flags read back from Docker under both runtimes
- [x] All M1 tests and the Python round trip pass under runsc; differences documented
- [x] Escape suite 12/12 under runc and runsc, each attack proving it ran and was blocked
- [x] `make vm-up` builds the VM from the checked-in config
- [x] gVisor CI job green; `nightly.yml` green
- [x] Escape results committed; E5 cites them
- [x] ADR 0010 accepted; ADR 0001 amended
- [x] No managed containers left after any test

Mapping to tests: `docs/progress/M2-isolation/acceptance.md`.

## Review closely
1. **Kill escalation and death handling** in `sandboxd/src/backend/docker.rs` (`classify_kill`, `kill_group`, `died`, `answers`, the `KEEPER` script): what counts as "couldn't start", and why a gVisor SIGKILL death is reported as OOM.
2. **Limits per runtime** in `sandboxd/src/limits.rs::host_config`: `nproc` plus the pids budget under gVisor, and `shm_size`.
3. **Escape suite assertions** in `sandboxd/tests/escape/main.rs`, especially `mount_allowed`, `other_sandbox_procs` and `host_paths`: each one is written so it can't pass without the attack having run.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
