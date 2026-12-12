# 0007. Retry, feedback and submission policy; budgets

Status: accepted
Date: 2026-12-10

## Context
The orchestrator, not the model, decides when a task stops and what happens after a failure (AGENTS.md, SPEC §4.3, §4.4, §11). M5 needs three of those decisions now:
- **Budgets:** when a task or a run must stop spending.
- **Loop detection:** when an agent is going in circles.
- **Step retries:** what happens when infrastructure fails under a step: a sandbox that dies, sandboxd that goes away, a worker that crashes (ADR 0003 describes the mechanism; this ADR sets the limits).

The attempt-level feedback loop and the final submission policy (SPEC §4.3) need the tester and reviewer, so they are decided in M6 as an amendment to this ADR. M5 runs the coder with one attempt.

M4 already had per-task limits in the coder (`max_turns` 40, `max_tokens` 1.5M, `max_wall_s` 1200, optional `max_cost_usd`), with outcomes `limit:<kind>`, and a per-run `--max-usd` cap in the toy runner. Those numbers come from the M4 toy run: 8 to 13 turns per task, about 25,000 tokens per task.

Constraints: spend must be counted honestly across crashes (a re-executed step's tokens were really paid for); a budget breach must never silently truncate (SPEC §4.4); and outcomes must be deterministic enough that a chaos run can be compared with a crash-free one.

## Options
1. **Budgets in the store, checked by the engine at fixed points.** Spend (tokens, cost, active time, turns, tool calls) is summed per task and per run in the event store, so it survives a resume; the engine checks before and after each model call and before each tool call. Pros: survives crashes; one place to reason about; testable without a model. Cons: a breach is only seen after a model call returns, so a budget can be overshot by one call. Cost to switch later: low.
2. **Budgets kept in the coder process, as in M4.** Pros: already built. Cons: lost on every crash, so a crash-looping task could spend without limit; the run cap can't be shared across worker processes. Cost to switch later: low, but wrong for M5.
3. **Provider-side spend limits only** (the API key's balance). Pros: a hard backstop nothing can bypass. Cons: per account, not per task or run; can't produce `budget_exceeded:<kind>`. Useful as a backstop, not as the policy.

## Decision
**Option 1.** Budgets live in the store and the engine enforces them; the prepaid provider balance stays as an outer backstop.

**Budget kinds** (per task unless noted), each ending the task as `budget_exceeded:<kind>`. This replaces M4's `limit:<kind>`, to match the SPEC's failure taxonomy:

| Kind | Default | Counts |
|---|---|---|
| `turns` | 40 | model calls that returned, replayed ones included |
| `tool_calls` | 200 | tool calls executed in the attempt |
| `tokens` | 1,500,000 | input plus output tokens of every paid call, retries and wasted re-executions included; cached responses count 0 |
| `cost` | $1.00 | USD of the same calls, from the price table (ADR 0008) |
| `time` | 1,200 s | **active** time: time spent inside step executions, wasted ones included, up to the last heartbeat for an execution a crash cut off. Time waiting for capacity, for sandboxd to come back, or for a lease to expire is not counted |
| `run_cost` (per run) | required for paid runs | USD across all tasks; once reached, no task makes another model call and each ends `budget_exceeded:run_cost` |

- **When checked:** turns, tokens, cost and the run cap before each model call; tokens, cost and the run cap again after the call returns (a reply that crossed a budget is recorded but not acted on, as in M4); tool calls before each tool call; time before each model call and tool call.
- **Overshoot is bounded and reported:** the cost of a call isn't known until it returns, so a task can overshoot its budget by one model call, and the run cap by at most one call per task running at that moment. Results record the actual spend, never the budget.
- Defaults can be changed per run in its config file, and the values used are recorded in the run.

**Loop detection.** Either rule ends the attempt as `stalled` (in M5, with one attempt, the task outcome is `stalled`; from M6 the next attempt gets feedback):
- **Repeated call:** the same tool with the same arguments (canonical JSON) 3 times in a row, counting tool calls across turns.
- **No progress:** 15 turns in a row whose workspace diff hash (taken at the end of each turn, ADR 0003) didn't change. The count starts at the first turn, so reading without editing counts too. 15 is above the M4 toy maximum of 13 turns for a whole task; the value is revisited with SWE-bench data in the M7 pilot.

**Step retries** (infrastructure failures; the mechanism is in ADR 0003):
- **Sandbox lost** (`not_found`, a sandbox that died): restart the step from the last snapshot.
- **sandboxd unreachable:** retry the call with exponential backoff and jitter (0.5 s, doubling, capped at 5 s) for up to 120 s; then restart the step from the last snapshot.
- **`capacity`:** wait with the same backoff, without limit and without counting it as a failure. The task's time budget doesn't run while it waits; the run is bounded by its own caps and the operator.
- **Model errors** after the adapter's own retries (ADR 0008): no further retry. The task ends `error:model`.
- **Bound:** a step may be executed at most **5 times** in total, whatever the cause (sandbox lost, sandboxd gone, a worker taking the task over). A sixth execution ends the task `error:sandbox` if the last failure was a sandbox or sandboxd failure, else `error:step_retries`. This stops a crash loop from spending forever, and is far above what the chaos run should need.

**Feedback and submission (decided in M6):** what feedback a new attempt gets, `max_attempts` (SPEC default 3) and the final submission policy will be added here as an amendment when the tester and reviewer exist.

## Consequences
- Easier: spend survives any crash; one place enforces every limit; the outcome names match the taxonomy M7 classifies; the chaos harness can assert that budgets hold across resumes.
- Harder: every model call and tool call does a store read or write for accounting; active time needs heartbeats to account for executions a crash cut off; a budget can be overshot by one call, which has to be explained rather than hidden.
- Revisit if: SWE-bench tasks (M7 pilot) regularly hit a default (the turn, token, cost or no-progress limits were set from toy runs); the 5-execution bound is hit in chaos runs that should have recovered; or M6 needs attempts to share or split budgets differently.

## Interview angle
- **Q: Why count active time rather than wall-clock time for the time budget?** A: The budget is meant to limit the agent's work. If a worker dies and its lease takes 30 seconds to expire, or sandboxd restarts, that outage isn't the task's fault, and counting it would make a crashed run end differently from a clean one. Wasted re-executions do count, because that time was really spent.
- **Q: Can your budgets be exceeded?** A: By at most one model call per task, because a call's cost is only known when it returns, and the run cap by at most one call per running task. The results record the real spend, so an overshoot is visible rather than rounded away.
- **Q: How do you tell an agent that's exploring from one that's stuck?** A: Two cheap signals: the same tool call with the same arguments three times in a row, and fifteen turns without the workspace diff changing. Both are deterministic and computed by the orchestrator, not judged by a model; the thresholds get re-tuned on SWE-bench data, since toy tasks are short.
