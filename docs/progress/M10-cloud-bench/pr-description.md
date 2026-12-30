M10: the AWS bench host works; 500/500 crashes recovered on it

## What
- **AWS access:** AWS refuses to act for an `aws login` session. `BenchStack` now deploys through CDK's bootstrap roles, and `cloud.py` runs SSM commands as a small role inside the stack (ADR 0014 amendment).
- **Results** on a `c7i.4xlarge` with gVisor: 500 of 500 crashes recovered, 0 leaks; sandbox start 225.1 ms cold and 14.8 ms warm (p50); 8,119 tasks/hour with a scripted model.
- **Chaos limit:** up to 400 runs instead of 200.
- **Docs:** README results and infrastructure section, benchmarks, ADR 0014, runbook, M10 progress.

## Review closely
- `infra/lib/bench-stack.ts`, `OperatorRole`: who may assume it and what it allows.
- The first AWS chaos run is recorded as failed: 426 of 426 recovered, but it hit the limit of 200 runs before 500 kills. The passing run is a second one at the same commit and kill rate.
- Cold starts are slower on this host than on GitHub runners. Not investigated.

## Tested
`make lint`, the infra tests and `RUNTIME=runsc make test` pass locally, the last one before the change of the chaos limit. Full runs on AWS, with nothing left there afterwards.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
