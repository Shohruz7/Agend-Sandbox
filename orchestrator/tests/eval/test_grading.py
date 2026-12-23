from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from agentsandbox.eval import grading
from agentsandbox.eval.grading import NAME, Grade, grade, write_predictions

IDS = ["good", "wrong", "blank", "noapply", "flaky", "dead"]


class FakeHarness:
    """Writes what swebench 5.0.2 writes. `flaky` is graded the second time, `dead` never."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, predictions: Path, ids: Sequence[str], run_id: str, work: Path) -> None:
        self.calls.append(list(ids))
        good = {"good"} | ({"flaky"} if len(self.calls) > 1 else set())
        report = {
            "resolved_ids": [i for i in ids if i in good],
            "unresolved_ids": [i for i in ids if i == "wrong"],
            "empty_patch_ids": [i for i in ids if i == "blank"],
            "infra_failure_ids": [i for i in ids if i == "dead"],
            "failure_reasons": {"dead": "container_unavailable"},
        }
        (work / f"{NAME}.{run_id}.json").write_text(json.dumps(report))
        logs = work / "logs" / "run_evaluation" / run_id / NAME
        for i in ids:
            (logs / i).mkdir(parents=True)
        if "wrong" in ids:
            tests = {"FAIL_TO_PASS": {"failure": ["t1"]}, "PASS_TO_PASS": {"failure": []}}
            doc = {"wrong": {"resolved": False, "tests_status": tests}}
            (logs / "wrong" / "report.json").write_text(json.dumps(doc))
        if "noapply" in ids:
            (logs / "noapply" / "run_instance.log").write_text(">>>>> Patch Apply Failed:\nx")


def test_every_task_gets_one_grade_and_failures_are_retried_once(tmp_path: Path) -> None:
    write_predictions(tmp_path, [(i, "" if i == "blank" else "diff") for i in IDS])
    harness = FakeHarness()
    got = grade(tmp_path, IDS, "r", harness=harness)
    assert got == {
        "good": Grade("resolved"),
        "wrong": Grade("unresolved", None, ("t1",), ()),
        "blank": Grade("empty"),
        "noapply": Grade("apply_failed"),
        "flaky": Grade("resolved"),
        "dead": Grade("error", "container_unavailable"),
    }
    assert harness.calls == [IDS, ["flaky", "dead"]]
    again = grade(tmp_path, IDS, "r", harness=harness)
    assert len(harness.calls) == 2 and {i: g.status for i, g in again.items()} == {
        i: g.status for i, g in got.items()
    }


def test_a_crashed_harness_leaves_no_grades(tmp_path: Path) -> None:
    write_predictions(tmp_path, [("a", "diff")])

    def crash(*_: object) -> None:
        raise RuntimeError("killed")

    with pytest.raises(RuntimeError):
        grade(tmp_path, ["a"], "r", harness=crash)
    assert not (tmp_path / grading.GRADES).exists()


def test_the_harness_gets_no_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, dict[str, str]] = {}
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret")
    monkeypatch.setattr(grading.subprocess, "run", lambda cmd, **kw: seen.update(env=kw["env"]))
    grading.run_harness(tmp_path / "p", ["a"], "r", tmp_path)
    assert "secret" not in seen["env"].values() and "PATH" in seen["env"]
