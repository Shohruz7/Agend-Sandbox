# M10 acceptance

Checked 2026-12-23 on the branch, before CI. gVisor runs used the Lima VM (aarch64).

| Criterion | State | Evidence |
|---|---|---|
| ADR 0014 accepted before the code | done | [ADR 0014](../../adr/0014-bench-host.md) |
| `cdk synth` and `cdk-nag` in CI, suppressions with reasons | built; CI not yet run | `infra` job in `ci.yml`; `npm run synth` passes locally |
| Template test: no NAT, no inbound, no key, tags, lifecycle, budget | done | `infra/test/bench-stack.test.ts`, 9 pass |
| `cloud.py` prints its plan and does nothing without `--confirm` | done | `test_without_confirm_nothing_is_called`; `make bench-cloud` |
| Destroys on failure or interrupt; host ends itself | done against a fake AWS; never run on AWS | `bench/tests/test_cloud.py`; template test for the shutdown timer |
| Every new benchmark has a smoke run without AWS | done | `bench/tests` on gVisor: 52 pass |
| Disk and thread budget refused; escape suite | done | `lease.rs`, `config.rs`, `pool.rs` tests; `make escape RUNTIME=runsc` 12/12 (cold source; CI also runs the pool source) |
| E3, E4, E6 files from the bench host | **not done: needs the paid run** | |
| E4 shows 500 injections and lock waits | done on a GitHub runner and the dev Mac; **the bench host needs the paid run** | `bench/results/chaos-runsc-20261229-b1a9c59.json`, `bench/results/chaos-runsc-20261229-56d27c5.json` |
| No resources left after the last run | **not done: nothing was deployed** | |
| `make lint` and `make test` in CI | **pending the PR** | `make lint` passes locally |

Local test runs: `cargo test --all-targets`, the orchestrator tests (661 passed, 2 skipped) and `make e2e` passed under gVisor. That `make test` run failed on 2 `sandbox_perf` tests (an absolute `cwd`); after the fix `bench/tests` passed, 52 of 52.
