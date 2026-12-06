@AGENTS.md

## Claude Code specifics

- Slash commands: `/task`, `/milestone`, `/review`, `/adr`, `/explain`, `/bench`, `/wrap` (defined in `.claude/skills/`, each one points at `docs/prompts/`).
- Plan in plan mode; implement only after the human approves the plan.
- Delegate diff review to the `reviewer` subagent and missing tests to the `test-writer` subagent.
- A Stop hook runs `make test-fast` whenever code changed. If it blocks you, fix the failure; never weaken or skip tests to get past it.
- A formatting hook runs after every edit; don't fight it.
- Docker commands that change state outside this project (`docker system prune`, removing images or volumes you didn't create) need the human's approval.
