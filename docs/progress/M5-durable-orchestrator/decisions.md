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
