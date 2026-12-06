# Workflow: adr (draft an architecture decision record)

Argument: the decision topic, e.g. `rate-limit state location`.

1. Read `SPEC.md` (especially "ADRs to write"), existing ADRs, and `docs/adr/0000-template.md`.
2. Create `docs/adr/NNNN-<slug>.md` with the next free number, using the template.
3. **Context:** the concrete problem in *this* project, with constraints (latency, cost, ops effort, team of one).
4. **Options:** 2-4 real options. For each: how it works in one line, pros, cons, and what it would cost to switch later.
5. **Recommendation:** pick one and say why, tied to this project's constraints. Set `Status: proposed`. The human decides and changes it to `accepted`.
6. **Consequences:** what gets easier, what gets harder, what would make us revisit.
7. Append a section **Interview angle**: 3 questions an interviewer might ask about this decision, each with a 2-3 sentence answer.
