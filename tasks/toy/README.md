# Toy task suite

~10 small Python repos, each with a planted bug, an `issue.md`, and hidden tests the agents never see. Used for local development, CI end-to-end runs with the fake model, and chaos runs. Built in M4.

Layout per task:
```
tasks/toy/<task-id>/
  repo/            the code at the "base commit"
  issue.md         what an agent sees
  hidden_tests/    used only by the grader
  meta.toml        test command, timeout, expected fail-to-pass test ids
```
