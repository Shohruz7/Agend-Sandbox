# Toy task suite

10 small Python repos, each with a planted bug, an issue an agent sees, and hidden tests
it never sees. Used for local development, CI end-to-end runs with the fake model (`make
e2e`), and the M4 recording run with a real model. Built in M4.

Layout per task:
```
tasks/toy/<task-id>/
  repo/             the code at the base commit: the only files that reach an agent sandbox
  issue.md          what the agent is told
  hidden_tests/     used only by the grader (orchestrator/src/agentsandbox/eval/toy.py)
  gold.diff         a reference fix, made with git; proves the task is solvable
  meta.toml         id, bug kind, test command, timeout, fail_to_pass and pass_to_pass ids
  fake_script.json  the fake model's scripted solution, for plumbing tests (make e2e);
                    written independently of gold.diff, never copied into a sandbox
  fake_roles.json   the same for the planner, tester, reviewer and later coder attempts,
                    keyed `<role>/<attempt>`; its tests come from the issue text only
```

A task is solved when every `fail_to_pass` and every `pass_to_pass` test passes after
the agent's patch (SWE-bench style). Every task is validated on both runtimes: the
`fail_to_pass` tests fail on the base repo and everything passes with `gold.diff`.

The sandbox image is `tasks/toy/Dockerfile` (Python 3.12 with pinned git, ripgrep and
pytest), built with `make toy-image`.

**Frozen:** once the real-model recording run (M4c) has results, tasks are not changed to
move the score. A broken task is fixed only with a note in `docs/progress/` saying why,
and the run is redone.

| Task | Bug kind |
|---|---|
| toy-01-pagination | off-by-one |
| toy-02-kvparse | wrong API use |
| toy-03-tags | mutable default argument |
| toy-04-units | spread over two files |
| toy-05-timestamps | wrong API use (format code) |
| toy-06-ranking | wrong edge case (ties) |
| toy-07-memo | wrong edge case (cache key) |
| toy-08-config | error handling |
| toy-09-textwrap | unicode |
| toy-10-money | numeric rounding |
