# M6 acceptance criteria → evidence

Local runs on 2026-12-23 at `6c4ea08` (only docs changed after it): `make lint` and `make test-fast`; every Docker test under runsc (46 passed, 2 skipped, plus `make e2e`'s 9); `make e2e`'s tests and `test_pipeline_docker.py` under runc. CI on PR #6 (`a726dde`, before the follow-up fix): `lint-and-test` and `test-gvisor` green, run 51315125798. Tests are under `orchestrator/tests/`.

| Criterion | Status | Evidence |
|---|---|---|
| ADRs accepted before the code | ✅ | `67da2b4` comes before the first code commit, `a11c294` |
| A marker in the coder's conversation reaches no tester or reviewer request | ✅ | `test_attempts.py::test_what_each_role_sees`, and attempt 2 in `::test_going_back_to_an_earlier_patch_is_not_checked_again` |
| Planner and reviewer can't write or run | ✅ | `test_attempts.py::test_read_only_roles_cannot_write`; `test_tools_unit.py::test_read_only_box_refuses_write_tools_without_touching_the_sandbox` |
| Hidden tests and gold patch reach no stage; grading only after the choice | ✅ | `test_toy_e2e.py::test_all_four_agents_solve_all_ten`, `::test_hidden_tests_and_gold_never_reach_the_agent`; `grade` runs after `select` (ADR 0003) |
| Issue, repo and agent text wrapped as data | ✅ | `test_attempts.py::test_text_from_agents_cannot_pose_as_instructions`; `test_pipeline.py::test_feedback_cannot_close_its_own_tag`; `test_prompt_wrap.py` |
| Right report for each tester scenario | ✅ | `test_pipeline_docker.py` (3 tests); `test_checks.py` (order, flaky, base failures, hangs); `test_attempts.py::test_a_patch_that_does_not_apply_is_rejected` |
| A tester's source edits or false claims don't change the report | ✅ | `test_pipeline_docker.py::test_the_tester_report_comes_from_code`; `test_attempts.py::test_only_new_test_files_of_the_tester_count` |
| Deleting or editing an existing test is caught | ✅ | `test_pipeline_docker.py::test_a_regression_is_caught_even_if_its_tests_are_gone`; `test_attempts.py::test_editing_an_existing_test_does_not_help` |
| Turn limits per session; token, cost and time limits per task | ✅ | `test_attempts.py::test_a_cut_short_coder_is_tested_but_never_approved`, `::test_a_task_budget_ends_the_task_and_submits_a_finished_attempt` |
| Each trigger starts an attempt with feedback, in the last workspace | ✅ | `test_pipeline.py::test_every_rejection_retries_until_the_last_attempt`, `::test_feedback_says_what_failed_and_stays_within_its_size`; `test_attempts.py::test_retry_gets_feedback_in_the_last_workspace` |
| Stops at `max_attempts` and at any budget | ✅ | the two tests above, and `test_which_ends_end_the_whole_task` |
| Submission policy, every case and ties | ✅ | `test_pipeline.py::test_submission_order` |
| All four configs run the toy suite; only enabled stages call the model | ✅ | `coder` and `full` in `make e2e` on both runtimes; `coder-retry` and `coder-tester` 10/10 under runc from the CLI; `test_attempts.py::test_the_coder_config_has_m5s_steps` |
| Invalid structured answers are bounded and never approve | ✅ | `test_attempts.py::test_three_invalid_reviews_stop_the_attempts`, `::test_a_failed_planner_means_no_plan`, `::test_a_tester_without_a_result_is_no_evidence_not_a_rejection` |
| Resume property test covers stages and attempts | ✅ | `test_resume_property.py::test_a_crashed_pipeline_ends_like_a_clean_one` (150 cases a run; 8 seeds passed after the last engine fix) |
| Sandbox killed in the test stage, worker killed in review | ✅ | `test_recovery_docker.py::test_a_sandbox_killed_while_code_runs_the_tests`, `::test_a_worker_killed_during_the_review_is_taken_over`, both runtimes |
| Short chaos session with `full`, nothing left | ✅ | runsc, at `f0d98d5`: 20 of 20 recovered, 8 of 8 runs passed, 0 containers and volumes left. Kills every 8–15 s. An earlier session at 3–8 s with 16 tasks failed (README). Dev check only: its report isn't in `bench/results/` |
| `make e2e` for `coder` and `full`, both runtimes; cassettes replay | ✅ | runsc 9 passed; runc 8 passed, 1 skipped (`test_toy_replay.py` included in the runsc run) |
| Paid pilot and toy run | ✅ | Approved by the human, $1.00 total cap. `full` on `deepseek-flash`, runsc: pilot 1/1 for $0.008630946 (`bench/results/toy-full-deepseek-flash-20261223-62a6ac7.json`), the other nine 9/9 for $0.065187042 (`bench/results/toy-full-deepseek-flash-20261223-62a6ac7-2.json`) |
| `make lint` and `make test` in CI | ✅ | PR #6, run 51315125798: `lint-and-test` and `test-gvisor` passed |
