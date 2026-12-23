# M6 decisions

The main decisions are in ADR 0006 and the M6 amendments to ADR 0003 and 0007. These are the ones made while building.

| Date | Decision | Why |
|---|---|---|
| 2026-12-23 | M6 is one task and one PR | Decided with the human |
| 2026-12-23 | No `TestRunner` interface, one pytest function | Decided with the human: the second implementation comes in M7 |
| 2026-12-23 | A step's output is returned as it will be read back from the store | A replayed output had its keys in another order, which changed the reviewer's prompt, missed the call cache and paid for a call twice (found by the property test) |
| 2026-12-23 | Cassettes are refused for every config but `coder` | A recording is one list of turns per task; M6 needs no multi-role recordings |
| 2026-12-23 | No session starts in a sandbox a test run has used, and the tester and reviewer always get a fresh one | The tester's files could reach the next coder attempt when two snapshots matched (found by the property test) |
| 2026-12-23 | The agent sandbox is dropped before grading | The grader makes its own; one sandbox per task at a time |

## Rules added after the review
They close ways a bad patch could look clean. Accepted by the human on 2026-12-23 and written into ADR 0006 and 0007.

| ADR text before | Rule now | Why |
|---|---|---|
| 0007: failing tests are rerun | The whole list of files is rerun, in a fresh sandbox | A test that fails only after another one was called flaky and dropped |
| 0007: up to 3 reruns | Still 3 on the patched code; 1 for a tester test that fails on the base | Failing on the base is what a good test does, so 3 reruns were the normal cost |
| 0007: run the tests the coder added | Includes tests added to an existing file: the edited file also runs, and only test ids that are new count | They were silently ignored |
| 0007: restore existing test files | pytest's config files go back to the base version too | A patch could deselect or rename away the tests that catch it |
| 0007: a patch identical to the previous attempt's isn't checked again | Identical to any earlier attempt's | Going back to attempt 1's patch replayed its cached calls and overstated the attempt's cost |
| 0007: an unchanged patch is rejected for the same reasons | Only reasons that came from the checks carry over, not a cut-short session | A correct patch could otherwise never be approved |
| 0007: approved means every check ran and passed | A test run on the patched code that is cut short rejects the attempt as `check_unfinished` | A missing result was read as a pass |
| 0006: new test files from the tester count | Also when the repo's or the patch's `.gitignore` ignores them | A patch could hide the tester's tests |
| 0006: files count when the tester submits | A tester that stops without `submit_tests` gives no evidence | Same rule for every way a session can end early |
