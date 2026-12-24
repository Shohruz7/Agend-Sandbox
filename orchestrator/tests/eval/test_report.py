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
    res = results(summary, {"t": graded("resolved")}, {"t": "diff --git a/x.pyx b/x.pyx\n"})
    assert (res["resolved"], res["task_count"]) == (1, 2)
    assert res["touches_compiled"] == 1 and res["no_baseline"] == 0
    assert res["classes"] == {"resolved": 1, "internal_error": 1}
    page = html(summary, res)
    assert "<script>" not in page and "&lt;script&gt;" in page and "r<1>" not in page
    assert "contamination" in page
    none = results(summary, {"t": graded("empty")}, {"t": ""})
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


class Health:
    def __init__(self, runtime: str) -> None:
        self.runtime, self.isolated = runtime, runtime == "runsc"


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """What `run_tasks` was asked to run, with sandboxd and Docker faked."""
    calls: list[list[str]] = []

    async def run_tasks(_client: object, ids: list[str], **_: object) -> None:
        calls.append(ids)

    async def health(_self: object) -> Health:
        return Health("runsc")

    monkeypatch.setattr(cli, "run_tasks", run_tasks)
    monkeypatch.setattr(cli.AsyncSandboxdClient, "health", health)
    monkeypatch.setattr(cli, "_images", lambda ids: dict.fromkeys(ids, "sha"))
    monkeypatch.setattr(cli.SwebenchSuite, "repo", lambda _s, _i: None)
    return calls


def start(d: Path, *extra: str) -> None:
    args = cli.parse_args(["run", "--sandboxd", "unix:///x", "--run-dir", str(d), *extra])
    asyncio.run(cli._run(args, "/x"))


def test_a_paid_run_starts_only_the_pilot(tmp_path: Path, started: list[list[str]]) -> None:
    start(tmp_path / "paid", "--model", "deepseek-flash", "--max-usd", "1")
    start(tmp_path / "free")
    assert [len(c) for c in started] == [5, 50]
    assert len(cli._plan(tmp_path / "paid")["tasks"]) == 50


def test_a_refused_start_keeps_the_other_runs_plan(
    tmp_path: Path, started: list[list[str]]
) -> None:
    make_run(tmp_path, cap=1.0)
    with pytest.raises(RunError, match="already holds a run"):
        start(tmp_path, "--tasks", "x")
    assert cli._plan(tmp_path)["tasks"] == ["a", "b", "c"] and started == []


def test_runc_needs_permission_and_a_run_keeps_its_runtime(
    tmp_path: Path, started: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def health(_self: object) -> Health:
        return Health("runc")

    start(tmp_path)
    monkeypatch.setattr(cli.AsyncSandboxdClient, "health", health)
    with pytest.raises(RunError, match="not isolation"):
        start(tmp_path / "x")
    with pytest.raises(RunError, match="started under runsc"):
        start(tmp_path, "--resume", "r", "--allow-runc")
    assert len(started) == 1


def test_a_missing_image_stops_the_run_before_it_starts() -> None:
    with pytest.raises(RunError, match="make images"):
        cli._images(["no-such-task"])


def test_an_infinite_cap_is_no_cap(capsys: pytest.CaptureFixture[str]) -> None:
    for cap in ("nan", "inf"):
        args = ["run", "--model", "deepseek-flash", "--max-usd", cap, "--sandboxd", "unix:///x"]
        assert cli.main(args) == 2
        assert "hard cap" in capsys.readouterr().err
