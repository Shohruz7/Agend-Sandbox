# M6 follow-ups

## Questions for the human
- **An unchanged patch can never recover from a cut-short session.** If attempt 1 has a correct patch but the coder stalled or ran out of turns, and attempt 2 submits the same patch properly, ADR 0007 rejects it "for the same reasons". Suggested: carry over only the reasons that came from the checks, not `stalled` or a turn limit.
- **Confirm the rules in [decisions.md](decisions.md) that go further than the ADR text,** so they can be written into ADR 0006 and 0007.

## Known limits
- **Code under test can forge pytest's output** from inside the process. The check report lists suspicious paths, as the toy grader does, but doesn't reject on them.
- **An existing test suite that can't finish on the base within 300 s** makes every attempt `check_unfinished`, so nothing is approved for that task. Watch for this in the M7 pilot.
- **`check` and `verify` are long steps** made of several pytest runs, each in a fresh sandbox. A crash restarts the whole step, and ADR 0007 allows 5 executions. Splitting them into one step per run would fix that but changes ADR 0003.
- **Edits to `conftest.py` by the coder** aren't used in the checks, so a coder test that needs a new fixture there fails.
- **The toy suite can't show a gain.** The coder alone already solves 10/10; M6 proves the mechanics only.
