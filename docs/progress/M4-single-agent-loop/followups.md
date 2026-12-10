# M4 follow-ups

## From the M4a review
- **Cassette writes are O(n²):** each step rewrites the whole file, and each step holds the whole conversation. Fine for toy tasks; append or batch before recording SWE-bench tasks (M7).
- **China's weekend make-up working days** are priced off-peak by our table. If DeepSeek prices them as peak, cost is undercounted on those days, against ADR 0008's "can only be too high". Check DeepSeek's wording before M8, or avoid running then.
- **M4b must decide on `message.tool_calls`, not `stop_reason`:** some OpenAI-compatible servers send `finish_reason: "stop"` together with tool calls.
- **Malformed tool arguments are sent back to the provider as the model wrote them.** If DeepSeek rejects invalid JSON in history with a 400, one bad tool call would end the task instead of letting the model recover. M4b should test this path with the fake model; M4c's trial shows what DeepSeek does.

## Watch in M4c's 1-task trial (first real requests)
- `DecodingError`s, or any other untyped error;
- any 400 that mentions `reasoning_content` or `arguments`;
- the `model` DeepSeek returns for `deepseek-flash`;
- whether the computed cost matches DeepSeek's billing page.
