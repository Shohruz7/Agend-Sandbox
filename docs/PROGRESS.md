# Progress: Agent-Sandbox

**Current task:** M4 single-agent loop ([docs/tasks/M4.md](tasks/M4.md)), approved 2026-12-09. Branch `task/M4-single-agent-loop`.

Per-milestone details live in `docs/progress/<milestone>/`; this file is the index.

## Done
| Milestone | Date | Summary | Details |
|---|---|---|---|
| Starter kit | 2026-12-05 | agent setup, SPEC, compiling scaffold | — |
| M1 sandboxd core | 2026-12-09 | Rust daemon: hardened Docker sandboxes, exec (timeout/OOM/output cap), confined file API, idempotent create; Python client; cold-start bench | [docs/progress/M1-sandboxd-core/](progress/M1-sandboxd-core/README.md) |
| M2 isolation | 2026-12-09 | gVisor default with a startup check; 12/12 escape attacks contained under runc and runsc (Mac VM, GitHub x86, nightly); ADR 0010 | [docs/progress/M2-isolation/](progress/M2-isolation/README.md) |
| M3 warm pool, snapshots, leases | 2026-12-10 | Leases + reaper + instance-scoped reconciliation, capacity; warm pools; XFS-quota workspace volumes; content-addressed snapshots; E3 dev numbers (warm-pool gVisor p50 10.9 ms vs 135.0 ms cold) | [docs/progress/M3-pool-snapshots-leases/](progress/M3-pool-snapshots-leases/README.md) |

## Next
1. M4a (model layer): done; reviewer findings fixed
2. M4b: done (tools, coder, 10 toy tasks, grader, traces, `make e2e`/`make dev`); reviewer findings fixed; push for CI
3. M4c: done: 10/10 toy tasks on `deepseek-flash` (`bench/results/toy-coder-deepseek-flash-20261210-b342994.json`); cassettes replay in `make e2e`
4. CI on PR #4, then `/wrap` M4

## Decisions log
| Date | Decision | ADR |
|---|---|---|
| 2026-12-08 | Docker backend, runtime as config; runc dev-only (not isolated), runsc default from M2 | [0001](adr/0001-sandbox-technology.md) |
| 2026-12-08 | HTTP/JSON over unix socket (TCP + token opt-in), bollard, stable error codes, Idempotency-Key, tmpfs workspace (interim) | [0002](adr/0002-sandboxd-api.md) |
| 2026-12-08 | Managed/TTL labels on every container; reaper + startup reconciliation in M3 | [0011](adr/0011-leases-and-reconciliation.md) |
| 2026-12-09 | Exec wrapper: backgrounded `setsid` + `wait`, group kill via pidfile on a private tmpfs; OOM via a per-exec cgroup `oom_kill` delta | M1 [decisions](progress/M1-sandboxd-core/decisions.md) |
| 2026-12-08 | gVisor environments: Lima VM on the Mac for dev, GitHub hosted runners for CI and nightly, EC2 bench host deferred to M8/M10. If hosted runners can't run gVisor, decide then | [M2 task](tasks/M2.md) |
| 2026-12-09 | ADR 0002 amended to match the implementation (image ENV, cwd, kill failure, keeper, client keys) | [0002](adr/0002-sandboxd-api.md) |
| 2026-12-09 | No network ever in agent sandboxes (`network_mode=none`, loopback only); changes need a new ADR | [0010](adr/0010-network-policy.md) |
| 2026-12-09 | gVisor is the default; refuse to start without it; pinned release `20261130.0` | [0001](adr/0001-sandbox-technology.md) amendment |
| 2026-12-09 | Escape suite: contained = test passed and evidence recorded; `/dev/shm` capped at 64 MiB; results files only from deliberate local runs, nightly uploads artifacts | M2 [decisions](progress/M2-isolation/decisions.md) |
| 2026-12-09 | Workspace: an XFS-quota Docker volume per sandbox (tmpfs only as an explicit opt-in), exec allowed; snapshots are `tar` inside the sandbox, zstd and sha256 outside | [0005](adr/0005-workspace-storage-and-snapshots.md) |
| 2026-12-09 | Reconciliation and the reaper are scoped by an `asbx.instance` label; pool entries and volumes are labelled and reconciled; pool entries count toward capacity | [0011](adr/0011-leases-and-reconciliation.md) M3 amendment |
| 2026-12-09 | Leases renewed only by `POST /lease`; the live table gates every call; capacity held until a destroy completes | [0002](adr/0002-sandboxd-api.md) M3a amendment |
| 2026-12-09 | Warm pools: paused entries in the live table, claimed on an exact (image, limits) match; refill within capacity, never evicting; gVisor destroy thaws first | [0002](adr/0002-sandboxd-api.md) M3b amendment |
| 2026-12-09 | Workspace volumes as built (no `nodev` on the XFS mount, helper-made `w/` subpath); snapshots in deterministic pax, hash re-checked on restore; memory check passed | [0005](adr/0005-workspace-storage-and-snapshots.md) M3c amendment, [0002](adr/0002-sandboxd-api.md) M3c amendment |
| 2026-12-10 | E3 start latency stays dev-only (runc and gVisor on different VMs); the resume number waits for the bench host | [benchmarks](benchmarks.md) E3 |
| 2026-12-09 | Models: one httpx `OpenAICompatible` adapter; DeepSeek `deepseek-flash` (thinking on) for the toy recording and M8, with `deepseek-v4-pro` or a local vLLM model (Qwen, Kimi, GLM) as fallbacks; cassettes are ordered per task, each step checked against a normalised request; time-of-day price table, holidays counted as peak | [0008](adr/0008-model-abstraction-and-testing.md) |
| 2026-12-10 | Models also retry HTTP 502 and a 200 with `finish_reason: aborted` (ADR 0008 amendment) | [0008](adr/0008-model-abstraction-and-testing.md) |
| 2026-12-09 | Under gVisor: process limit via `nproc`; emergency kill via keeper `USR1`; a SIGKILL death during an exec counts as OOM (Docker loses ~1 in 8 gVisor OOM signals) | [0002](adr/0002-sandboxd-api.md) M2 amendment |

