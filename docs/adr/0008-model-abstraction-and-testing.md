# 0008. Model abstraction and testing without paid calls

Status: accepted
Date: 2026-12-09

## Context
M4 puts a real model in the loop for the first time (SPEC §6.7, §14). The orchestrator needs one way to call models that:
- reports tokens and **cost** for every call, so budgets (M5) and E2 (cost per resolved task, SPEC §12.2) rest on real accounting;
- survives rate limits and server errors without hiding them;
- lets every test, CI job and chaos run go through the full pipeline **without a paid call** (AGENTS.md), deterministically;
- lets one real run be recorded once and replayed in CI.

Constraints:
- **The provider is DeepSeek** (your choice, 2026-12-09). Its API is OpenAI-compatible: `POST https://api.deepseek.com/chat/completions`, bearer key. The SPEC already wants an OpenAI-compatible adapter (§5, §6.7), so this adapter serves DeepSeek now and OpenAI, Gemini's compat endpoint or vLLM later through config.
- **DeepSeek specifics** (from api-docs.deepseek.com, read 2026-12-09):
  - Models: `deepseek-flash` and `deepseek-v4-pro`, both with tool calling and a 1M context.
  - Prices depend on the time of day: peak rates are 01:00–04:00 and 06:00–10:00 UTC on weekdays, off-peak rates are half, and Chinese public holidays are off-peak. Input is split into cache hit and cache miss (DeepSeek caches prompt prefixes automatically). The usage object has `prompt_cache_hit_tokens`, `prompt_cache_miss_tokens`, `completion_tokens` and `completion_tokens_details.reasoning_tokens`.
  - Thinking mode is on by default (effort `high`). **With tools, `reasoning_content` must be sent back in every later request, or the API returns 400.**
  - 429 means over the concurrency limit; the docs don't mention `retry-after`. 500 and 503 are "retry shortly". While a request waits, the server sends empty lines to keep the connection open, and closes it after 10 minutes without starting.
  - `tool_choice` `required` or a named tool returns 400 in thinking mode.
- **Agent requests aren't byte-identical between runs.** Tool output carries pytest timings, temp paths and similar noise, and each request contains all earlier tool output.
- **One developer:** the model layer must stay small, and each provider quirk must live in one place.

## Options
### A. How to call the provider
1. **httpx directly** (already a dependency). The adapter builds the request and parses the response itself.
   - Pros: no new dependency; one retry policy of our own, unit-tested with a fake clock, the same for every adapter; tests and cassettes plug in through `httpx.MockTransport`; DeepSeek-only fields (`thinking`, `reasoning_content`, the cache-hit counts) are plain JSON, with no `extra_body` workarounds.
   - Cons: we write the request and response types, the retry loop, and handle keep-alive empty lines ourselves.
   - Cost to switch later: low. It's one adapter module behind the `Model` protocol.
2. **The official `openai` Python SDK with `base_url` set to DeepSeek.**
   - Pros: typed responses; retries with backoff built in.
   - Cons: a new dependency; DeepSeek fields through `extra_body` and untyped extras; the retry behaviour is the SDK's, harder to test deterministically; cassettes still need transport injection.
   - Cost to switch later: low, behind the same protocol.

