# M2 follow-ups

## Known limits
- **Out of memory under gVisor ends the sandbox.** An agent that runs out of memory loses its sandbox state since the last snapshot (SPEC §11 recovery). Measure how often in M8.
- **Workspace and `/tmp` are `noexec`** (Docker's tmpfs default, both runtimes). Decide in ADR 0005 (M3) whether the workspace should allow exec.
- **The kill fallback (`docker kill -s USR1`) kills every running exec in that sandbox,** not just the timed-out one. It only fires when a new exec can't start at all (process limit exhausted).
- **A sandbox death Docker shows more than 2 s late** is reported as a plain exit code; the next call then gets `not_found`. Watch the "sandbox stopped during exec" warnings in M8.
- **Keeper at the process limit:** if code inside kills the keeper's `sleep` while the sandbox is at its process limit, the keeper can't restart it and the sandbox ends (`backend_error`). Only sandbox code can cause this.
- **runc OOM on a very busy host:** Docker's event buffer is finite, so an OOM event can be missed and the death reported as `backend_error`. runc is dev-only.

- **Host canary on the dev setup:** the committed escape results ran Docker in a VM, so the host canary is recorded as not meaningful there (`canary_same_host: false`). The nightly run on GitHub's runner covers the same-host case.
- **`nightly.yml` first runs on PR #2** (it triggers on PRs that change it). Its schedule and manual dispatch start working after the merge. Once a nightly report exists, cite it in E5 for the same-host canary.
- **No kernel exploits in the suite.** The suite shows the configuration holds. It doesn't try kernel exploits, which is the gap between runc and gVisor.

## For later milestones
- **M3:** workspace `exec` (ADR 0005); per-sandbox process budget feeds into capacity (`128 + 4 × pids` host threads under gVisor).
- **M10:** re-check the process-thread ratio (~3 host threads per sandbox process) on the x86 bench host.
