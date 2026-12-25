## M12b (second half): the draft pull request

`agentsandbox fix` now opens a draft pull request when the pipeline approved the patch and a new test proves it (ADR 0015).

### What to review closely
- `fix/publish.py`: everything that writes to GitHub. It only reads and creates: no update, delete or merge.
- `_unskippable` in the same file: decides whether pushing could run unreviewed code in the target repo's CI.
- `docs/adr/0015`: the list of refused triggers grew after acceptance (the two `pull_request_review` ones).

### Checks
Under gVisor in a Lima VM: `tests/fix` 126 passed, `make e2e`'s tests passed, `make lint` clean. A review found that several spellings of a `create` trigger got past the workflow check; fixed and tested.

### Not done
Only run against a fake GitHub. The demo on a real repo, with a real model, is still open.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
