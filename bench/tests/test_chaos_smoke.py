"""The chaos harness end to end, small: 8 tasks, 6 injections, through a real sandboxd on
the configured runtime (`make test`, CI). Needs Docker, a built sandboxd and the toy image."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import chaos as ch  # noqa: E402

from agentsandbox.devtools.sandboxd import (  # noqa: E402
    SandboxdProcess,
    SandboxdUnavailable,
    image_present,
)

pytestmark = pytest.mark.docker

RUNTIME = os.environ.get("ASBX_TEST_RUNTIME", "runc")
IMAGE = os.environ.get("ASBX_TOY_IMAGE", "agentsandbox/toy:1")


def _ready() -> None:
    try:
        SandboxdProcess(runtime=RUNTIME).cleanup()
        reason = None if image_present(IMAGE) else f"{IMAGE} is not built (make toy-image)"
    except SandboxdUnavailable as e:
        reason = str(e)
    if reason is None:
        return
    if os.environ.get("ASBX_REQUIRE_DOCKER") == "1":
        pytest.fail(f"ASBX_REQUIRE_DOCKER=1 but {reason}")
    pytest.skip(reason)


def test_a_small_chaos_session_passes_every_check(tmp_path: Path) -> None:
    _ready()
    argv = ["--runtime", RUNTIME, "--image", IMAGE, "--injections", "6", "--tasks", "8"]
    argv += ["--workers", "2", "--concurrency", "4", "--interval-s", "2", "5", "--seed", "11"]
    argv += ["--out-dir", str(tmp_path), "--host-label", "test"]
    assert ch.main(argv) == 0
    (path,) = tmp_path.glob("chaos-*.json")
    report = json.loads(path.read_text())
    s = report["summary"]
    assert s["passed"] and s["injections"] >= 6 and s["recovery_rate"] == 1.0
    assert report["reference"]["solved"] == 8
    for run in report["runs"]:
        assert run["solved"] == 8 and run["passed"]
