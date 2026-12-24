# Agent-Sandbox

> A sandboxed multi-agent coding pipeline: planner, coder, tester and reviewer agents whose code runs in gVisor-isolated containers managed by a Rust sandbox daemon, with durable crash-safe orchestration and an eval harness graded by the official SWE-bench harness.

**Status:** in development. See `docs/PROGRESS.md`.

## Why this is hard
_(3 lines. Fill in once the core is built.)_

## Architecture
_(diagram goes here; see SPEC.md §5 for the draft)_

## Results
One round on 50 SWE-bench Verified tasks, model `deepseek-flash`, 1,500,000 tokens per task, gVisor. Method and breakdowns: [docs/benchmarks.md](docs/benchmarks.md#e1-ablation).

| Config | Resolved (n = 50) | Cost per resolved task | Results file |
|---|---|---|---|
| Coder with retries | 28/50 | $0.0614 | [`coder-retry`](bench/results/m8-round/swebench-coder-retry-deepseek-flash-20261224-142771c.json) |
| Planner, coder, tester, reviewer | 27/50 | $0.1264 | [`full`](bench/results/m8-round/swebench-full-deepseek-flash-20261224-142771c.json) |

- **Resolve rate: not significant** (exact McNemar, p = 1.0000, n = 50, `deepseek-flash`; [`comparison.md`](bench/results/m8-round/comparison.md)). The four-role pipeline solved no more tasks and cost about twice as much.
- **Submitted patches:** the four-role pipeline submitted 27 and all passed the official grader; the coder with retries submitted 33, of which 28 passed. The other 23 ran out of tokens, so this is not evidence of better filtering (same two files, n = 50, `deepseek-flash`; counts only, no significance test).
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
- Every task the four-role pipeline failed ran out of its token budget; a larger budget was not measured.
- SWE-bench Verified has known contamination and flawed tests.

## Working on this repo with coding agents
See `AGENTS.md` and `docs/AGENT_SETUP.md`.
