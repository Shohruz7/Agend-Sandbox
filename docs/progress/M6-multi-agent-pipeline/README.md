# M6: Multi-agent pipeline

**Status:** built 2026-12-23, PR #6; paid toy run done the same day. PR description: [pr-description.md](pr-description.md); evidence: [acceptance.md](acceptance.md).

Branch `task/M6-multi-agent-pipeline` · task file `docs/tasks/M6.md` · ADRs 0006 (roles and isolation), 0003 and 0007 (M6 amendments)

| File | What's in it |
|---|---|
| [decisions.md](decisions.md) | Decisions made while building, and the rules added after the review |
| [followups.md](followups.md) | Known limits |
| [acceptance.md](acceptance.md) | Each acceptance criterion and its evidence |
| [pr-description.md](pr-description.md) | The PR description |

## How one attempt works
coder → test check (code runs pytest) → tester writes tests → code runs them on the patched and the base code → reviewer. The first rejection ends the attempt; the next one is a new conversation with condensed feedback, in the last workspace. After at most 3 attempts, code picks what to submit: approved, else best evidence, else nothing.

| Config | Attempts | Test check | Tester | Planner and reviewer |
|---|---|---|---|---|
| `coder` (as in M5) | 1 | – | – | – |
| `coder-retry` | 3 | yes | – | – |
| `coder-tester` | 3 | yes | yes | – |
| `full` | 3 | yes | yes | yes |

Run one with `python -m agentsandbox.toy --config full --spawn-sandboxd`.

## Where the code is
- `workflow/engine.py` drives the pipeline; `steps.py` is the durable step machinery; `session.py` runs one conversation for any role.
- `workflow/pipeline.py`: pure functions that decide, build feedback and choose the submission.
- `workflow/checks.py`, `pytests.py`: the two steps where code runs tests.
- `agents/roles.py`: what each role sees, its tools and limits.

## The paid toy run
`full` on `deepseek-flash` under gVisor solved 10/10 for $0.073817988 (price table; `bench/results/toy-full-deepseek-flash-20261223-62a6ac7.json` and `bench/results/toy-full-deepseek-flash-20261223-62a6ac7-2.json`). M4's coder-only run solved the same ten for $0.018204585, so `full` costs about four times as much here, with nothing to gain on tasks the coder already solves.
- Every task was approved on its first attempt, so **the retry path has only run with scripted agents**.
- The tester produced discriminating tests for all ten; none was flaky, broken or dropped, and no check found a regression.

## Bugs found while building
- **A model call paid for twice after a crash** (property test): a replayed output had its keys in another order, so the next prompt missed the cache.
- **The tester's files could reach the next coder attempt** (property test): two snapshots matched and a used sandbox was kept.
- **The first chaos session failed:** `check` and `verify` were long enough to be killed 5 times in a row. They now do fewer reruns, and the session that passed kills every 8–15 s instead of 3–8 s, with 8 tasks instead of 16.
- **The review found four blocking problems,** three of which let a bad patch look clean: parametrized ids with spaces, order-dependent failures called flaky, a `.gitignore` hiding the tester's files, and an oversized file ending the task. All are fixed with tests (`test_checks.py` runs real git and pytest).
