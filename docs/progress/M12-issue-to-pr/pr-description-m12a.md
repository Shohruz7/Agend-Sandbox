M12a: agent fixes from M8's findings

## What
- **Budgets:** $0.25 per task is the main limit; tokens (10,000,000) are a backstop. `eval.yml`'s default caps follow.
- **Planner:** 15 turns, was 25, and a message to hand in the plan when 3 are left.
- **`apply_patch`:** takes the `*** Begin Patch` format and diffs with stray markers.
- **Docs:** the M12 task file, and ADR 0007's amendment on why conversations are not shortened.

## Review closely
- `tools/begin_patch.py`, `_update` and `_find`: where a change lands. A wrong place would be reported as a success.
- `tools/toolbox.py`, `_path_clash`: what git would only notice half way through writing.
- `workflow/session.py`, `apply_turn`: the wrap-up message has to be the same after a resume.

## Tested
`make lint`; Rust, orchestrator, bench and e2e tests under runc; the orchestrator's Docker-backed and e2e tests under gVisor too, with the toy replay. Details: [progress](docs/progress/M12-issue-to-pr/README.md).

## Recording
The toy cassettes were recorded again, because `apply_patch` now answers differently: 10/10 solved, $0.010574634 (`bench/results/toy-coder-deepseek-flash-20261224-450dd86.json`). This says nothing about the SWE-bench solve rate.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
