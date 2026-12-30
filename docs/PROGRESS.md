# Progress: Agent-Sandbox

**Current task:** [M12](tasks/M12.md), issue to pull request. Part M12a (agent fixes) is done ([progress](progress/M12-issue-to-pr/README.md)). M12b, `agentsandbox fix` from an issue to a draft pull request, is built; only its paid demo is left, then M12c; [ADR 0015](adr/0015-issue-to-pull-request.md) is accepted. [M8](tasks/M8.md) is closed with two of four configs run.

**Also open:** [M10](tasks/M10.md) is built and merged (PR #11). The AWS bench host works since 2026-12-30 and has measured throughput (E6); start, exec, density, snapshot and chaos have not run there yet. The 500-kill chaos run now passes on a GitHub runner ([progress](progress/M10-cloud-bench/README.md)).

Per-milestone details live in `docs/progress/<milestone>/`; this file is the index.

**Tooling:** Codex now shares the seven workflows and has project agents, hooks and
a push rule. Review and trust the hooks per [agent setup](AGENT_SETUP.md#codex-project-setup).
No milestone or ADR changes.

## Done
| Milestone | Date | Summary | Details |
|---|---|---|---|
| Starter kit | 2026-12-05 | agent setup, SPEC, compiling scaffold | — |
| M1 sandboxd core | 2026-12-09 | Rust daemon: hardened Docker sandboxes, exec (timeout/OOM/output cap), confined file API, idempotent create; Python client; cold-start bench | [docs/progress/M1-sandboxd-core/](progress/M1-sandboxd-core/README.md) |
| M2 isolation | 2026-12-09 | gVisor default with a startup check; 12/12 escape attacks contained under runc and runsc (Mac VM, GitHub x86, nightly); ADR 0010 | [docs/progress/M2-isolation/](progress/M2-isolation/README.md) |
| M3 warm pool, snapshots, leases | 2026-12-10 | Leases + reaper + instance-scoped reconciliation, capacity; warm pools; XFS-quota workspace volumes; content-addressed snapshots; E3 dev numbers (warm-pool gVisor p50 10.9 ms vs 135.0 ms cold) | [docs/progress/M3-pool-snapshots-leases/](progress/M3-pool-snapshots-leases/README.md) |
| M4 single-agent loop | 2026-12-10 | Model layer (DeepSeek adapter, price table, fake model, cassettes); 7 tools; coder loop; 10 toy tasks + hardened grader; JSONL traces; `make e2e`/`make dev`; real run 10/10 on `deepseek-flash` for $0.018204585, replayed in CI | [docs/progress/M4-single-agent-loop/](progress/M4-single-agent-loop/README.md) |
| M5 durable orchestrator | 2026-12-12 | SQLite event store with fenced leases; durable per-turn steps with snapshots and a model-call cache; budgets and loop detection; worker processes, takeover, outage and capacity waits, snapshot GC, `--resume`; chaos harness, E4 200/200 injections recovered under gVisor (`bench/results/chaos-runsc-20261212-065fde0.json`), nightly chaos | [docs/progress/M5-durable-orchestrator/](progress/M5-durable-orchestrator/README.md) |
| M6 multi-agent pipeline | 2026-12-23 | Planner, tester, reviewer; up to 3 attempts with feedback; code runs the tests and picks the submission; configs `coder`, `coder-retry`, `coder-tester`, `full`, each 10/10 on the toy suite with the fake model; real run of `full` 10/10 on `deepseek-flash` for $0.073817988 | [docs/progress/M6-multi-agent-pipeline/](progress/M6-multi-agent-pipeline/README.md) |
| M9 observability | 2026-12-23 | `/metrics` on sandboxd (API plus an opt-in loopback listener), exporter over the run stores, Grafana dashboard with a local Prometheus, OTLP export of finished traces; built alongside M8 and M10 | [docs/progress/M9-observability/](progress/M9-observability/README.md) |
| M10 cloud bench automation (**E6 run on AWS; E3 and E4 left**) | 2026-12-30 | Disk and host threads in capacity; lock waits recorded; E3 exec, density and snapshot benchmarks; E6; CDK bench host and `bench/cloud.py`. On AWS: 8,119 tasks/hour at 16 at once (`bench/results/throughput-runsc-20261230-d2cc5e2.json`); 500/500 chaos on a GitHub runner | [docs/progress/M10-cloud-bench/](progress/M10-cloud-bench/README.md) |
| M8 experiments | 2026-12-24 | E1 and E2 on GitHub runners; one round of `coder-retry` and `full` on 50 tasks: 28/50 vs 27/50, not significant (`bench/results/m8-round/comparison.md`); `coder` and `coder-tester` not run | [docs/progress/M8-experiments/](progress/M8-experiments/README.md) |
| M12a agent fixes | 2026-12-24 | Cost budget ($0.25 per task), 15-turn planner with a wrap-up message, `apply_patch` takes the Begin Patch format; toy suite re-recorded, 10/10 for $0.010574634 | [docs/progress/M12-issue-to-pr/](progress/M12-issue-to-pr/README.md) |
| M8 held-out round | 2026-12-27 | 150 unused tasks: `coder` 108, `coder-retry` 91, `full` 104; `full` beats `coder-retry` (p = 0.0241), not `coder` (p = 0.5413) | [docs/progress/M8-experiments/](progress/M8-experiments/README.md) |

## Next
1. [M12](tasks/M12.md), issue to pull request (SPEC §6.11), in three parts: M12a agent fixes ([done](progress/M12-issue-to-pr/README.md)), M12b issue to draft pull request (ADR 0015 accepted), M12c label start and Jira source
2. M10: the rest of the paid EC2 run, `--only start,exec,density,snapshot,chaos` ([runbook](runbooks/bench-host.md)), then E3 and E4 in `docs/benchmarks.md` and the resume rows

## Decisions log
| Date | Decision | ADR |
|---|---|---|
| 2026-12-08 | Docker backend, runtime as config; runc dev-only (not isolated), runsc default from M2 | [0001](adr/0001-sandbox-technology.md) |
| 2026-12-08 | HTTP/JSON over unix socket (TCP + token opt-in), bollard, stable error codes, Idempotency-Key, tmpfs workspace (interim) | [0002](adr/0002-sandboxd-api.md) |
| 2026-12-08 | Managed/TTL labels on every container; reaper + startup reconciliation in M3 | [0011](adr/0011-leases-and-reconciliation.md) |
| 2026-12-09 | Exec wrapper: backgrounded `setsid` + `wait`, group kill via pidfile on a private tmpfs; OOM via a per-exec cgroup `oom_kill` delta | M1 [decisions](progress/M1-sandboxd-core/decisions.md) |
| 2026-12-08 | gVisor environments: Lima VM on the Mac for dev, GitHub hosted runners for CI and nightly, EC2 bench host deferred to M8/M10. If hosted runners can't run gVisor, decide then | [M2 task](tasks/M2.md) |
| 2026-12-09 | ADR 0002 amended to match the implementation (image ENV, cwd, kill failure, keeper, client keys) | [0002](adr/0002-sandboxd-api.md) |
| 2026-12-09 | No network ever in agent sandboxes (`network_mode=none`, loopback only); changes need a new ADR | [0010](adr/0010-network-policy.md) |
| 2026-12-09 | gVisor is the default; refuse to start without it; pinned release `20261130.0` | [0001](adr/0001-sandbox-technology.md) amendment |
| 2026-12-09 | Escape suite: contained = test passed and evidence recorded; `/dev/shm` capped at 64 MiB; results files only from deliberate local runs, nightly uploads artifacts | M2 [decisions](progress/M2-isolation/decisions.md) |
| 2026-12-09 | Workspace: an XFS-quota Docker volume per sandbox (tmpfs only as an explicit opt-in), exec allowed; snapshots are `tar` inside the sandbox, zstd and sha256 outside | [0005](adr/0005-workspace-storage-and-snapshots.md) |
| 2026-12-09 | Reconciliation and the reaper are scoped by an `asbx.instance` label; pool entries and volumes are labelled and reconciled; pool entries count toward capacity | [0011](adr/0011-leases-and-reconciliation.md) M3 amendment |
| 2026-12-09 | Leases renewed only by `POST /lease`; the live table gates every call; capacity held until a destroy completes | [0002](adr/0002-sandboxd-api.md) M3a amendment |
| 2026-12-09 | Warm pools: paused entries in the live table, claimed on an exact (image, limits) match; refill within capacity, never evicting; gVisor destroy thaws first | [0002](adr/0002-sandboxd-api.md) M3b amendment |
| 2026-12-09 | Workspace volumes as built (no `nodev` on the XFS mount, helper-made `w/` subpath); snapshots in deterministic pax, hash re-checked on restore; memory check passed | [0005](adr/0005-workspace-storage-and-snapshots.md) M3c amendment, [0002](adr/0002-sandboxd-api.md) M3c amendment |
| 2026-12-10 | E3 start latency stays dev-only (runc and gVisor on different VMs); the resume number waits for the bench host | [benchmarks](benchmarks.md) E3 |
| 2026-12-09 | Models: one httpx `OpenAICompatible` adapter; DeepSeek `deepseek-flash` (thinking on) for the toy recording and M8, with `deepseek-v4-pro` or a local vLLM model (Qwen, Kimi, GLM) as fallbacks; cassettes are ordered per task, each step checked against a normalised request; time-of-day price table, holidays counted as peak | [0008](adr/0008-model-abstraction-and-testing.md) |
| 2026-12-10 | Models also retry HTTP 502 and a 200 with `finish_reason: aborted` (ADR 0008 amendment) | [0008](adr/0008-model-abstraction-and-testing.md) |
| 2026-12-10 | Coder outcomes add `error:model`/`error:sandbox`/`error:internal`; the patch is graded whatever the outcome; `pass_to_pass` graded too; paid runs need `--max-usd` | M4 [decisions](progress/M4-single-agent-loop/decisions.md) |
| 2026-12-10 | Toy grader runs only the graded files, trusts only pytest's final summary (duplicates are conflicts), flags import tricks; official grader for SWE-bench (M7) | M4 [decisions](progress/M4-single-agent-loop/decisions.md) |
| 2026-12-10 | Tool output made deterministic for replay (`rg --sort=path`, `PYTHONHASHSEED=0`); cassettes replay only on the workspace storage they were recorded on (XFS volume) | M4 [decisions](progress/M4-single-agent-loop/decisions.md) |
| 2026-12-10 | Orchestrator: hand-built durable engine in Python; one step per coder turn with a snapshot; completed steps replayed from the log, the in-flight one re-run from the last snapshot; model-call cache; workers hold fenced task leases | [0003](adr/0003-orchestrator-engine.md) |
| 2026-12-10 | Event store: SQLite WAL behind a `Store` interface; Postgres only if lock waits matter (checkpoint at M10) or for multi-host | [0004](adr/0004-event-store.md) |
| 2026-12-10 | Budgets in the store (turns, tool calls, tokens, cost, active time; run USD cap) end tasks `budget_exceeded:<kind>`; loop detection → `stalled`; a step runs at most 5 times; feedback and submission in M6 | [0007](adr/0007-retry-feedback-submission-budgets.md) |
| 2026-12-10 | Fake model and cassette replay serve steps by turn, so a resumed task replays (crash-free runs unchanged) | [0008](adr/0008-model-abstraction-and-testing.md) amendment |
| 2026-12-10 | M5a: a cached turn's pre-call budget check is replayed, not re-made; the diff hash uses a throwaway git index; a lost sandbox restarts the step | M5 [decisions](progress/M5-durable-orchestrator/decisions.md) |
| 2026-12-12 | M5c: a grader sandbox that died mid-test restarts grading; a third death in a row counts as a real out-of-memory test run; chaos kills every 3-8 s | M5 [decisions](progress/M5-durable-orchestrator/decisions.md) |
| 2026-12-09 | Under gVisor: process limit via `nproc`; emergency kill via keeper `USR1`; a SIGKILL death during an exec counts as OOM (Docker loses ~1 in 8 gVisor OOM signals) | [0002](adr/0002-sandboxd-api.md) M2 amendment |
| 2026-12-23 | Roles get separate conversations built by code from fixed inputs; the tester only writes tests, code runs them | [0006](adr/0006-agent-roles-and-information-isolation.md) |
| 2026-12-23 | Up to 3 attempts, each a fresh conversation in the last coder snapshot; a code-run test check in every multi-attempt config; submit approved, else best evidence, else nothing; turn and tool-call limits per session, tokens, cost and time per task | [0007](adr/0007-retry-feedback-submission-budgets.md) M6 amendment |
| 2026-12-23 | One live sandbox per task still; `check`, `verify`, `decide` and `select` are durable steps; old stores are refused | [0003](adr/0003-orchestrator-engine.md) M6 amendment |
| 2026-12-23 | M7 keeps SWE-bench Verified despite its known flaws, disclosed next to every number; the spike runs on a GitHub runner, no paid host yet | [M7 task](tasks/M7.md) |
| 2026-12-23 | SWE-bench Verified, 50 tasks; derived images link `/testbed` to `/workspace`; official harness `swebench==5.0.2` on a throwaway host; resolved out of 50; main comparison `coder-retry` vs `full` | [0009](adr/0009-eval-dataset-grading-and-statistics.md) |
| 2026-12-23 | E1 and E2 run on GitHub runners, one job per (config, task); the key only in a protected environment; the first result of a job stands | [0012](adr/0012-paid-evals-on-github-runners.md) |
| 2026-12-23 | Metrics on a loopback-only listener; orchestrator numbers derived from the run stores, not counted in workers; traces exported after the run | [0013](adr/0013-metrics-and-trace-export.md) |
| 2026-12-23 | The bench host is an ephemeral EC2 stack driven from the laptop over SSM with a short-lived session; it ends itself after 12 h | [0014](adr/0014-bench-host.md) |
| 2026-12-23 | E6 is measured with the fake model only; sandboxd capacity also counts disk and host threads | M10 [decisions](progress/M10-cloud-bench/decisions.md), [0002](adr/0002-sandboxd-api.md) M10a amendment |
| 2026-12-24 | M8 runs only the main comparison, one round (cost); stall and turn limits raised after the pilot, then frozen at `142771c` | [0007](adr/0007-retry-feedback-submission-budgets.md) amendment, M8 [decisions](progress/M8-experiments/decisions.md) |
| 2026-12-24 | M12: a pull request needs an approved patch and a new test that fails before it and passes after; `full` by default; label starts by polling; the pull request shows only the run id | [M12 task](tasks/M12.md) |
| 2026-12-24 | M12a: cost ($0.25 per task) is the main budget, tokens (10,000,000) a backstop; planner 15 turns with a wrap-up message; conversations are not shortened, because it breaks the prompt cache | [0007](adr/0007-retry-feedback-submission-budgets.md) amendment |
| 2026-12-24 | M12b: dependencies install under gVisor, with only PyPI reachable, and no fallback to runc; branches and draft pull requests through GitHub's API with a fine-grained token; `[skip ci]` on pushed code; labels by polling | [0015](adr/0015-issue-to-pull-request.md) |
| 2026-12-26 | A held-out round of 150 unused Verified tasks (`coder`, `coder-retry`, `full`), run once; main test `coder-retry` vs `full`, analysis fixed before any model sees them | [0009](adr/0009-eval-dataset-grading-and-statistics.md) amendment |
| 2026-12-28 | M10: chaos on GitHub runners kills every 6–16 s, as the nightly does; ADR 0007's limit of 5 executions stays | M10 [decisions](progress/M10-cloud-bench/decisions.md) |
| 2026-12-30 | M10: `BenchStack` deploys through CDK's bootstrap roles, and SSM commands use a role in the stack, because AWS refuses to act for an `aws login` session | [0014](adr/0014-bench-host.md) amendment |

## Open questions for the human
- M10: run the remaining bench-host benchmarks? Estimated at 4–6 hours and $3–4.50 at list prices.
- M10, ADR 0004's checkpoint: E6 on the bench host shows short store lock waits (at most 133.6 ms) and slightly lower throughput at 32 at once than at 16. Keep SQLite? Decide after chaos has run there.
- M8: turn admin bypass off for the `paid-eval` environment (ADR 0012 asks for it).
- M8: `coder` and `coder-tester` are not run, so E1 is incomplete against SPEC §12.1 and M8's four-config criterion is unmet. Run them later?
- Firecracker (M11) would need a `.metal` instance.
- Warm-pool sizing: the default pool (target = expected concurrency, max 2×) hit 0.667–0.78 under a back-to-back loop. Size pools from measured think time on the bench host (M10), or raise the defaults now?
- Keep the nightly escape report only as a GitHub artifact (expires, 90 days by default), or also commit it unchanged to `bench/results/`?

- Snapshots taken just before a crash, before the store records them, stay in sandboxd's store (21 files in the E4 run). Add a sweep that deletes snapshot files no store references (sandboxd would need to list snapshots), or accept it until the bench host?
- Please check the toy run's cost once against DeepSeek's usage page: the price table gives $0.018204585 for the run plus $0.001385718 and $0.001729635 for the two trial recordings.

## Later / ideas (not in scope yet)
- Label warm-pool metrics by something shorter than image and limits, if pools on SWE-bench images ever become a thing (their names hold task ids)
- Test sandboxd against an Alpine/busybox image (image requirements are documented, untested there)

## Measured so far
| What | p50 | p99 | Results file | Date |
|---|---|---|---|---|
| Cold create, runc, Docker Desktop on M5 Mac (dev baseline, not isolated), c=1 | 186.0 ms | 407.1 ms | `bench/results/sandbox-start-cold-runc-c1-20261210-768040b.json` | 2026-12-10 |
| Cold create, gVisor, Lima VM (4 CPUs), c=1 | 135.0 ms | 199.2 ms | `bench/results/sandbox-start-cold-runsc-c1-20261210-768040b.json` | 2026-12-10 |
| Warm-pool create, gVisor, Lima VM (4 CPUs), c=1 | 10.9 ms | 671.3 ms | `bench/results/sandbox-start-pool-runsc-c1-20261210-768040b.json` | 2026-12-10 |

| What | Result | Cost | Results file | Date |
|---|---|---|---|---|
| Toy suite, coder only, `deepseek-flash`, runsc | 10/10 solved | $0.018204585 (price table) | `bench/results/toy-coder-deepseek-flash-20261210-b342994.json` | 2026-12-10 |
| Toy suite, coder only, `deepseek-flash`, runsc, after M12a | 10/10 solved | $0.010574634 (price table) | `bench/results/toy-coder-deepseek-flash-20261224-450dd86.json` | 2026-12-24 |
| Toy suite, `full`, `deepseek-flash`, runsc | 10/10 solved (pilot 1/1, then 9/9) | $0.073817988 (price table) | `bench/results/toy-full-deepseek-flash-20261223-62a6ac7.json` and `bench/results/toy-full-deepseek-flash-20261223-62a6ac7-2.json` | 2026-12-23 |

## Resume numbers
Placeholders on the resume until measured. Fill from results files only.

| Resume claim (placeholder) | SPEC | Real value | Results file | Date |
|---|---|---|---|---|
| resolve rate X% → Y% | §12.1 | Held-out (n=150, `deepseek-flash`): `coder` 108/150, `coder-retry` 91/150, `full` 104/150; `coder-retry`→`full` p = 0.0241, `coder`→`full` p = 0.5413 (no gain over a single coder) | `bench/results/heldout-round/comparison.md` | 2026-12-27 |
| $Z per resolved task | §12.2 | Held-out: $0.0153 (`coder`), $0.0378 (`coder-retry`), $0.0705 (`full`) | `bench/results/heldout-round/comparison.md` | 2026-12-27 |
| 100% of 500 injected crashes recovered, 0 duplicates, 0 leaks | §12.4 | GitHub runner, one kill every 6–16 s: 500/500 recovered, 0 duplicates, 0 leaks. Same on the dev Mac at 3–8 s. An earlier runner run at 3–8 s failed (466/500). Bench host not run | `bench/results/chaos-runsc-20261229-b1a9c59.json`, `bench/results/chaos-runsc-20261229-56d27c5.json`, `bench/results/chaos-runsc-20261227-3c32c79.json` | 2026-12-29 |
| sandbox start X ms → Y ms (warm pool, p50) | §12.3 | GitHub runner: 128.5 ms → 10.2 ms (gVisor, one at a time, 500 ms between warm creates); second run 167.1 ms → 10.9 ms. Bench host not run | `bench/results/sandbox-start-cold-runsc-c1-20261227-3c32c79.json`, `bench/results/sandbox-start-pool-runsc-c1-20261227-3c32c79-2.json`, `bench/results/sandbox-start-cold-runsc-c1-20261229-b1a9c59.json`, `bench/results/sandbox-start-pool-runsc-c1-20261229-b1a9c59-2.json` | 2026-12-29 |
| tasks/hour (fake model) | §12.6 | Bench host (`c7i.4xlarge`, gVisor): 8,119 median at 16 at once | `bench/results/throughput-runsc-20261230-d2cc5e2.json` | 2026-12-30 |
| reviewer precision vs. official grader (backup metric) | §12.2 | Held-out: 77/95 approved patches passed (recall 77/104) | `bench/results/heldout-round/comparison.md` | 2026-12-27 |
