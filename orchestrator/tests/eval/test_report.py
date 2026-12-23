from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest

from agentsandbox.eval import __main__ as cli
from agentsandbox.eval.report import bootstrap, classify, html, results
from agentsandbox.toy.runner import RunError
from agentsandbox.workflow.sqlite import SQLiteStore


def record(outcome: str = "submitted", case: str = "best_evidence", **kw: Any) -> dict[str, Any]:
    coder = {"task_id": "t", "outcome": outcome, "ended_by": kw.get("ended_by", "submit")}
    coder |= {"cost_usd": 0.5, "input_tokens": 1, "output_tokens": 1, "wall_s": 1.0}
    attempts = [{"reasons": kw.get("reasons", [])}]
    return {"coder": coder, "pipeline": {"policy_case": case, "attempts": attempts}}


def graded(status: str, p2p: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"status": status, "pass_to_pass_failed": list(p2p)}


@pytest.mark.parametrize(
    ("rec", "grade", "want"),
    [
        (record(), graded("resolved"), "resolved"),
        (record("budget_exceeded:cost"), graded("resolved"), "resolved"),
        (record("error:sandbox"), graded("empty"), "sandbox_error"),
        (record("error:model"), graded("empty"), "internal_error"),
        (record(), graded("error"), "grader_error"),
        (record(case="approved"), graded("unresolved"), "approved_but_wrong"),
        (record(case="approved"), graded("apply_failed"), "approved_but_wrong"),
        (record("budget_exceeded:tokens"), graded("empty"), "budget_exceeded:tokens"),
        (record("attempts_exhausted", ended_by="stalled"), graded("empty"), "stalled"),
        (
            record("attempts_exhausted", reasons=["changes_requested"]),
            graded("unresolved"),
            "review_rejected_exhausted",
        ),
        (record("attempts_exhausted", case="none"), graded("empty"), "no_patch"),
        (record(), graded("apply_failed"), "patch_apply_failed"),
        (record(), graded("unresolved", ("p",)), "regression"),
        (record(), graded("unresolved"), "tests_fail"),
    ],
)
def test_classes(rec: dict[str, Any], grade: dict[str, Any], want: str) -> None:
    assert classify(rec, grade, checked=True) == want


def test_a_config_without_checks_never_approves() -> None:
    rec = record(case="approved")
    assert classify(rec, graded("unresolved"), checked=False) == "tests_fail"


def test_bootstrap() -> None:
    assert bootstrap([True] * 5) == (1.0, 1.0) and bootstrap([False] * 5) == (0.0, 0.0)
    low, high = bootstrap([True] * 25 + [False] * 25)
    # The normal approximation gives 0.5 ± 0.139.
    assert low == pytest.approx(0.36, abs=0.021) and high == pytest.approx(0.64, abs=0.021)
    assert bootstrap([True, False]) == bootstrap([True, False])


SUMMARY = {
    "run_id": "r<1>",
    "model": "m",
    "runtime": "runsc",
    "isolated": True,
    "config": {"name": "full", "check": True},
    "cost_usd": 0.5,
    "unfinished": ["late"],
}


def test_every_task_counts_and_model_text_is_escaped() -> None:
    evil = record("<script>alert(1)</script>")
    summary = {**SUMMARY, "records": [evil]}
    res = results(summary, {"t": graded("resolved")})
    assert (res["resolved"], res["task_count"]) == (1, 2)
    assert res["classes"] == {"resolved": 1, "internal_error": 1}
    page = html(summary, res)
    assert "<script>" not in page and "&lt;script&gt;" in page and "r<1>" not in page
    assert "contamination" in page
    none = results(summary, {"t": graded("empty")})
    assert none["cost_per_resolved_usd"] is None and "none resolved" in html(summary, none)


def test_pilot_and_projection() -> None:
    ids = [f"t{i:02}" for i in range(50)]
    assert cli.pilot_of(ids) == ["t00", "t10", "t20", "t30", "t40"]
    assert cli.pilot_of(ids[:3]) == ids[:3]
    assert cli.projection([0.1, 0.3], 50) == (pytest.approx(10.0), pytest.approx(15.0))


def make_run(d: Path, cap: float, status: str = "done", spent: float = 0.1) -> SQLiteStore:
    store, now = SQLiteStore(d / "store.db"), time.time()
    store.create_run("r", {"max_usd": cap}, "sha", now)
    store.add_tasks("r", ["a"])
    (d / cli.PLAN).write_text(json.dumps({"tasks": ["a", "b", "c"], "git_commit": "x"}))
    with store._tx() as c:
        c.execute("UPDATE tasks SET status=?, spent_usd=?", (status, spent))
    return store


def test_confirm_adds_the_rest_once(tmp_path: Path) -> None:
    store = make_run(tmp_path, cap=1.0)
    for _ in range(2):
        asyncio.run(cli._confirm(tmp_path, "r"))
        assert sorted(t.task_id for t in store.tasks("r")) == ["a", "b", "c"]


@pytest.mark.parametrize(
    ("kw", "why"),
    [({"cap": 0.2}, "over the run's cap"), ({"cap": 1.0, "status": "pending"}, "isn't finished")],
)
def test_confirm_refuses(tmp_path: Path, kw: dict[str, Any], why: str) -> None:
    store = make_run(tmp_path, **kw)
    with pytest.raises(RunError, match=why):
        asyncio.run(cli._confirm(tmp_path, "r"))
    assert len(store.tasks("r")) == 1


def test_the_command_refuses_unsafe_starts(capsys: pytest.CaptureFixture[str]) -> None:
    where = ["--sandboxd", "unix:///none"]
    assert cli.main(["run", "--model", "deepseek-flash", *where]) == 2
    assert "--max-usd" in capsys.readouterr().err
    assert cli.main(["run", "--confirm", *where]) == 2
    assert cli.main(["run", "--resume", "r", "--max-usd", "9", *where]) == 2
