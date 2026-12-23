# M6 follow-ups

## Before M8 freezes the prompts
- **The reviewer's first approval is often refused:** 4 of 10 sent `reasons` as strings instead of objects, got a tool error and tried again. Say in the prompt or schema that an approval needs no reasons (a new version).
- **`apply_patch` still fails first:** 14 failed calls (9 coder, 5 tester) in this run. Same open question as in M4.

## Known limits
- **A rejected real patch hasn't been seen yet:** with a real model, every toy task passed on attempt 1.
- **Code under test can forge pytest's output** from inside the process. The check report lists suspicious paths, as the toy grader does, but doesn't reject on them.
- **An existing test suite that can't finish on the base within 300 s** makes every attempt `check_unfinished`, so nothing is approved for that task. Watch for this in the M7 pilot.
- **`check` and `verify` are long steps** made of several pytest runs, each in a fresh sandbox. A crash restarts the whole step, and ADR 0007 allows 5 executions. Splitting them into one step per run would fix that but changes ADR 0003.
- **Edits to `conftest.py` by the coder** aren't used in the checks, so a coder test that needs a new fixture there fails.
- **The toy suite can't show a gain.** The coder alone already solves 10/10; M6 proves the mechanics only.
