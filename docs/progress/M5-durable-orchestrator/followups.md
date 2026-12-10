# M5 follow-ups

## Known limits (M5a)
- **A crash between a model call returning and `record_call`** loses that call's accounting: it's asked again on resume, and the first call's cost isn't recorded. The window is a few lines of code.
- **Sandbox idempotency keys** are `run:task:step:epoch:n`. A run id reused with a fresh store would collide on the same sandboxd. Add a per-store nonce to the key (M5b).
- **The run USD cap under concurrency** is checked before and after each call, so each task running at once can overshoot it by one call.
- **The Docker restart test destroys the sandbox through sandboxd's API.** The acceptance criterion says `docker kill`; that path is M5b's.

## For M5b
- Worker processes (`SIGKILL` and lease takeover), sandboxd killed and restarted mid-run, `capacity` waited out, snapshot GC, `--resume`, on both runtimes.
