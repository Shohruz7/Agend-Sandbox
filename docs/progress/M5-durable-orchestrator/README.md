# M5: Durable orchestrator

**Status:** done 2026-12-12. CI and the nightly green on PR #5 (runs 48942583112, 48942583089). PR description: [pr-description.md](pr-description.md); acceptance evidence: [acceptance.md](acceptance.md).
- **M5a** (event store, durable steps, budgets, loop detection, resume property test, engine-backed runner): done 2026-12-10.
- **M5b** (worker processes, lease takeover, sandboxd outage and capacity, snapshot GC, `--resume`): done 2026-12-11.
- **M5c** (chaos harness, 200 injections, nightly): built 2026-12-12; E4 passed (`bench/results/chaos-runsc-20261212-065fde0.json`).

Branch `task/M5-durable-orchestrator` · task file `docs/tasks/M5.md` · ADRs 0003 (engine), 0004 (event store), 0007 (budgets, retries)

| File | What's in it |
|---|---|
| [decisions.md](decisions.md) | Decisions made while building |
| [followups.md](followups.md) | Known limits and later work |
| [acceptance.md](acceptance.md) | Each acceptance criterion and its evidence |
| [pr-description.md](pr-description.md) | The PR description |

## What changed (M5a)
- **Turn-indexed fake model and cassette replay:** the step is the number of assistant messages in the request, so a resumed task picks up at the right step. M4's recorded replay still matches its results file.
- **Event store** (`workflow/sqlite.py`): SQLite in WAL mode behind a `Store` protocol. Every write is fenced by the task's lease epoch; a step moves `started` → `completed` once (guarded in SQL); one prediction per task; model responses cached by exact request hash, with spend added in the same transaction.
- **Engine** (`workflow/engine.py`): steps `setup`, one `coder` step per turn (snapshot after each turn that ran a tool), `coder_end`, `capture`, `grade`, `predict`. Completed steps replay from their outputs; the step in flight re-runs from the last snapshot, with its model call served from the cache. A lost sandbox restarts the step, at most 5 executions.
- **Budgets and loop detection** (`workflow/budgets.py`, `loops.py`): turns, tool calls, tokens, cost, active time and a run USD cap; `budget_exceeded:<kind>` replaces M4's `limit:<kind>`. The same call 3 times in a row, or 15 turns without the diff changing, ends the task `stalled`.
- **Worker** (`workflow/worker.py`): in-process; claims tasks, runs several at once, books active time with a heartbeat, releases a task the orchestrator fails on as `error:internal`.
- **Toy runner on the engine:** `python -m agentsandbox.toy` runs through the store (`<trace dir>/store.db`) and the worker; new `--concurrency`, `--store`, `--max-active-s`. The old in-memory coder loop is gone; its scenarios are ported to `tests/workflow/test_engine.py`.
- **Traces:** schema v2; lines carry a `session`; traces append across resumes, with `resumed` and `step_restart` events.

## What changed (M5b)
- **Worker processes and a scheduler:** `python -m agentsandbox.toy --workers N` (default 1; `0` runs in-process for tests with hooks) starts N `python -m agentsandbox.toy.worker` processes (`workflow/scheduler.py`). A worker that exits while tasks remain is replaced under a new name; too many restarts stop the run. Workers keep polling until every task is done, so a dead worker's task is taken over when its lease expires (epoch bump, its old sandbox destroyed first).
- **Run spec in the store** (`toy/jobs.py`): model, cassette, image, budgets, trace dir, lease and outage settings are the run's stored config; a worker process needs only the store path and run id. The job factory is shared by in-process runs and workers.
- **sandboxd outages and capacity** (`client/retry.py`, opt-in per client): connection errors are retried for any call for up to 120 s; errors mid-request only for calls safe to send twice (never an `exec`); `capacity` on create is waited out without limit. Backoff is full jitter from 0.5 s, doubling, capped at 5 s (ADR 0007). Waits pause the task's active time and appear in the trace as `wait` events.
- **Snapshot cleanup:** every snapshot is recorded (fenced) as soon as it's taken; a durable `gc` step after `predict` deletes the task's snapshots no unfinished task in the store still uses; an end-of-run sweep catches the rest. The summary reports `snapshots_left`.
- **`--resume RUN_ID`** finishes a run from its store, with the same spec; flags that would change the run are refused, and a new run refuses a trace dir that already holds a store.
- **Store schema v2:** a per-store id (now in every sandbox idempotency key), the task's result written with its release, snapshot references, run status, and a `cached` flag on step rows. Run summaries are rebuilt from the store, so they're the same whichever worker finished a task. Tasks are claimed and listed in the order the run was given them.
- **The cassette completeness check** runs in the worker and counts turns an earlier session was served, so a resumed replay isn't flagged.

