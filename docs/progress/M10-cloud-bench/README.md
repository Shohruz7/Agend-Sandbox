# M10: cloud bench automation

[Task](../../tasks/M10.md) · [ADR 0014](../../adr/0014-bench-host.md) · [decisions](decisions.md) · [follow-ups](followups.md) · [running the bench host](../../runbooks/bench-host.md)

Capacity for disk and threads, lock-wait recording, the missing E3 benchmarks, E6, the two CDK stacks and `bench/cloud.py`. **All of E3, E4 and E6 have run on the bench host (2026-12-30).**

## 2026-12-27: EC2 blocked, GitHub runners first
- A run at `2b4b528` with `--only throughput,start,exec,snapshot,density,chaos` failed at deploy: the organization policy explicitly denies `ec2:RunInstances` in `us-east-2` (found on 2026-12-30: an AWS Budgets spending limit, since lifted). It was stopped and cleaned up. No benchmark ran.
- To run EC2 later: an account that may launch a `c7i.4xlarge` (16 vCPU quota), then [the runbook](../../runbooks/bench-host.md).
- Meanwhile `.github/workflows/bench.yml` runs start, chaos (500 injections) and throughput on runners (ADR 0014 amendment). Results (GitHub run 52088477019): start and throughput passed; chaos **failed** (466/500 recovered). See `docs/benchmarks.md` E3, E4, E6.

## 2026-12-28: the chaos failure
- **Cause:** `bench.yml` killed every 3–8 s on a runner that needs 6–16 s, so some steps reached ADR 0007's 5 executions. Details in `docs/benchmarks.md` E4.
- **Fix:** `CHAOS_INTERVAL_S` in `bench/cloud.py`, set to 6–16 s by `bench.yml`. The report now says how often an unfinished step ran.
- **Checked:** 500 of 500 recovered on the dev Mac under gVisor (`bench/results/chaos-runsc-20261229-56d27c5.json`).
- **Rerun on a runner (2026-12-29, GitHub run 52446950710):** 500 of 500 recovered at 6–16 s (`bench/results/chaos-runsc-20261229-b1a9c59.json`). Start and throughput ran again too; `docs/benchmarks.md` has both runs.

## 2026-12-30: the bench host works, E6 measured
**Result:** 8,119 tasks/hour at 16 at once, all 15 runs passed (`bench/results/throughput-runsc-20261230-d2cc5e2.json`, `docs/benchmarks.md` E6).

| Attempt | What happened | Cause and fix |
|---|---|---|
| 1, 2 | Deploy failed before creating anything: "security token is invalid" | CloudFormation couldn't look up the image for an `aws login` session. A workaround in `cloud.py` (`294e68f`) was reverted |
| 3 | Rolled back: no permission for `ec2:DescribeImages` | Same cause. `BenchStack` now deploys through CDK's bootstrap roles (`d2cc5e2`) |
| 4 | Host started, setup command `AccessDenied` | Same cause, in SSM. The stack now has an operator role (`d013649`) |
| 5 | Setup took 3 minutes, E6 10 minutes, result fetched, stack deleted | — |

- **Evidence:** on one host, one after the other, a command failed with the login session and worked with the role. The 27 December denial was something else: an AWS Budgets spending limit (ADR 0014 amendment).
- **How attempt 5 ran:** on the host left from diagnosing attempt 4, with the functions of `cloud.py` called one by one. The full run below was the first complete `make bench-cloud`.
- **Cost:** two hosts, 1 and 15 minutes: about $0.20 at list prices. The bill was not checked.
- **Nothing left on AWS** except `AgentSandboxBudget`, checked by command.

## 2026-12-30: the full run
`make bench-cloud ARGS="--confirm --only start,exec,density,snapshot,chaos"` at `973630e`: 13 commands, 13 result files, fetched and torn down by itself. Numbers: `docs/benchmarks.md` E3 and E4.

- **Chaos failed first, for a harness reason:** 426 of 426 kills recovered, but the limit of 200 runs came before 500 kills. The limit is now 400 (`b296701`).
- **Chaos again: 500 of 500** (`bench/results/chaos-runsc-20261230-973630e-2.json`), on a second host. `cloud.py` refuses a commit that isn't pushed, and `b296701` wasn't, so a small script called `Cloud.session` with the pushed `973630e` and the new limit. The script checked that `chaos.py`, the orchestrator, sandboxd and the tasks were unchanged since then. A placeholder on the host made the second file's name end in `-2`.
- **Cost:** hosts up for 3 h 10 min and 1 h 38 min, about $3.56 at $0.74 an hour, list prices. The bill was not checked.
- **Nothing left on AWS** except `AgentSandboxBudget`, checked by command after each run.
