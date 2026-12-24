# 0009. Eval dataset, workspace, grading and statistics

Status: accepted
Date: 2026-12-23

## Context
M7 runs the pipeline on SWE-bench tasks and grades the patches; M8 compares the four configs. The numbers are only worth something if tests run the patched code, no agent sees a hidden test, and nobody can say we graded ourselves.

What we know, from the M7 spike (GitHub run 51380044763, one task: `pallets__flask-5014`) and from the dataset's 500 rows:
- The images keep the repo in `/testbed`, usually installed in place. Our sandboxes write only to `/workspace`. In the original image, `import flask` in our sandbox loads `/testbed/src`, so tests would check the **unpatched** code without any error.
- With `/testbed` replaced by a link to `/workspace`, the import loads our copy, the gold patch turns the failing test green, and nothing else breaks. This was under gVisor, as uid 1000, offline.
- `rg` isn't in the image, and our `search` tool needs it.
- The test check's pytest command from M6 fails all 59 existing tests in the file, because it turns `conftest.py` off.
- 9 of the 12 repos run plain `pytest`. Django has its own runner, SymPy uses `bin/test`, and Sphinx runs pytest through `tox`.
- The official grading script reinstalls the project before testing. `requests` isn't installed in place, so a link alone doesn't help there. No gold patch in the dataset touches compiled code.
- The official harness doesn't run an empty patch; it counts it apart from "unresolved".

SWE-bench Verified has known problems: OpenAI stopped reporting it in February 2026, citing flawed tests and contamination.

## Options
**Dataset**
1. **Verified, 50 tasks.** Human-checked, prebuilt images, widely understood. Contaminated, and some tests are flawed.
2. **SWE-bench Pro.** Newer, but OpenAI withdrew its recommendation after finding many broken tasks.
3. **Our own recent issues.** No contamination, but weeks of work, and nobody could compare or trust it.

**Repo and environment in the sandbox**
1. **A thin derived image:** `/testbed` moved aside and linked to `/workspace`, plus `rg`. No change to isolation.
2. **Make the workspace path configurable in sandboxd.** Cleaner paths, but touches the isolation code and every tool and prompt.
3. **Run the agents in the harness's own containers.** No sandboxd, so no project.

**Grading**
1. **The official harness, on the same host's Docker, after the agents finish.**
2. **The official test script inside our sandboxes.** Isolated, but it needs network and a writable image, and it would be our own grader.

## Decision
**Dataset: Verified, 50 tasks.** We compare configs on the same tasks with the same model, which survives a noisy benchmark better than a headline score does. Every published number carries the caveat, and we lead with the difference between configs.
- Sampling is proportional per repo (largest remainder) with a fixed seed. That gives Django about 23 of the 50 and leaves the two smallest repos (Seaborn, Flask) out.
- Any task whose gold patch isn't resolved, or whose existing tests can't run in our sandbox, is replaced by the next id in the seeded order **before any model runs**. Replacements are listed in the results. After that the list is frozen.

**Workspace: the derived image**, built by `make images`.
- Task setup copies the repo, including built and ignored files, into `/workspace` **without `.git`**, and commits it as one base commit. The agent never sees upstream history.
- Tests run as `python -m pytest`, which puts the workspace first on the import path. That should cover `requests`; it's a check, not an assumption.
- **Import check:** for every task, the project must load from `/workspace`. If not, the task is replaced as above.
- A patch to compiled code can't take effect in our sandbox, because nothing is rebuilt. The official grader does rebuild. Such patches are flagged.

**Test command: a small table by repo** in the orchestrator: pytest (also for Sphinx), Django's runner and SymPy's `bin/test`, each with a parser to our statuses. The repo's own `conftest.py` and pytest config are used in their base version, as M6 already restores them. The toy suite keeps its stricter command. The dataset's own test script is never used here, since it contains the hidden tests.

**Grading: the official harness, pinned to `swebench==5.0.2`,** as a separate step after a run's agents are done.
- It runs untrusted patches under runc with network access. So it runs only on a throwaway host, and model keys are removed from that host before grading starts.
- A run can be graded again from its predictions file at any time.
- **Resolved is counted out of all 50.** Empty, invalid and errored patches are failures. An infrastructure failure in the harness is retried once, then listed, never dropped.

**Statistics:**
- The resolve rate gets a 95% bootstrap interval over tasks.
- Pairs of configs are compared with the exact McNemar test on the tasks where they differ.
- The main comparison, fixed now, is `coder-retry` against `full`. `coder` against `full` is secondary.
- With repeated runs, each run is reported on its own, with mean and range. Runs aren't pooled as if they were more tasks.

## Consequences
- Easier: isolation doesn't change; grading isn't ours to argue about; a bad task is caught before money is spent.
- Harder: derived images take disk; three test runners to maintain; the grading host has to be thrown away after use.
- Weak point: 50 tasks can only show a large difference. If `full` gains 5 tasks and loses none, the exact McNemar test gives p = 0.0625.
- Revisit if: the import check fails for a whole repo; many tasks need replacing; or a clean, maintained alternative to Verified appears.

## Interview angle
- **Q: How do you know your tests ran the patched code?** A: By default they wouldn't have. The images install the project from another path, and tests there pass or fail on the old code without any error. I link that path to the workspace and check, for every task, where the import really comes from.
- **Q: Why use a benchmark OpenAI dropped?** A: My claim is about the difference between two pipelines on the same tasks and model, not about a score. Contamination can shrink that difference, so I say so next to the number.
- **Q: Why `coder-retry` as the main baseline?** A: Otherwise a gain could come just from having three tries. That comparison isolates what the separate agents add.
