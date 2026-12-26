# M12: Issue to pull request

[Task](../../tasks/M12.md) · [decisions](decisions.md) · [follow-ups](followups.md) · [PR description, M12a](pr-description-m12a.md) · [M12b, first PR](pr-description-m12b-report.md) · [second PR](pr-description-m12b-pull-request.md)

## M12a: agent fixes (done 2026-12-24, PR #14)
- **Budgets:** $0.25 per task is the main limit, 10,000,000 tokens the backstop. The per-job cap of a paid round follows it, and so do the defaults in `eval.yml`.
- **Planner:** 15 turns. With 3 left, code tells it to hand in what it has.
- **`apply_patch`:** also takes the `*** Begin Patch` format (`tools/begin_patch.py`) and unified diffs with stray begin or end markers. It refuses patches that would lose a file, clash with a folder, or fit in several places.

| Criterion | State | Evidence |
|---|---|---|
| ADR 0007 amendment accepted before the code | done | `7b794fa` |
| Wrap-up message, same requests after a crash at any point | done | `test_attempts.py::test_a_long_planner_is_told_once_to_hand_in_its_plan`, `::test_a_planner_resumed_at_any_point_sends_the_same_requests` (every crash point, one by one) |
| Cost ends a task, cheap tokens don't | done | `test_engine.py::test_cost_budget`, `::test_many_cheap_tokens_do_not_end_a_task` |
| Patch formats; a bad patch changes nothing; paths confined | done | `test_begin_patch.py` (real git), `test_tools_docker.py::test_apply_patch_takes_the_begin_patch_format` (real sandbox) |
| Toy replay passes on a new recording | done, CI green | `make e2e`'s tests under gVisor; no prompt text changed, so no new prompt version |

Checked on 2026-12-24 under runc on Docker Desktop: `make lint`, the Rust, orchestrator and bench tests, and the e2e tests. Under gVisor in the Lima VM: the Docker-backed orchestrator tests and the e2e tests pass, the replay of the new recording included. The Rust and bench tests were not run under gVisor; CI does that. The first full run had a random failure that predates M12a ([follow-ups](followups.md)).

## The paid recording (2026-12-24)
Run by the human at `450dd86` (clean tree), under gVisor, all calls off-peak, hard cap $0.10: **10/10 solved, $0.010574634** by the price table (`bench/results/toy-coder-deepseek-flash-20261224-450dd86.json`). The cassettes in `orchestrator/tests/cassettes/toy/deepseek-flash/` are from this run, and hold no key-shaped text.

- The first recording cost $0.018204585 for the same tasks (`bench/results/toy-coder-deepseek-flash-20261210-b342994.json`). One run each, so this is not a measured saving.
- 2 of 13 `apply_patch` calls failed, both unified diffs whose context didn't match.
- **To record again:** record into an empty folder with `--cassette-dir`, since a recording never overwrites, then copy the files over. It needs the Lima VM (`ASBX_WORKSPACE=volume`).

## M12b, first half: issue to patch and report (2026-12-24, PR #15, CI green)
`agentsandbox fix <issue URL>` reads the issue, clones the repo, builds its dependency image under gVisor, checks that its tests run, runs the pipeline and writes `.runs/<run id>/report.md`. The second half adds the draft pull request.

The repo needs `.agentsandbox.toml` at its root:

```toml
python = "3.12"                  # 3.10 to 3.13
install = "pip install -e ."
test = "python -m pytest"
```

It needs Docker with gVisor (on the Mac, the Lima VM), `cargo build -p sandboxd`, `--max-usd` and `DEEPSEEK_API_KEY`. `GITHUB_TOKEN` is optional for reading a public issue.

Checked on 2026-12-24 under gVisor in the Lima VM: 868 passed and 2 skipped in the orchestrator's tests, the e2e tests passed, and `make lint` is clean. The Rust and bench tests were not rerun: no Rust or bench file changed. `sandboxd` didn't change, so `make escape` wasn't needed. **Never tried on a real GitHub repo or with a real model.**

## M12b, second half: the draft pull request (2026-12-25, PR #16, CI green)
When the evidence rule is met and `GITHUB_TOKEN` is set, the command creates a new branch with two commits (the patch, then the tester's tests, ending `[skip ci]`) and opens a draft pull request. Anything else ends in the report, with the reason.

The token: fine-grained, only the target repo, **Issues read, Contents write, Pull requests write, no Workflows**.

| Criterion | Evidence (`orchestrator/tests/fix/`) |
|---|---|
| Only with the evidence | `test_fix_report.py` |
| Draft, new branch, nothing updated or deleted | `test_fix_publish.py::test_a_draft_pull_request_on_a_new_branch` |
| Crash or timeout at every GitHub call gives one branch, one PR | `test_fix_publish.py` (crash and timeout, before and after each call) |
| No token in the run's files or the request bodies; scan before sending | `test_fix_command_gvisor.py`, `test_fix_publish.py` |
| Target CI doesn't run unreviewed code | `test_fix_publish.py` (workflow triggers) |
| Demo on a real repo | **not done: needs the human** |

Checked on 2026-12-25 under gVisor in the Lima VM: 126 tests in `tests/fix` pass and `make lint` is clean. The full run before the last fix had 908 passed, 2 skipped and 1 failed, and that failure is the one fixed. The e2e tests passed. **Only ever run against a fake GitHub.**

## Pilot after M12a (2026-12-26, GitHub run 51874350873, `full`, 5 tasks)

- 5/5 resolved by the official grader for $0.283840746 (`bench/results/m12-pilot/swebench-full-deepseek-flash-20261226-6fcf2cd.json`, commit `6fcf2cd`, gVisor).
- The same five tasks in M8's round: 3 resolved; `astropy-13977` and `django-14007` ended `budget_exceeded:tokens` (`bench/results/m8-round/`).
- Five tasks, one run: not evidence of a higher resolve rate.

## Full round after M12a (2026-12-26, GitHub run 51911978481, 50 tasks, commit `6fcf2cd`)

| Config | M8 resolved | Now resolved | M8 cost | Cost now | Newly resolved / lost |
|---|---|---|---|---|---|
| `coder-retry` | 28/50 | 33/50 | $1.7196 | $1.1222 | 6 / 1 |
| `full` | 27/50 | 40/50 | $3.4133 | $2.5419 | 15 / 2 |

- Sources: `bench/results/m12-round/` and `bench/results/m8-round/` (`comparison.md` and the results files). The last column compares the two rounds task by task.
- `full` against `coder-retry` in this round: p = 0.0654, not significant.
- No task ended `budget_exceeded`.
- One job (`full`, `sympy__sympy-21612`) failed on a Docker Hub 502 during the image pull, before any model call, and was re-run.
- **Limits of the before-and-after comparison:** M12a was designed from M8's failures on these same 50 tasks; one round each, on different days, and the model behind `deepseek-flash` may have changed.

