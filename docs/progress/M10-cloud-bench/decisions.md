# M10 decisions

The human authorised this session to approve its own task file, plan and ADR (`~/dev/asbx-rules.md`, 2026-12-23).

| Decision | Why |
|---|---|
| E1 and E2 stay in M8; no real-model E6 run | the host then needs no model key; SPEC §12.6 has a note |
| EC2 runs come at the end (human) | everything else is free to build and test |
| Bench-host ADR is 0014 | M8 took 0012, M9 took 0013 |
| Disk default 32768 MiB, threads 65536 | fixed numbers; symmetric with memory, and one max-size sandbox of each runtime fits |
| Lock waits are logged, not stored | a log line survives a killed worker; no schema change |
| E6 reuses the chaos harness with no injections | same checks, same leak assertions |
| `cloud.py` uses the AWS CLI, no boto3 | no new Python dependency |
| Stack names `AgentSandboxBench`, `AgentSandboxBudget` | another project in the same account plans cloud benchmarks |
| Budget in its own stack, 50 USD a month | alerts lag by hours, so it must outlive the host. Change `MONTHLY_USD` if wanted |
| Results that can't be fetched keep the bucket; the host is terminated | no data lost, spend stopped |
| Chaos on runners kills every 6–16 s; ADR 0007's limit stays 5 | as decided for the nightly (M5, 2026-12-12); `bench.yml` had missed it. Raising the limit would reverse that decision |
| `BenchStack` uses CDK's bootstrap roles, and SSM an operator role in the stack | AWS refuses to act for an `aws login` session (ADR 0014, 2026-12-30). The other project's test role was not reused: it is for its own hosts |
| Chaos may take up to 400 runs on the bench host | At 200 it ended after 426 kills; the kill rate stays 3–8 s |
| No `run-bench` SSM document | `AWS-RunShellScript` does the same |

New dependencies (all in `infra/` only): `aws-cdk-lib`, `constructs`, `aws-cdk`, `typescript` (SPEC §8.1 asks for CDK), `cdk-nag` (CONVENTIONS), `@types/node`. The alternative was plain CloudFormation YAML with no nag check.
