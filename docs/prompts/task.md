# Workflow: task (draft a task file from the SPEC)

Argument: a milestone id, e.g. `M3`.

Do **not** write code in this workflow.

1. Read `docs/PROGRESS.md`, `SPEC.md` (the milestone row and every section it relies on), existing ADRs, and `docs/tasks/_TEMPLATE.md`.
2. Draft `docs/tasks/<id>.md` from the template:
   - **Goal:** one sentence.
   - **Context:** SPEC sections and ADRs that apply (link them).
   - **In scope / Out of scope:** explicit lists. Push anything not needed for the acceptance criteria to out of scope.
   - **Acceptance criteria:** testable checkboxes. Each one must be verifiable by a test, a command, or a demo step.
   - **Test plan:** unit, integration, failure-path tests to add.
   - **ADRs required:** list them; mark any that don't exist yet as **MISSING**.
   - **Risks / unknowns:** what could blow up the estimate.
   - **Size:** if this won't fit in one focused session, propose a split into `<id>a`, `<id>b`.
3. Show the draft to the human and wait for edits/approval. Then update PROGRESS.md to name it as the current task.
