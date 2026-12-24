# SPEC: Agent-Sandbox: Sandboxed Multi-Agent Coding Pipeline

Repo: `github.com/Shohruz7/Agent-Sandbox` · Rust daemon in `sandboxd/` · Python orchestrator in `orchestrator/` · Benchmarks in `bench/` · CDK in `infra/`

---

## 1. Pitch

A system that takes a coding task (a GitHub issue plus a repo at a commit) and runs it through a pipeline of AI agents, **planner → coder → tester → reviewer**, where every agent's tool calls execute inside isolated, resource-limited sandboxes. It has two halves:

1. **`sandboxd`** (Rust): a sandbox daemon that creates, pools, snapshots, limits and reaps gVisor-isolated containers. It exposes a small HTTP API: create, exec, read/write files, snapshot, destroy.
2. **The orchestrator** (Python): a durable, event-sourced workflow engine that drives the agents. It enforces token/cost/time budgets, routes failures back to the coder, and resumes a task from its last checkpoint after any crash.

An **eval harness** runs the pipeline on a fixed SWE-bench subset in parallel and grades the results with the **official SWE-bench harness**. Its central experiment is an ablation: does adding independent tester and reviewer agents actually raise the solve rate, and at what cost?

**What makes it impressive**
1. **It's the infrastructure under coding agents** (the problem every AI-coding company runs at scale): isolation, scheduling, warm pools, snapshots, crash recovery and cost control. It's not a prompt wrapper.
2. **Verification is designed, not hoped for.** The tester never sees the coder's transcript, its tests must fail on the original code and pass on the patch (fail-to-pass check), and the reviewer's verdicts are scored against the official grader (reviewer precision/recall).
3. **Measured like a systems project:** cold vs. warm start latency, sandbox density, gVisor overhead, injected-crash recovery and a paired statistical test on the ablation, not a single cherry-picked percentage.
4. **Security is tested by attacking it:** an escape suite (network, fork bomb, OOM, disk fill, host files, privilege escalation) runs in CI, and API keys never enter a sandbox.

---

## 2. Resume bullets this project must back up

> **A.** Built a multi-agent coding pipeline (planner, coder, tester, reviewer) on a Rust sandbox daemon running agent code in gVisor-isolated containers; independent test and review agents raised SWE-bench Verified resolve rate from **[X]%** to **[Y]%** on **[50]** tasks at **[$Z]** per resolved task

> **B.** Engineered durable, event-sourced orchestration with workspace snapshots and lease-based cleanup, recovering **[100]%** of **[500]** injected sandbox and worker crashes with zero duplicate steps or leaked sandboxes; a warm pool cut sandbox start from **[X] ms** to **[Y] ms** p50

| Placeholder | Benchmark | Section |
|---|---|---|
| X% → Y% resolve rate on N tasks | Ablation E1, same model, official grader | §12.1 |
| $Z per resolved task | Cost accounting E2 | §12.2 |
| 100% of 500 injected crashes, zero duplicates/leaks | Chaos E4 (fake model, free) | §12.4 |
| X ms → Y ms sandbox start | Sandbox perf E3 | §12.3 |

**Honesty notes (keep them in the README):**
- With 50 tasks, a difference of a few points can be noise. Report the paired test result (§12.1). If the gain isn't significant, say "raised from X% to Y% (n=50, not significant)" or report the stronger, defensible metric (e.g. reviewer precision) instead.
- The resolve rate depends heavily on the model. Name the model in the README and on the resume if asked; the claim is the **relative** gain with the model held fixed.
- Public benchmarks may be in model training data (contamination). That affects absolute rates more than the ablation, which is another reason to lead with the relative result.
- "Zero duplicate steps" means no completed step is executed twice. The step that was in flight when a crash hit is re-run (at-least-once), and the wasted tokens are reported, not hidden.

---

## 3. Goals and non-goals

**Goals**
- Agent-generated code can never touch the host, the network or another task's sandbox
- Any process can be killed at any moment and the run still completes correctly, with no leaked sandboxes
- Every run is reproducible from a config file plus a commit, and every resume number comes from a script
- Each agent stage can be switched off, so the value of each one can be measured

**Non-goals**
- Beating the SWE-bench leaderboard (the goal is sound infrastructure and honest measurement, not state-of-the-art prompting)
- A general-purpose agent framework, a UI beyond a static run report, multi-host scheduling (stretch), training or fine-tuning models

