"""E1 and E2 across results files (SPEC §12.1, §12.2; ADR 0009).

    python -m agentsandbox.eval.compare bench/results/swebench-*.json

The files of one config, in the order given, are its rounds. Rounds are reported one by one,
never pooled. Prints Markdown with every number's source file.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

# The main comparison first: fixed before any run (ADR 0009).
PAIRS = (("coder-retry", "full"), ("coder", "full"))


def mcnemar(b: int, c: int) -> float:
    """Exact two-sided p-value from the two discordant counts; 1 when there are none."""
    n = b + c
    return min(1.0, 2 * sum(math.comb(n, k) for k in range(min(b, c) + 1)) / (1 << n))


def paired(a: Mapping[str, Any], b: Mapping[str, Any]) -> tuple[int, int, float]:
    """(solved only by a, solved only by b, p). The two must hold the same tasks."""
    x = {t["task_id"]: t["class"] == "resolved" for t in a["records"]}
    y = {t["task_id"]: t["class"] == "resolved" for t in b["records"]}
    if x.keys() != y.keys():
        raise ValueError("the two runs hold different tasks")
    only_a = sum(x[t] and not y[t] for t in x)
    only_b = sum(y[t] and not x[t] for t in x)
    return only_a, only_b, mcnemar(only_a, only_b)


def precision_recall(said: Sequence[bool], resolved: Sequence[bool]) -> tuple[str, str]:
    """As counts, so a small denominator is visible. precision: said yes -> resolved;
    recall: resolved -> said yes."""
    hit = sum(s and r for s, r in zip(said, resolved, strict=True))
    return f"{hit}/{sum(said)}", f"{hit}/{sum(resolved)}"


def signals(doc: Mapping[str, Any]) -> dict[str, list[bool]]:
    """Per task, in one order: resolved, the submitted patch was approved, and it had a
    passing discriminating test."""
    records = {r["coder"]["task_id"]: r.get("pipeline") or {} for r in doc["pipeline_records"]}
    out: dict[str, list[bool]] = {"resolved": [], "approved": [], "evidence": []}
    for t in doc["records"]:
        p = records.get(t["task_id"], {})
        chosen = p.get("submitted_attempt")
        out["resolved"].append(t["class"] == "resolved")
        out["approved"].append(p.get("policy_case") == "approved")
        out["evidence"].append(
            any(a["attempt"] == chosen and a["evidence"] > 0 for a in p.get("attempts", ()))
        )
    return out


def stages(doc: Mapping[str, Any]) -> dict[str, tuple[int, float]]:
    """Tokens and cost of each role's completed turns."""
    out: dict[str, tuple[int, float]] = defaultdict(lambda: (0, 0.0))
    for r in doc["pipeline_records"]:
        for s in (r.get("pipeline") or {}).get("sessions", ()):
            tokens, usd = out[s["role"]]
            out[s["role"]] = (
                tokens + s["input_tokens"] + s["output_tokens"],
                usd + s["cost_usd"],
            )
    return dict(out)


def _row(*cells: object) -> str:
    return "| " + " | ".join(map(str, cells)) + " |"


def _table(head: Sequence[str], rows: Sequence[str]) -> list[str]:
    return [_row(*head), _row(*["---"] * len(head)), *rows, ""]


