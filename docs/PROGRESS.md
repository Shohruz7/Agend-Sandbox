# Progress: Agent-Sandbox

**Current task:** `docs/tasks/M1.md` (status: not started)

## Done
- Starter kit committed (agent setup, SPEC, CI skeleton, compiling scaffold)

## Next
1. Write ADRs 0001 (sandbox technology), 0002 (sandboxd API) and 0011 (leases) with `/adr`; accept them
2. Run `/task M1` to review the pre-written task, then `/milestone M1`

## Decisions log
| Date | Decision | ADR |
|---|---|---|

## Open questions for the human
- Which model for experiments? (Pick before M8; it goes in the README and the resume conversation.)
- Bench host: EC2 c7i (SPEC §8.1) or another x86 Linux box you already have?

## Later / ideas (not in scope yet)
-

## Resume numbers
Placeholders on the resume until measured. Fill from results files only.

| Resume claim (placeholder) | SPEC | Real value | Results file | Date |
|---|---|---|---|---|
| resolve rate X% → Y% on 50 tasks | §12.1 | | | |
| $Z per resolved task | §12.2 | | | |
| 100% of 500 injected crashes recovered, 0 duplicates, 0 leaks | §12.4 | | | |
| sandbox start X ms → Y ms (warm pool, p50) | §12.3 | | | |
| reviewer precision vs. official grader (backup metric) | §12.2 | | | |
