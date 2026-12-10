# PR: M4 single-agent loop

## Summary
A coder agent, run by orchestrator code through a model protocol and sandboxd tools, fixes small Python bugs end to end:
- It solved **10/10 toy tasks with DeepSeek `deepseek-flash`**, for **$0.018204585** by the price table (`bench/results/toy-coder-deepseek-flash-20261210-b342994.json`).
- The run is recorded as cassettes. CI replays it with no key and no network, under runc and gVisor, and gets the same outcomes, turns, tokens and cost.
- The whole loop also runs free with a scripted fake model (`make e2e`, `make dev`).
- Every model call, tool call and sandbox operation is traced to JSONL.

## Changes
- **ADR 0008** (model abstraction and testing), accepted before any model code, plus a 2026-12-10 amendment (retry 502 and `aborted`).
- **Model layer** (`orchestrator/src/agentsandbox/models/`):
  - the `Model` protocol and typed errors;
  - a time-of-day price table (`config/prices.toml`);
  - one httpx adapter for OpenAI-compatible APIs (DeepSeek), with retries, backoff and `retry-after`;
  - the scripted fake model;
  - cassettes: an ordered list of steps per task, each checked against a normalised request;
  - key redaction everywhere.
- **Tools** (`tools/`): `read_file`, `write_file`, `apply_patch`, `run`, `search`, `list_dir`, `submit`.
  - Arguments are checked against JSON schemas, and paths are confined to the workspace.
  - Tool errors go back to the model; only a lost sandbox ends a task.
  - Output is cut to its head and tail, and a read-only subset is enforced in code.
- **Coder** (`agents/`):
  - The prompt `coder-v1` is pinned to its sha256.
  - The issue and tool output are wrapped as tagged data.
  - Limits on turns, tokens, wall time and an optional USD cap.
  - Outcomes `submitted`, `no_patch`, `limit:*` and `error:model|sandbox|internal`.
- **Toy suite** (`tasks/toy/`):
  - a pinned toy image, built with no build context;
  - 10 tasks covering 8 bug kinds, each validated on both runtimes;
  - `AgentTask` and `GraderTask` are separate types, so hidden tests can't reach the agent.
- **Grader** (`eval/toy.py`):
  - applies the patch in a fresh sandbox and writes the hidden tests after it;
  - runs only the graded files;
  - trusts only pytest's final summary, and counts a test reported twice as not passed;
  - flags import tricks.
- **Traces** (`trace/`):
  - a schema checked on every line;
  - `TracedClient` traces every public client operation, and a test fails if one is ever left untraced;
  - the coder's and grader's traces are separate files.
- **Runner** (`python -m agentsandbox.toy`): fake or real model, cassettes off, record or replay, a USD cap required for paid runs, results file via `--out`, crash isolation per task.
- **Make and CI:** `make toy-image`, `make e2e` (fake 10/10, isolation, failure paths, cassette replay) and `make dev`. `make test` leaves e2e out. CI builds the toy image and runs `make e2e` in both jobs.

## How it was tested
- **Unit tests** cover the price windows and cost maths, the adapter and retries against mock transports, cassettes, the fake model, tool validation and truncation, the coder loop's limits and outcomes, the trace schema, the grader's parser and the runner's checks.
- **Docker tests** under runc and runsc cover:
  - every tool, including its error paths;
  - key isolation from the sandbox;
  - toy task validation (the base repo fails, the gold patch solves it);
  - grader tricks: a stray broken test file, a fake `pytest.py`, a late `PASSED` line.
- **End-to-end:**
  - the fake model solves 10/10, with trace coverage checked;
  - information isolation is checked, and was mutation-tested: a single leaked line fails it;
  - a sandbox destroyed mid-task ends cleanly;
  - an orchestrator crash in one task doesn't end the run;
  - the command-line runner works;
  - the cassette replay matches.
- **Leaks** are checked after every test while sandboxd is still running.
- **Paid run:** a 1-task pilot first (it found and fixed a replay non-determinism), then all 10 tasks under a $1.00 cap, from a clean commit, under gVisor.
- **CI on PR #4** (run 48528718703): both jobs green, and `make e2e` ran 7 of 7 with no skips in each.

## Acceptance criteria
All 17 met; evidence per criterion in [acceptance.md](acceptance.md).

## Things to review closely
1. **`orchestrator/src/agentsandbox/eval/toy.py`**: what counts as solved. `parse_statuses` reads only the last summary block and marks duplicate ids `CONFLICT`. Read it with `tasks/toy/*/meta.toml` `test_cmd` (graded files only, console-script pytest, `-o pythonpath=.`).
2. **`orchestrator/src/agentsandbox/agents/coder.py`** (`run_loop`, `solve`): how limits are checked, how every tool call gets its result before the next model call, how outcomes are chosen, and why a failed destroy after a captured patch is `cleanup_error` rather than a relabel.
3. **`orchestrator/src/agentsandbox/tools/toolbox.py`** (`_dispatch`): which failures go back to the model as tool errors and which end the task (`SandboxFailure`, after the `_alive()` probe).

## Known limits
In [followups.md](followups.md):
- The model's habit of sending OpenAI-format patches first.
- Code the hidden tests import still runs in pytest's process.
- A call cut off by the time limit may be billed without its usage being known.
- Cassettes depend on the XFS workspace.
- 10/10 says nothing about SWE-bench difficulty.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
