# M4 decisions

## Before code
- **ADR 0008** (accepted 2026-12-09): DeepSeek `deepseek-flash` through an httpx OpenAI-compatible adapter, with `deepseek-v4-pro` or a local vLLM model (Qwen, Kimi, GLM) as fallbacks; cassettes as ordered steps checked against a normalised request; time-of-day price table.

## Made while building (M4a)
| Decision | Why |
|---|---|
| Every 5xx is retried, not only 500/503/504 | 502 from a gateway is as transient as 503; 4xx stays non-retryable |
| A fresh `httpx.AsyncClient` per `complete()` call | A client is bound to its event loop; one TLS handshake per call is small next to model latency |
| A tool error goes to the model as `[tool error] <text>` | The OpenAI format has no error flag on tool results |
| Assistant `content` is sent as `""` when the model gave none | Accepted with and without tool calls by OpenAI-compatible APIs; `null` isn't always |
| Plain-OpenAI usage (`prompt_tokens_details.cached_tokens`) is understood too | So OpenAI, Gemini's compat endpoint or vLLM need no parser change |
| Cassettes record every 200 response, including answerless ones that get retried | Replay then reproduces the exact request sequence |
| Replay skips retry waits but keeps the retry logic | A recorded answerless 200 is retried in replay exactly as it was live |
| Replay prices calls at replay time | Cost in replay isn't a measurement; the recording run's results file is the source for spend |
| The adapter takes `require_key=False` only from `replay_model` | Replay has no key in CI; any real transport still needs one |
| Key-shaped strings (`sk-` + 8 or more characters) are scrubbed from errors and logs, not only our own key | A provider may echo some other key back |
| The no-network guard in tests blocks `connect`, DNS and `create_connection`, not `socket.socket` | Replacing `socket.socket` breaks the event loop's own self-pipe |