---

## 4. Workflow specification (what the agent must implement exactly)

### 4.1 Stages

```
            ┌─────────┐   plan.json   ┌─────────┐  patch.diff  ┌─────────┐ test_report  ┌──────────┐
 task ────▶ │ PLANNER │─────────────▶ │  CODER  │────────────▶ │ TESTER  │────────────▶ │ REVIEWER │──▶ approve ──▶ DONE
            └─────────┘               └─────────┘              └─────────┘              └──────────┘
             read-only                 own sandbox ▲             fresh sandbox               no exec
             sandbox                   (snapshots) │             + patch applied                 │
                                                   │                                             │
                                                   └──── feedback (failing tests / review) ◀─────┘
                                                         attempt < max_attempts, budget left
```

| Stage | Sees | Can do | Produces |
|---|---|---|---|
| **Planner** | issue text, repo tree, search results | read files, `rg`, list dirs, **no writes, no exec of repo code** | `plan.json`: suspected files, root-cause hypothesis, steps, test strategy |
| **Coder** | issue, plan, feedback from previous attempts | read/write files, run shell commands in its sandbox | a patch (`git diff` against the base commit), via `submit` |
| **Tester** | issue, plan, the patch. **Not** the coder's transcript or reasoning | write test files, run tests in a fresh sandbox | `test_report.json` (below) |
| **Reviewer** | issue, patch, test report | read files only | `verdict.json`: `approve` or `request_changes`, reasons with `file:line` |

**The orchestrator is code, not an LLM.** It owns the state machine, budgets, retries and all decisions about what happens next.

### 4.2 Tester protocol (the fail-to-pass check)
1. Start a sandbox from the task's **base snapshot** and apply the patch. If it doesn't apply cleanly → `patch_apply_failed`, sent back to the coder.
2. Run the repo's existing relevant tests (selected by file proximity to the patch, capped at a time budget) on the patched code. Regressions are reported.
3. Write new tests for the issue. Run them on the **patched** code: they must pass.
4. Run the same new tests on the **unpatched** base code: they should fail. A new test that passes on both proves nothing; it's flagged `non_discriminating` and doesn't count as evidence.
5. Rerun any failing test up to 3 times. Inconsistent results are marked `flaky` and excluded from the verdict (and reported).

```json
{ "patch_applied": true,
  "existing": {"passed": 41, "failed": 0, "regressions": []},
  "new_tests": [{"id": "test_issue_123_empty_input", "patched": "pass", "base": "fail", "discriminating": true}],
  "flaky": [], "summary": "1 discriminating test; no regressions" }
```

### 4.3 Retry and feedback policy
- On `request_changes`, failing tests, regressions or a patch that doesn't apply: the coder resumes **from its last workspace snapshot** (not from scratch) with condensed feedback (failing output truncated to N lines, reviewer reasons).
- `max_attempts` (default 3) per task. On exhaustion the task is marked `failed` with the reason and full trace.
- **Final submission policy** (configurable, default shown): submit the last approved patch; if none was approved, submit the attempt with the most discriminating passing tests and no regressions; if none exists, submit nothing. The eval report counts each case separately.

### 4.4 Budgets and loop detection
Per task: max tokens, max cost (USD), max wall time, max tool calls per agent turn sequence, max attempts. Per run: hard USD cap.
- A budget breach ends the task with `budget_exceeded:<kind>`; it never silently truncates. Turn and tool-call limits apply per agent session (one role in one attempt) and end only that session when there are several attempts (ADR 0007, M6 amendment).
- **Loop detection:** the same tool call with the same arguments 3 times in a row, or N turns with no change to the workspace diff → the turn sequence is stopped and the attempt ends with `stalled`.

### 4.5 Information isolation (the anti-leakage rules)
- Hidden evaluation tests (SWE-bench `FAIL_TO_PASS` / `PASS_TO_PASS` and the gold patch) **never** enter any sandbox or prompt. Grading happens after the run, in the official harness.
- Sandboxes have **no network** during agent runs, so the fix can't be looked up.
- Only the orchestrator holds model API keys. A test asserts that the sandbox environment contains no key-like variables.
- Repo content and issue text are **untrusted input** (prompt injection). The worst an injected instruction can do is act inside its own sandbox, which is the point of the design.

---

## 5. Architecture

