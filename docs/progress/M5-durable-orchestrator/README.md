# M5: Durable orchestrator

**Status:** M5a done 2026-12-10 (reviewer findings: see below); M5b and M5c not started.
- **M5a** (event store, durable steps, budgets, loop detection, resume property test, engine-backed runner): done 2026-12-10.
- **M5b** (worker processes, lease takeover, sandboxd outage and capacity, snapshot GC, `--resume`): next.
- **M5c** (chaos harness, 200 injections, nightly): after M5b.

Branch `task/M5-durable-orchestrator` · task file `docs/tasks/M5.md` · ADRs 0003 (engine), 0004 (event store), 0007 (budgets, retries)

| File | What's in it |
|---|---|
| [decisions.md](decisions.md) | Decisions made while building |
| [followups.md](followups.md) | Known limits and later work |

## What changed (M5a)
- **Turn-indexed fake model and cassette replay:** the step is the number of assistant messages in the request, so a resumed task picks up at the right step. M4's recorded replay still matches its results file.
- **Event store** (`workflow/sqlite.py`): SQLite in WAL mode behind a `Store` protocol. Every write is fenced by the task's lease epoch; a step moves `started` → `completed` once (guarded in SQL); one prediction per task; model responses cached by exact request hash, with spend added in the same transaction.
- **Engine** (`workflow/engine.py`): steps `setup`, one `coder` step per turn (snapshot after each turn that ran a tool), `coder_end`, `capture`, `grade`, `predict`. Completed steps replay from their outputs; the step in flight re-runs from the last snapshot, with its model call served from the cache. A lost sandbox restarts the step, at most 5 executions.
- **Budgets and loop detection** (`workflow/budgets.py`, `loops.py`): turns, tool calls, tokens, cost, active time and a run USD cap; `budget_exceeded:<kind>` replaces M4's `limit:<kind>`. The same call 3 times in a row, or 15 turns without the diff changing, ends the task `stalled`.
- **Worker** (`workflow/worker.py`): in-process; claims tasks, runs several at once, books active time with a heartbeat, releases a task the orchestrator fails on as `error:internal`.
- **Toy runner on the engine:** `python -m agentsandbox.toy` runs through the store (`<trace dir>/store.db`) and the worker; new `--concurrency`, `--store`, `--max-active-s`. The old in-memory coder loop is gone; its scenarios are ported to `tests/workflow/test_engine.py`.
- **Traces:** schema v2; lines carry a `session`; traces append across resumes, with `resumed` and `step_restart` events.

## How it's tested
- **Property test** (`tests/workflow/test_resume_property.py`, no Docker, in `make test-fast`): random scripts and budgets, random crashes at every crash point plus sandbox kills, then a resume. Checks the same outcome, patch, grade, turns, tokens and cost as a clean run; every step completed once; one prediction; no repeated model call for a completed step; no sandbox left. 150 cases per run; 20 seeds (about 3,000 cases) passed after the fixes below. Five deliberately planted resume bugs were each caught.
- **Engine tests** (in memory): the M4 coder-loop scenarios plus durability cases (cache hit after a crash, restart bound, budgets across a resume, trace continuity).
- **Docker** (`tests/workflow/test_engine_docker.py`, runc and runsc): crashes at three fixed points on a real toy task resume to the reference patch; a sandbox destroyed mid-turn restarts that turn once; the diff hash leaves the agent's git state untouched.
- **E2E** through the engine, both runtimes: fake model 10/10, the isolation test, a sandbox destroyed mid-task (now restarts and solves), and the M4 cassette replay (gVisor).

## Bugs found while building
- **The diff hash staged into the real git index**, so the agent's next `git diff` looked different from the recording. Caught by the M4 cassette replay; it now stages into a throwaway index, with a Docker regression test.
- **A resumed turn re-ran the pre-call budget check** against spend that already included its own cached call, ending the task a turn early. Caught by the property test (5 of 10 seeds); the check is now replayed, not re-made, with a regression test.
