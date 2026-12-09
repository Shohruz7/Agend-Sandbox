# M1: sandboxd core

**Status:** done, 2026-12-09 · branch `task/M1-sandboxd-core` (not pushed) · task file `docs/tasks/M1.md`

A Rust daemon that creates hardened, resource-limited Docker containers and runs commands and file I/O in them over a small HTTP API. It ships with a typed Python client and a cold-start benchmark.

| File | What's in it |
|---|---|
| [decisions.md](decisions.md) | Decisions made during M1, and what the spikes showed |
| [acceptance.md](acceptance.md) | Each acceptance criterion → the test that proves it |
| [results.md](results.md) | Cold-start numbers (from the results file) |
| [followups.md](followups.md) | Known limits, open questions, items for M2/M3 |

## What exists now
```
sandboxd/src/
  config.rs     CLI/env config: unix socket default, loopback TCP + token, runc|runsc
  error.rs      typed errors, stable codes (ADR 0002)
  limits.rs     limits → hardened Docker HostConfig (every flag pinned by a unit test)
  output.rs     head/tail capped output capture
  paths.rs      lexical path confinement + in-sandbox realpath scripts
  backend/      Backend trait; docker.rs (bollard): create/exec/files/destroy
  state.rs      Idempotency-Key cache
  api/          axum router, handlers, bearer auth (TCP only)
sandboxd/tests/ lifecycle, limits, network, files (real Docker, leak-checked)
orchestrator/src/agentsandbox/client/   sync + async Python client
bench/sandbox_start.py                  cold-start benchmark
.claude/ .github/workflows/ci.yml       agent plumbing, CI
docs/adr/0001 0002 0011                 accepted
```

## How to use it
```bash
cargo run -p sandboxd                       # listens on /tmp/asbx/sandboxd.sock
curl --unix-socket /tmp/asbx/sandboxd.sock http://x/health
make test                                   # needs Docker running (skips otherwise)
make bench NAME=sandbox_start               # writes bench/results/sandbox-start-*.json
```

## Numbers
- Tests: 79 Rust (63 unit, 16 Docker integration) and 22 Python (20 unit, 2 round trip). All pass; 0 leaked containers.
- Cold start, runc, M5 Mac: **p50 199.6 ms, p99 271.0 ms** (details in [results.md](results.md)).
