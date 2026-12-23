"""What happens after each attempt, and what gets submitted (ADR 0007, M6 amendment).

Pure functions of recorded step outputs: a resume recomputes them and can't choose
differently. No I/O, no model.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from agentsandbox.agents.wrap import wrap
from agentsandbox.tools.truncate import truncate
from agentsandbox.workflow import budgets as bud

CONFIG_DIR = Path(__file__).resolve().parents[3] / "config"
MAX_FEEDBACK_CHARS = 12_000
_MAX_DIFF_CHARS = 4_000
_MAX_CODE_CHARS = 2_000

# A session that ended for one of these ends only itself; any other kind ends the task.
_SESSION_ENDS = {"stalled", "invalid_answer", *(bud.outcome(k) for k in bud.SESSION_KINDS)}


@dataclass(frozen=True)
class PipelineConfig:
    """Which stages run. `coder` alone is M5's single attempt, submitted as it is."""

    name: str = "coder"
    max_attempts: int = 1
    planner: bool = False
    check: bool = False  # code runs the tests near the patch
    tester: bool = False
    reviewer: bool = False

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if not self.check and (self.max_attempts > 1 or self.tester or self.reviewer):
            raise ValueError("retries, the tester and the reviewer need check = true")

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def load(cls, name: str, directory: Path = CONFIG_DIR) -> PipelineConfig:
        path = directory / f"{name}.toml"
        if name not in config_names(directory):
            raise ValueError(f"no config {name!r}; choose from {', '.join(config_names())}")
        try:
            return cls(name=name, **tomllib.loads(path.read_text())["pipeline"])
        except (KeyError, TypeError) as e:
            raise ValueError(f"{path}: {e}") from e


def config_names(directory: Path = CONFIG_DIR) -> list[str]:
    return sorted(p.stem for p in directory.glob("*.toml") if p.stem != "prices")


def ends_task(end: Mapping[str, Any]) -> bool:
    kind = end.get("kind")
    return kind is not None and kind not in _SESSION_ENDS


@dataclass(frozen=True)
class Attempt:
    """One finished attempt, rebuilt from its steps' outputs."""

    number: int
    patch: str
    end: Mapping[str, Any]  # how the coder session ended
    truncated: bool = False
    check: Mapping[str, Any] | None = None
    new_tests: Mapping[str, Any] | None = None
    review: Mapping[str, Any] | None = None  # {"verdict", "reasons"}, or {"failed": why}
    error: str | None = None  # reading the patch failed
    # The patch is an earlier attempt's: the reports are too, and so are the checks' reasons.
    repeats: tuple[str, ...] = ()

    @property
    def cut_short(self) -> bool:
        """The coder was stopped (stalled, or out of turns): never approved."""
        return self.end.get("kind") in _SESSION_ENDS

    @property
    def unfinished(self) -> bool:
        """A test run that has to finish was cut short: a missing result is not a pass."""
        check = self.check is not None and self.check["applied"] and bool(self.check["error"])
        return check or bool((self.new_tests or {}).get("unfinished"))

    @property
    def tests_clean(self) -> bool:
        return not _patch_reasons(self) and not _test_reasons(self)

    @property
    def evidence(self) -> int:
        """Discriminating new tests that pass."""
        return sum(t["discriminating"] for t in (self.new_tests or {}).get("tests", []))


def _patch_reasons(a: Attempt) -> list[str]:
    if a.truncated:
        return ["patch_too_large"]
    if not a.patch.strip():
        return ["no_patch"]
    if a.check is not None and not a.check["applied"]:
        return ["patch_apply_failed"]
    return []


def _test_reasons(a: Attempt) -> list[str]:
    out = []
    if a.check is not None and a.check["applied"]:
        if a.check["existing"]["regressions"]:
            out.append("regression")
        if a.check["coder_tests"]["failing"]:
            out.append("coder_test_failed")
    if any(t["patched"] == "fail" for t in (a.new_tests or {}).get("tests", [])):
        out.append("new_test_failed")
    return out


def reasons(a: Attempt) -> list[str]:
    """Why the attempt is rejected; empty if every check that ran came out clean."""
    out = _patch_reasons(a) + _test_reasons(a)
    if a.review is not None:
        if "failed" in a.review:
            out.append("review_failed")
        elif a.review["verdict"] != "approve":
            out.append("changes_requested")
    if a.unfinished:
        out.append("check_unfinished")
    if a.cut_short:
        out.append(str(a.end["kind"]))
    return out + [r for r in a.repeats if r not in out]


def check_reasons(a: Attempt) -> tuple[str, ...]:
    """The reasons that are about the patch, not about how the coder's session ended."""
    return tuple(r for r in reasons(a) if r not in _SESSION_ENDS)


