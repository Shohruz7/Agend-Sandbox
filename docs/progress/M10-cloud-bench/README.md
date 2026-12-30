# M10: cloud bench automation

[Task](../../tasks/M10.md) · [ADR 0014](../../adr/0014-bench-host.md) · [decisions](decisions.md) · [follow-ups](followups.md) · [running the bench host](../../runbooks/bench-host.md)

Built without AWS: capacity for disk and threads, lock-wait recording, the missing E3 benchmarks, E6, the two CDK stacks and `bench/cloud.py`. **Nothing has been deployed and no number has been measured.** The paid run is the one step left.

## 2026-12-27: EC2 blocked, GitHub runners first
- A run at `2b4b528` with `--only throughput,start,exec,snapshot,density,chaos` failed at deploy: the organization policy explicitly denies `ec2:RunInstances` in `us-east-2` (found on 2026-12-30: an AWS Budgets spending limit, since lifted). It was stopped and cleaned up. No benchmark ran.
- To run EC2 later: an account that may launch a `c7i.4xlarge` (16 vCPU quota), then [the runbook](../../runbooks/bench-host.md).
- Meanwhile `.github/workflows/bench.yml` runs start, chaos (500 injections) and throughput on runners (ADR 0014 amendment). Results (GitHub run 52088477019): start and throughput passed; chaos **failed** (466/500 recovered). See `docs/benchmarks.md` E3, E4, E6.

## 2026-12-28: the chaos failure
- **Cause:** `bench.yml` killed every 3–8 s on a runner that needs 6–16 s, so some steps reached ADR 0007's 5 executions. Details in `docs/benchmarks.md` E4.
- **Fix:** `CHAOS_INTERVAL_S` in `bench/cloud.py`, set to 6–16 s by `bench.yml`. The report now says how often an unfinished step ran.
- **Checked:** 500 of 500 recovered on the dev Mac under gVisor (`bench/results/chaos-runsc-20261229-56d27c5.json`).
- **Rerun on a runner (2026-12-29, GitHub run 52446950710):** 500 of 500 recovered at 6–16 s (`bench/results/chaos-runsc-20261229-b1a9c59.json`). Start and throughput ran again too; `docs/benchmarks.md` has both runs.
- **Left:** the bench host (paid).
