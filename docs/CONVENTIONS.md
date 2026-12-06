# Shared Conventions (all four projects)

This file lives in every repo as `docs/CONVENTIONS.md`. AGENTS.md has the per-repo rules; this file has the cross-project standards.

## Portfolio at a glance

| Repo | What | Language | Resumes |
|---|---|---|---|
| Data-Analyzer | AI data analyst with eval suite and sandbox | Python + React | AI, Data |
| Agent-Sandbox | Sandboxed multi-agent coding pipeline: Rust sandbox daemon, durable orchestrator, SWE-bench eval harness | Rust + Python | AI, Infra |
| Vector-Index | HNSW engine + server with WAL/snapshots | Rust + PyO3 | AI, Infra |
| Data-Platform | NYC data platform + `linkkit` entity resolution | Python + dbt | Data |

The projects are independent. None depends on, calls or references another; only these shared conventions are common to all four.

**Build order (resume priority first):** Vector-Index core (M1–M7) → Agent-Sandbox (M1–M8) → Data-Analyzer → Data-Platform. Data-Platform can run on a second agent in parallel. The LLM-Gateway project was dropped (too close to the HTTP/2 proxy); its repo can be renamed to Agent-Sandbox.

## Roles

- **You:** write and accept every ADR, approve every plan, review every PR, run every benchmark, own every number, and understand every module (`/explain`).
- **Agents:** implement one task at a time from `docs/tasks/`, with tests, inside the ADRs.

## Repo layout (common parts)

```
README.md  SPEC.md  AGENTS.md  CLAUDE.md  Makefile
docs/   CONVENTIONS.md  AGENT_SETUP.md  PROGRESS.md  benchmarks.md
        adr/  tasks/  prompts/  runbooks/  writeup.md (optional)
bench/  scripts + results/*.json (written by scripts only)
infra/  AWS CDK (TypeScript)
.github/workflows/  ci.yml, release.yml, + project-specific
.claude/  settings.json, hooks/, skills/, agents/
```

## ADRs (`docs/adr/NNNN-title.md`)

Use the template in `docs/adr/0000-template.md`. Write ADRs **before** the agent builds the part they govern. Each one ends with an "Interview angle" section. In interviews, "why X over Y" is answered from these.

## Benchmark rules (these protect the resume numbers)

1. Every resume number comes from a script in `bench/` runnable with one command.
2. Each run writes `bench/results/<name>-<YYYYMMDD>-<shortsha>.json` with: git commit + dirty flag, instance type, CPU model, kernel/OS, tool versions, full config, raw samples (or histograms), and summary stats. Commit these files.
3. Latency: report p50/p99 (and p99.9 where it matters), state open- vs. closed-loop, and avoid coordinated omission (open-loop generators).
4. Warm up; run ≥3 times; report the median run and the spread.
5. Always compare against a baseline (hnswlib, coder-only agent, runc, previous config, naive version).
6. For LLM experiments: fix the model, prompt versions and budgets; report the model name; compare configs on the same tasks with a paired test; report spend.
7. Real numbers replace resume placeholders, even when worse. Features not built come off the bullet.

## Infrastructure baseline (every AWS deployment)

**Accounts and access**
- One AWS account is fine; use **separate CDK stacks per project** and tags `project=<Repo>`, `env=<local|demo|bench>`.
- Activate the `project` cost-allocation tag in Billing so Cost Explorer can split spend by project.
- **No long-lived AWS keys anywhere.** CI deploys via a **GitHub OIDC** role whose trust policy is limited to `repo:Shohruz7/<Repo>:ref:refs/tags/v*` (and `environment:` if used).
- Human access to instances is **SSM Session Manager only**: no SSH keys, and no port 22 open.

**Networking**
- VPCs have **no NAT gateways** (they cost ~$32/month each). Use public subnets with tight security groups for small instances or Fargate tasks, plus free **S3 / DynamoDB gateway endpoints**.
- Security groups allow only what's needed; egress is limited to 443 where practical.

**Secrets**
- SSM Parameter Store SecureString under `/<repo>/<env>/...`, read at boot or task start via the instance/task role. Never in images, env files in git, or logs.

**IAM**
- One role per workload with least privilege (specific bucket prefixes, specific parameters, specific ECR repos). `cdk-nag` (AwsSolutions) runs in CI; every suppression has a written reason.

**Cost guardrails**
- AWS Budget per project with email alerts at 50/80/100%.
- Benchmark fleets are **ephemeral**: `make bench-up` / `make bench-down`, destroyed the same day.
- S3 lifecycle rules on every bucket that holds temporary or raw data; CloudWatch log retention set explicitly (14–30 days).

**Observability**
- Prometheus-style `/metrics` on every service; JSON structured logs with a request/run id; dashboards committed as code (Grafana JSON or CloudWatch dashboard in CDK).
- Alerts go to one SNS topic per project → your email.

**Delivery**
- `ci.yml` on every PR (lint, types, tests, `cdk synth` + `cdk-nag`), `release.yml` on tags (multi-arch images to ECR/GHCR, deploy, smoke test).
- `main` is protected: PR + green CI required.

## README standard

1. One-line pitch + "why this is hard" (3 lines)
2. Architecture diagram (Mermaid or exported PNG)
3. **Results table** linking to `docs/benchmarks.md`
4. Quickstart (`make setup && make dev`, under 5 minutes)
5. Infrastructure section: AWS diagram, monthly cost, how to deploy/destroy
6. Design decisions → links to ADRs
7. Limitations and next steps
8. Demo GIF or 60–90 s video

## Engineering standards

- Rust: `cargo fmt`, `clippy -D warnings`, `cargo deny`; no `unwrap()` in non-test code without a justified invariant.
- Python: `ruff` (lint + format), `mypy` strict on core packages, `pytest`; `uv` for environments.
- TypeScript (web, CDK): eslint + prettier; CDK snapshot tests.
- Coverage target 80%+ on core logic.
- Tests never call paid APIs; use fakes, mocks or recorded fixtures.
- Dependencies pinned via lockfiles; use the latest stable versions when adding them.

## Definition of done (per project, before it goes on a resume)

- [ ] All milestones merged; CI green on `main`
- [ ] ADRs written and accepted for every listed decision
- [ ] Benchmarks run by you; results JSON committed; README results table filled from them
- [ ] Infrastructure deployable and destroyable with one command each; monthly cost stated in README
- [ ] Demo GIF/video recorded
- [ ] Repo public (or link removed from the resume); red `\tbd{}` values replaced with measured `\textbf{}` values
- [ ] You can answer every question in the spec's "Interview prep" section out loud