### B. How cassettes match requests
1. **Exact hash of the full request** (the SPEC's "request hash → response").
   - Pros: simplest; any change is caught.
   - Cons: pytest's `in 0.03s` changes the hash, so replay misses on noise and the cassette is useless in CI.
2. **Exact hash of a normalised request.** Durations, temp paths, timestamps and ids are replaced by placeholders before hashing.
   - Pros: survives known noise.
   - Cons: an unknown kind of noise still means a miss with no hint about where; a lookup by hash can also return a response recorded for a different point in the run if two requests normalise the same.
3. **An ordered list per task, each step checked by its normalised hash.** Replay serves the task's steps in order. Each step stores the normalised request, and replay compares it with the live request.
   - Pros: the order of calls is part of what's checked; a mismatch names the step and shows the first differing message, so drift is visible; known noise is handled by B2's normalisation.
   - Cons: a run that legitimately takes a different path (a changed prompt) can't reuse the cassette; it has to be re-recorded, which costs money.
   - Cost to switch later: low; a cassette file format with a version field.

### C. Which DeepSeek model
1. **`deepseek-v4-pro`** (DeepSeek-V4-Pro-0813): peak $0.044 / $1.32 / $3.96 per 1M tokens (input cache hit / input cache miss / output); off-peak half.
   - Pros: DeepSeek's top-priced model, probably stronger on hard multi-step fixes (not measured here).
   - Cons: 3.3–7.3× Flash's per-token rates (4.4× for cache-miss input, 3.3× for output). Most spend is output tokens, so the whole project would cost several times more. An older release than Flash.
2. **`deepseek-flash`** (DeepSeek-V4.1-Flash-1017): peak $0.006 / $0.3 / $1.2 per 1M tokens; off-peak half.
   - Pros: much cheaper, so the M8 matrix (4 configs × 50 tasks, ideally repeated) stays affordable; DeepSeek's newer release; a higher concurrency limit (2500 against 500).
   - Cons: may be weaker on hard multi-step fixes than Pro (not measured here). `deepseek-flash` is an alias that DeepSeek has already moved once to a newer model, so the model behind it can change between runs.

## Decision
- **A1: httpx directly**, one `OpenAICompatible` adapter configured per provider (base URL, model, key variable, provider extras). DeepSeek is its first configuration. The deciding reasons: the SPEC asks for our own retry policy with backoff and jitter, and testing it deterministically is easier when we own it; and no new dependency is needed.
- **B3 with B2's normalisation:** one cassette file per task (`orchestrator/tests/cassettes/<suite>/<task>.json`), an ordered list of steps. Replay fails on a mismatch by default, naming the step and showing the first differing message. A `--cassette-drift=warn` option is for local investigation only. The deciding reason: replay must survive timing noise, and real drift must still fail loudly.
- **C2: `deepseek-flash`** (your choice, 2026-12-09), thinking mode on at effort `high` (the default), for the toy recording and the M8 experiments. The deciding reason is cost over the whole project: the experiments measure what the pipeline's stages add, not the best possible solve rate (SPEC §3 non-goals), so a cheaper capable model buys more repeats and tighter statistics.
  - Because the alias can move, every results file records the `model` field DeepSeek returns in each response, along with the id we asked for. Cassettes and E1 configs compared against each other must share that returned model; a mismatch is reported, not averaged over.
  - Fallbacks, in order, if cost or quality becomes a problem: `deepseek-v4-pro` (a config change), or an open-weights model (Qwen, Kimi or GLM) served by vLLM on our own GPU host through the same `OpenAICompatible` adapter. A local model has no per-token price, so its entry in the price table records $0 with a note, and the GPU host's cost is reported separately in the results.

**The `Model` protocol** (`agentsandbox/models/`):
- `complete(messages, tools, params) -> Response`, async.
- `Response` has the assistant message (text, tool calls, `reasoning_content`), `stop_reason` (normalised: `end_turn`, `tool_calls`, `max_tokens`, `content_filter`), usage (cache-hit input, cache-miss input, output, reasoning), `cost_usd`, the price window used, and latency.
- Messages are our own small types, converted to the provider's format only in the adapter. `reasoning_content` is kept on assistant messages and sent back on every later request, because DeepSeek requires it with tools.
- `tool_choice` is always `auto`; forcing a tool is a 400 in thinking mode. The coder is told in its prompt to finish with `submit`.

**Cost and the price table** (`orchestrator/config/prices.toml`):
- One entry per model: provider, currency, `checked` date, source URL, and rates per window (`input_cache_hit`, `input_cache_miss`, `output`, per 1M tokens).
- A per-provider schedule for the peak windows, in UTC.
- The window is chosen by the request's **start time**. DeepSeek's docs don't say whether start or finish decides, so this is an assumption.
- **Chinese public holidays are treated as peak.** We don't keep a holiday calendar, so the computed cost can only be too high, never too low, which is the safe direction for a spending cap.
- Reasoning tokens are billed as output: DeepSeek reports them inside `completion_tokens`.
- A model with no entry is an error, never $0.
- Results files copy the price table they used, so a later price change never alters old results.
- After the recording run, the computed total is compared once with DeepSeek's billing page, and the difference is written in the M4 decisions file.

**Retries and timeouts:**
- Retried: 429, 500, 503, 504, connection errors, and the per-call deadline.
- Also retried: a 200 response with `finish_reason` `insufficient_system_resource`. DeepSeek returns that as a normal response, but it carries no answer.
- At most 5 attempts. Exponential backoff from 1 s, doubling to a 60 s ceiling, with full jitter.
- A `retry-after` header is honoured if one comes (up to the ceiling), although DeepSeek's docs don't promise one.
- Not retried, raised as typed errors: 400, 401, 402 (out of balance), 422. They need a person.
- Every attempt is logged and traced, with its status and wait.
- The deadline per attempt is 300 s overall, not per read. DeepSeek's keep-alive empty lines would otherwise reset a read timeout forever.

**Keys and redaction:**
- `DEEPSEEK_API_KEY` is read from the environment by the adapter, at the moment it builds a request. It's never stored in a config object that gets logged, traced or written to a results file.
- Cassettes store the normalised request body and the response body, never headers.
- The redaction test plants a fake key and searches logs, traces, cassettes and error messages for it.

**Fake model:** `FakeModel(script)` returns scripted responses in order: tool calls or text, with usage numbers so cost code is exercised. It costs $0 under a price entry for `fake`. A script that runs out raises an error naming the task and the step. Scripts live next to the toy tasks they solve.

**Normalisation for cassette checks** (applied only to the copy that's compared, never to what the model sees):
- durations (`0.03s`, `1.2 seconds`);
- temp paths;
- hex ids of 12 characters or more;
- ISO timestamps.

Each rule has a unit test with a real pytest output sample.

## Consequences
- **Easier:**
  - every test, `make e2e` and the chaos runs in M5 cost nothing and are deterministic;
  - adding OpenAI, Gemini's compat endpoint or vLLM is a config entry plus tests;
  - cost per call is known and capped from the first real run.
- **Harder:**
  - we maintain the provider's request and response mapping and the retry loop;
  - a prompt or tool change means re-recording cassettes, which costs money (small for the toy suite, more once SWE-bench tasks are recorded);
  - time-of-day pricing makes the cost of the same run depend on when it ran. Results record the window per call, so this is visible and not hidden.
- **Revisit if:**
  - DeepSeek changes its API in a way the adapter can't absorb;
  - the toy run shows `deepseek-flash` can't reach 7/10, or the M7 cost pilot projects more than we want to spend; then the fallbacks above;
  - DeepSeek moves the `deepseek-flash` alias to a new model in the middle of M8;
  - cassette drift turns out to be common even after normalisation;
  - a second real provider is added and its quirks don't fit the one adapter.

### Amendment 2026-12-10 (M4a review: two more retryable failures), accepted
The retry list above missed two failures that are transient, not something a person must fix:
- **HTTP 502** (bad gateway): a proxy or load balancer in front of the provider failed to reach it. It's as transient as 503, and an OpenAI-compatible endpoint behind a gateway (vLLM, a hosted proxy) returns it routinely.
- **A 200 with `finish_reason` `aborted`**: DeepSeek lists it as a request ended early on its side. Like `insufficient_system_resource`, it carries no usable answer.

Both are now retried under the same policy (5 attempts, full-jitter backoff, tokens of the failed attempt counted in the call's cost). Every other 5xx still fails at once with `ModelUnavailableError`, and the 4xx rules are unchanged.

### Amendment 2026-12-10 (M5a: replay by turn, for resume), accepted
B3 said replay serves a task's steps in order. A durable task (ADR 0003) can crash and resume mid-turn, and then asks again for a turn it was already served, so order of arrival no longer identifies the step. What changes:
- **The fake model and cassette replay pick a step by turn:** the number of assistant messages in the request. A crash-free run asks for turns in order, so it gets exactly what B3 gave it, and M4's cassettes replay unchanged (checked in `make e2e`).
- **A recorded retry within one turn** (several steps for the same turn) is still served in order inside that turn.
- **Replay is complete when every recorded step was served at least once,** instead of exactly once in sequence: a resumed turn may be served twice.
- **Unchanged:** each step is still checked against its normalised request, and a mismatch still fails with the step and the first differing message.

## Interview angle
- **Q: Why not just use the provider SDK?** A: The SPEC needs one retry and cost policy across providers that I can test with a fake clock, and every OpenAI-compatible endpoint has small differences (DeepSeek's `reasoning_content`, its cache-hit usage fields). Owning a thin httpx adapter kept those in one tested module with no new dependency. Swapping in an SDK later is one module behind the protocol.
- **Q: How do you test an LLM agent without paying for calls, and without the test lying to you?** A: Two layers. A scripted fake model drives the full pipeline in CI, which proves the plumbing. Recorded cassettes from one real run prove the real model's path replays. Cassettes are a list per task, served by turn (so a crashed and resumed task replays too), each step checked against a normalised copy of the request, so timing noise doesn't break replay, and a real change (prompt, tools, model) fails with a diff instead of silently serving a stale answer.
- **Q: How do you know what a run cost?** A: Every response's usage is priced from a dated, versioned price table: DeepSeek's cache-hit and cache-miss input rates, output, and its peak and off-peak windows. Unknown models are an error. Holidays count as peak, so the estimate can only be high. The results file copies the table, and the first real run was checked against the provider's billing page.
- **Q: Why run the experiments on a cheap model rather than a frontier one?** A: The project measures what independent tester and reviewer stages add, not the best possible solve rate. A cheaper model that can still fix real bugs pays for more tasks and repeats, which is what makes a paired McNemar test meaningful. The adapter is provider-neutral, so a stronger or local model is one config entry away if the results call for it.
