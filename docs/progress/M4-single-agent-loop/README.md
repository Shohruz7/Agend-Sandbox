# M4: Single-agent loop

**Status:** done 2026-12-10 (PR #4). Evidence per acceptance criterion: [acceptance.md](acceptance.md); PR text: [pr-description.md](pr-description.md).
- **M4a** (model layer): done 2026-12-10; reviewer findings fixed.
- **M4b** (tools, coder, toy suite, traces, `make e2e`): done 2026-12-10; reviewer findings fixed; CI on GitHub pending your push.
- **M4c** (the paid toy recording run): done 2026-12-10: 10/10 solved on `deepseek-flash`, $0.018204585 by the price table (`bench/results/toy-coder-deepseek-flash-20261210-b342994.json`).

Branch `task/M4-single-agent-loop` · task file `docs/tasks/M4.md` · ADR 0008 (model abstraction and testing)

| File | What's in it |
|---|---|
| [decisions.md](decisions.md) | Decisions made while building |
| [followups.md](followups.md) | Known limits and later work |

## What changed (M4c)
- **Re-checked before spending (2026-12-10):** DeepSeek's pricing page still lists `deepseek-flash` as DeepSeek-V4.1-Flash-1017, at the prices and UTC windows in `config/prices.toml`.
- **1-task trial** (`toy-01-pagination`): solved; the re-recorded trial cost $0.001729635 (its trace, not committed). Its first recording didn't replay: `search` returned matches in a different order each run. Fixed with `rg --sort=path` and `PYTHONHASHSEED=0` in the sandbox env.
- **Recording run** at `b342994` (clean tree), under runsc with XFS volume workspaces, all calls off-peak, hard cap $1.00:
  - **10/10 solved**, $0.018204585 total by the price table, prompt `coder-v1`; every answer from `deepseek-flash`.
  - Results: `bench/results/toy-coder-deepseek-flash-20261210-b342994.json`. Cassettes: `orchestrator/tests/cassettes/toy/deepseek-flash/` (10 files, 1.6 MB).
  - Every graded test PASSED; no suspicious paths, no grading or cleanup errors; the key is in no cassette, trace or results file.
- **Replay** (`tests/e2e/test_toy_replay.py`, in `make e2e`): no key, no network (DNS and TCP fail the test), and every task's outcome, turns, tokens and cost match the results file. Checked under runsc and under runc on the VM's XFS Docker.
- **Results files** (`--out`) record the commit, dirty flag, runtime, workspace storage, image id and price-table date.

## What changed (M4b)
- **Toy image** (`tasks/toy/Dockerfile`, `make toy-image`): `python:3.12-slim` pinned by digest, plus pinned git, ripgrep and pytest. Built with no context, into Docker Desktop and the Lima VM on macOS, and in both CI jobs.
- **Toy suite** (`tasks/toy/`, `agentsandbox/toy/suite.py`): 10 tasks over 8 bug kinds. `AgentTask` (issue and repo) and `GraderTask` (hidden tests, gold patch, test ids) keep what an agent can see apart by type. The tasks are frozen before M4c.
- **Grader** (`agentsandbox/eval/toy.py`): applies the patch in a fresh sandbox, writes the hidden tests after it, and solves a task only if every `fail_to_pass` and `pass_to_pass` test reports `PASSED`. Every task is validated on both runtimes: the base repo fails and `gold.diff` solves it.
- **Tools** (`agentsandbox/tools/`): the seven tools over sandboxd.
  - Arguments are checked against the same schemas the model sees.
  - Mistakes go back to the model as tool errors; only a lost sandbox ends the task.
  - Output is cut to 16,000 characters, keeping the head and the tail.
  - The read-only subset is enforced in code.
- **Coder** (`agentsandbox/agents/`):
  - The prompt is versioned and pinned to its sha256.
  - The issue and tool output are wrapped as tagged data.
  - The loop has limits on turns, tokens, wall time and an optional cost cap.
  - Outcomes are `submitted`, `no_patch`, `limit:<kind>` and `error:model|sandbox`.
- **Traces** (`agentsandbox/trace/`): JSONL with a schema checked on every line. `TracedClient` traces every sandbox operation, and the coder's and grader's traces are separate files.
- **Runner** (`python -m agentsandbox.toy`): fake or real model, cassettes off, record or replay, an optional USD cap for the run, and a summary table.
- **`make e2e`** runs the fake model on all 10 tasks (10/10) plus the isolation, sandbox-lost and CLI tests, on both runtimes in CI. **`make dev`** runs one task. `make test` now leaves e2e out.

## Reviewer pass (M4b)
The `reviewer` subagent found 2 blocking issues, 9 should-fix and 7 nits. All are fixed, each with a test:
- **Blocking 1:** a correct fix could be graded unsolved. If the agent left a `tests/test_issue.py` or any test file that fails to import, pytest aborted collection. `test_cmd` now lists the graded files and uses `--import-mode=importlib`.
- **Blocking 2:** the leak check ran after sandboxd had stopped, and sandboxd destroys what it owns on shutdown, so the check could never fail. It now runs after each test while sandboxd is up; a deliberately leaky test fails it.
- **Should-fix:**
  - the grader resists a fake `pytest.py` and late `PASSED` lines;
  - per-task crash isolation, and the summary is always written;
  - a paid run requires `--max-usd`;
  - the runtime is in the summary;
  - unreadable files are tool errors;
  - calls cut off by the time limit are traced;
  - every client operation is traced;
  - lone surrogates can't crash a run;
  - the isolation test now really searches the prompts and traces (a one-line leak into the prompt fails it);
  - `make e2e` can't pass by skipping.

**Checked locally (2026-12-10):** `make lint`; `make test` and `make e2e` under runc on Docker Desktop and runsc in the VM, with no containers or volumes left over; `make dev`. A mutation check confirmed that the isolation test fails when hidden tests are leaked into the agent's view.

## What changed (M4a)
Package `orchestrator/src/agentsandbox/models/`:
- **`Model` protocol** (`base.py`, `types.py`): `complete(messages, tools, params) -> Response`, with provider-neutral messages, tool specs and tool calls. Each response carries usage (cache-hit input, cache-miss input, output, reasoning), cost, the price window, the model asked for and the model that answered, and every HTTP attempt.
- **Price table** (`prices.py`, `config/prices.toml`): DeepSeek `deepseek-flash` and `deepseek-v4-pro` (checked 2026-12-09 on DeepSeek's pricing page) and `fake`. Peak and off-peak windows in UTC; holidays priced as peak; a model with no entry is an error.
- **DeepSeek adapter** (`openai_compat.py`): one httpx adapter for OpenAI-compatible APIs.
  - `reasoning_content` goes back on every later assistant turn.
  - Malformed tool arguments are kept raw for the loop to report back to the model.
  - Retries: up to 5 attempts on 429, 500, 502, 503, 504, transport errors, a 300 s overall deadline per attempt, and a 200 with `insufficient_system_resource` or `aborted`. Waits use full jitter capped at 60 s, and `retry-after` is honoured.
  - Everything else is a typed error (`ModelAuthError`, `ModelBalanceError`, `ModelRequestError`, `ModelResponseError`, `ModelUnavailableError`), and each carries the attempts made.
- **Fake model** (`fake.py`): plays a JSON script of tool calls and text; running out of script, or drifting from it, is an error.
- **Cassettes** (`cassette.py`): `recording_model` and `replay_model`.
  - One file per task: an ordered list of steps, each checked against a normalised copy of the request.
  - Replay needs no key and opens no connection.
  - A mismatch names the step and the JSON path.
- **Redaction:** the key is read per attempt and never stored. Provider echoes of it, and anything key-shaped, are scrubbed from errors and logs, and tests search everything for it.

No real request to DeepSeek has been made yet; the first is M4c's 1-task trial.
