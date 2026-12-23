# 0003. Orchestrator engine: a hand-built durable engine in Python

Status: accepted
Date: 2026-12-10

## Context
M5 makes the orchestrator durable (SPEC §6.6, §11, §12.4). A task must survive three kinds of crash: its sandbox killed, its worker process `SIGKILL`ed, and sandboxd killed. Completed work must not be redone (bullet B: "zero duplicate steps"), the step that was running when the crash hit may run again (at-least-once, with the waste reported), and the final prediction is written exactly once.

Constraints:
- **One developer, one host.** The engine runs on a laptop, a 4-CPU VM, GitHub's runners and one bench host. Anything that needs a cluster to operate costs more than it saves.
- **The engine is the thing being shown.** Bullet B and interview question 2 (SPEC §18) are about how resume works, so the mechanism has to be visible and testable, not hidden in a platform.
- **Everything else is Python:** the model layer, tools, agents and the SWE-bench harness (M7).
- **Agents run in sandboxes, so a step's side effects live in a workspace.** sandboxd already offers content-addressed workspace snapshots (ADR 0005). Measured on a toy workspace (2026-12-10, 20 snapshots each): a snapshot takes 38 ms p50 under runc (Docker Desktop, tmpfs) and 30 ms p50 under gVisor (Lima VM, XFS volume); a new sandbox restored from a snapshot takes 218 ms and 194 ms p50, against 157 ms and 148 ms for a plain create.

## Options
1. **Hand-built engine in Python (asyncio) over an event store.** Steps are recorded `started` and `completed` in a database (ADR 0004); resume replays completed steps from the log and re-runs the one in flight from the last snapshot. Pros: no new service; every guarantee is code we can test and explain; fits the existing async client and model layer. Cons: we own the hard parts (leases, fencing, replay) and their bugs. Cost to switch later: moderate. Steps already look like Temporal activities (recorded input, recorded output), so moving is mostly mechanical.
2. **Temporal (Python SDK).** Workflows are replayed deterministically from Temporal's history; activities are retried. Pros: battle-tested durability, timers, visibility UI. Cons: a server to run everywhere (dev, CI, nightly, bench host); workflow code must be deterministic under Temporal's sandbox rules; and the mechanism the project is meant to demonstrate becomes Temporal's, not ours. Cost to switch later: high in both directions, since workflow code is shaped by the SDK.
3. **Engine in Rust, beside or inside sandboxd.** Pros: one language for the infrastructure, strong typing for the state machine. Cons: splits the agent loop from the Python model layer, tools and SWE-bench harness, so every step crosses a process boundary; much more code for the same guarantees. Cost to switch later: high.
4. **A task queue or workflow library (Celery, Prefect, DBOS).** Pros: queues and retries out of the box. Cons: Celery and Prefect retry whole tasks, not steps with recorded outputs, so "no completed step runs twice" still has to be built on top; DBOS is closest in model but adds Postgres and a framework the interview would then be about. Cost to switch later: moderate.

## Decision
**Option 1: a hand-built durable engine in Python.** It needs no service on any of the four machines, and it keeps the recovery mechanism in this repo, where the property test and the chaos harness can attack it directly.

How it works:
- **Steps.** Step identity is `(run, task, stage, attempt, seq)` (SPEC §6.6). M5's steps are:
  - `setup`: create the sandbox, write the repo, commit it, take the **base snapshot**;
  - one step per **coder turn**: the model call, every tool call it asked for, then a workspace snapshot and a hash of the workspace diff;
  - `capture` (the patch), `grade` (the toy grader), `predict` (the prediction write).

  One turn per step, because a turn is the smallest unit whose workspace state can be snapshotted and whose effects are fully recorded. The measured snapshot cost (30–40 ms) is small next to a model call. A coarser step (a whole coder attempt) would rely on the model-call cache to avoid paying twice, but would re-run every tool call of the attempt after a crash.
- **Recording.** A step is written `started` before any side effect and `completed`, with its output, after. A coder turn's output holds the assistant message (with `reasoning_content`), the tool results exactly as sent to the model, the snapshot id, the diff hash, usage and cost.
- **Resume.** Completed steps are replayed from the log: the conversation is rebuilt from their outputs, with no model call and no sandbox call. The step in flight is re-executed in a new sandbox restored from the last completed step's snapshot (the base snapshot if no turn completed). Its earlier, unfinished execution is recorded as wasted (time, and tokens if its model call wasn't cached).
- **Model-call cache.** Each model response is stored, keyed by (run, task, sha256 of the exact canonical request: model, messages, tools, params), as soon as it returns. A re-executed turn whose request is identical is served from the cache. The key is the exact request, not the cassette-normalised one, so two different requests can never share a response.
- **Turn-indexed fake model and cassettes.** The fake model and cassette replay pick their step from the number of assistant messages in the request, not from a counter in memory, so a resumed task carries on from the right step. M4's recordings keep working: without crashes, the two orderings are the same.
- **Workers.** Separate OS processes, each running several tasks concurrently under asyncio. A worker claims a task with a lease (`UPDATE … WHERE lease_expires_at < now`), renews it by heartbeat, and gives it up when the task ends. Defaults: lease 30 s, heartbeat 10 s (chaos runs use shorter values).
- **Fencing.** Every claim increments the task's `lease_epoch`. Every write a worker makes for a task (step started or completed, events, cache entries, the prediction) checks the worker id and epoch in the same transaction. A worker that lost its lease, for example after a long pause, can't record anything and abandons the task. A false takeover is therefore safe, though it wastes the in-flight step.
- **Sandboxes.** The task row records its current sandbox id. A worker that takes over a task destroys that sandbox first (best effort; the sandbox lease and reaper are the backstop, ADR 0011). Creates carry an idempotency key built from the step id, the epoch and a counter, so a create retried after a transport error doesn't make a second sandbox.
- **Infrastructure failures** (policy in ADR 0007):
  - a lost sandbox (`not_found`, a sandbox that died) restarts the step from the last snapshot;
  - sandboxd unreachable: calls retry with backoff for a bounded time, then the step restarts as above. After a sandboxd restart its reconciliation has destroyed the instance's sandboxes, so every running task restarts its step; snapshots survive on disk;
  - `capacity` from sandboxd is waited out with backoff, not counted as a failure (SPEC §6.5).
