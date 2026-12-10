# M4: Single-agent loop

**Status:** in progress.
- **M4a** (model layer): done 2026-12-10; reviewer findings fixed.
- **M4b** (tools, coder, toy suite, traces, `make e2e`): not started.
- **M4c** (the paid toy recording run): not started; needs your OK after a 1-task trial.

Branch `task/M4-single-agent-loop` · task file `docs/tasks/M4.md` · ADR 0008 (model abstraction and testing)

| File | What's in it |
|---|---|
| [decisions.md](decisions.md) | Decisions made while building |
| [followups.md](followups.md) | Known limits and later work |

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
