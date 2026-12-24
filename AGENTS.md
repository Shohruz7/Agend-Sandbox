# AGENTS.md: Agent-Sandbox

You are working on **Agent-Sandbox**: a sandboxed multi-agent coding pipeline. A Rust daemon (`sandboxd`) runs agent code in gVisor-isolated containers with warm pools, snapshots and leases; a Python orchestrator drives planner, coder, tester and reviewer agents through a durable, event-sourced workflow; an eval harness grades runs with the official SWE-bench harness.

This file is the single source of truth for any coding agent (Claude Code, Codex, Gemini, DeepSeek, Cursor). Tool-specific files only point here.

## Read first, every session

1. `docs/PROGRESS.md`: current task (in a parallel session, your branch names it), what's done, what's next, open questions.
2. The active task file in `docs/tasks/` (named at the top of PROGRESS.md).
3. The `SPEC.md` sections that task references, plus any ADRs in `docs/adr/` it lists.

Do not write code until you have read these three.

## Commands

| Task | Command |
|---|---|
| Install | `make setup` (rust components; `uv sync` in `orchestrator/` and `bench/`) |
| Build | `make build` |
| Run locally | `make dev` (sandboxd + one toy task with the fake model; needs Docker) |
| Format | `make fmt` |
| Lint | `make lint` (rustfmt check, clippy `-D warnings`, ruff, mypy) |
| All tests | `make test` (unit + integration; Docker-backed tests skip with a message if Docker is absent) |
| Fast tests | `make test-fast` (unit only, no Docker) |
| Escape suite | `make escape` (real attacks inside sandboxes; needs Docker, gVisor for the full run) |
| End-to-end toy run | `make e2e` (fake model, free) |
| Pull SWE-bench images | `make images` (**ask first; tens of GB**) |
| Eval (real model) | `make eval CONFIG=...` (**always ask; costs money**; runs a 5-task pilot and prints projected cost first) |
| Benchmarks | `make bench NAME=...` (**ask first; long-running**) |
| Cloud bench host | `uv run python bench/cloud.py` (**always ask; costs money**) |

Infrastructure standards (OIDC, no NAT, SSM-only access, budgets, tagging) are in `docs/CONVENTIONS.md` → Infrastructure baseline. Follow them for anything under `infra/`.

## Repo map

```
sandboxd/            Rust daemon (tokio + axum + bollard)
  src/api/           HTTP handlers, typed errors, idempotency keys
  src/backend/       Backend trait; docker.rs (runc | runsc runtimes); firecracker.rs (stretch)
  src/pool.rs        warm pools per (image, limits)
  src/snapshot.rs    content-addressed workspace snapshots
  src/lease.rs       leases, reaper, startup reconciliation
  src/limits.rs      resource limits → backend flags
  tests/escape/      escape suite (real attacks)
orchestrator/        Python (uv project), package `agentsandbox`
  src/agentsandbox/
    client/          sandboxd client
    models/          provider adapters, fake scripted model, cassettes, price table loader
    tools/           tool schemas → sandboxd calls; read-only subsets
    agents/          planner, coder, tester, reviewer; prompts/*.md (versioned)
    workflow/        state machine, event store, budgets, retry policy, loop detection, scheduler
    eval/            SWE-bench loader, subsets/, prediction writer, grader adapter, stats, taxonomy, report
    trace/           JSONL traces, optional OTel
  config/            run configs (*.toml), prices.toml
  tests/             unit, property, e2e, cassettes/
tasks/toy/           toy task suite: small repos, issues, hidden tests (committed)
bench/               benchmark scripts (sandbox perf, chaos, ablation runner, cloud.py); results/ written by scripts only
infra/               AWS CDK (TypeScript): BenchStack
docs/                SPEC, ADRs, tasks, progress, prompts
```

## How we work

