"""Run setup checks: no paid run without a cap and a key; the fake model has no cassette."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentsandbox.toy.runner import RunError, RunSummary, check_model_setup, write_results


def test_fake_needs_no_cassette() -> None:
    check_model_setup("fake", "off", None)
    with pytest.raises(RunError, match="no cassette"):
        check_model_setup("fake", "record", None)


@pytest.mark.parametrize("cassette", ["off", "record"])
@pytest.mark.parametrize("cap", [None, 0.0, -1.0])
def test_a_paid_run_needs_a_cap(cassette: str, cap: float | None) -> None:
    with pytest.raises(RunError, match="--max-usd"):
        check_model_setup("deepseek-flash", cassette, cap)  # type: ignore[arg-type]


def test_a_paid_run_needs_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with pytest.raises(RunError, match="DEEPSEEK_API_KEY is not set"):
        check_model_setup("deepseek-flash", "record", 2.0)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-not-a-real-key-000")
    check_model_setup("deepseek-flash", "record", 2.0)


def test_replay_needs_neither_cap_nor_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    check_model_setup("deepseek-flash", "replay", None)


def test_unknown_model() -> None:
    with pytest.raises(RunError, match="unknown model"):
        check_model_setup("gpt-x", "off", None)


def test_results_file_records_the_run_and_never_overwrites(tmp_path: Path) -> None:
    summary = RunSummary(
        run_id="r1",
        model="fake",
        cassette="off",
        prompt_version="coder-v1",
        image="agentsandbox/toy:1",
        trace_dir=str(tmp_path / "traces"),
        runtime="runsc",
        isolated=True,
    )
    first = write_results(summary, tmp_path)
    second = write_results(summary, tmp_path)
    assert first != second and first.exists() and second.exists()
    assert first.name.startswith("toy-coder-fake-") and second.stem.endswith("-2")
    doc = json.loads(first.read_text())
    env = doc["environment"]
    assert len(env["git_commit"]) == 40 and isinstance(env["git_dirty"], bool)
    assert env["runtime"] == "runsc" and env["isolated"] is True
    assert env["workspace"] in ("volume", "tmpfs")
    assert doc["model"] == "fake" and doc["prompt_version"] == "coder-v1"
    assert doc["solved_count"] == 0 and doc["records"] == []


# --- M5b: run spec, records from the store, resume flags ---


def test_the_run_spec_round_trips_through_json() -> None:
    from agentsandbox.toy.jobs import RunSpec
    from agentsandbox.workflow.budgets import Budgets

    spec = RunSpec(
        model="fake",
        cassette="off",
        image="img",
        trace_dir="/t",
        budgets=Budgets(turns=7, run_cost_usd=2.0),
        max_usd=2.0,
        lease_ttl_s=3.0,
        outage_window_s=5.0,
        sandbox_ttl_s=15,
    )
    assert RunSpec.from_json(json.loads(json.dumps(spec.to_json()))) == spec


def test_records_are_rebuilt_from_stored_results(tmp_path: Path) -> None:
    from agentsandbox.toy.runner import record_from_row
    from agentsandbox.workflow.sqlite import SQLiteStore

    s = SQLiteStore(tmp_path / "s.db")
    s.create_run("r", {}, "sha", 1.0)
    s.add_tasks("r", ["ok", "bug", "open"])
    coder = {
        "task_id": "ok",
        "outcome": "submitted",
        "ended_by": "submit",
        "patch_bytes": 5,
        "patch_truncated": False,
        "turns": 2,
        "input_tokens": 10,
        "output_tokens": 3,
        "cost_usd": 0.0,
        "wall_s": 1.5,
        "prompt_version": "coder-v1",
        "models_returned": ["fake"],
        "error": None,
        "cleanup_error": None,
    }
    grade = {
        "task_id": "ok",
        "solved": True,
        "applied": True,
        "error": None,
        "fail_to_pass": {},
        "pass_to_pass": {},
        "suspicious_paths": [],
        "duration_s": 0.5,
    }
    for task, result in (
        ("ok", {"coder": coder, "grade": grade, "cassette_error": "1 recorded step unused"}),
        ("bug", {"internal_error": "RuntimeError: boom"}),
    ):
        lease = s.claim("r", "w", 30, 1.0, task)
        assert lease is not None
        reason = "submitted" if task == "ok" else "error:internal"
        s.release(lease, "done", reason, 2.0, result=result)
    rows = {t.task_id: t for t in s.tasks("r")}
    ok = record_from_row(rows["ok"], "patch", "coder-v1")
    assert ok is not None and ok.coder.patch == "patch" and ok.coder.models_returned == ("fake",)
    assert ok.grade is not None and ok.grade.solved and not ok.solved  # the cassette check
    bug = record_from_row(rows["bug"], "", "coder-v1")
    assert bug is not None and bug.coder.outcome == "error:internal"
    assert bug.coder.error == "internal: RuntimeError: boom"
    assert record_from_row(rows["open"], "", "coder-v1") is None


def test_resume_refuses_flags_that_would_change_the_run() -> None:
    from agentsandbox.toy.__main__ import main, resume_conflicts

    assert resume_conflicts(["--resume", "r", "--workers", "2"]) == []
    assert resume_conflicts(["--resume", "r", "--model=fake", "--tasks", "a"]) == [
        "--tasks",
        "--model",
    ]
    assert main(["--resume", "r", "--sandboxd", "unix:///x", "--max-turns", "3"]) == 2


def test_a_new_run_refuses_a_trace_dir_that_holds_a_store(tmp_path: Path) -> None:
    import asyncio

    from agentsandbox.toy.runner import run_tasks

    (tmp_path / "store.db").write_bytes(b"")
    with pytest.raises(RunError, match="--resume"):
        asyncio.run(run_tasks(None, ["t"], image="i", trace_dir=tmp_path))  # type: ignore[arg-type]


def test_resume_refuses_a_spawned_sandboxd_and_abbreviated_flags() -> None:
    from agentsandbox.toy.__main__ import main

    # A new sandboxd has none of the run's snapshots: every started task would fail.
    assert main(["--resume", "r", "--spawn-sandboxd"]) == 2
    # Abbreviations would slip past the check for flags that change the run.
    with pytest.raises(SystemExit):
        main(["--resume", "r", "--sandboxd", "unix:///x", "--max-t", "3"])


def test_resume_refuses_a_recording_run(tmp_path: Path) -> None:
    import asyncio

    from agentsandbox.toy.jobs import RunSpec
    from agentsandbox.toy.runner import resume_run
    from agentsandbox.workflow.sqlite import SQLiteStore

    spec = RunSpec(model="deepseek-flash", cassette="record", image="i", trace_dir=str(tmp_path))
    SQLiteStore(tmp_path / "store.db").create_run("r", spec.to_json(), "sha", 1.0)
    with pytest.raises(RunError, match="recording run can't be resumed"):
        asyncio.run(resume_run(None, tmp_path / "store.db", "r"))  # type: ignore[arg-type]


def test_a_worker_whose_scheduler_died_stops() -> None:
    import asyncio

    from agentsandbox.toy.worker import watch_parent

    parents = iter([100, 100, 100, 1])  # re-parented to init: the scheduler is gone
    called: list[bool] = []

    async def go() -> None:
        await asyncio.wait_for(
            watch_parent(lambda: called.append(True), getppid=lambda: next(parents), interval_s=0),
            5,
        )

    asyncio.run(go())
    assert called == [True]
