# M9: metrics, dashboard and trace export

## Summary
`sandboxd` and the orchestrator now export Prometheus metrics, a Grafana dashboard shows them, and a finished task trace can be sent to an OpenTelemetry collector (ADR 0013).

## Changes
- `sandboxd`: `metrics.rs`, `/metrics` on the API router, `--metrics-listen` (loopback only). New dependency: `prometheus-client`.
- `orchestrator`: exporter in `agentsandbox/metrics/`, a read-only `read_totals` in `workflow/sqlite.py`, `trace/otlp.py`.
- `observability/` and `docs/runbooks/observability.md`.
- No change to the engine, the store schema, `backend/` or `limits.rs`.

## How it was tested
`make lint`, `make test`, `make e2e` on Docker Desktop (runc), plus a local demo and a real OpenTelemetry collector. Details in `docs/progress/M9-observability/README.md`.

## Acceptance criteria
All in `docs/tasks/M9.md` are met. CI passes on this PR: `lint-and-test` (runc) and `test-gvisor` (runsc).

## Things to review closely
- The loopback listener has no token: any local user can read the counts.
- Spend that no step asked for is reported as `stage="unattributed"`.
- Pool metrics are labelled with the image name. A pool on a SWE-bench image would put a task id in a label.
- M10 also changes `Config`, `api/mod.rs` and the capacity stats: expect a merge conflict.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
