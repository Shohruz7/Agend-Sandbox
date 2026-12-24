"""E6: the worker split and the per-level summary, plus one small real run (`make test`;
needs Docker, a built sandboxd and the toy image)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import chaos as ch  # noqa: E402
import throughput as tp  # noqa: E402

from agentsandbox.devtools.sandboxd import docker_ok, image_present  # noqa: E402

RUNTIME = os.environ.get("ASBX_TEST_RUNTIME", "runc")
IMAGE = os.environ.get("ASBX_TOY_IMAGE", "agentsandbox/toy:1")


def test_shape_runs_exactly_the_asked_concurrency() -> None:
    assert [tp.shape(c) for c in (1, 4, 6, 8, 16, 32)] == [
        (1, 1),
        (4, 1),
        (3, 2),
        (4, 2),
        (4, 4),
        (4, 8),
    ]


def test_a_level_fails_on_an_unsolved_task_or_a_failed_check() -> None:
    def run(solved: int, run_s: float, leak: list[str]) -> ch.RunReport:
        return ch.RunReport(
            "r", False, 99.0, 4, solved, checks={"no_leaks": leak}, counters={"run_s": run_s}
        )

    good = tp.row(4, [run(4, 10.0, []), run(4, 20.0, []), run(4, 40.0, [])])
    assert good["passed"]
    assert good["tasks_per_hour"] == {"median": 720.0, "min": 360.0, "max": 1440.0}
    assert not tp.row(4, [run(3, 10.0, [])])["passed"]
    assert not tp.row(4, [run(4, 10.0, ["a: leaked"])])["passed"]


@pytest.mark.docker
def test_a_small_throughput_run(capsys: pytest.CaptureFixture[str]) -> None:
    if not docker_ok() or not image_present(IMAGE):
        if os.environ.get("ASBX_REQUIRE_DOCKER") == "1":
            pytest.fail("ASBX_REQUIRE_DOCKER=1 but Docker or the toy image is missing")
        pytest.skip("needs Docker and the toy image")
    argv = ["--runtime", RUNTIME, "--image", IMAGE, "--concurrency", "2", "--tasks", "4"]
    assert tp.main([*argv, "--runs", "1", "--no-write"]) == 0
    assert "no results file written" in capsys.readouterr().out