```
                         bench/ (eval runner, chaos, sandbox perf)  ── results/*.json
                                         │
┌──────────────────────────── orchestrator/ (Python, asyncio) ───────────────────────────────┐
│  scheduler: task queue with leases, concurrency limits                                      │
│  workflow/: state machine · event store (SQLite WAL) · budgets · retry policy · resume      │
│  agents/:   planner · coder · tester · reviewer  (prompts + tool schemas, versioned)        │
│  models/:   provider adapters (Anthropic, OpenAI, OpenAI-compatible) · fake scripted model  │
│             · record/replay cassettes                                                       │
│  tools/:    read_file · write_file · apply_patch · run · search · list_dir · submit         │
│  eval/:     SWE-bench loader · subset files · prediction writer · official-grader adapter    │
│             · statistics (McNemar, bootstrap) · failure taxonomy · HTML run report          │
│  trace/:    per-task JSONL traces (+ optional OpenTelemetry export)                          │
└───────────────────────────────┬─────────────────────────────────────────────────────────────┘
                                │ HTTP/JSON over a unix socket (or localhost + bearer token)
┌───────────────────────────────▼──────────── sandboxd/ (Rust, tokio + axum) ─────────────────┐
│  api: create · exec · files · snapshot · lease · destroy · /health · /metrics               │
│  pool: warm pools per (image, limits) · claim/release · refill                              │
│  snapshot: workspace snapshots (overlay upper dir → content-addressed tar.zst) · restore     │
│  lease + reaper: TTL leases, heartbeat renewal, orphan reconciliation at startup             │
│  limits: cpu, memory, pids, disk, exec timeout, output caps                                 │
│  backends: Docker API via bollard, runtime = runc (dev) | runsc/gVisor (default)            │
│            | Firecracker (stretch, KVM hosts only)                                          │
└─────────────────────────────────────────────────────────────────────────────────────────────┘
```

---

## 6. Component design

### 6.1 sandboxd API (HTTP/JSON, versioned under `/v1`)

| Method | Path | Body → Response |
|---|---|---|
| POST | `/v1/sandboxes` | `{image, limits{cpus, mem_mb, pids, disk_mb}, network:"none", from_snapshot?, ttl_s, labels}` → `{id, source:"pool"\|"cold", start_ms}` |
| POST | `/v1/sandboxes/{id}/exec` | `{cmd[], cwd, env, timeout_s, stdin?, max_output_bytes}` → `{exit_code, stdout, stderr, truncated, duration_ms, killed: null\|"timeout"\|"oom"}` |
| GET / PUT | `/v1/sandboxes/{id}/files?path=` | read / write one file (size-capped, path confined to the workspace) |
| POST | `/v1/sandboxes/{id}/snapshot` | → `{snapshot_id}` (content-addressed) |
| POST | `/v1/sandboxes/{id}/lease` | heartbeat: extends the TTL |
| DELETE | `/v1/sandboxes/{id}` | destroy (idempotent) |
| GET | `/v1/pool`, `/health`, `/metrics` | pool state, liveness, Prometheus metrics |

- **Errors** are typed JSON (`{code, message}`) with stable codes: `not_found`, `capacity`, `limit_exceeded`, `backend_error`, `invalid_path`.
- **Idempotency:** `POST /v1/sandboxes` accepts an `Idempotency-Key` header, so an orchestrator retry after a timeout doesn't create two sandboxes.
- **Exec** kills the whole process group on timeout and reports why. Output beyond `max_output_bytes` is truncated with a marker (agents get the head and the tail).

### 6.2 Isolation and limits
- **Runtime:** gVisor (`runsc`) by default on Linux: a user-space kernel that intercepts syscalls, so a kernel exploit inside the sandbox hits gVisor, not the host. `runc` is allowed in dev (e.g. on macOS) and clearly marked as **not isolated** in logs and metrics.
- **Container hardening (every runtime):** non-root user, `--cap-drop=ALL`, `no-new-privileges`, read-only root filesystem plus a writable workspace and a size-capped `/tmp`, `--network none`, `--pids-limit`, `--memory` with swap equal to memory, `--cpus`, no Docker socket, no host mounts except the workspace.
- **Disk:** the workspace lives on a size-capped volume (a loop-mounted file or an XFS project quota; ADR 0005 decides). Exceeding it fails writes inside the sandbox, never on the host.
- **The escape suite** (`sandboxd/tests/escape/`) runs real attacks and expects each to be contained: outbound TCP, DNS resolution, fork bomb, memory hog, disk fill, CPU hog (stays at quota), reading host paths, writing outside the workspace, setuid escalation, `/proc/sys` writes, seeing other sandboxes' processes, looking for the Docker socket. The report is "N/N contained" per runtime.

