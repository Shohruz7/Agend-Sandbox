# M8 decisions

Self-approved under the rules the human wrote on 2026-12-23 (`~/dev/asbx-rules.md`).

- **ADR 0012 accepted** after checking it against SPEC §8.1 and §12, and ADRs 0007 and 0009. It replaces the EC2 host for E1 and E2 only.
- **Task file:** approved by the human.
- **Plan:** `eval/round.py` (the steps of a round: matrix, job check, key scan, grading, merge), `eval/compare.py` (statistics across results files), `.github/workflows/eval.yml`. Both modules are standard library only.
- **The reviewer's `reasons` is optional** in `submit_review`, and the prompt says so (`reviewer-v2`). `request_changes` without a reason is still refused.
- **The `apply_patch` description is unchanged.** Any change to it, or to what it accepts, breaks the recorded toy replay that CI runs, and re-recording is a paid call. Asked of the human with the pilot, before the freeze.
- **Approval metrics are about the submitted patch only.** Only it is graded, so precision and recall can't be measured per reviewer verdict.
- **The workflow also runs on pushes to `task/**` branches, with the fake model only,** so it can be rehearsed before it is on `main`.
- **Money (human, 2026-12-23): "cap it", "a few dollars is fine".** Read as $5 for all paid runs together, pilot included. The workflow refuses a round whose jobs could together exceed its limit. Going above $5 needs a new OK.
- **Review changed one rule of ADR 0012:** the merge no longer refuses a second result after a final one. The first result stands and the later one counts as lost spend. Refusing made a round unmergeable whenever a finished job failed afterwards; the fixed rule still leaves nothing to pick.

## Pilot (2026-12-24, GitHub run 51482346056, `full`, 5 tasks, $0.24478578)
- 2 resolved, 2 `stalled`, 1 `no_patch`. No output was cut off by the model, no test run was killed, gVisor throughout.
- **Retuned:** no-progress limit 15 to 30, planner and reviewer turns 15 to 25, tester 25 to 40 (ADR 0007 amendment).
- **`apply_patch` stays as it is.** Its failures were recovered from, and changing it needs a paid re-recording.
- **Scope (human, 2026-12-24): only the main comparison,** `coder-retry` against `full`, one round, about $5 and maybe slightly over. `coder` and `coder-tester` are not run, so the criterion that every config has a complete run stays unmet.
- **Freeze:** the merge commit of PR #12. Per-job cap $0.25, so 100 jobs could cost $25 at most; the hard bound is the DeepSeek balance.

## Round (2026-12-24, GitHub run 51531195397, freeze `142771c`)
- Every job succeeded on the first attempt. $5.132917782, no lost spend.
- The human copied the artifacts into `bench/results/m8-round/` and `m8-pilot/`; the session may not write there.
- Open deviation from ADR 0012: admin bypass on `paid-eval` is still on. Turning it off is the human's.
