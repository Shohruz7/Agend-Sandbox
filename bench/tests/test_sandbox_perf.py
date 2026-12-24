"""The E3 extras: the density stop rule, and each measurement run small on a real sandboxd
(`make test`; needs Docker and the toy image)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sandbox_perf as sp  # noqa: E402

from agentsandbox.devtools.sandboxd import docker_ok, image_present  # noqa: E402

RUNTIME = os.environ.get("ASBX_TEST_RUNTIME", "runc")
IMAGE = os.environ.get("ASBX_TOY_IMAGE", "agentsandbox/toy:1")


def test_density_stops_on_latency_or_at_the_limit() -> None:
    assert sp.stop_reason(19.0, 10.0, 10, 40) is None
    assert sp.stop_reason(20.0, 10.0, 10, 40) is None  # 2x is not past 2x
    assert "2x" in str(sp.stop_reason(20.1, 10.0, 10, 40))
    assert sp.stop_reason(10.0, 10.0, 40, 40) == "reached --max"


@pytest.mark.parametrize("what", ["exec", "density", "snapshot"])
@pytest.mark.docker
def test_a_small_run_of_each_measurement(what: str, capsys: pytest.CaptureFixture[str]) -> None:
    if not docker_ok() or not image_present(IMAGE):
        if os.environ.get("ASBX_REQUIRE_DOCKER") == "1":
            pytest.fail("ASBX_REQUIRE_DOCKER=1 but Docker or the toy image is missing")
        pytest.skip("needs Docker and the toy image")
    argv = ["--what", what, "--runtimes", RUNTIME, "--image", IMAGE, "--no-write"]
    argv += ["--n", "2", "--step", "2", "--max", "4", "--probes", "4", "--sizes-mb", "1"]
    sp.main(argv)
    assert "no results file written" in capsys.readouterr().out
