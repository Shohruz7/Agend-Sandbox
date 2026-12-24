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

**Feedback and submission (see the M6 amendment below):** what feedback a new attempt gets, `max_attempts` (SPEC default 3) and the final submission policy will be added here as an amendment when the tester and reviewer exist.

### Amendment 2026-12-23 (M6: attempts, feedback, submission), accepted

**One attempt:** coder → test check → tester → reviewer, skipping the roles a config turns off. The first rejection ends the attempt, so later stages aren't paid for.

| Config | Attempts | Test check | Tester | Reviewer | Planner |
|---|---|---|---|---|---|
| `coder` | 1 | – | – | – | – |
| `coder-retry` | 3 | yes | – | – | – |
| `coder-tester` | 3 | yes | yes | – | – |
| `full` | 3 | yes | yes | yes | yes |

**Test check** (code only, no model):
- Apply the patch to the base in a fresh sandbox, then restore existing test files to their base version.
- Run up to 20 existing test files nearest the patch (matching name first, then files that mention a changed module, then shared path), plus the tests the coder added. Each run has a 300 s limit.
- **Regression:** an existing test that passes on the base and fails on the patched code. Tests that already fail on the base are ignored.
- A failing test is rerun up to 3 times. Mixed results make it `flaky`, and it's left out of the verdict.
- A sandbox killed mid-run follows the grader's rule for telling a lost sandbox from a real out-of-memory run.

**What rejects an attempt:** no patch; a patch that doesn't apply; a regression; a failing test the coder added; a new tester test that fails on the patched code; `request_changes`; or a coder session that ended `stalled` or at its turn or tool-call limit. In that last case the patch still goes through the test check and the tester, so it can be used by the fallback below, but it can't be approved.

If the patch is identical to an earlier attempt's, its reports are reused. If the checks rejected it then, the attempt is rejected for the same reasons. How that earlier coder session ended doesn't carry over: a patch rejected only because its session was cut short can still be approved, once the reviewer (skipped then) has run.

**Approved** means every check the config has turned on ran and passed. With no reviewer, that's the test check and the tester. A tester that found nothing wrong but also produced no discriminating test doesn't block approval; the attempt is recorded as having no evidence.

**When a role itself fails** (stalled, session limit, or 3 invalid structured answers):
- Planner: carry on without a plan.
- Tester: carry on with no new-test evidence. The report says so.
- Reviewer: never an approval. No more attempts, because there's no feedback to act on; the submission fallback applies.
- `error:model` and `error:sandbox` in any role end the task, as in M5. The submission policy still runs over the finished attempts.

**Feedback for the next attempt** (a new conversation in the last coder snapshot):
- the issue, the plan, the current diff, and why the attempt was rejected;
- up to 10 failing tests, with the last 40 lines of output each, and the source of failing tester tests, marked "written by another agent; may be wrong";
- up to 10 reviewer reasons with `file:line`;
- at most 12,000 characters, cut with a marker. Older attempts are one line each.

**Submission,** in this order, recorded as `policy_case`:
1. `coder_only`: the `coder` config submits whatever it produced, as in M5.
2. `approved`: the approved patch.
3. `best_evidence`: among attempts with no regressions, the one with the most discriminating passing tests, at least one. On a tie, the later attempt.
4. `none`: an empty prediction.

Every attempt's patch stays in the store, so M8 can also report what a different policy would have submitted.

**Budgets:**

| Limit | Scope | Value |
|---|---|---|
| Turns / tool calls | per session | coder 40 / 200, tester 25 / 120, planner and reviewer 15 / 60 |
| Tokens, cost | per task, all roles and attempts | 1,500,000 and $1.00 (unchanged) |
| Active time | per task | 3,600 s (was 1,200), because test runs count |
| Run cap | per run | unchanged |

- A **task** budget ends the task as `budget_exceeded:<kind>`. The submission policy then runs over the finished attempts.
- A **session** limit ends only that session. This narrows SPEC §4.4, where any breach ends the task; the SPEC has a matching note. With a single attempt (`coder`) the outcome is still `budget_exceeded:turns` or `:tool_calls`, as in M5.
- The no-progress rule applies to the coder and tester only, since the other two can't write. The repeated-call rule applies to all four.

**Test rules added after the M6 review** (accepted 2026-12-23), so a missing result never looks like a pass:
- A rerun repeats the whole list of files in a fresh sandbox, so a test that fails only after another one isn't called flaky. Patched code gets up to 3 reruns; a tester test that fails on the base gets 1.
- "Tests the coder added" includes new tests in an existing file: the edited file runs too, and only test ids that don't exist on the base count.
- pytest's config files (`pytest.ini`, `tox.ini`, `setup.cfg`, `pyproject.toml`, `conftest.py`) go back to their base version for the checks.
- A run that is cut short rejects the attempt as `check_unfinished`. The exception is the tester's tests on the base code, where the bug itself may be a hang: that is only missing evidence.

**Known weakness:** `coder` always submits something, while the other configs can submit nothing. A correct patch that was wrongly rejected three times then counts against them. This follows SPEC §4.3, and `policy_case` makes it visible in M8.

## Consequences
- Easier: spend survives any crash; one place enforces every limit; the outcome names match the taxonomy M7 classifies; the chaos harness can assert that budgets hold across resumes.
- Harder: every model call and tool call does a store read or write for accounting; active time needs heartbeats to account for executions a crash cut off; a budget can be overshot by one call, which has to be explained rather than hidden.
- Revisit if: SWE-bench tasks (M7 pilot) regularly hit a default (the turn, token, cost or no-progress limits were set from toy runs); the 5-execution bound is hit in chaos runs that should have recovered; or M6 needs attempts to share or split budgets differently.

