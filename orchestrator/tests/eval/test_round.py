"""The steps of a round on CI (ADR 0012), on made-up job directories: no Docker, no model."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from agentsandbox.eval import compare
from agentsandbox.eval.grading import Grade
from agentsandbox.eval.round import (
    CAP_USD,
    RoundError,
    check,
    grade_group,
    main,
    matrix,
    merge,
    scan,
)
from agentsandbox.eval.swebench import HELDOUT, SwebenchSuite, subset_ids

A, B = subset_ids()[:2]
CONFIGS = ("coder-retry", "full")


def job(
    root: Path,
    config: str,
    task: str,
    *,
    attempt: int = 1,
    outcome: str = "submitted",
    status: str | None = "resolved",
    result: bool = True,
    commit: str = "abc",
    image: str = "img",
    cost: float = 0.25,
) -> Path:
    """An agent job's directory and, with `status`, the grading job's copy of its grade."""
    name = f"{config}.{task}.{attempt}"
    d = root / "runs" / name
    d.mkdir(parents=True)
    mine = json.dumps({"config": config, "task": task, "attempt": attempt})
    (d / "job.json").write_text(mine)
    if not result:
        return d
    reviewed = config == "full"
    coder = {
        "task_id": task,
        "outcome": outcome,
        "ended_by": "submit",
        "cost_usd": cost,
        "input_tokens": 10,
        "output_tokens": 5,
        "wall_s": 2.0,
    }
    session = {"role": "coder", "input_tokens": 10, "output_tokens": 5, "cost_usd": cost}
    pipeline = {
        "policy_case": "approved",
        "submitted_attempt": 1,
        "attempts": [{"attempt": 1, "reasons": [], "evidence": int(reviewed)}],
        "sessions": [session],
    }
    summary = {
        "run_id": "one-job",
        "model": "fake",
        "config": {"name": config, "check": True, "reviewer": reviewed, "tester": reviewed},
        "budgets": {"cost_usd": 1.0},
        "runtime": "runsc",
        "isolated": True,
        "image": "agentsandbox/swebench",
        "cost_usd": cost,
        "records": [{"coder": coder, "pipeline": pipeline}],
    }
    plan = {
        "git_commit": commit,
        "runtime": "runsc",
        "images": {task: image},
        "prompts": {"coder": "coder-v1"},
        "dataset": {"name": "d", "revision": "r"},
    }
    (d / "summary.json").write_text(json.dumps(summary))
    (d / "plan.json").write_text(json.dumps(plan))
    line = {"instance_id": task, "model_patch": "--- a/x.py\n+++ b/x.py\n"}
    (d / "predictions.jsonl").write_text(json.dumps(line) + "\n")
    if status is not None:
        g = root / "grades" / name
        g.mkdir(parents=True)
        (g / "job.json").write_text(mine)
        (g / "grades.json").write_text(
            json.dumps({task: {"status": status, "pass_to_pass_failed": []}})
        )
    return d


def mark(root: Path, config: str, task: str, attempt: int) -> None:
    d = root / "started" / f"{config}.{task}.{attempt}"
    d.mkdir(parents=True)
    (d / "started.json").write_text(
        json.dumps({"config": config, "task": task, "attempt": attempt})
    )


def full_round(root: Path, **skip: Any) -> None:
    for config in CONFIGS:
        for task in (A, B):
            if (config, task) not in skip.get("skip", ()):
                job(root, config, task, status="unresolved" if config != "full" else "resolved")


def run_merge(root: Path, cap: float = 1.0) -> dict[str, dict[str, Any]]:
    written = merge(root, CONFIGS, (A, B), run_id="42", cap=cap, out=root / "out")
    docs = [json.loads(p.read_text()) for p in written]
    return {d["config"]["name"]: d for d in docs}


def test_merge_writes_one_results_file_per_config_and_compare_reads_them(tmp_path: Path) -> None:
    full_round(tmp_path)
    docs = run_merge(tmp_path)
    full = docs["full"]
    assert (full["resolved"], full["task_count"], full["run_id"]) == (2, 2, "42")
    assert full["cost_usd"] == 0.5 and full["lost_spend_usd"] == 0
    assert full["run_git_commit"] == "abc" and full["images"] == {A: "img", B: "img"}
    assert docs["coder-retry"]["resolved"] == 0
    assert len(list((tmp_path / "out").glob("*.html"))) == 2

    text = compare.markdown([(f"{c}.json", d) for c, d in docs.items()])
    assert "| coder-retry vs full (main) | 1 | 0 | 2 | 0.5000 | Not significant |" in text
    assert "| full | 1 | approval | 2/2 | 2/2 |" in text
    assert "| full | 1 | discriminating test | 2/2 | 2/2 |" in text
    assert "| full | 1 | coder | 30 | $0.5000 |" in text


def test_merge_refuses_a_missing_job_and_writes_nothing(tmp_path: Path) -> None:
    full_round(tmp_path, skip={("full", B)})
    with pytest.raises(RoundError, match=f"full {B}: no result"):
        run_merge(tmp_path)
    assert not (tmp_path / "out").exists()


def test_merge_refuses_a_job_that_appears_twice(tmp_path: Path) -> None:
    full_round(tmp_path)
    d = tmp_path / "runs" / f"full.{A}.1"
    shutil.copytree(d, tmp_path / "runs" / "copy")
    with pytest.raises(RoundError, match="appears twice"):
        run_merge(tmp_path)


def test_a_later_run_never_replaces_a_final_result(tmp_path: Path) -> None:
    full_round(tmp_path)
    job(tmp_path, "full", A, attempt=2, status="unresolved", cost=0.1)
    full = run_merge(tmp_path)["full"]
    assert (full["resolved"], full["lost_spend_usd"]) == (2, 0.1)


def test_the_second_result_stands_and_a_third_does_not(tmp_path: Path) -> None:
    full_round(tmp_path, skip={("full", A)})
    job(tmp_path, "full", A, outcome="error:model")
    job(tmp_path, "full", A, attempt=2, outcome="error:model", status="unresolved")
    job(tmp_path, "full", A, attempt=3)
    assert run_merge(tmp_path)["full"]["resolved"] == 1


def test_merge_waits_for_the_rerun_of_an_api_error(tmp_path: Path) -> None:
    full_round(tmp_path, skip={("full", A)})
    job(tmp_path, "full", A, outcome="error:model")
    with pytest.raises(RoundError, match="re-run it once"):
        run_merge(tmp_path)
    mark(tmp_path, "full", A, 2)  # the re-run died: the first result stands
    full = run_merge(tmp_path, cap=0.4)["full"]
    assert (full["resolved"], full["lost_spend_usd"]) == (2, 0.4)


def test_a_rerun_after_an_api_error_stands_and_its_spend_is_counted(tmp_path: Path) -> None:
    full_round(tmp_path, skip={("full", A)})
    job(tmp_path, "full", A, outcome="error:model", cost=0.1)
    job(tmp_path, "full", A, attempt=2, status="unresolved")
    full = run_merge(tmp_path)["full"]
    assert full["resolved"] == 1
    assert (full["lost_spend_usd"], full["lost_spend_is_upper_bound"]) == (0.1, False)


def test_an_attempt_that_left_nothing_counts_as_its_cap(tmp_path: Path) -> None:
    full_round(tmp_path, skip={("full", A), ("full", B)})
    mark(tmp_path, "full", A, 1)  # died: nothing but the mark
    job(tmp_path, "full", A, attempt=2)
    job(tmp_path, "full", B, result=False)  # uploaded no result
    job(tmp_path, "full", B, attempt=2)
    full = run_merge(tmp_path, cap=1.0)["full"]
    assert (full["lost_spend_usd"], full["lost_spend_is_upper_bound"]) == (2.0, True)


@pytest.mark.parametrize(
    ("file", "key", "value", "what"),
    [
        ("plan.json", "git_commit", "def", "git_commit"),
        ("plan.json", "runtime", "runc", "runtime"),
        ("plan.json", "prompts", {"coder": "coder-v2"}, "prompts"),
        ("plan.json", "dataset", {"revision": "other"}, "dataset"),
        ("plan.json", "images", {A: "img other-base"}, "images"),
        ("summary.json", "model", "another", "model"),
        ("summary.json", "budgets", {"cost_usd": 2.0}, "budgets"),
    ],
)
def test_merge_refuses_jobs_of_another_setup(
    tmp_path: Path, file: str, key: str, value: object, what: str
) -> None:
    full_round(tmp_path)
    path = tmp_path / "runs" / f"full.{A}.1" / file
    path.write_text(json.dumps(json.loads(path.read_text()) | {key: value}))
    with pytest.raises(RoundError, match=what):
        run_merge(tmp_path)


def test_merge_refuses_one_config_run_two_ways(tmp_path: Path) -> None:
    full_round(tmp_path)
    path = tmp_path / "runs" / f"full.{A}.1" / "summary.json"
    doc = json.loads(path.read_text())
    doc["config"]["reviewer"] = False
    path.write_text(json.dumps(doc))
    with pytest.raises(RoundError, match="differ in config"):
        run_merge(tmp_path)


def test_each_runners_own_image_id_is_no_mismatch(tmp_path: Path) -> None:
    for i, config in enumerate(CONFIGS):
        for task in (A, B):
            job(tmp_path, config, task, image=f"sha256:{i}{task} official@sha256:abc")
    assert run_merge(tmp_path)["full"]["images"][A].endswith("official@sha256:abc")


def test_rounds_are_paired_by_their_run(tmp_path: Path) -> None:
    full_round(tmp_path)
    docs = run_merge(tmp_path)
    second = [(f"{c}-2.json", d | {"run_id": "43"}) for c, d in docs.items()]
    first = [(f"{c}-1.json", d) for c, d in docs.items()]
    text = compare.markdown(second[::-1] + first)
    assert "- full: mean 2.0/2, range 2 to 2." in text
    assert "`coder-retry-2.json`, `full-2.json`" in text
    assert "`coder-retry-1.json`, `full-1.json`" in text
    with pytest.raises(ValueError, match="same runs"):
        compare.markdown([first[0], second[1]])
    with pytest.raises(ValueError, match="not a merged round"):
        compare.markdown([("x.json", {"model": "m"})])


def test_merge_refuses_an_ungraded_result(tmp_path: Path) -> None:
    full_round(tmp_path, skip={("full", A)})
    job(tmp_path, "full", A, status=None)
    with pytest.raises(RoundError, match="not graded"):
        run_merge(tmp_path)


def test_matrix_interleaves_the_configs() -> None:
    doc = matrix("coder-retry,full", f"{A},{B}")
    assert [(j["task"], j["config"]) for j in doc["jobs"]] == [
        (A, "coder-retry"),
        (A, "full"),
        (B, "coder-retry"),
        (B, "full"),
    ]
    assert doc["cap"] == CAP_USD and doc["groups"] == [A, B]
    everything = matrix("all", "all")
    assert len(everything["jobs"]) == 200 and len(everything["groups"]) == 10
    assert sorted(",".join(everything["groups"]).split(",")) == sorted(subset_ids())


def test_the_heldout_parts_cover_every_task_once() -> None:
    three = "coder,coder-retry,full"
    rounds = [matrix(three, f"heldout:{n}") for n in (1, 2, 3)]
    assert [len(r["jobs"]) for r in rounds] == [150] * 3
    assert sorted(",".join(r["tasks"] for r in rounds).split(",")) == subset_ids(HELDOUT)
    with pytest.raises(RoundError, match="at most 256"):
        matrix(three, ",".join(subset_ids(HELDOUT)))


@pytest.mark.parametrize(
    ("configs", "tasks"), [("nope", "all"), ("all", "x__y-1"), ("all", f"{A},{A}")]
)
def test_matrix_refuses_what_it_does_not_know(configs: str, tasks: str) -> None:
    with pytest.raises(RoundError):
        matrix(configs, tasks)


def test_matrix_refuses_a_round_that_could_cost_too_much() -> None:
    assert len(matrix("full", f"{A},{B}", cap=0.2, max_total=0.4)["jobs"]) == 2
    with pytest.raises(RoundError, match=r"\$0.40, over the limit of \$0.30"):
        matrix("full", f"{A},{B}", cap=0.2, max_total=0.3)
    for cap in (0, -1, CAP_USD + 1, float("nan")):
        with pytest.raises(RoundError, match="cap per job"):
            matrix("full", A, cap=cap)


def test_matrix_refuses_a_limit_that_is_not_a_number() -> None:
    with pytest.raises(RoundError, match="over the limit"):
        matrix("all", "all", max_total=float("nan"))


def test_fake_scripts_cover_every_role_and_attempt() -> None:
    for role in ("planner", "coder", "tester", "reviewer"):
        SwebenchSuite().fake_model(A, role, 3)


@pytest.mark.parametrize(
    ("outcome", "result", "ok"),
    [
        ("submitted", True, True),
        ("budget_exceeded:cost", True, True),
        ("error:model", True, False),
        ("error:sandbox", True, False),
        ("submitted", False, False),
    ],
)
def test_check_fails_only_a_job_that_may_be_rerun(
    tmp_path: Path, outcome: str, result: bool, ok: bool
) -> None:
    d = job(tmp_path, "full", A, outcome=outcome, result=result)
    assert main(["check", str(d)]) == (0 if ok else 1)
    if ok:
        check(d)


def test_scan_finds_the_key_and_key_shaped_text(tmp_path: Path) -> None:
    (tmp_path / "clean").write_text(
        "a task-list-item-checkbox, flask-sqlalchemyintegration and some sk-short text"
    )
    assert scan(tmp_path, "s3cret-value") == []
    (tmp_path / "a").write_text("x s3cret-value y")
    (tmp_path / "b").write_bytes(b"\xff Bearer sk-" + b"0" * 32)
    assert [p.name for p in scan(tmp_path, "s3cret-value")] == ["a", "b"]


def test_grading_copies_each_jobs_grade_under_its_own_name(tmp_path: Path) -> None:
    for config in CONFIGS:
        job(tmp_path, config, A, status=None)
    job(tmp_path, "full", B, status=None, result=False)
    seen: list[str] = []
    pruned: list[None] = []

    def grader(run_dir: Path, ids: list[str], run_id: str) -> dict[str, Grade]:
        seen.append(run_id)
        return {i: Grade("resolved") for i in ids}

    grade_group(
        tmp_path / "runs",
        [A, B],
        tmp_path / "grades",
        grader=grader,
        after_task=lambda: pruned.append(None),
    )
    assert seen == [f"coder-retry.{A}.1", f"full.{A}.1"] and len(pruned) == 2
    out = tmp_path / "grades" / f"full.{A}.1"
    assert json.loads((out / "grades.json").read_text())[A]["status"] == "resolved"
    assert (out / "job.json").is_file()
