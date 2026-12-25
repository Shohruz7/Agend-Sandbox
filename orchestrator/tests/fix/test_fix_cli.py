from pathlib import Path

import pytest

from agentsandbox.fix.__main__ import main

URL = "https://github.com/me/demo/issues/1"


@pytest.mark.parametrize("args", [[], ["--max-usd", "0"], ["--max-usd", "inf"]])
def test_a_paid_run_needs_a_cap_before_anything_happens(
    args: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Nothing answers here: reaching GitHub would fail differently.
    monkeypatch.setenv("ASBX_GITHUB_API", "http://127.0.0.1:1")
    run = tmp_path / "r"
    assert main(["fix", URL, "--run-dir", str(run), *args]) == 1
    assert "hard cap" in capsys.readouterr().err and not run.exists()


def test_a_bad_url_and_an_unknown_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["fix", "https://example.com/x", "--run-dir", str(tmp_path / "a")]) == 1
    assert main(["fix", "--resume", "nope", "--run-dir", str(tmp_path / "b")]) == 1
    err = capsys.readouterr().err
    assert "issue URL" in err and "no run in" in err
