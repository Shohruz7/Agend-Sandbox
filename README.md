# Agent-Sandbox

> A sandboxed multi-agent coding pipeline: planner, coder, tester and reviewer agents whose code runs in gVisor-isolated containers managed by a Rust sandbox daemon, with durable crash-safe orchestration and an eval harness graded by the official SWE-bench harness.

**Status:** in development. See `docs/PROGRESS.md`.

## Why this is hard
_(3 lines. Fill in once the core is built.)_

## Architecture
_(diagram goes here; see SPEC.md §5 for the draft)_

## Results
_(table of headline numbers, each linked to `docs/benchmarks.md`; filled only from `bench/results/`. Name the model used.)_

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
_(be honest: sample size, model dependence, benchmark contamination, gVisor compatibility gaps)_

## Working on this repo with coding agents
See `AGENTS.md` and `docs/AGENT_SETUP.md`.
