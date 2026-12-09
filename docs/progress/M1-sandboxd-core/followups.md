# M1 follow-ups

## Needs you
- **Delete the smoke-run file** `bench/results/sandbox-start-20261209-1c6b2d7.json`. It's untracked: a 5-create smoke test written before `--no-write` existed. The deny rule on `bench/results/` correctly stopped me from removing it.
- **Push the branch and check the first CI run.** CI has never run; the most likely friction is Docker behaviour on the GitHub runner (cgroup paths, OOM, `update_container` for the pids headroom).
- Open questions carried over from PROGRESS.md: the experiment model, and the bench host.

## Known limits (by design for now)
- **runc only; no isolation boundary.** M2 adds runsc and re-runs every integration test under it (tmpfs `uid=`, `memory.events`, process-group kill all need re-checking under gVisor).
- **Workspace is tmpfs,** so workspace files count against `mem_mb`. ADR 0005 (M3) revisits this.
- **Idempotency keys are in memory** and lost on restart. Orphans are cleaned up by M3 reconciliation.
- **No reaper yet:** `asbx.expires_at` is only a label, and a crashed client's sandboxes live until they are deleted (M3).
- **Image requirements:** the image needs `sh`, `setsid`, `kill`, `sleep`, `cat`, `realpath`, `mkdir`, `stat` and `dirname`. Debian, Ubuntu and SWE-bench images have them; Alpine/busybox is untested.
- **Missing Docker socket at startup:** if the socket file doesn't exist at all, sandboxd exits with an error. If the file exists but the daemon is down, `/health` reports `degraded`.

## For later milestones
- **M2:** gVisor runtime; escape suite; the `asbx.runtime` label and `/health.isolated` already exist for marking runc. Re-check under runsc: `setsid`, `/sys/fs/cgroup/memory.events`, the tmpfs `uid=` options, `update_container` pids, the keeper.
- **Watch in production:** "timeout kill failed" errors, the rate of `exit_code: null`, `killed:"oom"` against Docker's OOMKilled, stopped-but-labelled containers.
- **M3:** pool (`source:"pool"`), snapshots, `POST /lease`, reaper, startup reconciliation (destroy everything labelled managed), capacity limits (`capacity` code already defined).
- **M9:** `/metrics` (exec kill reasons and start latency are already measured in code paths, just not exported).
