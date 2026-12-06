# Workflow: milestone (plan and implement a task)

Argument: a task id, e.g. `M3` → `docs/tasks/M3.md`.

## Phase 1: Prepare (no code)
1. Read `AGENTS.md`, `docs/PROGRESS.md`, `docs/tasks/<id>.md`, the referenced SPEC sections and ADRs.
2. If any ADR the task requires is missing or still "proposed", **stop** and tell the human which ones (suggest the `adr` workflow).
3. If acceptance criteria are vague or contradict the SPEC/ADRs, stop and ask.

## Phase 2: Plan (wait for approval)
Present:
- Files/modules to create or change, and the role of each
- Key types/interfaces (signatures, not full code)
- Order of work as small steps, each ending in a passing test run
- Tests you will add (unit, integration, failure paths)
- Risks and how you'll check them early

Wait for the human to approve or edit the plan.

## Phase 3: Implement
1. Create branch `task/<id>-<slug>` if not already on it.
2. Work step by step. After each step: `make lint && make test-fast`, then commit with a clear message.
3. Stay inside the task scope. Out-of-scope ideas go under "Later" in PROGRESS.md.
4. If you hit a decision the ADRs don't cover, pause and ask.

## Phase 4: Verify
1. Run `make lint && make test` (full).
2. Walk the acceptance criteria one by one and state how each is satisfied (test name, command, or demo step).
3. Review your own diff with `docs/prompts/review.md` (Claude Code: use the `reviewer` subagent). Fix all blocking items.

## Phase 5: Wrap
Follow `docs/prompts/wrap.md`.
