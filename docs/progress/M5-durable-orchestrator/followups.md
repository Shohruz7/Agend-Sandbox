# M5 follow-ups

## Known limits (M5a)
- **A crash between a model call returning and `record_call`** loses that call's accounting: it's asked again on resume, and the first call's cost isn't recorded. The window is a few lines of code.
- **The run USD cap under concurrency** is checked before and after each call, so each task running at once can overshoot it by one call.

## Known limits (M5b)
- **Snapshot cleanup sees one store.** Snapshots are content-addressed, so two stores running the same toy task at once on one sandboxd could delete each other's shared snapshot; the affected task would end `error:sandbox` after its restarts. Chaos runs use one store. (Within one store, cleanup claims before deleting, so a live task's matching snapshot is refused and retaken.)
- **A snapshot taken just before a crash, before its reference is written,** is never deleted (a window of one store write).
- **When sandboxd stays down past the window,** the task's snapshots can't be deleted; they stay on disk and the summary's `snapshots_left` counts them.
- **A sandbox a killed orchestrator hadn't yet recorded** (a create in flight, the grader's own sandbox) is removed by sandboxd's lease reaper, up to 120 s later (the default TTL).
- **The cassette check across sessions** counts an earlier session's turns as served by turn number; a recorded retry inside such a turn isn't verified.
- **A resumed run's workers reuse the names `w1`, `w2`, ...** Fencing is by epoch, so it's safe; traces tell sessions apart by `name@epoch`.
- **A worker that dies in a recording run ends its task** (the cassette can't be continued); record runs use one worker.
- **A snapshot retaken after a refused reference** restarts the step it belongs to, a rare extra restart.

## Resolved in M5b (from M5a)
- Sandbox idempotency keys now start with a per-store id.
- Cached-turn step rows record the cached call's usage, flagged `cached`.
- `skipped` is now `unfinished`: tasks not done when the run stopped.
- A new run refuses a trace dir that already holds a store (`--resume` instead).
- `runs.status` is set `done` when every task is.
- `capacity` and outages are waited out with ADR 0007's backoff, without counting as active time.
- A task left after a store error is picked up again by a polling worker.
- The Docker restart path is tested with `docker kill`, as the acceptance criterion says.

## For M5c
- The chaos harness drives `--workers` runs with this module's kill points: worker `SIGKILL`, sandboxd `SIGKILL` and restart, `docker kill`.
- Wasted-work report: step rows flagged `cached` plus `step_restart` events.