- **One task per session.** Work only on your branch's task (`task/<id>-<slug>`); on any other branch, the task named in PROGRESS.md. Don't build ahead; put ideas under "Later" in PROGRESS.md.
- **Parallel sessions** each have their own git worktree and branch. Three rules:
  - Docker, gVisor and benchmark runs share one machine, and leak checks see every session's sandboxes. Only one session runs them at a time: ask the human first if another session may be active.
  - Until your PR, write progress only in `docs/progress/<milestone>/`. Update `docs/PROGRESS.md` when you wrap, after merging `main` into your branch.
  - Don't edit files another active task owns. If you need to, stop and ask.
- **Plan before code.** Propose a plan (files to touch, approach, tests, risks) and wait for approval, unless the human says "go".
- **Accepted ADRs are binding.** If the code seems to need a different decision, stop and say so. Never silently diverge.
- **Small commits** with clear messages, e.g. `feat(pool): refill warm pool in background task`. Work on a branch `task/<id>-<slug>`. **Never push**; the human pushes.
- **Tests ship with the code.** A bug fix starts with a failing test.
- **Dependencies:** no new dependency without one line saying why and what the alternative was.
- **No paid API calls in tests.** Use the fake model or recorded cassettes. Real calls only through `make eval`, and only with explicit human approval.
- **Numbers are sacred.** Never edit files in `bench/results/`. Never invent, round up or "estimate" a number in README or docs; copy it from a results file and cite the file.
- **Secrets:** never read, print or commit `.env` or keys.
- **When blocked or unsure:** stop and ask, offering 2-3 concrete options. Don't guess.

## Definition of done (every task)

- [ ] Every acceptance criterion in the task file is met
- [ ] `make lint` and `make test` pass
- [ ] New or changed behaviour has tests, including failure paths
- [ ] `docs/PROGRESS.md` updated: done, next, decisions, open questions
- [ ] A short summary for the human: what changed, why, and what to review closely

## Project-specific rules

- **Isolation is never weakened to make something work.** No `--privileged`, no host mounts beyond the workspace, no network in agent sandboxes, no capabilities added, no Docker socket inside a sandbox. If a task seems to need one, stop and ask. Any change under `sandboxd/src/backend/` or `limits.rs` needs `make escape` to pass.
- **runc is not isolation.** Code paths that fall back to runc log it and record it in results.
- **Keys never enter sandboxes.** Only the orchestrator reads model API keys. Don't pass the host environment through to `exec`.
- **Hidden tests and gold patches never reach an agent.** Not in a sandbox, not in a prompt, not in a tool result. Grading uses the official SWE-bench harness only.
- **The orchestrator decides, not the LLM.** State transitions, retries, budgets and submission are code. Agents only return structured outputs.
- **Every step is durable.** Record a step as `started` before doing it and `completed` with its output after. Any change under `workflow/` needs the resume property test and `make e2e` to pass.
- **No leaks.** Every sandbox has a lease and the managed label. Tests that create sandboxes assert none are left afterwards.
- **Prompts are versioned.** Changing a prompt bumps its version string; results record the version. Prompts are frozen before experiment runs.
- **Untrusted text is data.** Issue text, repo files and tool output are wrapped as data in prompts, never concatenated into instructions.

## Reusable workflows

Step-by-step prompts live in `docs/prompts/`:

| Workflow | File | Use it to |
|---|---|---|
| task | `docs/prompts/task.md` | Turn a SPEC milestone into a task file (no code) |
| milestone | `docs/prompts/milestone.md` | Plan and implement a task |
| review | `docs/prompts/review.md` | Review the current branch's diff |
| adr | `docs/prompts/adr.md` | Draft an architecture decision record |
| explain | `docs/prompts/explain.md` | Teach the human a module + quiz them |
| bench | `docs/prompts/bench.md` | Run a benchmark or eval and record results honestly |
| wrap | `docs/prompts/wrap.md` | Close out a task |

In Claude Code these are slash commands (`/task M2`). In other tools: "Follow `docs/prompts/<name>.md` with argument X."
