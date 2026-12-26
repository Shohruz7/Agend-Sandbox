# Agent-Sandbox

> A sandboxed multi-agent coding pipeline: planner, coder, tester and reviewer agents whose code runs in gVisor-isolated containers managed by a Rust sandbox daemon, with durable crash-safe orchestration and an eval harness graded by the official SWE-bench harness.

**Status:** in development. See `docs/PROGRESS.md`.

## Why this is hard
_(3 lines. Fill in once the core is built.)_

## Architecture
_(diagram goes here; see SPEC.md §5 for the draft)_

## Results
One round on 50 SWE-bench Verified tasks, model `deepseek-flash`, $0.25 per task, gVisor. Method and breakdowns: [docs/benchmarks.md](docs/benchmarks.md#e1-ablation).

| Config | Resolved (n = 50) | Cost per resolved task | Results file |
|---|---|---|---|
| Coder with retries | 33/50 | $0.0340 | [`coder-retry`](bench/results/m12-round/swebench-coder-retry-deepseek-flash-20261226-6fcf2cd.json) |
| Planner, coder, tester, reviewer | 40/50 | $0.0635 | [`full`](bench/results/m12-round/swebench-full-deepseek-flash-20261226-6fcf2cd.json) |

- **The two configs: not significant** (exact McNemar, p = 0.0654, n = 50, `deepseek-flash`; [`comparison.md`](bench/results/m12-round/comparison.md)).
- **Before the M12a agent fixes** (a cost budget in place of a token budget, a shorter planner, one more patch format) the same tasks gave 28/50 and 27/50 ([M8's `comparison.md`](bench/results/m8-round/comparison.md)). The fixes were designed from that round's failures on these same tasks, so expect a smaller gain on new ones.
- **Caveat:** SWE-bench Verified has known contamination and flawed tests, so these rates are not absolute scores.

## Quickstart
```
make setup
make dev        # starts sandboxd (Docker required) and runs one toy task with the fake model
```

## Infrastructure
_(AWS diagram, cost per eval run (EC2 + model spend), `make bench-up` / `make bench-down`)_

## Design decisions
See `docs/adr/`.

## Limitations and next steps
- One round, 50 tasks, one model. Only a large difference would have shown, and the results may not hold for another model.
- Two of the four configs (`coder`, `coder-tester`) were not run.
- The agent fixes were tuned on the tasks they are measured on; no held-out set was run.
- SWE-bench Verified has known contamination and flawed tests.

## Working on this repo with coding agents
See `AGENTS.md` and `docs/AGENT_SETUP.md`.
