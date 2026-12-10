"""Run setup checks: no paid run without a cap and a key; the fake model has no cassette."""

from __future__ import annotations

import pytest

from agentsandbox.toy.runner import RunError, check_model_setup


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
