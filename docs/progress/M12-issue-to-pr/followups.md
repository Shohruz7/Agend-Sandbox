# M12 follow-ups

- **`test_recovery_docker.py::test_a_sandbox_killed_while_code_runs_the_tests` fails at random under runc on the Mac.** It also fails on `7b794fa`, before M12a. Probable cause, not confirmed: the kill is sent 0.1 s into a test run that can finish sooner, so there is nothing to recover from. It could make the kill certain, for example by holding the test run until the sandbox is dead.
- **No evidence yet that these fixes solve more tasks.** That needs a new paid round.
- **The M8 trace measurements in ADR 0007 can't be repeated once the GitHub artifacts expire,** and the scripts aren't in the repo.
- **`fix`: the config's `test` command is only used for the base check.** A repo that needs special settings to run its tests is refused. Making the pipeline use the command would need a way to pass it test files.
- **`fix`: the repo size limit applies after the clone,** so a huge repo is downloaded before it is refused.
- **`fix`: killing only the `agentsandbox` process leaves its `sandboxd` running.** `--resume` cleans up the run's sandboxes, but not the old daemon.
- **`fix`: nothing removes old `agentsandbox/fix:*` images.**
- **`fix`: the workflow check can't see third-party CI or apps** that build a new branch without GitHub Actions. Check the target repo's settings before publishing to it.
- **`fix`: the fake GitHub is our reading of the API.** The demo is the first contact with the real one; look at the repo's Actions tab right after it.
