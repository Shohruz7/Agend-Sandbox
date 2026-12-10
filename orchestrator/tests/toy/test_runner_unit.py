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
