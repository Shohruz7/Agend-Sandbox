# 0012. Running paid evals on GitHub runners

Status: accepted
Date: 2026-12-23

## Context
E1 and E2 are four configs on 50 SWE-bench tasks, once or twice: 200 or 400 paid task runs (M8). SPEC §8.1 puts them on an EC2 host that doesn't exist yet. SWE-bench needs x86, the sandboxes need gVisor, and `swebench-check` already does both on free GitHub runners.

Constraints:
- The repo is public. Logs and artifacts can be read by others.
- One developer, so nobody else can review a paid run.
- A standard public-repo runner has 4 CPUs, 16 GB RAM and a 14 GB SSD ([GitHub docs](https://docs.github.com/en/actions/reference/runners/github-hosted-runners)). One unpacked task image was 4.23 GB (M7 spike). A job can run 6 hours, a matrix holds 256 jobs ([limits](https://docs.github.com/en/actions/reference/limits)).
- Workspace snapshots and the event store die with the runner.
- The official grader runs untrusted patches with network access, on a throwaway host with no keys (ADR 0009).
- All configs get the same budgets (SPEC §12.1). The task cost budget is $1.00 (ADR 0007).

## Options
1. **GitHub runners, one job per (config, task).** A round is one matrix of 200 jobs. Free, fresh machine per task, a failed task is re-run alone. Repeats setup 200 times; the key is in CI of a public repo. Switching later: the merge stays, only the workflow is replaced.
2. **GitHub runners, a few shards of many tasks.** Less setup. A lost runner loses every finished task in it unless we build our own saving off the machine; images must be pruned between tasks, so the runner code changes. Switching to option 1 is cheap.
3. **EC2 host (SPEC §8.1).** One machine, resume works, sandbox times are usable. Costs money, needs the CDK stack first (M10), and grading needs a second host or a key removal we have to trust.
4. **A self-hosted x86 box.** Free if one exists. A self-hosted runner on a public repo, running untrusted patches under runc with network, on a machine that isn't thrown away, is unsafe.

## Decision
**Option 1**, for E1 and E2 only. E3, E4 and E6 stay on the bench host. A shard is one task, so a dead runner loses only the task it was running, with no checkpoint code.

**Key**
- `DEEPSEEK_API_KEY` is a secret of the GitHub Environment `paid-eval` only, never a repository secret.
- The environment has the owner as required reviewer, allows deployment from `main` only, and has admin bypass off. "Prevent self-review" stays off, or nobody could approve.
- It is a separate DeepSeek key, with little credit on the account beyond what was approved.
- Only the agent job names the environment, and only the step that runs the orchestrator gets the key.
- Before anything is uploaded, a script searches the files for the key and for key-shaped text. On a hit nothing is uploaded and the job fails.

**Jobs**
- The workflow is started by hand. Inputs: model, configs, task ids. With the fake model it names no environment and needs no key. The pilot is this workflow with `full` and 5 ids.
- **agent** (matrix): build, pull one image, run one task, upload the run directory. It never runs the grader.
- **grade** (matrix of about 10 groups, `needs: agent`): no environment. Downloads predictions, grades, one image at a time.
- **merge**: writes one results file per config and uploads it. It is committed unchanged; CI never pushes.
- The matrix is ordered by task, then config, so configs run interleaved. A second round is a second run.

**Caps**
- Each job runs with a hard `--max-usd`, the same for every config and at most the task cost budget. Below the budget, it cuts off the costlier configs more often; the results then say so.
- The worst case is jobs × cap: $200 for one round at $1.00, plus at most one model call per job (ADR 0007). The dispatch prints it before the approval, and refuses to start above the round's limit. The pilot may lower the budget, for all configs, before the freeze.
- No shared cap stops a round partway. The bounds are the worst case above and the account's credit.

**Recovery**
- Only "Re-run failed jobs" is used, and it needs a new approval.
- A job fails if the task produced no result, or ended `error:model` or `error:sandbox`. Such a task is run again once; the second result stands, whatever it is.
- Every other outcome is final: the first result stands and a later run never replaces it. The merge refuses one attempt that appears twice, a missing task, a task still waiting for its re-run, or a mismatch in commit, prompts, config, model, runtime, dataset or official image.
- Spend of every other attempt is added to the results as lost spend. Each attempt is marked before it calls the model; one that left no summary counts as its full cap, marked as an upper bound.

**Kept**
- Artifacts: traces, predictions, run summaries, grading reports. No event store. They expire (90 days by default).
- Committed: the results files, each with the run id and the commit, which for a paid round is the freeze commit.

## Consequences
- Easier: nothing to provision or tear down; runner cost is zero; grading is on another machine than the key by construction; no resume across machines.
- Harder: 200 builds and image pulls per round; rounds take longer than on one large host; times are reported as rough only.
- Unverified, to check in the fake-model rehearsal: that one approval releases every matrix job waiting on the environment; that a task's run fits the runner's disk for the largest image; that Docker Hub doesn't rate-limit the pulls.
- Revisit if: a check above fails; a task doesn't fit a runner; the model API's rate limit rejects parallel jobs (first lower `max-parallel`); or the bench host exists before the runs.

## Interview angle
- **Q: How do you keep an API key safe in a public repo's CI?** A: It lives in an environment that only `main` can use and that waits for my approval. The job that runs untrusted patches with network is a different machine that never gets it, and artifacts are scanned before upload.
- **Q: How do you avoid cherry-picking when you re-run failed jobs?** A: The rule is fixed before the runs: only infrastructure and API errors are re-run, once. The merge refuses a second result for anything else, and lost spend is published.
- **Q: Why not one long-running host?** A: It needs infrastructure I haven't built, and a dead run needs resume logic across processes. One job per task makes the unit of loss a single task, at the price of repeated setup.