### 6.3 Warm pool
- One pool per `(image, limits)` key, with a target size and max size from config.
- Pool entries are created and **paused** (`docker pause`); claiming one unpauses it and attaches the workspace. Released sandboxes are **destroyed, never reused** (no state leaks between tasks), and the pool refills in the background.
- Metrics: claim latency, hit rate, refill lag. The pool never exceeds the host capacity limit (§6.5).

### 6.4 Workspace snapshots
- A snapshot captures the workspace's changes relative to the image (the overlay upper dir, or a `git`-aware diff plus untracked files), stored as a content-addressed `tar.zst` in a local store (optionally S3).
- **Restore** = a new sandbox from the same image plus the snapshot extracted into the workspace. Process state is **not** restored; agents are written so a step can always restart from files alone.
- Snapshot points: the task's base state (after repo checkout and environment check), and after every completed coder step.
- Garbage collection: snapshots not referenced by any live task are deleted after the run (reference counting in the event store).

### 6.5 Leases, capacity and the reaper (no leaks)
- Every sandbox has a lease (default TTL 120 s) that the orchestrator renews by heartbeat. When a lease expires (the orchestrator died or hung) the reaper destroys the sandbox.
- **At startup**, sandboxd lists every container with the label `asbx.managed=true` and destroys any that isn't in its live table: crash-safe even if sandboxd itself was killed.
- **Capacity:** sandboxd refuses `create` (`capacity` error) beyond a configured max of concurrent sandboxes and memory reserved. The orchestrator queues instead of failing.
- The chaos benchmark checks `docker ps` after every run: **zero leaked sandboxes** is a test assertion, not a hope.

### 6.6 Durable orchestration (the event store)
- **SQLite in WAL mode** (Postgres optional behind the same interface; ADR 0004). Tables:
  - `runs(run_id, config_json, git_sha, started_at, status)`
  - `tasks(run_id, task_id, status, lease_owner, lease_expires_at, attempt, final_reason)`
  - `steps(step_id PK, run_id, task_id, stage, attempt, seq, status, input_hash, output_json, tokens_in, tokens_out, cost_usd, snapshot_id, started_at, ended_at)`
  - `events(seq PK, run_id, task_id, type, payload_json, ts)`: append-only
  - `predictions(run_id, task_id UNIQUE, patch, policy_case)`
- **Step identity** = `(run, task, stage, attempt, seq)`. A step is recorded `started` before it runs and `completed` with its output after. On resume, completed steps are **replayed from the log** (no model call, no cost), and the in-flight step is re-executed from its last snapshot.
- **Workers** claim tasks with a lease (`UPDATE ... WHERE lease_expires_at < now`). If a worker dies, its lease expires and another worker resumes the task. The `UNIQUE` constraint on predictions makes the final write exactly-once.
- **Model call results are cached by input hash** inside a run, so a retried step with an identical prompt doesn't pay twice.

