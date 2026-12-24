# M8: Experiments

E1 and E2 run on GitHub runners (ADR 0012). One round of `coder-retry` and `full` on 50 tasks: 28/50 against 27/50, not significant. Numbers and method: [benchmarks](../../benchmarks.md) E1 and E2. Choices made along the way: [decisions](decisions.md).

## What was built
- `.github/workflows/eval.yml`: plan, one agent job per (config, task) holding the key, grading without it, merge.
- `eval/round.py` (matrix and spending limit, key scan, grading groups, merge) and `eval/compare.py` (McNemar, cost, reviewer signals).
- Run it: Actions → eval → Run workflow, then approve the `paid-eval` environment. A dead job: "Re-run failed jobs".

## Not met
- **Every config has a complete run:** only `coder-retry` and `full` (human's choice, to keep the cost near $5).
- **The fake model on all 50 tasks:** rehearsals ran a few tasks only.
- **Spend:** $5.13 for the round plus $0.2448 for the pilot, about $5.38 in total, slightly over the $5 limit, as the human accepted.

## Follow-ups
- `full` ran out of tokens on every task it failed; the planner used over a third of them. Worth trying a tighter planner before a bigger budget (a new round, after a new freeze).
- Run `coder` and `coder-tester`, and a second round.
- `apply_patch` still rejects the patch format the model tries first.
- Admin bypass is still on for the `paid-eval` environment; ADR 0012 asks for it off (human: Settings → Environments → paid-eval).