def markdown(docs: Sequence[tuple[str, Mapping[str, Any]]]) -> str:
    """`docs`: (file name, results document)."""
    _check(docs)
    rounds: dict[str, list[tuple[str, Mapping[str, Any]]]] = defaultdict(list)
    for name, doc in docs:
        rounds[doc["config"]["name"]].append((name, doc))
    first = docs[0][1]
    n = first["task_count"]
    out = [
        f"# E1 and E2: {first['model']}, n = {n}",
        "",
        first["caveat"],
        "",
        "## Resolve rate",
        "",
    ]
    rows, costs, stage_rows, quality, classes = [], [], [], [], []
    for config, items in rounds.items():
        for i, (name, doc) in enumerate(items, 1):
            low, high = doc["rate_ci95"]
            solved = doc["resolved"]
            rows.append(_row(config, i, f"{solved}/{n}", f"{low:.0%} to {high:.0%}", f"`{name}`"))
            tokens = sum(t["tokens"] for t in doc["records"])
            seconds = sum(t["active_s"] for t in doc["records"])
            per = doc["cost_per_resolved_usd"]
            costs.append(
                _row(
                    config,
                    i,
                    f"${doc['cost_usd']:.4f}",
                    f"${doc['cost_usd'] / n:.4f}",
                    f"${per:.4f}" if per is not None else "none resolved",
                    f"{tokens / n:.0f}",
                    f"{tokens / solved:.0f}" if solved else "none resolved",
                    f"{seconds / n:.0f} s",
                    f"{seconds / solved:.0f} s" if solved else "none resolved",
                    f"${doc['lost_spend_usd']:.4f}"
                    + (" at most" if doc["lost_spend_is_upper_bound"] else ""),
                )
            )
            for role, (tok, usd) in stages(doc).items():
                stage_rows.append(_row(config, i, role, tok, f"${usd:.4f}"))
            s = signals(doc)
            if doc["config"]["reviewer"]:
                quality.append(
                    _row(config, i, "approval", *precision_recall(s["approved"], s["resolved"]))
                )
            if doc["config"]["tester"]:
                quality.append(
                    _row(
                        config,
                        i,
                        "discriminating test",
                        *precision_recall(s["evidence"], s["resolved"]),
                    )
                )
            retried = sum(t.get("attempts", 0) > 1 for t in doc["records"])
            found = ", ".join(f"{k} {v}" for k, v in doc["classes"].items())
            classes.append(_row(config, i, retried, found))
    out += _table(("Config", "Round", "Resolved", "95% CI", "Results file"), rows)
    several = [(c, [d["resolved"] for _, d in x]) for c, x in rounds.items() if len(x) > 1]
    out += [
        f"- {c}: mean {sum(v) / len(v):.1f}/{n}, range {min(v)} to {max(v)}." for c, v in several
    ]
    out += ["", "## Paired comparisons (exact McNemar)", ""]
    tests = []
    for i, (a, b) in enumerate(PAIRS):
        # A round is one workflow run: its configs ran interleaved and are paired by it.
        mine = {d["run_id"]: (name, d) for name, d in rounds.get(a, ())}
        theirs = {d["run_id"]: (name, d) for name, d in rounds.get(b, ())}
        if mine and theirs and mine.keys() != theirs.keys():
            raise ValueError(f"{a} and {b} are not from the same runs")
        both = [(mine[r], theirs[r]) for r in mine if r in theirs]
        for k, ((na, da), (nb, db)) in enumerate(both, 1):
            only_a, only_b, p = paired(da, db)
            verdict = "significant" if p < 0.05 else "Not significant"
            kind = "main" if i == 0 else "secondary"
            tests.append(
                _row(
                    f"{a} vs {b} ({kind})",
                    k,
                    only_a,
                    only_b,
                    f"{p:.4f}",
                    verdict,
                    f"`{na}`, `{nb}`",
                )
            )
    out += _table(
        ("Pair", "Round", "Only first", "Only second", "p", "At 0.05", "Results files"), tests
    )
    out += ["## Cost, tokens and time", "", "Times come from shared CI runners: rough only.", ""]
    out += _table(
        (
            "Config",
            "Round",
            "Cost",
            "Per task",
            "Per resolved",
            "Tokens per task",
            "Tokens per resolved",
            "Time per task",
            "Time per resolved",
            "Lost spend",
        ),
        costs,
    )
    out += ["## Per stage", ""]
    out += _table(("Config", "Round", "Role", "Tokens", "Cost"), stage_rows)
    out += ["## Verification against the official grader (submitted patches)", ""]
    out += _table(("Config", "Round", "Signal", "Precision", "Recall"), quality)
    out += ["## Retries and failure classes", ""]
    out += _table(("Config", "Round", "Tasks retried", "Classes"), classes)
    return "\n".join(out)


def _check(docs: Sequence[tuple[str, Mapping[str, Any]]]) -> None:
    """Only runs of one setup are comparable."""
    if not docs:
        raise ValueError("no results files")
    fields = ("model", "run_git_commit", "prompts", "budgets", "task_count", "runtime", "dataset")
    for name, doc in docs:
        if missing := [f for f in (*fields, "lost_spend_usd", "run_id") if f not in doc]:
            raise ValueError(f"{name} is not a merged round: no {', '.join(missing)}")
    for field in fields:
        if len({json.dumps(d[field], sort_keys=True) for _, d in docs}) > 1:
            raise ValueError(f"the results files differ in {field}")


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m agentsandbox.eval.compare")
    p.add_argument("files", nargs="+", type=Path)
    p.add_argument("--out", type=Path)
    a = p.parse_args(argv)
    try:
        text = markdown([(f.name, json.loads(f.read_text())) for f in a.files])
    except (ValueError, KeyError, OSError) as e:
        print(f"error: {e!r}", file=sys.stderr)
        return 1
    if a.out:
        a.out.write_text(text + "\n")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