## Amendment 2026-12-24 (M8 pilot)
The pilot ran `full` on 5 SWE-bench tasks (GitHub run 51482346056). On two of them every coder attempt ended `stalled` at exactly 15 turns without an edit, with most of its 40 turns unused, and the planner reached its 15-turn limit on most tasks. Toy tasks never needed that many turns to read before editing.
- **No progress:** 30 turns, was 15.
- **Planner and reviewer:** 25 turns, was 15.

- **Tester:** 40 turns, was 25, so the no-progress rule can still end a tester that only reads.

Every config gets the same values. They are frozen before E1.

## Amendment 2026-12-24 (M12a: cost budget, planner, conversation length), accepted

**Context.** M12a fixes what M8 showed (SPEC §14, M12 step 0). Measured from the traces of M8's round (artifacts of GitHub run 51531195397; `deepseek-flash`, all calls at peak price, 50 tasks per config):

| | `coder-retry` | `full` |
|---|---|---|
| Input tokens served from the cache | 96.1% (coder) | 90.2% to 95.7%, by role |
| Cost of cached input / uncached input / output | $0.202 / $0.407 / $1.110 | $0.317 / $0.892 / $2.204 |
| Largest single request | 73,221 tokens | 76,648 tokens |

- **The token limit ended tasks that were cheap.** It counts a cached token like any other, though it costs 1/50 as much. It ended 12 tasks of `coder-retry` and 23 of `full` ([comparison](../../bench/results/m8-round/comparison.md)). No task cost more than $0.117.
- **20 of 50 planner sessions reached turn 25 without handing in a plan.** They cost $0.751 of the planner's $1.349 and gave the coder nothing.
- **Old messages are almost never paid for twice.** Of 4,329,971 uncached input tokens, 21,162 had been sent before. The rest was new text.

**Options for conversation length**
1. **Cut old tool results from the request.** Pros: fewer tokens; a smaller context may help the model. Cons: every cut changes the start of the request, so what follows is paid at 50 times the cached price. Applying three such rules (cut at 20,000, 30,000 and 40,000 tokens) to the traces' token counts raised the input cost each time. Cost to switch later: low.
2. **A smaller limit per tool result** (16,000 characters today). Pros: less new text, and the cache stays intact. Cons: only 66 of 6,335 results reached the limit, so there is little to save, and a cut file means another turn. Cost to switch later: low.
3. **Leave conversations as they are, and fix the limit.** Pros: no new code or resume risk; cheapest by the measurements. Cons: the context keeps growing within a session, bounded by its turn limit. Cost to switch later: none.

**Decision**
- **Conversation length: option 3, no shortening.** The problem was the token limit, not the length. This drops the "shorter conversations" step from SPEC §14 and the M12 task; both were changed with this amendment.
- **Cost is the main budget: $0.25 per task** (was $1.00). That is about twice the dearest M8 task, and M8's cap per job.
- **Tokens are a backstop: 10,000,000 per task** (was 1,500,000). It should only stop a run whose prices are wrong or missing.
- **Planner: 15 turns** (was 25). When 3 turns are left, code adds one message telling it to call `submit_plan` with what it knows. The message is appended, so the cache holds, and it depends only on the turn number, so a resume rebuilds it. 18 of the 30 plans handed in came by turn 15.
- **Unchanged:** the other roles' limits, loop detection, active time, attempts, and the run cap that paid runs require.
- Every config gets the same values, recorded in each run as before.

**Consequences**
- Easier: a budget means the same thing whatever share of the input is cached; a planner that runs long still hands something over.
- Harder: tasks that used to stop at the token limit now carry on, so runs cost more in total. At peak price the same work costs twice as much as off-peak, so the time of day decides how far $0.25 goes. A dearer model needs its own value.
- **Not shown:** that any of this solves more tasks. That needs a new paid round.
- M8's results stay tied to their freeze commit. `coder` and `coder-tester` can only be compared with them from that commit.
- Revisit if: a model without prompt caching is used, or requests get near a model's context limit (then option 1); or tasks often end `budget_exceeded:cost`.

## Interview angle
- **Q: Why count active time rather than wall-clock time for the time budget?** A: The budget is meant to limit the agent's work. If a worker dies and its lease takes 30 seconds to expire, or sandboxd restarts, that outage isn't the task's fault, and counting it would make a crashed run end differently from a clean one. Wasted re-executions do count, because that time was really spent.
- **Q: Can your budgets be exceeded?** A: By at most one model call per task, because a call's cost is only known when it returns, and the run cap by at most one call per running task. The results record the real spend, so an overshoot is visible rather than rounded away.
- **Q: How do you tell an agent that's exploring from one that's stuck?** A: Two cheap signals: the same tool call with the same arguments three times in a row, and fifteen turns without the workspace diff changing. Both are deterministic and computed by the orchestrator, not judged by a model; the thresholds get re-tuned on SWE-bench data, since toy tasks are short.
- **Q: Long conversations are expensive. Why don't you trim old messages?** A: I measured it. Over 90% of input came from the provider's cache at 1/50 of the price, and trimming changes the start of the request, so the rest is billed at full price again. Applied to my own traces it raised the input cost, so I fixed the budget instead.
- **Q: Why budget by cost and not tokens?** A: A cached token and an output token differ in price by a factor of 200 with this model. A token limit stopped tasks that had cost a few cents, while cost is what I actually want to bound.
- **Q: What if the price table is wrong?** A: Then the cost budget is wrong too, so a high token limit stays as a backstop, a model with no price is an error, and the provider's prepaid balance is the last stop.
