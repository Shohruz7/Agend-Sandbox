# PR: M5 durable orchestrator

## Summary
Toy tasks now survive crashes. Every step is recorded in a SQLite event store before and after it runs. Separate worker processes hold tasks through fenced leases, and a crashed task resumes from its last completed step and last workspace snapshot, without repeating paid model calls.

**E4 passed under gVisor:** 200 of 200 random kills of sandboxes, workers and sandboxd recovered, at 32 tasks at once. All 52 chaos runs matched a crash-free reference: same outcome, patch, grade and steps, with no step completed twice and nothing leaked (`bench/results/chaos-runsc-20261212-065fde0.json`, cited in `docs/benchmarks.md`). The nightly runs the same 200 kills on GitHub's runner, and passed there too.

## Changes
- **ADRs 0003** (hand-built durable engine), **0004** (SQLite event store) and **0007** (budgets, retries; feedback and submission come in M6), accepted before the code. **ADR 0008** amendment: fake and recorded models replay by turn.
- **Event store** (`workflow/sqlite.py`): SQLite in WAL mode behind a `Store` protocol.
  - Every write is fenced by lease and epoch.
  - A step completes once, guarded in SQL, and each task gets one prediction.
  - Model responses are cached by request hash.
  - Snapshot references are claimed before they're deleted.
- **Engine** (`workflow/engine.py`): durable steps `setup`, one `coder` step per turn (snapshot after each), `coder_end`, `capture`, `grade`, `predict` and `gc`.
  - Resume replays completed steps from the log.
  - The step in flight re-runs from the last snapshot.
  - A lost sandbox restarts the step, at most 5 times.
- **Budgets and loop detection** (`workflow/budgets.py`, `loops.py`):
  - turns, tool calls, tokens, cost and active time, plus a run USD cap, end a task `budget_exceeded:<kind>`;
  - repeated calls or no diff change end it `stalled`.
- **Workers and scheduler** (`workflow/worker.py`, `scheduler.py`, `toy/worker.py`):
  - worker processes are replaced when they die;
  - a dead worker's tasks are taken over when its lease expires;
  - `--resume RUN_ID` finishes a run.
- **Outages and capacity** (`client/retry.py`): sandboxd outages are retried with jittered backoff inside 120 s, and `capacity` is waited out. Waits don't count as active time.
- **Grader under gVisor** (`eval/toy.py`, found by chaos): a grader sandbox that dies mid-test or mid-`git apply` restarts grading. The third death in a row is graded as a real out-of-memory test run, as under runc.
- **Chaos harness** (`bench/chaos.py`, `make chaos`): a reference run, then runs with random kills, every run checked against the reference, and a JSON report. The nightly `chaos-gvisor` job uploads its report.
- **Toy runner** on the engine and the store; traces schema v2, appended across resumes.

## How it was tested
- **Resume property test** (`hypothesis`, no Docker): random scripts and budgets, crashes at every crash point plus sandbox kills, then resume. It checks the same result, tokens and cost as a clean run. It passed 20 seeds, and five planted resume bugs were each caught.
- **Engine, store, worker, scheduler and retry unit tests**, with the M4 coder-loop scenarios ported.
- **Docker recovery tests on both runtimes** cover:
  - a worker `SIGKILL`ed;
  - sandboxd killed and restarted;
  - an outage longer than the window;
  - a `docker kill`;
  - a full sandboxd;
  - `--resume` after killing the whole CLI.
- **Mutation checks:** removing the retry policy or the wait pause fails the recovery tests. Under chaos, removing snapshot restore, forgetting completed steps or not replacing dead workers each fails the right check.
- **Chaos:** unit tests on hand-built stores for every check; a small session in `make test` on both runtimes; three local 200-kill gVisor runs, the last passing (the earlier two are kept and superseded); the nightly on GitHub (run 48942583089, passed).
- **CI on PR #5** (run 48942583112): both jobs green, and `make e2e` 8 of 8 in each.

## Acceptance criteria
All 16 met; evidence per criterion in [acceptance.md](acceptance.md).

## Things to review closely
1. **`orchestrator/src/agentsandbox/workflow/engine.py`** (`_step`, `_sandbox`, `_grade`): how a step is recorded around its side effects, what makes an error infrastructure (restart) rather than the agent's, and how a resumed task picks up from the last snapshot and the model-call cache.
2. **`orchestrator/src/agentsandbox/workflow/sqlite.py`** (`claim`, `step_started`, `step_completed`, `claim_gc`): the fencing and the guarded SQL. Every "exactly once" guarantee rests on these statements.
3. **`orchestrator/src/agentsandbox/eval/toy.py`** (`_alive_or_raise`, `deaths_during_tests`) **and `bench/chaos.py`** (`check_run`, `settle_injections`): how a gVisor sandbox death is told apart from a real out-of-memory test run, and what E4's checks actually prove.

## Known limits
In [followups.md](followups.md):
- E4 is a dev-machine number; the bench host's 500 kills are M10's.
- Snapshots taken just before a crash, before the store records them, are left in sandboxd's store.
- Orphaned sandboxes after a crash wait for sandboxd's reaper.
- A real out-of-memory test run under gVisor costs two extra grader sandboxes.
- Snapshot cleanup sees one store at a time.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
