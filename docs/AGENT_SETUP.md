# Agent setup and daily workflow

How this repo is wired for coding agents, and how to run it day to day.

## How the pieces fit

```
AGENTS.md            ← the rules. Every agent reads this (Codex natively, Claude via CLAUDE.md).
CLAUDE.md            ← "@AGENTS.md" + Claude-only notes
SPEC.md              ← what we're building
docs/PROGRESS.md     ← where we are (any agent can resume from it)
docs/tasks/Mx.md     ← the current work order
docs/adr/            ← decisions you made (agents must follow them)
docs/prompts/*.md    ← the workflows (task, milestone, review, adr, explain, bench, wrap)
.claude/skills/      ← /task, /milestone… → each just points at docs/prompts/
.claude/agents/      ← reviewer + test-writer subagents
.claude/hooks/       ← auto-format after edits; run tests before Claude says "done"
.claude/settings.json← permissions: no push, no .env, no editing bench results
.agents/skills/      ← Codex shortcuts to the same workflows
.codex/agents/       ← Codex reviewer and test-writer
.codex/hooks.json    ← registers the project hooks in .codex/hooks/
.codex/rules/        ← forbids git push
```

Everything that matters lives in plain markdown, so switching models never loses context.

## One-time setup

1. Copy this kit into the empty repo you created, commit, push.
2. If your GitHub repo name differs from the kit name, search-and-replace the name in `AGENTS.md`, `README.md`, `docs/PROGRESS.md`.
3. Install the toolchain listed in AGENTS.md → Commands (plus `python3` and `git`, which the hooks need).
4. Protect `main` on GitHub: Settings → Rules → Rulesets → New branch ruleset for `main`: require a pull request and require the CI status check. Now nothing merges without green CI, whichever agent wrote it.
5. API keys go in `.env` (gitignored; copy from `.env.example`). Create a separate key per project with a monthly spend limit at each provider.
6. Open Claude Code in the repo once and run `/status` to confirm project settings loaded, and `/hooks` to see both hooks registered.

## The loop for every milestone

| Step | Who | Claude Code | Any other agent |
|---|---|---|---|
| 1. Decide | You | `/adr <topic>` → edit → set `accepted` | "Follow docs/prompts/adr.md for <topic>" |
| 2. Scope | Agent drafts, you approve | `/task M2` | "Follow docs/prompts/task.md for M2" |
| 3. Plan | Agent proposes, you approve | `/milestone M2` (plan mode) | "Follow docs/prompts/milestone.md for M2" |
| 4. Build | Agent | continues after approval | same |
| 5. Cross-review | **A different model** | — | `codex --profile deepseek` → "Follow docs/prompts/review.md" |
| 6. Fix | Original agent | paste findings, fix blocking ones | same |
| 7. Understand | You | `/explain <module>` | "Follow docs/prompts/explain.md for <module>" |
| 8. Close | Agent | `/wrap` | "Follow docs/prompts/wrap.md" |
| 9. Merge | You | push, open PR, CI green, merge | same |

Step 5 is the main reason to keep several models around: a second model with a fresh context catches different mistakes.

Step 7 is not optional. You will be interviewed on this code.

## Codex project setup

Open Codex at the repository root and trust the project after reviewing its configuration.
Run `/hooks` to review and trust PreToolUse, PostToolUse and Stop. Repeat after hook
definition changes. Review the Python script itself when pulling changes.

Use `$task M5`, `$milestone M5`, `$review`, `$adr <topic>`, `$explain <module>`,
`$bench <name>` or `$wrap`. Ask explicitly for the `reviewer` agent for read-only
diff review or the `test-writer` agent for coverage gaps. The latter has workspace
write access and follows a tests-only instruction. Review its diff before committing.

- The push rule and pre-tool checks cover direct commands and patch paths.
  Simple reads of benchmark results are allowed. Computed paths, scripts, shell
  aliases and other tools can escape these checks. Keep following `AGENTS.md`.
- After `apply_patch`, Codex formats touched Rust files and Python files under
  `bench/` and `orchestrator/`. Shell edits do not trigger formatting.
- Stop runs `make test-fast` on uncommitted Rust, Python, TOML or Makefile changes.
  After two retries, report any remaining failure for human review. Counters
  are per session in ignored `.codex/state/`.
- Run `python3 .codex/hooks/test_project.py` to test the hooks in disposable repos.
  Always run `make lint && make test` before committing.

## Using Codex with DeepSeek or Gemini

Codex reads `AGENTS.md` automatically. Model providers are configured in your **user-level** `~/.codex/config.toml` (Codex ignores provider settings in a project's `.codex/config.toml`).

Example (verify field names and current model IDs against the Codex config reference before using):

```toml
# ~/.codex/config.toml
[model_providers.deepseek]
name = "DeepSeek"
base_url = "https://api.deepseek.com/v1"
env_key = "DEEPSEEK_API_KEY"
wire_api = "chat"

[model_providers.gemini]
name = "Gemini"
base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
env_key = "GEMINI_API_KEY"
wire_api = "chat"
```

Profiles are separate files next to it, selected with `codex --profile <name>`:

```toml
# ~/.codex/deepseek.config.toml
model_provider = "deepseek"
model = "<current DeepSeek model id>"
```

If your Codex version no longer supports a chat-completions provider, put an OpenAI-compatible router (e.g. LiteLLM) in front of the provider.


## Working on several projects at once

- One agent per repo is the simplest split (e.g. Claude on `Vector-Index`, Codex on `Data-Platform`).
- Two agents in the same repo: use `git worktree add ../<repo>-<task> -b task/<id>` so they never touch the same checkout.

## When things go wrong

- **Agent wandered out of scope:** `git diff --stat`, revert unrelated files, then restate the task file.
- **Agent stuck in a test-fix loop:** the Stop hook gives up after 3 attempts. Read the failure yourself, decide, and give a specific instruction.
- **Context getting long:** have it run `/wrap` (or update PROGRESS.md), then start a fresh session. PROGRESS.md is the handoff.
