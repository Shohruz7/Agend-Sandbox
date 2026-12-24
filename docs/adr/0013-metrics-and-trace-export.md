# 0013. Metrics and trace export

Status: accepted
Date: 2026-12-23

## Context
SPEC §9 asks for Prometheus metrics from `sandboxd` and the orchestrator, and optional OpenTelemetry export. Three facts shape how:
- `sandboxd` listens on a unix socket by default (ADR 0002), which Prometheus can't scrape.
- Orchestrator workers are separate, short-lived processes that chaos runs kill. Counts in their memory would be lost or counted twice.
- The run store (ADR 0004) and the JSONL traces already record almost everything, durably.

It is one developer on one host, so there should be little to run and few dependencies.

## Options

### How Prometheus reaches `sandboxd`
1. **A second, opt-in listener that serves only `/metrics`, on loopback.** Pros: the API socket stays as it is; nothing new is exposed by default. Cons: any local user can read the counts. Switching later: cheap, one flag.
2. **Scrape through the API's TCP mode.** Pros: no new code. Cons: moves the whole API off the unix socket and hands Prometheus the token that can run commands.
3. **A proxy from TCP to the unix socket.** Pros: no change to `sandboxd`. Cons: one more process, and it forwards the whole API unless configured carefully.

### Rust metrics
1. **`prometheus-client`,** the Prometheus project's Rust client. Pros: typed labels, histograms and correct text output. Cons: a new dependency.
2. **`metrics` with `metrics-exporter-prometheus`.** Pros: short macros. Cons: two crates and a global recorder, which makes tests share state.
3. **Hand-written text.** Pros: no dependency. Cons: our own histograms and escaping to get right.

### Orchestrator metrics
1. **An exporter process that reads the run stores on each scrape.** Pros: survives crashes; no double counting; no change to workers. Cons: only what the store holds; deleting a run lowers totals.
2. **A push gateway.** Pros: workers report directly. Cons: a service to run; a killed worker's last counts are lost and re-run steps count twice.
3. **An endpoint in each worker.** Cons: workers come and go on changing ports, and their counts die with them.

### Trace export
1. **Convert the JSONL trace to OTLP/JSON and post it with `httpx`,** already a dependency. Pros: no new dependency; no engine change; works on old runs of the current trace version. Cons: we maintain the encoding; spans arrive after the fact.
2. **The OpenTelemetry SDK as an optional extra.** Pros: standard encoding, batching and retries. Cons: several packages, mostly for live tracing we don't do.
3. **Live spans from the engine.** Cons: changes `workflow/`, and a resumed task would have to restore its span context.

## Decision
- **Loopback metrics listener:** `--metrics-listen` / `ASBX_METRICS_LISTEN`, off by default, refusing any non-loopback address, serving `/metrics` and nothing else, without a token. `/metrics` is also on the API router, under the API's own auth.
- **`prometheus-client`** in `sandboxd`, with one registry held in `AppState`.
- **An exporter over the stores** (`python -m agentsandbox.metrics`), loopback only. It opens each store read-only; the SQL lives beside the store (ADR 0004). The Python text output is hand-written: it is only counters and gauges.
- **Traces converted to OTLP/JSON by a command** run after a run. Nothing is sent unless it is run with a collector address.

Where the orchestrator numbers come from:

| Metric | Source |
|---|---|
| `asbx_tasks{state}` | `tasks.status` |
| `asbx_model_tokens_total`, `asbx_cost_usd_total` `{model,stage}` | `model_calls` (one row per paid call), stage from the step with that request hash, model from the run config |
| the same, `stage="unattributed"` | the store's total minus those calls: uncached failures and calls of a worker that lost its lease |
| `asbx_step_retries_total{stage}` | `steps.executions - 1` |
| `asbx_recoveries_total` | `claimed` events whose previous claim was never `released` |

The total for cost is `runs.spent_usd`; for tokens, the tasks' sums plus `unowned_spend` events.

*2026-12-23, during the build:* the token and cost source changed from completed `steps` to `model_calls`. A step that replays a cached call records its cost again, so summing steps can count a call twice.

## Consequences
- Easier: no new service besides Prometheus and Grafana; no change to the engine or store schema; metrics for finished runs still work.
- Harder: the exporter depends on the store schema, so a schema change must update it, and old stores are skipped. Each scrape reads every store, so time grows with the number of runs kept.
- Harder: Prometheus in a container needs a route to the host's loopback (`host.docker.internal` on Docker Desktop, host networking on Linux).
- Revisit if: scrapes get slow; scheduling moves to several hosts; live traces are wanted; or a real collector rejects our OTLP.

## Interview angle
- **Q: Why not count in the workers?** A: They are killed on purpose in chaos runs, so their counters vanish, and a re-run step would count twice. The store already records each step once, so deriving totals from it survives any crash.
- **Q: Why a separate port for metrics?** A: The API can run commands in sandboxes. A scraper should not hold a credential that can do that, so it gets a loopback listener that can only read aggregate counts.
- **Q: What does post-hoc trace export lose?** A: You can't watch a task live. In exchange the engine has no tracing code, and a crash or a dead collector can't affect a run.
