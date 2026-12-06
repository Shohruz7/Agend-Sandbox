# Workflow: wrap (close out a task)

1. Run `make lint && make test`. If anything fails, fix it first.
2. Tick each item of the Definition of done in AGENTS.md and say how it's met.
3. Update `docs/PROGRESS.md`:
   - Move the task to **Done** with a one-line summary and date
   - Add decisions made (and ADR links) to the **Decisions log**
   - Add questions for the human under **Open questions**
   - Suggest the next task under **Next**
4. Write a PR description: Summary, Changes, How it was tested, Acceptance criteria checklist, Things to review closely.
5. List the 2-3 places in the diff the human should read carefully (so they can explain it in an interview).
6. Don't push. Tell the human the branch is ready.
