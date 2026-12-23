# M7 follow-ups

- **`binary_round_trip_and_overwrite` failed once under gVisor in CI** (run 51463373919): writing an empty file returned 502 after about 30 s. The job had passed in ten of the eleven runs before (one was cancelled), and M7 doesn't change sandboxd. If it happens again, look at how an empty stdin is closed in `exec`.
- **Checks can't see patches to compiled code**, because nothing is rebuilt in our sandbox. The report counts these tasks (`touches_compiled`).
- **`requests-1142` has weak test feedback**: many existing `requests` tests need the network. The report counts tasks where no existing test passed (`no_baseline`).
- **Large repos may not finish 20 test files in 300 s.** If the run on the base code is cut short, no attempt can be approved. Check this in the pilot before `--confirm`.
- **Not tested end to end on a SWE-bench task:** killing a paid run and resuming it. The toy suite tests the same engine code; the pilot, `--confirm` and resume were rehearsed on stand-in tasks.