## What changed (M5c)
- **Chaos harness** (`bench/chaos.py`, `make chaos`): a crash-free reference run, then chaos runs of 32 toy tasks (4 worker processes × 8, fake model) while an injector kills a random sandbox (`docker kill`), worker (`SIGKILL`) or sandboxd (`SIGKILL`, restart) every 3–8 s, until 200 kills that affected a running task have landed. Each run is checked against the reference: tasks done; same outcome, patch, grade and steps; no step completed twice; one prediction per task; nothing left in Docker; the injector and the run ended cleanly; no recorded snapshot left. The reference must solve every task and leave nothing for the reaper. The report has recovery rate and time (overall and by kind), wasted work, takeovers and store contention.
- **Orchestrator hooks:** toy task copies (`toy-01-pagination~2`), the scheduler's live workers, a configurable worker-restart cap, and a sandbox lease for the run's sandboxes (15 s in chaos, so orphans don't hold capacity).
- **Grader under gVisor** (bugs found by chaos): gVisor reports any SIGKILL death of a sandbox as `oom` (ADR 0002), so a `docker kill` of the grader's sandbox graded a correct patch unsolved, during the test run or during `git apply` ("does not apply"). A sandbox that died now restarts the grade step; the third death in a row is graded as a real out-of-memory test run, as runc grades it (decided with the human). The engine passes the grader the previous execution's error, which carries the death count.
- **Nightly:** a `chaos-gvisor` job runs the 200 injections and uploads the report (and the run files when it fails); it never commits.
- **E4** (`docs/benchmarks.md`): 200 of 200 injections recovered, 52 of 52 runs passed. Two earlier 200-injection runs failed and are kept, superseded: each found a grader problem above.

## How it's tested
- **Property test** (`tests/workflow/test_resume_property.py`, no Docker, in `make test-fast`): random scripts and budgets, random crashes at every crash point plus sandbox kills, then a resume. Checks the same outcome, patch, grade, turns, tokens and cost as a clean run; every step completed once; one prediction; no repeated model call for a completed step; no sandbox left. 150 cases per run; 20 seeds (about 3,000 cases) passed after the fixes below. Five deliberately planted resume bugs were each caught.
- **Engine tests** (in memory): the M4 coder-loop scenarios plus durability cases (cache hit after a crash, restart bound, budgets across a resume, trace continuity).
- **Docker** (`tests/workflow/test_engine_docker.py`, runc and runsc): crashes at three fixed points on a real toy task resume to the reference patch; a sandbox destroyed mid-turn restarts that turn once; the diff hash leaves the agent's git state untouched.
- **E2E** through the engine, both runtimes: fake model 10/10, the isolation test, a sandbox destroyed mid-task (now restarts and solves), and the M4 cassette replay (gVisor).
- **M5b recovery on Docker** (`tests/workflow/test_recovery_docker.py`, runc and runsc, each test with its own sandboxd), every result compared with a clean run's patch, every step completed once, nothing left behind:
  - a worker process `SIGKILL`ed at a hold point (after `apply_patch`, before the snapshot): a new worker takes over at epoch 2, destroys the dead worker's sandbox and finishes;
  - sandboxd `SIGKILL`ed mid-turn and started again 3 s later: the task waits it out (`wait` events), restarts the turn from its snapshot and solves;
  - sandboxd down longer than the retry window (0.5 s in the test): the task ends `error:sandbox`, and the summary reports the snapshots it couldn't delete;
  - `docker kill` of the task's sandbox: one restart, then solved;
  - three tasks at once against a sandboxd with room for one sandbox: all solved, at least two waited for capacity.

  Without the retry policy, the restart and capacity tests fail (checked).
- **`--resume` e2e** (`tests/e2e/test_toy_resume.py`): the CLI's whole process group (scheduler and two workers) is `SIGKILL`ed after 6 steps; `--resume` finishes all four tasks, at least one of them resumed mid-way.
- **Unit:** the retry policy (fake transport and clock), schema v2, the GC queries, worker polling and takeover, the scheduler (restarts, too many restarts, cancellation), the run spec, records rebuilt from the store, resume flag checks, the cassette check across sessions. The property test now also asserts no snapshot survives a crashed run (20 seeds passed).

## Bugs found while building
- **The diff hash staged into the real git index**, so the agent's next `git diff` looked different from the recording. Caught by the M4 cassette replay; it now stages into a throwaway index, with a Docker regression test.
- **A resumed turn re-ran the pre-call budget check** against spend that already included its own cached call, ending the task a turn early. Caught by the property test (5 of 10 seeds); the check is now replayed, not re-made, with a regression test.
- **Copying the git index without its timestamp hid edits** made in the same second as the base commit with the same file size (git's "racily clean" check). Caught by `make e2e` (toy-04 unsolved) once capture also staged aside; fixed with `cp -p`, with a Docker regression test.

## Reviewer findings (fixed)
- **Blocking: a lone surrogate in model output** crashed the task (`error:internal`) and lost the call's spend: canonical JSON is now ASCII-only.
- **A worker that lost its lease could still pay for model calls.** The heartbeat now cancels the engine when the lease is lost or not renewed within its TTL; the engine renews (fenced) right before each model call; spend paid after the lease was lost still counts against the run (`unowned_spend` event).
- **A failed model call is cached**, so a resume replays the failure instead of re-checking budgets and paying again.
- **Outcomes:** a patch lost to infrastructure is `error:sandbox`, not `no_patch`; an agent that breaks its repo (deleted `.git`) is not restarted as a lost sandbox; a grader bug keeps the patch and the prediction; exhausted `coder_end` and `predict` steps end the task cleanly.
- **Cleanup:** an abandoned session destroys its sandbox; a sandbox whose lease call fails right after creation is destroyed.
- **Worker robustness:** a busy store leaves the task for resume instead of failing it; one task's failed report doesn't stop the others; a stale session doesn't overwrite the new owner's result; one lease TTL for worker and engine.
- **Tests added:** the run cap; active time across a resume; the property test now prices calls and varies cost and run-cap budgets (outcome mix checked); worker tests for each path above; Docker tests for git trouble the agent caused.
- **ADR 0008 amendment** (replay by turn) accepted 2026-12-10.

- **M5c:**
  - unit tests on hand-built stores: each check catches its failure (duplicate completion, patch, grade or step-path mismatch, missing prediction, unfinished task, task count, leak, recorded snapshot left); recovery time ignores a step in flight at the kill; a missed `docker kill` isn't an injection; a sandbox kill affects its task only if the task uses that sandbox now;
  - a small chaos session through a real sandboxd in `make test` (both runtimes, CI);
  - mutation checks, each failing the right check under gVisor: no snapshot restore (`matches_reference`), completed steps forgotten (`no_double_completion`), dead workers not replaced (`terminal`, `run_finished`);
  - grader: a sandbox gone after an `oom` kill restarts grading, during the tests or `git apply`; the third death is a test result; a live sandbox's `oom` is a test result; the engine passes the death count to the retry.

## M5c reviewer findings (fixed)
- **Blocking: a real out-of-memory test run under gVisor** would have been regraded until "grading failed", unlike runc. Now graded as a test result after repeated deaths (above).
- **Blocking: a `docker kill` of a container already gone** counted as an injection with near-zero recovery. Now counted apart as a missed kill.
- **Recovery time** no longer ends at a step that was already in flight at the kill.
- **Affected tasks:** a sandbox kill counts only if it is the task's current coder sandbox or its grader's mid-grade; tasks already released are dropped.
- **Only kills that affected a task count** toward the 200; the rest are reported apart.
- **The reference is checked:** it must solve every task, leave no sandbox and no snapshot without the reaper; every run's task count and each task's steps must match.
- **The injector is stopped, not cancelled**, so a kill or a sandboxd restart always finishes; its errors, and a run the harness couldn't finish, are recorded as failed runs instead of losing the report.
- **Every kind lands:** a kind not seen yet is picked first.
- **Smaller:** busy-store lines counted once per lock; the report records the sandboxd build (debug); the nightly keeps and uploads run files on failure.

## M5b reviewer findings (fixed)
- **Blocking: `--resume` with `--spawn-sandboxd`** started a new sandboxd without the run's snapshots, so every started task used up its restarts and ended `error:sandbox` for good. `--resume` now requires `--sandboxd unix:///…`.
- **Recording runs can't be resumed** (a new session would start the cassette over); `--resume` refuses them.
- **Step rows of a turn served from the cache** now carry the call's usage and the `cached` flag, without counting it as new spend (M5c's wasted-work report reads them).
- **Outage waits:**
  - a `create` got two outage windows (240 s), now one;
  - snapshot cleanup stops at the first failed delete instead of waiting a window per snapshot, and leaves the rest to the sweep;
  - a sandbox lease heartbeat no longer pauses the task's clock (it runs without the retry policy);
  - a `capacity` answer starts the outage window over.
- **Active time a failed lease renewal didn't book** is kept for the next renewal instead of dropped.
- **Snapshot cleanup claims before it deletes.** Content addressing let a live task snapshot the id a finishing task was deleting. Cleanup now marks its candidates under a new generation in one transaction; a reference to an id claimed after the snapshot started is refused, and the step takes the snapshot again.
- **Orphaned workers stop:** a worker exits when its scheduler is gone, and `SIGTERM` to the CLI stops the workers like Ctrl-C.
- **Smaller fixes:**
  - idle polls check for claimable tasks read-only before taking the write lock;
  - CLI flags can't be abbreviated, so the `--resume` check can't be dodged;
  - trace and store paths are stored absolute;
  - the cassette check counts only turns earlier sessions were served, so a crash-free replay checks every recorded step again.
- **Tests added:**
  - for each fix above;
  - the Docker capacity test now checks each task's charged time plus its waits fits in the run's wall time, which fails if waits count as active time (checked by mutation).