- **Snapshot garbage collection.** Snapshot ids referenced by steps are counted per task. When a task ends, its snapshots are deleted unless another live task references the same id (content addressing means two runs of the same toy task share a base snapshot).
- **Exactly-once prediction.** `predictions` has `UNIQUE(run_id, task_id)` and the write is fenced, so a re-executed `predict` step finds the row and does nothing.
- **Traces.** The per-task JSONL trace is appended to by whichever worker runs the task. Each worker session writes a `resumed` line naming the worker, the epoch and the step it resumed from; `seq` is ordered within a session.

### Amendment 2026-12-23 (M6: several roles and attempts), accepted
- **Steps** keep the identity `(run, task, stage, attempt, seq)`. New ones, in order:
  - `plan/1/k`: planner turns;
  - for each attempt `a`: `coder/a/k`, `capture/a/0`, `check/a/0` (ADR 0007's test check), `test/a/k` (tester turns), `verify/a/0` (code runs the tester's files), `review/a/k`, and `decide/a/0` (approve, retry or stop, with the feedback);
  - `select/1/0` (the submission policy), then `grade`, `predict` and `gc` as before.
  - Each agent session closes with an `_end` step, like `coder_end` today.
- **What runs next is a pure function of completed step outputs.** A resume recomputes it and can't choose differently. `decide` and `select` are recorded so the reasons can be read later.
- **Grading stays after `select`,** so a grade can never influence the pipeline.
- **Snapshots:**
  - `check` also snapshots base plus patch, which is where the tester and reviewer sessions start.
  - Coder and tester turns snapshot as in M5. Planner and reviewer turns don't, because they can't change files; a restarted turn begins again from the session's starting snapshot.
  - Attempt `a+1` starts from attempt `a`'s last coder snapshot.
- **One live sandbox per task at a time,** as now: base and patched runs happen one after the other. It's slower than running both at once, but takeover and capacity work exactly as in M5.
- **Fake model and cassettes** pick their step by turn within a session, so a script is chosen by role and attempt. A script file without roles is the coder's first attempt, so M4's scripts and recordings still work.
- **Code layout:** `engine.py` is split into the step machinery, one session runner shared by all roles, and the pipeline. The split comes first and changes no behaviour.
- **Store:** the schema version goes up, because old runs have step sequences the new engine can't resume. An old store is refused, not migrated.

## Consequences
- Easier: the chaos harness and the property test exercise our own recovery code; no service to deploy anywhere; resume costs nothing for completed steps; a crash wastes at most one turn.
- Harder: we own leases, fencing and replay, and a subtle bug there breaks the headline number. A snapshot per turn adds about 30–40 ms and a stored object per turn (deleted when the task ends). Every step's output must be enough to rebuild the conversation, so changing what a step records is a migration.
- Revisit if: the scheduler has to span several hosts (SPEC §16), which points towards Postgres (ADR 0004) and possibly Temporal; or snapshots per turn turn out expensive on SWE-bench repos (M7), in which case steps get coarser and lean on the model-call cache.

## Interview angle
- **Q: Why not just use Temporal?** A: Temporal would give durability, but it needs a server on every machine I run on, imposes its determinism rules on workflow code, and turns the thing I'm demonstrating into Temporal's mechanism. My steps are shaped like Temporal activities (recorded input and output), so moving later is mostly mechanical if the project ever needs multi-host scheduling.
- **Q: A worker is `kill -9`'d mid-turn. What happens?** A: Its task lease stops being renewed and expires. Another worker claims it with a higher epoch, destroys the old sandbox, replays the completed turns from the log without calling the model, restores the last snapshot into a new sandbox and re-runs the interrupted turn. If that turn's model call had already returned, the response comes from the cache; only its tool calls run again.
- **Q: How do you stop a slow-but-alive worker from writing after another worker took over?** A: Fencing. Every claim increments an epoch, and every write checks the writer's id and epoch in the same transaction, so a stale worker's writes are refused and it abandons the task. Without fencing a lease is only a hint.