## Open questions for the human
- Bench host: EC2 c7i (SPEC §8.1) or another x86 Linux box you already have? Firecracker (M11) would need a `.metal` instance.
- Warm-pool sizing: the default pool (target = expected concurrency, max 2×) hit 0.667–0.78 under a back-to-back loop. Size pools from measured think time on the bench host (M10), or raise the defaults now?
- Keep the nightly escape report only as a GitHub artifact (expires, 90 days by default), or also commit it unchanged to `bench/results/`?

## Later / ideas (not in scope yet)
- Export the exec kill reasons and start latency as Prometheus metrics (M9)
- Test sandboxd against an Alpine/busybox image (image requirements are documented, untested there)

## Measured so far
| What | p50 | p99 | Results file | Date |
|---|---|---|---|---|
| Cold create, runc, Docker Desktop on M5 Mac (dev baseline, not isolated), c=1 | 186.0 ms | 407.1 ms | `bench/results/sandbox-start-cold-runc-c1-20261210-768040b.json` | 2026-12-10 |
| Cold create, gVisor, Lima VM (4 CPUs), c=1 | 135.0 ms | 199.2 ms | `bench/results/sandbox-start-cold-runsc-c1-20261210-768040b.json` | 2026-12-10 |
| Warm-pool create, gVisor, Lima VM (4 CPUs), c=1 | 10.9 ms | 671.3 ms | `bench/results/sandbox-start-pool-runsc-c1-20261210-768040b.json` | 2026-12-10 |

| What | Result | Cost | Results file | Date |
|---|---|---|---|---|
| Toy suite, coder only, `deepseek-flash`, runsc | 10/10 solved | $0.018204585 (price table) | `bench/results/toy-coder-deepseek-flash-20261210-b342994.json` | 2026-12-10 |

## Resume numbers
Placeholders on the resume until measured. Fill from results files only.

| Resume claim (placeholder) | SPEC | Real value | Results file | Date |
|---|---|---|---|---|
| resolve rate X% → Y% on 50 tasks | §12.1 | | | |
| $Z per resolved task | §12.2 | | | |
| 100% of 500 injected crashes recovered, 0 duplicates, 0 leaks | §12.4 | | | |
| sandbox start X ms → Y ms (warm pool, p50) | §12.3 | (needs gVisor + warm pool on the bench host) | | |
| reviewer precision vs. official grader (backup metric) | §12.2 | | | |
