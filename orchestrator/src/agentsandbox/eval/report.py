"""One run's results: why each task failed, the resolve rate, and a static HTML page
(SPEC §6.10). Built only from the run's `summary.json` and `grades.json`.
"""

from __future__ import annotations

import random
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from html import escape
from typing import Any

from agentsandbox.workflow.pytests import patch_paths

_COMPILED = re.compile(r"\.(pyx|pxd|pxi|c|cc|cpp|h|hpp|f|f90)(\.(in|tp))?$")
CAVEAT = (
    "SWE-bench Verified has known contamination and flawed tests (ADR 0009). Compare configs on"
    " the same tasks; don't read the rate as an absolute score."
)


def classify(record: Mapping[str, Any], grade: Mapping[str, Any], *, checked: bool) -> str:
    """Exactly one class per task. What stopped the pipeline comes before what the patch did.
    `checked`: the config has a test check, so its approval means something."""
    coder, pipeline = record["coder"], record.get("pipeline") or {}
    status, outcome = grade["status"], coder["outcome"]
    if status == "resolved":
        return "resolved"
    if outcome.startswith("error:"):
        return "sandbox_error" if outcome == "error:sandbox" else "internal_error"
    if status == "error":
        return "grader_error"
    if checked and pipeline.get("policy_case") == "approved":
        return "approved_but_wrong"
    if outcome.startswith("budget_exceeded:"):
        return str(outcome)
    if outcome == "stalled" or coder["ended_by"] == "stalled":
        return "stalled"
    attempts = pipeline.get("attempts") or [{}]
    if outcome == "attempts_exhausted" and "changes_requested" in attempts[-1].get("reasons", ()):
        return "review_rejected_exhausted"
    if status == "empty":
        return "no_patch"
    if status == "apply_failed":
        return "patch_apply_failed"
    return "regression" if grade["pass_to_pass_failed"] else "tests_fail"


def bootstrap(solved: Sequence[bool], n: int = 10_000, seed: int = 0) -> tuple[float, float]:
    """95% interval of the resolve rate, resampling tasks (ADR 0009)."""
    rng, k = random.Random(seed), len(solved)  # noqa: S311 - statistics, not secrets
    rates = sorted(sum(rng.choices(solved, k=k)) / k for _ in range(n))
    return rates[int(0.025 * n)], rates[int(0.975 * n) - 1]


def results(
    summary: Mapping[str, Any],
    grades: Mapping[str, Mapping[str, Any]],
    patches: Mapping[str, str],
) -> dict[str, Any]:
    """Every task of the run counts, unfinished ones as failures."""
    tasks = []
    for r in summary["records"]:
        c, p = r["coder"], r.get("pipeline") or {}
        g = grades[c["task_id"]]
        tasks.append(
            {
                "task_id": c["task_id"],
                "class": classify(r, g, checked=summary["config"]["check"]),
                "outcome": c["outcome"],
                "policy_case": p.get("policy_case"),
                "attempts": len(p.get("attempts", ())),
                "cost_usd": c["cost_usd"],
                "tokens": c["input_tokens"] + c["output_tokens"],
                "active_s": round(c["wall_s"], 1),
                "grade": dict(g),
                # The official grader rebuilds compiled code; our sandbox doesn't, so its
                # own checks said nothing about such a patch.
                "touches_compiled": any(map(_COMPILED.search, patch_paths(patches[c["task_id"]]))),
                "no_baseline": any(a.get("baseline_passed") == 0 for a in p.get("attempts", ())),
            }
        )
    tasks += [
        {"task_id": t, "class": "internal_error", "outcome": "unfinished", "cost_usd": 0.0}
        for t in summary["unfinished"]
    ]
    solved = [t["class"] == "resolved" for t in tasks]
    low, high = bootstrap(solved)
    return {
        "resolved": sum(solved),
        "task_count": len(tasks),
        "rate_ci95": [low, high],
        "cost_usd": summary["cost_usd"],
        "cost_per_resolved_usd": summary["cost_usd"] / sum(solved) if any(solved) else None,
        "classes": dict(Counter(t["class"] for t in tasks).most_common()),
        "touches_compiled": sum(t.get("touches_compiled", False) for t in tasks),
        "no_baseline": sum(t.get("no_baseline", False) for t in tasks),
        "caveat": CAVEAT,
        "records": tasks,
    }


_CSS = (
    "body{font:15px/1.5 system-ui;max-width:70rem;margin:2rem auto;padding:0 1rem}"
    "table{border-collapse:collapse;margin:1rem 0}th,td{text-align:left;padding:.3rem .8rem;"
    "border-bottom:1px solid #ccc}"
)


def _table(head: Sequence[str], rows: Sequence[Sequence[object]]) -> str:
    """Cells are escaped here, once: ids, outcomes and reasons can hold a model's text."""
    top = "".join(f"<th>{escape(h)}</th>" for h in head)
    body = "".join(
        "<tr>" + "".join(f"<td>{escape(str(c))}</td>" for c in row) + "</tr>" for row in rows
    )
    return f"<table><tr>{top}</tr>{body}</table>"


def html(summary: Mapping[str, Any], res: Mapping[str, Any]) -> str:
    low, high = res["rate_ci95"]
    per = res["cost_per_resolved_usd"]
    title = f"{summary['run_id']}: {summary['config']['name']}, {summary['model']}"
    facts = [
        ("Resolved", f"{res['resolved']} of {res['task_count']} (95% CI {low:.0%} to {high:.0%})"),
        ("Cost", f"${res['cost_usd']:.4f}"),
        ("Cost per resolved task", f"${per:.4f}" if per is not None else "none resolved"),
        ("Patches to compiled code (not rebuilt in our checks)", res["touches_compiled"]),
        ("Tasks where no existing test passed before the patch", res["no_baseline"]),
        ("Runtime", summary["runtime"] + ("" if summary["isolated"] else " (NOT ISOLATED)")),
    ]
    rows = [
        (
            t["task_id"],
            t["class"],
            t["outcome"],
            t.get("attempts", ""),
            t.get("tokens", ""),
            f"${t['cost_usd']:.4f}",
            f"{t['task_id']}.jsonl",
        )
        for t in res["records"]
    ]
    head = ("Task", "Class", "Pipeline outcome", "Attempts", "Tokens", "Cost", "Trace")
    return (
        f'<!doctype html><html lang="en"><meta charset="utf-8"><title>{escape(title)}</title>'
        f"<style>{_CSS}</style><h1>{escape(title)}</h1><p>{escape(res['caveat'])}</p>"
        + _table(("", ""), facts)
        + "<h2>Why tasks failed</h2>"
        + _table(("Class", "Tasks"), list(res["classes"].items()))
        + "<h2>Tasks</h2>"
        + _table(head, rows)
        + "</html>\n"
    )
