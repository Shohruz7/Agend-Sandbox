# M7 decisions beyond ADR 0009

- **Two failure classes the SPEC doesn't have:** `internal_error` (the model API or our own code failed) and `grader_error` (the official harness couldn't grade). Calling these `sandbox_error` would mislead.
- **What stopped the pipeline is classified before what the patch did,** and `approved_but_wrong` comes before the budget and stall classes.
- **A test timeout in the official harness isn't a `grader_error`:** it is mostly the patch's fault.
- **The pilot is part of the real run.** `--confirm` adds the other tasks to the same run, so nothing is paid for twice and one cap covers it all.
- **The image drops the repo's git history.** It could hold the fix, and an agent can read the whole image.
- **Ignored build products never enter a patch.** They are in the base commit but marked `skip-worktree`.