def decide(cfg: PipelineConfig, a: Attempt) -> dict[str, Any]:
    """{"action": approve | retry | stop, "reasons": [...]}"""
    why = reasons(a)
    if not why:
        # Fail closed: an attempt is approved only if every enabled stage left a result.
        ran = a.check is not None
        ran = ran and (not cfg.tester or a.new_tests is not None)
        ran = ran and (not cfg.reviewer or a.review is not None)
        if ran:
            return {"action": "approve", "reasons": []}
        why = ["not_checked"]
    if "review_failed" in why or a.number >= cfg.max_attempts:
        return {"action": "stop", "reasons": why}
    return {"action": "retry", "reasons": why}


def select(cfg: PipelineConfig, attempts: Sequence[Attempt]) -> tuple[str, Attempt | None]:
    """(policy case, the attempt to submit)."""
    for a in attempts:
        if decide(cfg, a)["action"] == "approve":
            return "approved", a
    usable = [
        a
        for a in attempts
        if a.evidence and not _patch_reasons(a) and "regression" not in _test_reasons(a)
    ]
    if usable:
        return "best_evidence", max(usable, key=lambda a: (a.evidence, a.number))
    return "none", None


_WHY = {
    "no_patch": "You made no change to the repository.",
    "patch_too_large": "The patch was too large to use.",
    "patch_apply_failed": "The patch does not apply to the original code.",
    "regression": "Existing tests that passed before the patch fail with it.",
    "check_unfinished": "The test run was cut short, so it can't confirm the patch.",
    "coder_test_failed": "Tests you added fail.",
    "new_test_failed": "New tests, written by another agent, fail with the patch. "
    "They may be wrong: check them against the issue.",
    "changes_requested": "A reviewer asked for changes.",
    "stalled": "You were stopped for repeating yourself or making no progress.",
    "budget_exceeded:turns": "You ran out of turns before submitting.",
    "budget_exceeded:tool_calls": "You ran out of tool calls before submitting.",
}


def feedback(cfg: PipelineConfig, attempts: Sequence[Attempt]) -> str:
    """What the next attempt is told, as tagged data. At most `MAX_FEEDBACK_CHARS` inside."""
    last = attempts[-1]
    lines = [f"Attempt {last.number} of {cfg.max_attempts} was not accepted:"]
    lines += [f"- {_WHY.get(r, r)}" for r in reasons(last)]
    if last.repeats:
        lines.append("- The patch is the same as in an earlier attempt.")
    for a in attempts[:-1]:
        lines.append(f"Attempt {a.number} was not accepted either: {', '.join(reasons(a))}.")
    check = last.check or {}
    for error in (last.error, check.get("error"), (last.new_tests or {}).get("error")):
        if error:
            lines.append(f"Reading the patch, applying it or running the tests reported: {error}")
    failures = [*check.get("failures", []), *(last.new_tests or {}).get("failures", [])]
    shown_code: set[str] = set()
    details = []
    for f in failures[:10]:
        part = f"\n### {f['id']} ({f['source']})\n{f['output']}"
        path = f["id"].split("::", 1)[0]
        if f["code"] and path not in shown_code:
            shown_code.add(path)
            part += f"\nSource of {path}:\n{truncate(f['code'], _MAX_CODE_CHARS)[0]}"
        details.append(part)
    for r in (last.review or {}).get("reasons", [])[:10]:
        at = f"{r['file']}:{r['line']}" if "line" in r else r["file"]
        details.append(f"\nReviewer, {at}: {r['reason']}")
    diff = truncate(last.patch, _MAX_DIFF_CHARS)[0] if last.patch.strip() else "(no changes)"
    room = MAX_FEEDBACK_CHARS - len(diff)
    text = truncate("\n".join(lines + details), room - 100)[0]  # 100: the cut's own marker
    return (
        wrap("your_current_diff", diff)
        + "\n\n"
        + wrap("feedback", text, source="orchestrator, tests and other agents")
    )


def review_report(a: Attempt) -> dict[str, Any]:
    """What the reviewer is shown (SPEC §4.2's shape). Built by code from code-run results."""
    check, new = a.check or {}, a.new_tests
    report: dict[str, Any] = {
        "patch_applied": bool(check.get("applied")),
        "existing": check.get("existing"),
        "tests_added_by_the_coder": check.get("coder_tests"),
        "test_files_restored_to_their_original_version": check.get("restored", []),
        "flaky": sorted({*check.get("flaky", []), *(new or {}).get("flaky", [])}),
        "test_runs_cut_short": [
            e for e in (check.get("error"), (new or {}).get("error")) if e is not None
        ],
    }
    if new is not None:
        report["new_tests"] = new["tests"]
        report["new_tests_that_could_not_run"] = new["broken"]
        report["other_edits_by_the_tester_dropped"] = new["dropped"]
        n = a.evidence
        report["summary"] = (
            f"{n} new test(s) fail on the original code and pass with the patch"
            if n
            else "no evidence from new tests: none fails on the original code and passes now"
        )
        if "failed" in new:
            report["summary"] += f" (the tester did not finish: {new['failed']})"
    return report
