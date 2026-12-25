"""What a `fix` run ends with: the evidence rule, and the report on disk.

Everything from the issue, the repo and the agents is untrusted, so it goes into fenced
blocks, and the whole text is scanned for secrets before it is written or sent.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

NO_HIDDEN_TESTS = (
    "There are no hidden tests for a real issue: the evidence below is the pipeline's own, "
    "and a person has to review the change."
)
# DeepSeek and OpenAI-style keys, and GitHub's token prefixes.
_SECRET = re.compile(
    r"(?<![A-Za-z0-9])(?:sk-[A-Za-z0-9]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,})"
)

_GITHUB_DIR = re.compile(
    r"^(?:diff --git|---|\+\+\+|rename|copy) .*(?<![\w.-])\.github(?![\w.-])", re.MULTILINE
)


@dataclass(frozen=True)
class Result:
    """The pipeline's end, as the report and the pull request need it."""

    issue_url: str
    commit: str
    config: str
    model: str
    runtime: str
    cost_usd: float
    run_id: str
    trace: str
    outcome: str
    policy_case: str
    patch: str
    truncated: bool
    tests: Sequence[Mapping[str, Any]] = ()  # the tester's, each with `discriminating`
    test_files: Mapping[str, str] = field(default_factory=dict)  # those that discriminate


def refusal(r: Result) -> str | None:
    """Why no pull request is opened; None if one may be (ADR 0015)."""
    if r.outcome != "submitted" or r.policy_case != "approved":
        return f"the pipeline didn't approve the patch ({r.outcome}, {r.policy_case})"
    if not r.patch.strip() or r.truncated:
        return "there is no whole patch"
    if not any(t["discriminating"] for t in r.tests) or not r.test_files:
        return "no new test fails before the change and passes with it"
    # Any header line naming it, quoted or renamed; publishing checks the real paths again.
    if _GITHUB_DIR.search(r.patch) or any(p.startswith(".github/") for p in r.test_files):
        return "the change touches .github/, which could change what CI runs"
    return None


def secrets_in(text: str, *known: str) -> bool:
    return bool(_SECRET.search(text)) or any(k and k in text for k in known)


def fenced(text: str, info: str = "") -> str:
    """A code block the text can't break out of."""
    runs = [len(m) for m in re.findall(r"`{3,}", text)]
    fence = "`" * (max(runs, default=2) + 1)
    return f"{fence}{info}\n{text.rstrip(chr(10))}\n{fence}"


def evidence(r: Result) -> str:
    if not r.tests:
        return "No new tests."
    rows = "\n".join(f"{t['base']:8} {t['patched']:8} {t['id']}" for t in r.tests)
    return fenced(f"before   after    test\n{rows}")


def facts(r: Result) -> str:
    return (
        f"- Issue: {r.issue_url}\n- Base commit: `{r.commit}`\n- Config: `{r.config}`, "
        f"model `{r.model}`, sandbox runtime `{r.runtime}`\n- Cost: ${r.cost_usd:.4f}\n"
        f"- Run: `{r.run_id}`"
    )


def report(r: Result, note: str) -> str:
    """The local report; unlike the pull request, it says where the trace is."""
    tests = "\n\n".join(f"`{p}`\n\n{fenced(t, 'python')}" for p, t in r.test_files.items())
    return "\n\n".join(
        [
            f"# Run {r.run_id}",
            note,
            f"{facts(r)}\n- Trace: `{r.trace}`",
            NO_HIDDEN_TESTS,
            "## Evidence",
            evidence(r),
            "## Patch",
            fenced(r.patch, "diff") if r.patch.strip() else "No patch.",
            *(["## New tests", tests] if tests else []),
        ]
    )