### 6.7 Model layer
- One `Model` protocol: `complete(messages, tools, params) -> Response` with token usage and cost computed from a versioned price table (config, not code).
- Adapters: Anthropic, OpenAI, and any OpenAI-compatible endpoint (DeepSeek, Gemini's compat endpoint, local vLLM). Retries with exponential backoff and jitter on 429/5xx; timeouts on every call.
- **Fake scripted model** for tests and chaos runs: replays a script of tool calls, so the full pipeline runs in CI for free and deterministically.
- **Record/replay cassettes:** a real run can be recorded once (request hash → response) and replayed in tests. Tests never make paid calls.

### 6.8 Agents and tools
- Prompts live in `orchestrator/src/agentsandbox/agents/prompts/*.md` with a version string recorded in every step, so results can be tied to the exact prompt.
- Tools are JSON-schema functions that map to sandboxd calls: `read_file`, `write_file`, `apply_patch`, `run`, `search` (`rg`), `list_dir`, `submit`. The planner and reviewer get a **read-only** tool subset (enforced by the orchestrator, not by prompt).
- Tool results are truncated with head/tail markers to a token budget, so a huge test log can't blow the context.

### 6.9 Eval harness
- **Dataset:** a fixed **50-task subset of SWE-bench Verified** (human-validated tasks), sampled stratified by repo with a fixed seed. The list of instance IDs is committed in `orchestrator/src/agentsandbox/eval/subsets/verified-50.txt`. ADR 0009 records the choice and the alternatives (Lite, full Verified).
- **Environments:** the official prebuilt SWE-bench instance images, run by sandboxd under gVisor. These images are x86_64 and large, so real evals run on a Linux x86 host (§8.1). Local development uses the **toy task suite** (`tasks/toy/`: ~10 small Python repos with a planted bug, an issue text and hidden tests), which is fast, free with the fake model, and runs in CI.
- **Grading:** predictions are written in the SWE-bench JSONL format and graded with the **official `swebench` harness**, never a re-implementation. The harness version is recorded in results.
- **Parallelism:** N tasks concurrently, limited by sandboxd capacity; throughput (tasks/hour) is reported per concurrency level.

### 6.10 Run report
A static HTML page per run (`bench/reports/<run_id>.html`): resolve rate per config with CIs, cost per resolved task, the failure taxonomy table, and a link per task to its trace (each model call, tool call and sandbox operation with timings and tokens).

**Failure taxonomy** (rule-based classifier over the event log): `no_patch`, `patch_apply_failed`, `tests_fail`, `regression`, `review_rejected_exhausted`, `budget_exceeded:*`, `stalled`, `sandbox_error`, `approved_but_wrong` (approved by the pipeline, failed by the official grader). The last one measures how much the pipeline's own verification can be trusted.

### 6.11 Issue to pull request (M12)
Point the pipeline at a real repo: `agentsandbox fix <issue URL>` takes a GitHub issue and ends in a draft pull request, or in a report saying why there isn't one.

1. **Read the issue** through an issue-source interface. GitHub is the only source in use. A Jira source is built and tested against a fake server, but it is off by default and never used with a real account in M12.
2. **Clone the repo at a fixed commit** and record it.
3. **Build an image with the repo's dependencies,** before any agent runs. A small config file in the repo gives the Python version, install command and test command. First version: Python repos tested with pytest.
4. **Run the pipeline** (§4) with the same sandboxes, budgets and crash recovery as an eval task. Agent sandboxes still have no network (ADR 0010).
5. **Verify** with the tester protocol (§4.2). There are no hidden tests here, so the pipeline's own evidence is all there is, and the report says so.
6. **Output:** the patch, the new tests, the test evidence, the cost and a link to the trace. With verified evidence, a draft pull request carries them. Without it, no pull request is opened.

**Rules**
- **A person decides.** Pull requests are always drafts. Nothing is merged, released or pushed to an existing branch.
- **The issue text and the repo are untrusted** (§4.5). Installing dependencies runs the repo's own code with a network, so ADR 0015 must decide how that build is isolated. It never sees a key or a token.
- **The GitHub token stays in the orchestrator.** It has the least access that works, is used only to read the issue and open the pull request, and never appears in a sandbox, prompt, trace or report.
- **Every run has a spending cap.** Starting from an issue label works only for repos on an allowlist and labels added by people with write access.
- **One pull request per run:** a crash and resume never opens a second one.

---

## 7. Data and fixtures

| Item | What | Where |
|---|---|---|
| Toy task suite | ~10 small Python repos with a bug, an issue, hidden tests | `tasks/toy/` (committed, tiny) |
| SWE-bench Verified subset | 50 instance IDs, fixed seed | `orchestrator/.../eval/subsets/` |
| SWE-bench instance images | official prebuilt images | pulled by `make images` (not committed) |
| Cassettes | recorded model responses for tests | `orchestrator/tests/cassettes/` |
| Price table | per-model token prices with a date | `orchestrator/config/prices.toml` |

---

## 8. Infrastructure

### 8.1 Eval / bench host (`infra/`, CDK TypeScript)
```
BenchStack (ephemeral; `make bench-up` / `make bench-down`)
├─ VPC: 1 public subnet, no NAT; S3 gateway endpoint
├─ EC2 c7i.4xlarge (x86, required by SWE-bench images), gp3 root volume ≥ 300 GB for images
│    user data: Docker + gVisor (runsc) + Rust + uv; clone repo at a given commit; pre-pull subset images
├─ S3 bucket: results upload, snapshot store (lifecycle: 7 days)
├─ SSM Parameter Store: model API keys (SecureString), read by the instance role at run start
├─ SSM Run Command documents: run-eval (commit, config) and run-bench (benchmark name) → results JSON to S3
└─ IAM: instance role limited to the bucket, the parameters and SSM; tags project=Agent-Sandbox env=bench; Budget alarm
```
- `bench/cloud.py` creates the stack, runs the requested matrix through SSM, pulls results into `bench/results/`, and destroys the stack.
- **Model spend is the main cost, not EC2.** Before any real run, the runner does a 5-task pilot, prints the projected cost for the full matrix, and requires `--confirm`. The per-run USD cap in config is enforced by the orchestrator.

### 8.2 Firecracker backend (stretch)
Needs KVM: a `.metal` instance or a KVM-capable host. Same API, different backend; compared on boot time and density in §12.3.

### 8.3 CI/CD
- `ci.yml` (PR): Rust fmt/clippy/tests; Python ruff/mypy/pytest; **end-to-end toy run** with the fake model through a real sandboxd (Docker + runc on the runner; gVisor installed if available); escape suite.
- `nightly.yml`: chaos run (200 crash injections, fake model), escape suite under gVisor, toy suite with cassettes.
- `release.yml` (tag): sandboxd binary for linux x86_64/aarch64, container image to GHCR.

---

## 9. Observability
- **sandboxd metrics:** `asbx_sandbox_start_seconds{source,runtime}` (histogram), `asbx_exec_seconds`, `asbx_active_sandboxes`, `asbx_pool_size{key}`, `asbx_pool_claims_total{result=hit|miss}`, `asbx_reaped_total{reason=lease|orphan}`, `asbx_exec_killed_total{reason=timeout|oom}`, `asbx_snapshot_bytes`.
- **Orchestrator metrics:** `asbx_tasks{state}`, `asbx_model_tokens_total{model,stage,direction}`, `asbx_cost_usd_total{model,stage}`, `asbx_step_retries_total{stage}`, `asbx_recoveries_total`.
- **Traces:** one JSONL trace per task with a run id and task id on every line; optional OpenTelemetry export (spans: task → stage → model call / tool call → sandbox op).

---

## 10. Security
- sandboxd listens on a unix socket by default (filesystem permissions) or localhost with a bearer token; it never binds to a public interface.
- Paths in the file API are canonicalised and confined to the workspace (tested against `..`, symlinks and absolute paths).
- API keys: env or SSM, orchestrator only; never logged (a log redaction test), never passed to sandboxes (a test inspects the sandbox environment).
- Untrusted content (issue text, repo files, tool output) is wrapped and labelled as data in prompts; no agent can trigger an action outside its sandbox regardless of what it's told.

---

## 11. Reliability and failure modes

| Failure | Behaviour | Recovery |
|---|---|---|
| Sandbox OOM / timeout | exec returns `killed: oom\|timeout` | reported to the agent as a tool result; the agent can adapt |
| Sandbox crashes or disappears | exec returns `not_found` / `backend_error` | step restarts in a new sandbox from the last snapshot |
| Orchestrator worker killed | task lease expires | another worker resumes from the event log; completed steps replayed, not re-run |
| sandboxd killed | orchestrator calls fail; containers orphaned | orchestrator retries with backoff; sandboxd reconciles orphans at startup |
| Model API 429 / 5xx / timeout | adapter retries with backoff and jitter | after max retries the step fails with `model_error` (counted separately) |
| Budget exceeded | task stops | `budget_exceeded:<kind>` in taxonomy |
| Agent loops | loop detector stops it | attempt ends `stalled`; feedback to next attempt |
| Flaky test | rerun 3× | marked flaky, excluded from verdict, reported |
| Host disk fills (images/snapshots) | create fails with `capacity` | snapshot GC; pre-run disk check; alarm |

---

## 12. Benchmarks and experiments

Every number comes from a script in `bench/` writing `bench/results/<name>-<date>-<sha>.json` (CONVENTIONS → Benchmark rules).

### 12.1 E1: Ablation (produces "X% → Y%")
- **Configs**, all with the same model, prompts version and budgets:
  1. `coder` only (one attempt, submit whatever it produces)
  2. `coder+retry` (coder with self-run tests and max_attempts=3, no separate agents) — **this isolates the value of separate agents from the value of simply retrying**
  3. `coder+tester` (independent tester feedback)
  4. `full` (planner + coder + tester + reviewer)
- 50-task subset; run each config **≥2 times** if budget allows (model sampling is nondeterministic); report mean and range.
- **Statistics:** each task is paired across configs, so compare with **McNemar's test** on the discordant pairs, plus a bootstrap 95% CI on the resolve rate. Report p-values honestly.
- The headline is `coder` (or `coder+retry`) vs. `full`.

### 12.2 E2: Cost and verification quality
- Tokens, USD and wall time per task and **per resolved task**, per config and per stage.
- **Reviewer quality vs. the official grader:** precision (approved → actually resolved) and recall (resolved → approved). Same for "tester found a discriminating test".
- Failure taxonomy distribution per config.

### 12.3 E3: Sandbox performance (produces "X ms → Y ms")
- Start latency p50/p99: cold (runc), cold (gVisor), warm pool (gVisor); 1,000 creates each, closed-loop at concurrency 1 and 16.
- Exec overhead: gVisor vs. runc on a syscall-heavy microbenchmark and on a real test suite (`pytest` on a toy repo); report the slowdown ratio.
- Density: sandboxes per host at 512 MB limit before exec p99 degrades past 2× baseline; memory overhead per idle sandbox per runtime.
- Snapshot size and snapshot/restore latency vs. workspace size.
- Stretch: the same rows for Firecracker.

### 12.4 E4: Chaos (produces "100% of 500 crashes")
- Fake model, toy suite, 32 concurrent tasks. A chaos driver kills a random target at random times: a sandbox (`docker kill`), an orchestrator worker (`SIGKILL`), or sandboxd itself.
- Assertions per run: every task reaches a terminal state; final outputs match a crash-free reference run; no step marked `completed` twice; `predictions` has one row per task; **zero containers** with the managed label left after shutdown.
- Report: injections, recovery rate, mean recovery time, wasted (re-executed) steps.

### 12.5 E5: Isolation
- The escape suite (§6.2) per runtime: N/N contained. Documented, not a percentage on the resume.

### 12.6 E6: Throughput
- Tasks/hour vs. concurrency (1, 4, 8, 16, 32) on the bench host with the fake model (scheduler and sandbox overhead only) and with a real model on 10 tasks (to show where model latency dominates).
- **M10 (2026-12-23):** the real-model run is dropped: it costs money and would need a model key on the bench host. E6 is measured with the fake model only.

---

## 13. Testing strategy

| Layer | What | Tooling |
|---|---|---|
| Unit (Rust) | limit translation, path confinement, lease expiry, pool accounting, snapshot hashing | cargo test |
| Integration (Rust) | create/exec/snapshot/restore/destroy against real Docker; reconciliation after restart | cargo test (needs Docker) |
| Escape suite | real attacks inside sandboxes (§6.2) | cargo test, CI + nightly under gVisor |
| Unit (Python) | state machine transitions, budget accounting, retry policy, loop detector, taxonomy classifier, McNemar/bootstrap | pytest |
| Property (Python) | random crash points in the step sequence → resume always reaches the same terminal state | hypothesis |
| End-to-end | toy suite, fake model, real sandboxd | pytest, CI |
| Replay | toy tasks with recorded real-model cassettes | pytest, nightly |
| Chaos | §12.4 | nightly |

---

## 14. Milestones

**Resume-ready cut line: after M8.** M9+ makes it better but isn't needed for the bullets.

| # | Milestone | Acceptance criteria |
|---|---|---|
| M1 | sandboxd core | See `docs/tasks/M1.md` |
| M2 | Isolation | gVisor runtime; hardening flags; escape suite passing under gVisor (CI or nightly); runc marked not-isolated |
| M3 | Warm pool, snapshots, leases | Pool with claim/refill; snapshot/restore; leases + reaper + startup reconciliation; E3 start-latency rows |
| M4 | Single-agent loop | Model protocol + one real adapter + fake model + cassettes; tools; coder solves ≥ 7/10 toy tasks with a real model (recorded once); JSONL traces |
| M5 | Durable orchestrator | Event store, step identity and replay, task leases, budgets, loop detection; property test for resume; E4 chaos harness passing 200 injections |
| M6 | Multi-agent pipeline | Planner, tester (fail-to-pass protocol, flaky reruns), reviewer (structured verdicts); feedback loop; submission policy; config flags to disable each stage |
| M7 | Eval harness | SWE-bench Verified subset file; image pull; prediction writer; official grader adapter; parallel runner; cost pilot + cap; HTML run report with taxonomy |
| M8 | Experiments | E1 + E2 on the 50-task subset (on the bench host); statistics in the report; README results table filled |
| M9 | Observability polish | Prometheus metrics complete; optional OTel export; Grafana dashboard JSON |
| M10 | Cloud bench automation | CDK BenchStack, `bench/cloud.py`, E3/E4/E6 on the bench host, results committed |
| M11 | Firecracker (stretch)  | Backend on a KVM host; E3 rows for Firecracker |
| M12 | Issue to pull request | §6.11, in this order: **(0)** agent fixes from M8's findings: a cheaper planner, a budget based on cost, the patch format the model tries first (conversations are not shortened: ADR 0007, M12a amendment); **(a)** GitHub issue → local patch and report; **(b)** draft pull request; **(c)** start from an issue label; **(d)** Jira source, built and tested against a fake server, off by default. Tests use the fake model and a fake GitHub; one real issue on a repo we own is the demo |

---

## 15. ADRs to write
1. Sandbox technology: runc vs. gVisor vs. Firecracker, and the backend trait
2. sandboxd API: HTTP/JSON vs. gRPC; unix socket vs. TCP; bollard vs. shelling out to the Docker CLI
3. Orchestrator: hand-built durable engine in Python vs. Temporal vs. Rust
4. Event store: SQLite WAL vs. Postgres vs. Redis
5. Workspace snapshots and disk limits: overlay upper dir vs. `docker commit` vs. CRIU; loop volume vs. XFS quota
6. Agent roles and information isolation (who sees what, and why the tester can't see the coder's transcript)
7. Retry, feedback and submission policy; budgets
8. Model abstraction and testing without paid calls (fake model, cassettes)
9. Eval dataset, subset and grading (Verified-50, official harness) and statistics (McNemar, bootstrap)
10. Network policy: no network during agent runs
11. Leases and reconciliation for leak-free cleanup
12. Paid evals on GitHub runners
13. Metrics and trace export
14. Bench host
15. Issue to pull request: issue sources, isolation of the dependency build, GitHub credentials, when a pull request is opened (M12)

---

## 16. Stretch goals
- Firecracker backend with memory snapshots (true process-state restore)
- Multi-host scheduling (several sandboxd hosts behind one scheduler)
- Best-of-N sampling with the reviewer as a selector; compare to the ablation
- An egress proxy with a domain allowlist for tasks that need package installs

---

## 17. Risks

| Risk | Mitigation |
|---|---|
| Model spend runs away | 5-task pilot + projected cost + `--confirm`; per-task and per-run caps; provider keys with spend limits; fake model for everything except E1/E2 |
| SWE-bench images are big and x86-only | 50-task subset; pre-pull on the bench host; toy suite for local work |
| gVisor incompatibilities with some test suites | runc fallback per task, recorded and reported (never silent); count how often |
| The ablation shows no significant gain | That's a valid finding; report it, and lead with reviewer precision, cost and the infra numbers instead |
| Too much time on prompts | Prompts are versioned and frozen before E1; the project is judged on infrastructure and measurement |
| Docker-in-CI limitations (gVisor on hosted runners) | escape suite under runc in PR CI; gVisor in nightly or on the bench host |
| A malicious issue or repo steers the agents, or attacks the dependency build (M12) | No network or keys in agent sandboxes; the build is isolated (ADR 0015); draft PRs only, reviewed by a person |
| Real repos don't install or their tests don't run (M12) | Python and pytest only at first; explicit install and test commands; stop before any model call if the tests can't run on the base commit |

---

## 18. Interview prep (answer out loud)
1. Why gVisor over plain containers? What does it cost in performance, and where did you measure it? When would you pick Firecracker?
2. Walk through what happens when a worker is `kill -9`'d mid-step. What's replayed, what's re-run, and why can't a prediction be written twice?
3. How do you guarantee no sandbox leaks, even if sandboxd itself crashes?
4. Why can't the tester see the coder's transcript? What's a discriminating test, and why does it matter?
5. Your ablation went from X% to Y% on 50 tasks. Is that significant? Why McNemar and not a two-proportion test?
6. Why include `coder+retry` as a baseline?
7. How do you know the reviewer is useful? What's its precision against the official grader?
8. How do you stop prompt injection in an issue from doing damage?
9. How do you test the whole pipeline in CI without paying for a single model call?
10. What would change to run this on 100 hosts?
