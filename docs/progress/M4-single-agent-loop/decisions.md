# M4 decisions

## Before code
- **ADR 0008** (accepted 2026-12-09): DeepSeek `deepseek-flash` through an httpx OpenAI-compatible adapter, with `deepseek-v4-pro` or a local vLLM model (Qwen, Kimi, GLM) as fallbacks; cassettes as ordered steps checked against a normalised request; time-of-day price table.

## Made while building (M4a)
| Decision | Why |
|---|---|
| Retried: 429, 500, 502, 503, 504, and 200s with `insufficient_system_resource` or `aborted`; any other 5xx fails at once with `ModelUnavailableError` | ADR 0008 and its 2026-12-10 amendment (502 and `aborted` added after the review) |
| A fresh `httpx.AsyncClient` per `complete()` call | A client is bound to its event loop; one TLS handshake per call is small next to model latency |
| A tool error goes to the model as `[tool error] <text>` | The OpenAI format has no error flag on tool results |
| Assistant `content` is sent as `""` when the model gave none | Accepted with and without tool calls by OpenAI-compatible APIs; `null` isn't always |
| Plain-OpenAI usage (`prompt_tokens_details.cached_tokens`) is understood too | So OpenAI, Gemini's compat endpoint or vLLM need no parser change |
| Cassettes record every 200 response, including answerless ones that get retried | Replay then reproduces the exact request sequence |
| `Response.cost_usd` is everything the call spent, answerless retried attempts included; `usage` is the answering attempt's | Those tokens may be billed, and a spending cap must not undercount |
| Every `ModelError` carries the attempts the call made | So traces record retries and spend when a call fails, not only when retries run out |
| A price-table typo is caught when the adapter is built | Finding out after a paid call would lose its answer |
| A usage count that's missing is derived from `prompt_tokens`; counts that don't add up are an error | Never undercount input |
| Replay skips retry waits but keeps the retry logic | A recorded answerless 200 is retried in replay exactly as it was live |
| Each cassette step stores when it was recorded; replay prices calls at that time | Replayed cost then matches the recording, so a USD cap stops at the same point |
| Replay normalises both the recorded and the live request with today's rules; the stored hash only checks the file wasn't edited | Changing a rule later doesn't break old cassettes (re-recording costs money) |
| The recorder drops `content-encoding`, `content-length` and `transfer-encoding` from responses it hands on | It has already decoded the body; httpx would otherwise decode it again (a gzip reply crashed the first version) |
| The adapter takes `require_key=False` only from `replay_model` | Replay has no key in CI; any real transport still needs one |
| Key-shaped strings (`sk-` + 8 or more characters) are scrubbed from errors and logs, not only our own key | A provider may echo some other key back |
| The no-network guard in tests blocks `connect`, DNS and `create_connection`, not `socket.socket` | Replacing `socket.socket` breaks the event loop's own self-pipe |

## Reviewer pass (M4a)
The `reviewer` subagent found 1 blocking issue (recording a gzip reply crashed), 13 should-fix and 9 nits. I fixed all of them except the four kept as follow-ups (`followups.md`), with a test for each fix; the rows above cover the ones that changed behaviour.

## Made while building (M4b)
| Decision | Why |
|---|---|
| Outcomes add `error:model` and `error:sandbox` to the task file's `submitted`, `no_patch`, `limit:<kind>`; `ended_by` (`submit`, `stopped`, `limit`, `error`) is recorded separately | A failed model call or a lost sandbox is neither a limit nor a choice of the model |
| The patch is captured and graded whatever the outcome | As SWE-bench does: a fix made before a limit hit still counts |
| A text-only reply gets one nudge; a second one in a row ends the loop | Read from `message.tool_calls`, never `stop_reason` (M4a follow-up) |
| Token limit counts every attempt that reported usage | Answerless retried attempts may be billed |
| `pass_to_pass` tests are graded too | SWE-bench style: a fix that breaks other tests doesn't count |
| The grader runs pytest with `--noconftest`, writes hidden tests after the patch, and flags patches touching test config or `hidden_tests/` | A patch can't replace the hidden tests or easily fake results; the official grader covers SWE-bench (M7) |
| The coder's trace (`<task>.jsonl`) and the grader's (`<task>.grade.jsonl`) are separate files | The grader writes hidden tests; the agent-side trace must contain nothing of them |
| `TracedClient` shares the wrapped client's connection and overrides its operations | `sandbox()` and its lease heartbeat are then traced too: nothing can bypass the trace |
| Tool output in traces: only its size; arguments cut to 2,000 characters with length and sha256 | Traces stay small but can prove what was sent |
| `make test` excludes e2e tests; `make e2e` is its own CI step on both runtimes | Clear failure attribution; e2e runs once per job |
| The toy image is built from stdin with no build context | Hidden tests and gold patches never even reach the Docker daemon |
| apt packages in the toy image are pinned to exact Debian versions | Reproducible; a Debian point release that drops a version breaks the build loudly (then bump the pin) |
| `fake_script.json` sits next to each task, its fix written independently of `gold.diff` | `make e2e` needs it outside `tests/`; a scan for the gold text can't be fooled by the fake model |
| Tool paths may be given as `/workspace/...`; any other absolute path or `..` is a tool error before any exec | Models often use absolute paths; sandboxd also confines the files API |
| `run` marks a non-zero exit as a tool error | The task file: failed commands go back as tool errors |
| `deepseek-v4-pro` added as a provider config next to `deepseek-flash` | ADR 0008's first fallback is then one runner flag |
| The grader runs only the files `test_cmd` names, with the `pytest` console script, `-o pythonpath=.` and `--import-mode=importlib` | An agent's stray or broken test file can't abort collection; a repo-root `pytest.py` or `sitecustomize.py` isn't on the path when Python starts |
| Only the last short-summary block is parsed; an id reported twice is `CONFLICT` (not passed) | A line printed later by the code under test can't overwrite a real FAILED |
| New top-level modules, `pytest.py`, `_pytest/`, `*.pth`, `site/usercustomize.py` are flagged as suspicious | Import tricks are visible in results, not blocked (official grader in M7) |
| One task's unexpected exception is `error:internal`; the run goes on; `summary.json` is written after every task | A bug must not end a paid run or lose its summary |
| A paid run refuses to start without `--max-usd` | The task file requires a hard cap for the recording run |
| The leak check runs after each test while sandboxd is up | sandboxd destroys what it owns on shutdown, so checking afterwards hides leaks |
| A destroy that fails after the loop ended and the patch was captured is `cleanup_error`, not an outcome change | The agent's work isn't relabelled by an infrastructure hiccup; the error is still recorded |

## Made during M4c
| Decision | Why |
|---|---|
| `search` runs `rg --sort=path`; the sandbox env sets `PYTHONHASHSEED=0` | Tool output must be identical run to run, or recorded requests stop matching (the trial's first cassette failed on rg's parallel order) |
| Replay requires the workspace storage it was recorded on (XFS volume); the replay test skips on tmpfs (runc on macOS) and runs in CI | A `find` the model ran lists files in the filesystem's own order, which differs between tmpfs and XFS |
| The trial cassette was re-recorded once after the fix ($0.001729635) and replaced by the full run's recording | The full run records all 10 tasks with one run id and one results file |
| Hard cap $1.00 for the recording run (not $3) | The trial projected about $0.02 off-peak for all 10 |

