# Workflow: review (review the current branch)

Do not edit code in this workflow. Output findings only.

1. Get the diff: `git diff main...HEAD` (and `git log main..HEAD --oneline`).
2. Read the active task file and the ADRs it references.
3. Check, in order:
   - **Correctness** against each acceptance criterion
   - **Spec and ADR conformance**: anything that silently diverges?
   - **Tests**: do they test behaviour (not implementation)? Edge cases? Failure paths? Would they catch a regression?
   - **Error handling**: errors propagated with context; no swallowed errors; no panics/unwraps on input paths
   - **Resources and concurrency**: unbounded queues, leaks, blocking in async, races, missing timeouts
   - **Security**: secrets, injection, sandbox escapes, untrusted input reaching prompts or SQL
   - **Performance**: allocations or I/O on hot paths; N+1 queries; accidental O(n²)
   - **Dependencies**: new ones justified?
   - **Readability**: names, module boundaries, dead code, comments that explain *why*
4. Output three lists, each item with `file:line`, the problem, and a suggested fix:
   - **Blocking:** must fix before merge
   - **Should fix:** fix now unless there's a reason not to
   - **Nits:** optional
5. End with: "Riskiest part of this change, and what to watch in production."
