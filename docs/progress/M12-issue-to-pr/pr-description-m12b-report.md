## M12b (first half): `agentsandbox fix`, from a GitHub issue to a patch and a report

Builds ADR 0015's dependency build and the command up to a local report. No pull request is opened yet; that is the second half.

### What to review closely
- `fix/build.py`: the only place a stranger's code runs with a network. gVisor only, uid 1000, no capabilities, read-only root, size-limited volumes, and PyPI as the only reachable host.
- `fix/repo.py`: what the host reads from an untrusted clone.
- `fix/__main__.py`: the order of checks. Nothing paid happens before the tests have run on the base commit.
- `docs/adr/0015`: two sentences added after acceptance (the `test` command check, and what the proxy does not check).

### Checks
Under gVisor in a Lima VM: orchestrator tests 868 passed, 2 skipped; `make e2e`'s tests passed; `make lint` clean. A review found three blocking holes (repo code under runc, host disk filled by a sparse file, host files read through links on macOS); all are fixed with tests.

### Not done
Never run against a real repo or a real model.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
