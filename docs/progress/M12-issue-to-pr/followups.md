# M12 follow-ups

- **`test_recovery_docker.py::test_a_sandbox_killed_while_code_runs_the_tests` fails at random under runc on the Mac.** It also fails on `7b794fa`, before M12a. Probable cause, not confirmed: the kill is sent 0.1 s into a test run that can finish sooner, so there is nothing to recover from. It could make the kill certain, for example by holding the test run until the sandbox is dead.
- **No evidence yet that these fixes solve more tasks.** That needs a new paid round.
- **The M8 trace measurements in ADR 0007 can't be repeated once the GitHub artifacts expire,** and the scripts aren't in the repo.
