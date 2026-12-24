# Metrics, dashboard and traces

ADR 0013. Everything here listens on 127.0.0.1 only. Metric values are for looking at; numbers that get quoted still come from `bench/results/`.

## Dashboard
Needs Docker Desktop. The first `up` pulls the Prometheus and Grafana images.

```sh
docker compose -f observability/compose.yaml up -d

# Terminal 2: a long-running sandboxd with metrics on. runc is NOT isolation: dev only.
make toy-image
cargo run -p sandboxd -- --runtime runc --workspace tmpfs --metrics-listen 127.0.0.1:9464

# Terminal 3: the orchestrator's metrics, read from .runs/*/store.db
(cd orchestrator && uv run python -m agentsandbox.metrics)

# Terminal 4: something to look at (fake model, free)
(cd orchestrator && uv run python -m agentsandbox.toy --sandboxd unix:///tmp/asbx/sandboxd.sock --tasks toy-01-pagination)
```

Open http://127.0.0.1:3000/d/asbx. Both targets should be up at http://127.0.0.1:9090/targets.

Stop with Ctrl-C in terminals 2 and 3, then `docker compose -f observability/compose.yaml down`.

On Linux, `host.docker.internal` does not reach the host's loopback: run both containers with `network_mode: host` and point the targets at `127.0.0.1`.

## Traces to OpenTelemetry
Off unless you run it. It sends finished trace files, as they are (clipped and redacted), to an OTLP/HTTP collector:

```sh
cd orchestrator && uv run python -m agentsandbox.trace.otlp ../.runs/<run id>/*.jsonl --endpoint http://127.0.0.1:4318
```

## Reading the numbers
- `asbx_runtime_info{isolated="false"}` means runc: the sandboxes are not isolated.
- Pool metrics carry the configured image name as a label. A SWE-bench image name holds its task id, so a pool on one shows it.
- The exporter sums every store under `--runs`. Deleting a run directory lowers the totals, which Prometheus reads as a counter reset.
- `stage="unattributed"` is spend no step asked for: a failed call with nothing cached, or a call by a worker that had lost its task.
- `/metrics` is also served on sandboxd's API socket, with the API's own auth.
