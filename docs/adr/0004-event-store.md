# 0004. Event store: SQLite in WAL mode

Status: accepted
Date: 2026-12-10

## Context
The durable engine (ADR 0003) records every step, every task lease and every prediction in a store, and every recovery reads it back. The store must:
- make a write durable once it returns, even if the process is `SIGKILL`ed a moment later;
- give transactions, so a lease check and the write it guards happen together (fencing);
- let several worker processes on one host read and write at once (32 concurrent tasks in E4);
- be queryable after the run, for the chaos assertions, the run report and the failure taxonomy (M7);
- run with nothing to install or operate on the laptop, the Lima VM, GitHub's runners and the bench host.

The write rate is modest: a few writes per coder turn, so tens per second at 32 concurrent tasks with the fake model, and far fewer with a real model.

## Options
1. **SQLite in WAL mode** (Python's standard `sqlite3`). Pros: a file, no server; real transactions; WAL lets readers run while one writer commits; survives process crashes; easy to copy, inspect and attach to a bug report. Cons: one writer at a time per database; one host only; Python's driver is synchronous, so calls go through a thread. Cost to switch later: low if access goes through one interface (below).
2. **Postgres.** Pros: many concurrent writers, `SELECT … FOR UPDATE SKIP LOCKED` for queues, multi-host. Cons: a server to run and reset in every environment, including CI; more moving parts in the chaos harness (is a failure ours or the database's?). Cost to switch later: low, behind the same interface.
3. **Redis (streams plus hashes).** Pros: fast, simple queue primitives. Cons: durability depends on AOF and fsync settings; no multi-key transactions with conditions beyond `WATCH`/Lua; awkward to query afterwards. Cost to switch later: moderate.
4. **Append-only JSONL files.** Pros: trivially simple. Cons: no transactions, so fencing and exactly-once predictions would be hand-rolled with file locks; querying means a full scan. Cost to switch later: high.

## Decision
**SQLite in WAL mode, behind a `Store` interface.** It gives real transactions and crash durability with no server on any of the four machines, and the write rate is far below what one SQLite writer handles.

Details:
- **Driver:** the standard library's `sqlite3`, no new dependency. Calls run in a worker thread (`asyncio.to_thread`) with one connection per thread, so the event loop never blocks on the database.
- **Settings:** `journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout` of a few seconds, `foreign_keys=ON`. In WAL mode, `NORMAL` keeps every committed transaction across a process crash, which is what E4 injects. A power loss could drop the last few commits; that would re-run steps (at-least-once) but can't duplicate a prediction, because of the unique constraint. Power loss is out of scope.
- **Transactions are short:** `BEGIN IMMEDIATE`, one or two statements, commit. Nothing slow (a model call, a sandbox call) runs inside a transaction.
- **One database file per run directory** by default (`.runs/<run_id>/store.db`), so runs don't contend with each other and a run can be archived whole. The schema still carries `run_id` everywhere, as in SPEC §6.6, so several runs can share a file if needed.
- **Schema** (SPEC §6.6, plus what ADR 0003 needs):
  - `runs(run_id, config_json, git_sha, started_at, status, spent_usd)`;
  - `tasks(run_id, task_id, status, lease_owner, lease_epoch, lease_expires_at, attempt, sandbox_id, spent_tokens_in, spent_tokens_out, spent_usd, active_s, final_reason)`;
  - `steps(step_id PK, run_id, task_id, stage, attempt, seq, status, executions, input_hash, output_json, tokens_in, tokens_out, cost_usd, snapshot_id, started_at, ended_at)`, with `UNIQUE(run_id, task_id, stage, attempt, seq)`; `status` is `started`, `completed` or `failed`, and `completed` is final;
  - `events(seq PK, run_id, task_id, type, payload_json, ts)`, append-only;
  - `model_calls(run_id, task_id, request_hash, response_json, tokens_in, tokens_out, cost_usd, ts)`, primary key `(run_id, task_id, request_hash)`;
  - `predictions(run_id, task_id, patch, policy_case)`, with `UNIQUE(run_id, task_id)`;
  - `schema_version`, checked on open; a mismatch is an error, not a silent migration.
- **Fencing in SQL:** writes that need the lease are guarded statements such as `UPDATE steps … WHERE … AND EXISTS (SELECT 1 FROM tasks WHERE … lease_owner = ? AND lease_epoch = ?)`. Zero rows changed means the lease is gone, and the store raises `LeaseLost`.
- **`completed` is written once:** a step row moves `started → completed` only from `started`, in a guarded update, so a second completion is refused by the database, not just by the code. The chaos harness checks this independently from the `events` log.
- **Interface:** a `Store` protocol (claim, renew, release; step started, completed, failed; cache get and put; append event; write prediction; spend totals; queries for reports). Engine code never writes SQL. A Postgres implementation would implement the same protocol (multi-host, M-later); M5 builds only SQLite.

## Consequences
- Easier: nothing to install or reset; a run's whole state is one file to inspect with `sqlite3`; chaos assertions are SQL queries; the taxonomy (M7) and run report read the same file.
- Harder: one writer at a time, so a long transaction stalls every worker (hence short transactions and a busy timeout); one host only; synchronous driver calls hop through a thread.
- Revisit if: writers wait on the lock often enough to show in chaos or E6 (throughput) timings, or scheduling moves to several hosts. Postgres then goes behind the `Store` interface, and gets its own chaos run before any number is quoted from it.
- **Checkpoint at M10:** the E4 and E6 runs on the bench host record time spent waiting on the database lock. SQLite stays for the official numbers unless those waits matter.

## Interview angle
- **Q: Why SQLite for something that claims to be durable?** A: In WAL mode a committed transaction survives the process being killed, which is the failure E4 injects, and it gives real transactions for fencing with nothing to operate. Its limit is one writer and one host; my write rate is tens of small transactions per second, well within that.
- **Q: How do you make sure a prediction is written exactly once?** A: The `predictions` table has a unique constraint on run and task, and the write is fenced by the task lease in the same transaction. A re-executed predict step hits the constraint and becomes a no-op, so even a bug in the engine can't produce two rows.
- **Q: What does `synchronous=NORMAL` give up?** A: In WAL mode, only the last commits before an OS crash or power loss; process crashes lose nothing. Losing a commit there means a step runs again, which the design already allows, and the unique constraints still prevent duplicate predictions.
