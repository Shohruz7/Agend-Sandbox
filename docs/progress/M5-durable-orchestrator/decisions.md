# M5 decisions

| Date | Decision | Why |
|---|---|---|
| 2026-12-10 | Fake model and cassette replay pick their step by turn (assistant messages in the request), not by call count | A resumed task must get the reply for the turn it's on (ADR 0003) |
| 2026-12-10 | The diff hash stages into a throwaway git index | Staging into the real index changed what the agent saw next turn |
| 2026-12-10 | If a turn's request is already in the call cache, its pre-call budget check is not re-run | The earlier execution passed it and made the call; re-checking counts that call against itself |
| 2026-12-10 | A sandbox lost mid-task restarts the step (max 5 executions) instead of ending the task `error:sandbox` | ADR 0007; M4's e2e expectation changed accordingly |
| 2026-12-10 | Grade details go only to the grader's trace, not the coder's | They name hidden tests; the coder's trace must never contain them |
| 2026-12-10 | A task the orchestrator fails on is released `done` with `error:internal` | So no worker claims it again into the same bug |
| 2026-12-10 | The runner's event store defaults to `<trace dir>/store.db`; each run gets a unique run id | Sandbox idempotency keys include the run id; a reused id on the same sandboxd returned an old, destroyed sandbox |
| 2026-12-10 | CLI `--max-wall-s` replaced by `--max-active-s` | ADR 0007 counts active time, not wall time |
| 2026-12-10 | Canonical JSON (store and request hash) is ASCII-only | Untrusted model output may hold lone surrogates, which UTF-8 refuses |
| 2026-12-10 | A failed model call (error or time-out) is cached like a response | A resume replays the failure instead of paying again and re-deciding budgets |
| 2026-12-10 | Lease loss stops the engine (heartbeat), and the engine renews before each model call | Fencing guards store writes only; a stale worker must not pay for calls |
| 2026-12-10 | Spend paid after losing the lease counts against the run, not the task | The run cap stays honest; the task's totals belong to its new owner |
| 2026-12-10 | Git failures in a live sandbox are the agent's (no restart); the diff hash then reads `unhashable` | Restarting would replay the same breaking turn 5 times |
| 2026-12-10 | A patch lost to infrastructure ends the task `error:sandbox`, not `no_patch` | The outcome must not blame the agent for an infrastructure failure |
| 2026-12-10 | Diff hash and capture stage into a throwaway index and object directory, copied with `cp -p` | Nothing the agent sees changes; a stale `index.lock` doesn't break capture; the index mtime keeps git's racy-clean check working |
| 2026-12-10 | A store error (busy, locked) leaves the task running for resume instead of failing it | A short lock must not end a task permanently |
| 2026-12-10 | Trace schema v2: a `session` on every line, `resumed` and `step_restart` events, append across resumes | One file per task stays readable across crashes |
| 2026-12-11 | Retrying sandboxd calls is an opt-in client policy; after an error mid-request only calls safe to send twice are resent, never an `exec` | An `exec` sent twice could run twice; its step restarts instead |
| 2026-12-11 | `capacity` is waited out only on create | A full snapshot store also answers `capacity`, but waiting won't free it |
| 2026-12-11 | Waits pause active time; overlapping waits are counted; the heartbeat still renews the lease while paused | ADR 0007: outages and capacity aren't the task's time |
| 2026-12-11 | Snapshot cleanup is a durable `gc` step after `predict`, with references recorded right after each snapshot and an end-of-run sweep | Snapshots of cut-off steps are counted; a crash mid-cleanup repeats it safely; failures never change the outcome |
| 2026-12-11 | The run's spec is its stored config; worker processes read it, and `--resume` refuses flags that would change it | A resumed run must be the run that started |
| 2026-12-11 | Run summaries are rebuilt from the store (result written with the release, patch from the prediction) | The same summary whichever process finished a task |
| 2026-12-11 | The worker entry point is `python -m agentsandbox.toy.worker` (the plan said `workflow.worker`) | It builds toy jobs; the generic worker and scheduler stay in `workflow/` |
| 2026-12-11 | CLI `--workers` defaults to 1 (a worker process); `0` runs in-process | `make e2e` and `make dev` exercise the process path; tests with Python hooks use 0 |
| 2026-12-11 | Tasks are claimed and listed in the order the run was given them | Summaries and runs follow the order asked for |
| 2026-12-11 | `--hold-at POINT@N` is a hidden, test-only worker flag | Crash tests kill a worker at an exact point instead of racing a timer |
| 2026-12-11 | `--resume` needs the run's own sandboxd (`--sandboxd`), never a spawned one | A new sandboxd has none of the run's snapshots; resuming would end every started task `error:sandbox` |
| 2026-12-11 | Recording runs can't be resumed | A new session would start the cassette over; out of scope in the task file |
| 2026-12-11 | Snapshot cleanup claims its candidates (generation) before deleting; a reference to an id claimed after its snapshot started is refused | Content-addressed ids: a live task's snapshot can match one being deleted |
| 2026-12-11 | Cleanup stops at the first failed delete; the rest go to the end-of-run sweep | Each delete would otherwise wait out a whole outage window |
| 2026-12-11 | Sandbox lease heartbeats run without the retry policy | Their waits would pause the task's clock while its step is working |
| 2026-12-11 | A worker exits when its scheduler is gone; SIGTERM stops the CLI like Ctrl-C | No unsupervised workers next to a later `--resume` |

| 2026-12-11 | M5c: a grader sandbox that died during the tests (gVisor reports any SIGKILL death as `oom`, ADR 0002) restarts the grade step once; dying again on the retry is graded as a real out-of-memory test run (`tests killed: oom`, unsolved), as under runc | Decided with the human. A one-off kill is infrastructure; a memory bomb repeats, and must grade the same on both runtimes instead of ending "grading failed" after 5 attempts. Found by the chaos harness |
| 2026-12-11 | M5c: chaos kills every 3-8 s, not 1-4 s | Decided with the human. At 1-4 s a turn could be hit 5 times before finishing, hitting ADR 0007's per-step limit; the ADR stays |
| 2026-12-11 | M5c: only kills that affected a running task count toward the 200; kills that hit nothing and kills of a container already gone are reported apart | Reviewer: otherwise the headline number rests on fewer real crashes |
| 2026-12-11 | M5c: recovery time ends at progress made by a step started after the kill | A step already in flight that completes without noticing the kill would show near-zero recovery |
| 2026-12-12 | M5c: the grader trusts an `oom` death of its sandbox only after two deaths in a row (supersedes retry-once); each death restarts the grade step and its error carries the count | Decided with the human. The 200-injection rerun (`chaos-runsc-20261212-9a6077f.json`) killed one grader twice in 6 s and retry-once graded a correct patch unsolved; a real memory bomb now costs two extra grader sandboxes |
| 2026-12-12 | M5c: the nightly chaos job kills every 6-16 s, twice the dev Mac's interval | Decided with the human. GitHub's runner is about 2x slower (reference run 58 s against 28 s); at 3-8 s some steps took more kills than ADR 0007's 5 attempts (nightly run 48937406129: 27 of 30 runs passed). The ADR stays |
