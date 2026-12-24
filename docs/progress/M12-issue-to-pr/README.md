# M12: Issue to pull request

[Task](../../tasks/M12.md) · [decisions](decisions.md) · [follow-ups](followups.md) · [PR description, M12a](pr-description-m12a.md)

## M12a: agent fixes (built; the paid recording is left)
- **Budgets:** $0.25 per task is the main limit, 10,000,000 tokens the backstop. The per-job cap of a paid round follows it, and so do the defaults in `eval.yml`.
- **Planner:** 15 turns. With 3 left, code tells it to hand in what it has.
- **`apply_patch`:** also takes the `*** Begin Patch` format (`tools/begin_patch.py`) and unified diffs with stray begin or end markers. It refuses patches that would lose a file, clash with a folder, or fit in several places.

| Criterion | State | Evidence |
|---|---|---|
| ADR 0007 amendment accepted before the code | done | `7b794fa` |
| Wrap-up message, same requests after a crash at any point | done | `test_attempts.py::test_a_long_planner_is_told_once_to_hand_in_its_plan`, `::test_a_planner_resumed_at_any_point_sends_the_same_requests` (every crash point, one by one) |
| Cost ends a task, cheap tokens don't | done | `test_engine.py::test_cost_budget`, `::test_many_cheap_tokens_do_not_end_a_task` |
| Patch formats; a bad patch changes nothing; paths confined | done | `test_begin_patch.py` (real git), `test_tools_docker.py::test_apply_patch_takes_the_begin_patch_format` (real sandbox) |
| Toy replay passes on a new recording | **not done: needs the paid run below** | no prompt text changed, so no new prompt version |

Checked on 2026-12-24 under runc on Docker Desktop: `make lint`, the Rust, orchestrator and bench tests, and the e2e tests. Under gVisor in the Lima VM: the Docker-backed orchestrator tests and the e2e tests pass, except the replay test, as expected until the recording below. The Rust and bench tests were not run under gVisor; CI does that. The first full run had a random failure that predates M12a ([follow-ups](followups.md)).

## The paid recording (human)
Until it is done, `test_toy_replay` fails in CI: 9 of the 10 old recordings no longer replay (checked under gVisor), because a failed `apply_patch` in them is answered differently now. Commit everything first, so the results file names a clean commit. Needs the Lima VM, not Docker Desktop, and `DEEPSEEK_API_KEY` in the shell.

```
make vm-up && make toy-image && cargo build -p sandboxd
export DOCKER_HOST=unix://$HOME/.lima/asbx-gvisor/sock/docker.sock ASBX_TEST_RUNTIME=runsc ASBX_WORKSPACE=volume
cd orchestrator
uv run python -m agentsandbox.toy --spawn-sandboxd --model deepseek-flash --cassette record \
  --cassette-dir ../.runs/m12a-cassettes --max-usd 0.10 --out ../bench/results
cp ../.runs/m12a-cassettes/*.json tests/cassettes/toy/deepseek-flash/
cd .. && make e2e RUNTIME=runsc
```

If it stops early, delete `.runs/m12a-cassettes` before trying again: a recording never overwrites. Then commit the cassettes and the new results file, unchanged.
