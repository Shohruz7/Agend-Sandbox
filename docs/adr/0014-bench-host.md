# 0014. The bench host

Status: accepted
Date: 2026-12-23

## Context
E3, E4 and E6 (SPEC §12) need one x86 Linux machine with both runtimes, a real disk and enough cores. The dev numbers came from two different VMs on a Mac, so runc and gVisor can't be compared. The machine is needed for a few hours, by one developer, and a forgotten one costs money every hour.

The repo is public, so the host needs no credential to read it. M8 runs the paid evals on GitHub runners, so the host holds no model keys and no SWE-bench images.

## Options
1. **GitHub hosted runners.** Free, nothing to delete. But 4 shared vCPUs of varying speed: fine for tests, useless for latency numbers.
2. **An EC2 host made by hand.** Quick once, not repeatable, and nothing guarantees it is deleted.
3. **An ephemeral CDK stack, driven from the laptop over SSM** (`bench/cloud.py`). Repeatable, no inbound network access, deleted by the same command that made it.
4. **The same stack, driven by GitHub Actions through OIDC.** Survives a closed laptop, but gives a public repo's CI the right to create paid resources.

## Decision
**Option 3.**

- **Credentials:** the human's own short-lived AWS session (IAM Identity Center, `aws sso login`). `cloud.py` calls the AWS CLI and never handles keys. It refuses an identity that isn't an assumed role, because that means long-lived keys. Nothing in CI can deploy.
- **Spending needs a flag:** without `--confirm`, `cloud.py` prints its plan and calls nothing.
- **Code reaches the host by `git clone`** at one full commit hash. `cloud.py` refuses a dirty tree or a commit that isn't on GitHub, so every result names code anyone can read.
- **Commands go through SSM Run Command** (`AWS-RunShellScript`). No SSH key, no inbound rule. The custom `run-bench` document of SPEC §8.1 is dropped: it would only wrap the same shell command.
- **Results come back through S3.** The host may only write under `results/` in its bucket. They are uploaded even when a benchmark fails, then `cloud.py` copies them unchanged into `bench/results/`.
- **Teardown has two independent guards:**
  1. `cloud.py` destroys the stack in a `finally`: after success, failure or Ctrl-C, ignoring further signals. It then checks that the stack is gone. It fetches before deleting anything; if it can't, it terminates the host and keeps the bucket. It refuses to start on an existing stack.
  2. The host shuts itself down after a maximum lifetime (12 h), and shutdown terminates it and deletes its disks. This works with the laptop off. What can remain is a VPC and an almost empty bucket.
- **Stack names carry the project** (`AgentSandboxBench`, `AgentSandboxBudget`): the account is shared, and a teardown must never match another project's stack.
- **The budget is a second, permanent stack** (`BenchBudget`). AWS billing data lags by hours, so a budget deleted with the host the same day would never send an alert. The alert address is given at deploy time and never committed.
- **No CDK bootstrap:** the template has no assets, so the legacy synthesizer deploys it directly with the human's session.

## Consequences
- Easier: repeating a benchmark is one command. Both runtimes run on the same machine.
- Harder: the commit must be pushed before a run. The laptop must stay awake to fetch results, or they stay in S3 for at most 7 days.
- The benchmarks run as root on the host, which is acceptable on a machine that holds nothing else. Sandboxes keep every restriction they have elsewhere, including no network, so they can't reach the instance metadata service. The service also requires IMDSv2 with a hop limit of 1.
- Egress is open on port 443, and on port 80 for Ubuntu's package mirrors, whose packages are signed.
- Revisit if: benchmarks become a regular job (option 4), or Firecracker (M11) needs a `.metal` host.

## Interview angle
- Q: What if your laptop dies during a run? A: The host ends itself after a fixed lifetime. The `finally` is the normal path; the timer is the one that doesn't depend on me.
- Q: How does the host get secrets? A: It has none. Public code comes in, and results go out to one bucket prefix.
- Q: Why not SSH? A: No key to leak and no open port. SSM uses the instance role, and every command is logged.

## Amendment (2026-12-27, accepted): runner numbers while EC2 is blocked
The human asked for the runs on GitHub runners first, and on AWS after. The AWS account on hand can't launch the host: its organization policy explicitly denies `ec2:RunInstances` in `us-east-2`, and blocks or lacks EC2 in the other regions tried. No instance was created, and `AgentSandboxBench` was removed. `AgentSandboxBudget` remains.

`.github/workflows/bench.yml` runs start, chaos and throughput with the commands of `bench/cloud.py`, one runner per benchmark. Option 1's objection stands: a runner is small, shared and of varying speed. So every result is labelled `github-ubuntu-latest`, is cited as a runner number, and doesn't replace the bench-host run. Exec, density and snapshot wait for the bench host.

## Amendment (2026-12-30, accepted): AWS acts with roles, not with the `aws login` session
The human owns the AWS account and organization, and asked for this fix.

**What was wrong,** checked on 2026-12-30 in the console, CloudTrail and on a live host:
- The denial of 2026-12-27 was a spending limit: AWS Budgets had attached its policy `BudgetsSpendLimitDenyNewWorkloads`. It is no longer attached to anything. It can come back when forecast spend nears the limit.
- Separately, AWS refuses to act on behalf of an `aws login` session. CloudFormation could not look up the image, and SSM marked every command `AccessDenied` before it reached the host. The same session may make the same calls directly. On one host, one after the other, a command failed with the session and worked with a role. Why AWS does this is not known.

**Decision:**
- `BenchStack` deploys through the account's CDK bootstrap roles. This replaces "No CDK bootstrap" for that stack. `BenchBudget` keeps the legacy synthesizer.
- `BenchStack` has an `OperatorRole`, which may only run `AWS-RunShellScript` on this one host and read the result. `cloud.py` uses it for SSM through a temporary copy of the AWS config that names the role; the AWS CLI still handles all keys. The role is deleted with the stack.

**Cost:** the region needs the `CDKToolkit` stack, which other projects share and `cloud.py` never touches. Any identity in the account that may assume roles can use the operator role while the stack exists.
