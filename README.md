# Agent-Sandbox

> A sandboxed multi-agent coding pipeline: planner, coder, tester and reviewer agents whose code runs in gVisor-isolated containers managed by a Rust sandbox daemon, with durable crash-safe orchestration and an eval harness graded by the official SWE-bench harness.

**Status:** in development. See `docs/PROGRESS.md`.

## Why this is hard
_(3 lines. Fill in once the core is built.)_

## Architecture
_(diagram goes here; see SPEC.md §5 for the draft)_

## Results
**Held-out round:** 150 SWE-bench Verified tasks that no tuning saw, one round, analysis fixed beforehand ([ADR 0009](docs/adr/0009-eval-dataset-grading-and-statistics.md)), `deepseek-flash`, $0.25 per task, gVisor.

| Config | Resolved (n = 150) | Cost per resolved task | Results file |
|---|---|---|---|
| Single coder, one try | 108/150 | $0.0153 | [`coder`](bench/results/heldout-round/swebench-coder-deepseek-flash-20261227-7ce73a2.json) |
| Coder with retries | 91/150 | $0.0378 | [`coder-retry`](bench/results/heldout-round/swebench-coder-retry-deepseek-flash-20261227-7ce73a2.json) |
| Planner, coder, tester, reviewer | 104/150 | $0.0705 | [`full`](bench/results/heldout-round/swebench-full-deepseek-flash-20261227-7ce73a2.json) |

- **Main test, the pipeline against retries: significant** (exact McNemar, p = 0.0241; [`comparison.md`](bench/results/heldout-round/comparison.md)).
- **Secondary, the pipeline against a single coder: no difference detected** (p = 0.5413). The extra roles did not beat one coder here.
- **Retries did worse than one try:** an attempt that fails its checks can end with no patch submitted (`no_patch`: 29 tasks for `coder-retry`, 10 for `full`). That makes `coder-retry` a weak baseline.
- **Caveat:** SWE-bench Verified has known contamination and flawed tests, so these rates are not absolute scores.

**Earlier, on the 50 tasks the fixes were tuned on** ([benchmarks](docs/benchmarks.md#e1-ablation)):

| Config | Resolved (n = 50) | Cost per resolved task | Results file |
|---|---|---|---|
| Coder with retries | 33/50 | $0.0340 | [`coder-retry`](bench/results/m12-round/swebench-coder-retry-deepseek-flash-20261226-6fcf2cd.json) |
| Planner, coder, tester, reviewer | 40/50 | $0.0635 | [`full`](bench/results/m12-round/swebench-full-deepseek-flash-20261226-6fcf2cd.json) |

- **These two configs: not significant** (exact McNemar, p = 0.0654, n = 50, `deepseek-flash`; [`comparison.md`](bench/results/m12-round/comparison.md)).
- **Before the M12a agent fixes** (a cost budget in place of a token budget, a shorter planner, one more patch format) the same tasks gave 28/50 and 27/50 ([M8's `comparison.md`](bench/results/m8-round/comparison.md)). The fixes were designed from that round's failures on these same tasks, so expect a smaller gain on new ones.

### Sandboxes and crash safety (GitHub runner, 4 vCPUs, gVisor)
- Sandbox start, p50: 128.5 ms cold, 10.2 ms from the warm pool with 500 ms between creates. A second run on another runner: 167.1 ms and 10.9 ms.
- Throughput with a scripted model: 2,065 tasks/hour at 8 at once. A second run on a faster runner: 3,404.
- 500 injected crashes, one every 6–16 s: 500 recovered, 0 leak failures ([results](bench/results/chaos-runsc-20261229-b1a9c59.json)). An earlier run at 3–8 s failed (466 of 500): it killed faster than this runner could finish a step ([details](docs/benchmarks.md#e4-chaos)).

Details, files and limits: [docs/benchmarks.md](docs/benchmarks.md) E3, E4 and E6. These are not dedicated-host numbers.

### Sandboxes and crash safety on a dedicated host (AWS `c7i.4xlarge`, 16 vCPUs, gVisor)
- **Crash safety:** 500 injected crashes, one every 3–8 s: 500 recovered, 0 leak failures ([results](bench/results/chaos-runsc-20261230-973630e-2.json)). A first run is recorded as failed: it recovered 426 of 426, but hit its limit on runs before reaching 500 ([details](docs/benchmarks.md#e4-chaos)).
- **Sandbox start, p50:** 225.1 ms cold ([results](bench/results/sandbox-start-cold-runsc-c1-20261230-973630e.json)), 14.8 ms from the warm pool with 500 ms between creates ([results](bench/results/sandbox-start-pool-runsc-c1-20261230-973630e-2.json)).
- **Throughput with a scripted model:** 8,119 tasks/hour at 16 at once ([results](bench/results/throughput-runsc-20261230-d2cc5e2.json)). It measures the orchestrator and sandboxes, not a real model.
- **Cost of gVisor against runc:** 1.47× on pytest, 15.4× on a pure syscall loop ([results](bench/results/sandbox-perf-exec-runc-runsc-20261230-973630e.json)).
- **Idle density:** 500 sandboxes at once, the benchmark's own maximum, at 17.4 MB each ([results](bench/results/sandbox-perf-density-runsc-20261230-973630e.json)).

## Quickstart
```
make setup
make dev        # starts sandboxd (Docker required) and runs one toy task with the fake model
```

## Infrastructure
Benchmarks can run on a temporary AWS host that is deleted by the command that made it ([ADR 0014](docs/adr/0014-bench-host.md), [runbook](docs/runbooks/bench-host.md)).

```
laptop: bench/cloud.py
  ├─ CDK (deployment role) ──> VPC, one public subnet, no NAT, nothing allowed in
  │                            c7i.4xlarge: Docker, gVisor, Rust, uv; ends itself after 12 h at most
  ├─ SSM (operator role) ────> clones one pushed commit, runs the benchmarks
  └─ S3 <── result files ───── copied unchanged into bench/results/, then everything is deleted
```

- `make bench-cloud` prints the plan and costs nothing. `ARGS=--confirm` runs it. `make bench-down` cleans up.
- The host costs about $0.74 an hour at AWS list prices (`us-east-2`, December 2026). A budget sends alerts.
- Paid SWE-bench runs use GitHub runners, not this host ([ADR 0012](docs/adr/0012-paid-evals-on-github-runners.md)). Their model cost is in the tables above.

## Design decisions
See `docs/adr/`.

## Limitations and next steps
- One round, 50 tasks, one model. Only a large difference would have shown, and the results may not hold for another model.
- Two of the four configs (`coder`, `coder-tester`) were not run.
- The held-out round ran once; `coder-tester` was not run on it.
- SWE-bench Verified has known contamination and flawed tests.

## Working on this repo with coding agents
See `AGENTS.md` and `docs/AGENT_SETUP.md`.
