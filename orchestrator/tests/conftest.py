"""Shared fixtures: a private sandboxd per test module, and the toy image."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from agentsandbox.devtools.sandboxd import (
    SandboxdUnavailable,
    Spawned,
    image_present,
    leftovers,
    spawn_sandboxd,
)

TOY_IMAGE = os.environ.get("ASBX_TOY_IMAGE", "agentsandbox/toy:1")


def skip_or_fail(reason: str) -> None:
    """Skip locally; in CI (ASBX_REQUIRE_DOCKER=1) a missing prerequisite is a failure."""
    if os.environ.get("ASBX_REQUIRE_DOCKER") == "1":
        pytest.fail(f"ASBX_REQUIRE_DOCKER=1 but {reason}")
    pytest.skip(reason)


@pytest.fixture(scope="module")
def _daemon() -> Iterator[Spawned]:
    try:
        # Same default as the other Docker tests: runc unless `make ... RUNTIME=runsc`.
        cm = spawn_sandboxd(runtime=os.environ.get("ASBX_TEST_RUNTIME", "runc"))
        daemon = cm.__enter__()
    except SandboxdUnavailable as e:
        skip_or_fail(str(e))
        raise  # unreachable: skip_or_fail raises
    try:
        yield daemon
    finally:
        cm.__exit__(None, None, None)


@pytest.fixture
def sandboxd(_daemon: Spawned) -> Iterator[Spawned]:
    """A sandboxd shared by the module. After each test, while the daemon still runs,
    asserts the test left no container or volume behind: sandboxd destroys whatever it
    still owns when it stops, so checking after shutdown would hide a leak."""
    yield _daemon
    assert leftovers(_daemon.instance) == [], "sandboxes leaked by this test"


@pytest.fixture(scope="module")
def toy_image(_daemon: Spawned) -> str:
    if not image_present(TOY_IMAGE):
        skip_or_fail(f"{TOY_IMAGE} is not built (run `make toy-image`)")
    return TOY_IMAGE
