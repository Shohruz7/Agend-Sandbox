# M9 observability: done

[Task](../../tasks/M9.md) · [ADR 0013](../../adr/0013-metrics-and-trace-export.md) · [runbook](../../runbooks/observability.md) · [PR text](pr.md)

## Built (2026-12-23)
- `sandboxd`: `/metrics` on the API socket and on `--metrics-listen` (loopback only).
- Orchestrator: `python -m agentsandbox.metrics` reads `.runs/*/store.db`.
- `observability/`: Grafana dashboard and a local Prometheus + Grafana.
- `python -m agentsandbox.trace.otlp`: a finished trace to an OTLP/HTTP collector.

## Checked
- On the final code: `make lint`, `make test` (674 Python, 26 bench, all Rust), `make e2e` (8 passed, 2 skipped). Docker Desktop with runc and tmpfs, not gVisor.
- Demo: toy tasks 01 and 03 with `full` and the fake model; both Prometheus targets up, every panel with data, Grafana reaching Prometheus. Token and cost panels read 0 with the fake model.
- A real OpenTelemetry collector (0.167.0) accepted the export of that run: 353 spans in 2 trees.
- CI on PR #10: `lint-and-test` (runc) and `test-gvisor` (runsc) pass.
- Not run: `make escape` (nothing under `backend/` or `limits.rs` changed).

## Changed from the plan
- Tokens and cost come from `model_calls`, not the steps: a step replaying a cached call records its cost again (noted in ADR 0013).
- The demo uses a long-running `sandboxd`; `make dev` stops its own when the task ends.
