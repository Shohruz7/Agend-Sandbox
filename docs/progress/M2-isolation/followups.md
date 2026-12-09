# M2 follow-ups

## Known limits
- **Out of memory under gVisor ends the sandbox.** An agent that runs out of memory loses its sandbox state since the last snapshot (SPEC §11 recovery). Measure how often in M8.
- **Workspace and `/tmp` are `noexec`** (Docker's tmpfs default, both runtimes). Decide in ADR 0005 (M3) whether the workspace should allow exec.
- **The kill fallback (`docker kill -s USR1`) kills every running exec in that sandbox,** not just the timed-out one. It only fires when a new exec can't start at all (process limit exhausted).

## For later milestones
- **M3:** workspace `exec` (ADR 0005); per-sandbox process budget feeds into capacity (`128 + 4 × pids` host threads under gVisor).
- **M10:** re-check the process-thread ratio (~3 host threads per sandbox process) on the x86 bench host.
