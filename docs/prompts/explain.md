# Workflow: explain (teach a module for interview prep)

Argument: a path or module name.

The human will be asked about this code in interviews and did not write most of it. Make sure they understand it.

1. Read the module and its tests.
2. Explain, in this order and in plain language:
   1. Purpose in two sentences
   2. Data flow: what comes in, what goes out, who calls it
   3. Key types and the invariants they protect
   4. The 2-3 trickiest pieces of logic, line by line, and *why* they're written that way
   5. What happens under load, under failure, and with bad input
   6. Alternatives that were considered (check the ADRs) and why they lost
3. Then quiz the human: ask 3 questions, one at a time, and wait for each answer. Grade it honestly and fill gaps.
4. If the explanation reveals code that's harder than it needs to be, note it under "Later" in PROGRESS.md as a simplification candidate.
