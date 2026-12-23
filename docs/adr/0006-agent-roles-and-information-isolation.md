# 0006. Agent roles and information isolation

Status: accepted
Date: 2026-12-23

## Context
M6 adds a planner, a tester and a reviewer to the coder (SPEC §4.1, §4.2, §4.5). M8 then asks whether separate agents beat one agent that retries. That question only means something if the tester and reviewer judge the patch **independently**: a tester that reads the coder's reasoning tends to test what the coder believed, not what the issue asks.

Three things have to be decided:
- what each role sees, exactly;
- who runs the tests and whose word counts;
- how a role hands over a structured result.

Constraints: all roles use the same model in M6, so independence can only come from what they're shown. Repo content, issue text and every agent's output are untrusted (SPEC §10). Hidden tests and the gold patch never reach any role.

## Options
1. **One shared conversation, a new role prompt per stage.** Pros: simplest; no context is lost. Cons: no independence, and the history is paid for at every stage. Cost to switch later: moderate.
2. **Separate conversations, with prose handed from one role to the next.** Pros: smaller contexts. Cons: each role's opinion leaks into the next, and code can't act on prose. Cost to switch later: low.
3. **Separate conversations; code builds each role's input from a fixed list of recorded artifacts; code runs the tests.** Pros: isolation is a property of one function that a test can check; decisions rest on results code produced. Cons: more orchestrator code, and a role may re-read files another role already read. Cost to switch later: low.

## Decision
**Option 3.** Every session (one role in one attempt) starts a new conversation. Its first message is built by code from this list and nothing else:

| Role | Sees | Never sees | Sandbox | Tools |
|---|---|---|---|---|
| Planner | issue | – | base repo | read-only |
| Coder | issue, plan, and from attempt 2: its current diff and the feedback (ADR 0007) | tester's and reviewer's conversations | its own, kept across attempts through snapshots | all |
| Tester | issue, plan, full patch | the coder's messages, reasoning, tool output and submit summary; earlier attempts | base plus patch, fresh per attempt | all |
| Reviewer | issue, full patch, test report | the same as the tester, plus the tester's conversation | base plus patch, fresh per attempt | read-only |

- **The coder's submit summary is hidden** from the tester and reviewer. It's the coder arguing for its own patch.
- **The full patch is shown, including tests and comments the coder wrote.** They're part of the submission, and SPEC §4.1 gives both roles the patch. This is a known, limited leak of the coder's thinking. Removing the coder's tests from the tester's view would be stricter, but it depends on guessing which files are tests.
- **The plan is shown to the tester** (SPEC §4.1). The planner hasn't seen the coder's work, but a wrong plan can mislead both. The reviewer doesn't get the plan, so one role is free of it.
- **Everything from an agent, the issue or the repo is wrapped as data** (`agents/wrap.py`), with its source named.

**Code runs the tests; the tester only writes them.**
- When the tester submits, code lists what changed in its sandbox against the state it started from. It keeps only **new, regular files named `test_*.py` or `*_test.py`**, at most 10 files and 64 KiB each. Edits to existing files, `conftest.py`, config files and anything else are dropped and listed in the report.
- Files that `.gitignore` hides count too, so a patch can't hide the tester's tests. A tester that stops without `submit_tests` gives no evidence. (Added after the M6 review, accepted 2026-12-23.)
- Code runs the kept files itself, on base plus patch and on base alone, in fresh sandboxes. Nothing the tester says about results is used.
- The tester's files are never part of the submitted patch.
- Tests are run by one plain pytest function. SWE-bench repos need other commands; an interface comes with the second implementation (M7).

**Structured results come through a final tool call:** `submit_plan`, `submit_tests`, `submit_review`. Their arguments are checked against the tool's schema by the same validator as other tools (extended with arrays and nested objects), and a mistake goes back as a tool error. This works with every provider that supports tools, and uses the loop we already have. JSON mode was rejected: providers differ, and it adds a second way to end a session. The number of tries is in ADR 0007.

## Consequences
- Easier: isolation is testable with a marker planted in the coder's conversation; a prompt injection in the patch can't fake a test result; contexts stay small; each role can be switched off without changing the others' inputs, except that a missing plan or report is left out.
- Harder: roles re-read files, which costs tokens; the reviewer can still be talked into approving by text in the patch, limited by the test results that must also pass; test files that need helpers or fixtures of their own don't fit the "new test files only" rule.
- Revisit if: SWE-bench runs (M7) show many useful tests dropped by the file rule; or the tester mostly copies the coder's tests, in which case hide them.

## Interview angle
- **Q: Why can't the tester see the coder's reasoning?** A: Both use the same model, so if the tester reads why the coder thinks it's right, it tends to test that belief. It gets the issue and the patch only. A test plants a marker in the coder's conversation and checks that it never appears in a tester or reviewer request.
- **Q: How do you stop the tester from making up results?** A: It can't report results at all. It writes test files; code copies out only new test files, runs them on the patched and the base code in fresh sandboxes, and builds the report from that.
- **Q: What stops a malicious repo from telling the reviewer to approve?** A: Nothing guarantees the model ignores it, so I limit what it can do. The text is wrapped as data, the reviewer has no write or run tools, and approval alone isn't enough: the tests that code ran must also be clean.
