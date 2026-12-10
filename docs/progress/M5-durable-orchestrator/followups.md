# M5 follow-ups

## Known limits (M5a)
- **A crash between a model call returning and `record_call`** loses that call's accounting: it's asked again on resume, and the first call's cost isn't recorded. The window is a few lines of code.
- **Sandbox idempotency keys** are `run:task:step:epoch:n`. A run id reused with a fresh store would collide on the same sandboxd. Add a per-store nonce to the key (M5b).
- **The run USD cap under concurrency** is checked before and after each call, so each task running at once can overshoot it by one call.
- **The Docker restart test destroys the sandbox through sandboxd's API.** The acceptance criterion says `docker kill`; that path is M5b's.

## From the M5a review (not fixed yet)
- **Step rows for a re-executed turn served from the cache record 0 tokens**, so step rows don't add up to task spend; M5c's "wasted tokens" report needs the cached usage with a flag.
- **`skipped` in the runner summary is never filled** now that the run cap ends tasks `budget_exceeded:run_cost`. Remove it or fill it.
- **Traces append across resumes,** so reusing `--trace-dir` for a new run mixes runs in one `<task>.jsonl`. Refuse a non-empty trace dir for a new run, or key files by run id.
- **`runs.status` is never updated.**
- **`capacity` and transport errors restart a step at once, with no backoff** (ADR 0007's backoff is M5b). Until then keep `--concurrency` within sandboxd's capacity (said in the CLI help).
- **A busy store abandons the task until its lease expires;** the in-process worker doesn't come back for it. M5b's `--resume` and worker processes pick it up.

## For M5b
- Worker processes (`SIGKILL` and lease takeover), sandboxd killed and restarted mid-run, `capacity` waited out, snapshot GC, `--resume`, on both runtimes.
