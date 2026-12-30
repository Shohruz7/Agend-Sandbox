# Runbook: the EC2 bench host

**Costs money.** ADR [0014](../adr/0014-bench-host.md). Everything is in `bench/cloud.py`.

## Before the first run
1. `aws login` or `aws sso login` (long-lived keys are refused). Set the region with `AWS_REGION` or your profile.
   The region needs CDK's bootstrap stack (`CDKToolkit`); without it, run `npx cdk bootstrap` in `infra/` once.
2. Check the account's vCPU quota for on-demand standard instances: the host needs 16. In `us-east-2` the quota was exactly 16 on 2026-12-29, so nothing else may run there.
3. In Billing, activate the `project` cost-allocation tag, or the budget sees nothing.
4. `make setup` (installs the CDK packages in `infra/`).
5. Push the commit you want to measure. The host clones it from GitHub.

## Run
```sh
make bench-cloud                      # prints the plan, calls nothing
make bench-cloud ARGS="--confirm --budget-email you@example.com --only throughput"   # cheap first check
make bench-cloud ARGS="--confirm"     # the whole matrix
```
Keep the laptop awake (`caffeinate -i make bench-cloud ...`). The result files land in `bench/results/`: commit them unchanged.

## If something goes wrong
- **"NOT destroyed: results are in s3://..."**: the host is already terminated. Copy them (`aws s3 cp s3://<bucket>/results/ bench/results/ --recursive`), then `make bench-down`.
- **The laptop died**: the host terminates itself after `--max-hours` (12). Run `make bench-down`: it fetches the results first, then removes the rest (`ARGS=--discard` to delete them).
- **The AWS session expired**: sign in again, then `make bench-down`.
- **"explicit deny in a service control policy":** look the policy up in AWS Organizations, from the management account. `BudgetsSpendLimitDenyNewWorkloads` is the AWS Budgets spending limit.
- **A command fails with `AccessDenied`:** it was sent with your login, not the stack's operator role. `cloud.py` uses the role by itself; `aws ssm send-command` by hand doesn't.
- **Check nothing is left:**
  ```sh
  aws cloudformation describe-stacks --stack-name AgentSandboxBench   # must say "does not exist"
  aws ec2 describe-instances --filters Name=tag:project,Values=Agent-Sandbox Name=instance-state-name,Values=pending,running,stopping,stopped
  ```
`AgentSandboxBudget` stays on purpose.
