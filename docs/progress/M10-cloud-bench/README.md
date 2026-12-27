# M10: cloud bench automation

[Task](../../tasks/M10.md) · [ADR 0014](../../adr/0014-bench-host.md) · [decisions](decisions.md) · [follow-ups](followups.md) · [running the bench host](../../runbooks/bench-host.md)

Built without AWS: capacity for disk and threads, lock-wait recording, the missing E3 benchmarks, E6, the two CDK stacks and `bench/cloud.py`. **Nothing has been deployed and no number has been measured.** The paid run is the one step left.

## 2026-12-27: EC2 blocked, GitHub runners first
- A run at `2b4b528` with `--only throughput,start,exec,snapshot,density,chaos` failed at deploy: the organization policy explicitly denies `ec2:RunInstances` in `us-east-2`. It was stopped and cleaned up. No benchmark ran.
- To run EC2 later: an account that may launch a `c7i.4xlarge` (16 vCPU quota), then [the runbook](../../runbooks/bench-host.md).
- Meanwhile `.github/workflows/bench.yml` runs start, chaos (500 injections) and throughput on runners (ADR 0014 amendment). Results (GitHub run 52088477019): start and throughput passed; chaos **failed** (466/500 recovered). See `docs/benchmarks.md` E3, E4, E6.
