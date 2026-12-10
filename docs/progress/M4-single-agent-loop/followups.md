# M4 follow-ups

## From the M4a review
- **Cassette writes are O(n²):** each step rewrites the whole file, and each step holds the whole conversation. Fine for toy tasks; append or batch before recording SWE-bench tasks (M7).
- **China's weekend make-up working days** are priced off-peak by our table. If DeepSeek prices them as peak, cost is undercounted on those days, against ADR 0008's "can only be too high". Check DeepSeek's wording before M8, or avoid running then.
- **M4b must decide on `message.tool_calls`, not `stop_reason`:** some OpenAI-compatible servers send `finish_reason: "stop"` together with tool calls.
- **Malformed tool arguments are sent back to the provider as the model wrote them.** If DeepSeek rejects invalid JSON in history with a 400, one bad tool call would end the task instead of letting the model recover. M4b should test this path with the fake model; M4c's trial shows what DeepSeek does.

## From M4c
- **The model often sends patches in OpenAI's `*** Begin Patch` format.** 16 `apply_patch` calls failed across 9 of the 10 tasks (traces of the recording run); it recovered every time, at the cost of extra turns. Options before experiment prompts are frozen (M6/M8): describe the expected unified-diff format in the tool description, or accept the format. Changing either needs a new prompt/tool version.
- **10/10 means the toy suite doesn't separate models or pipelines.** It proves the loop works end to end; it says nothing about SWE-bench difficulty. That's M7/M8's job.
- **Check the computed cost against DeepSeek's billing page once** (task file risk): the price table gives $0.018204585 for the run, plus $0.001385718 and $0.001729635 for the two trial recordings (from their traces in `.runs/`, not committed).
- **Cassettes depend on workspace storage** (XFS volume). If CI's storage changes, replay will mismatch and must be re-recorded rather than loosened.

## From M4b
- **A call cut off by the time limit may still be billed.** Its usage is unknown, so the cost and the run's USD cap can undercount by one call. The trace marks it `cancelled`.
- **A command cut off by the time limit may keep running in the sandbox** while the patch is captured, so a `git` lock could make the capture fail (`error:sandbox`). sandboxd's own exec deadline still ends it.
- **The runner wraps the same client in a fresh `TracedClient` per trace**, copying its state once. The client never replaces its connection today; the coverage test catches new methods, not new state.
- **Code the hidden tests import runs inside pytest's process** and could still tamper with pytest internals. Flagged by path where possible, not prevented; SWE-bench uses the official grader.
- **`apply_patch` is strict `git apply`.** A hunk without trailing context is taken to be at the end of the file, and fuzzy matching isn't done. Models can fall back to `write_file`; watch the M4c trial for patch failures before loosening it.
- **The toy grader trusts pytest's `-rA` output.** A patch could still add a pytest plugin through a `setup.cfg` or a `sitecustomize`. Flagged, not blocked; SWE-bench uses the official grader (M7).
- **Patches are read as UTF-8 text.** A binary or non-UTF-8 file change would be garbled. Toy repos are plain text.
- **Tools depend on `toy.workspace`** for the exec environment and `git apply`. Move those to a neutral module when SWE-bench workspaces arrive (M7).

## Watch in M4c's 1-task trial (first real requests)
- `DecodingError`s, or any other untyped error;
- any 400 that mentions `reasoning_content` or `arguments`;
- the `model` DeepSeek returns for `deepseek-flash`;
- whether the computed cost matches DeepSeek's billing page.
