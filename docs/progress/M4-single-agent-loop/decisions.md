# M4 decisions

## Before code
- **ADR 0008** (accepted 2026-12-09): DeepSeek `deepseek-flash` through an httpx OpenAI-compatible adapter, with `deepseek-v4-pro` or a local vLLM model (Qwen, Kimi, GLM) as fallbacks; cassettes as ordered steps checked against a normalised request; time-of-day price table.

## Made while building (M4a)
| Decision | Why |
|---|---|
| Only the statuses ADR 0008 lists are retried (429, 500, 503, 504); any other 5xx fails at once with `ModelUnavailableError` | The ADR is binding; whether to add 502 is an open question for you |
| `finish_reason: aborted` is not retried (a `ModelResponseError`) | ADR 0008 lists only `insufficient_system_resource` |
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
