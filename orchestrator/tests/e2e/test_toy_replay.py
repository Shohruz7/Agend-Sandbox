"""Replay the recorded real-model run (M4c) from its cassettes: no key, no network, and the
same per-task outcomes and solved set as the committed results file."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from pathlib import Path
from typing import Any

import pytest

from agentsandbox.client import AsyncSandboxdClient
from agentsandbox.devtools.sandboxd import Spawned
from agentsandbox.toy.runner import CASSETTE_ROOT, RunSummary, run_tasks

pytestmark = [pytest.mark.e2e, pytest.mark.docker]
MODEL = "deepseek-flash"
RESULTS = Path(__file__).resolve().parents[3] / "bench" / "results"


def recorded() -> dict[str, Any]:
    files = sorted(RESULTS.glob(f"toy-coder-{MODEL}-*.json"))
    assert files, "no committed results file for the recording run"
    doc: dict[str, Any] = json.loads(files[-1].read_text())
    return doc


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any DNS lookup or TCP connection fails the test; sandboxd's unix socket still works."""

    def refuse(*a: Any, **k: Any) -> Any:
        raise AssertionError(f"network access during replay: {a[:2]}")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def test_replay_reproduces_the_recorded_run(
    sandboxd: Spawned,
    toy_image: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_network: None,
) -> None:
    if os.environ.get("ASBX_WORKSPACE") == "tmpfs":
        # The run was recorded on an XFS volume workspace (runsc, ADR 0005). tmpfs returns
        # directory entries in another order, so a `find` the model ran prints differently
        # and the next request no longer matches. CI uses XFS volumes on both runtimes.
        pytest.skip("replay needs the XFS volume workspace it was recorded on (not tmpfs)")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    want = recorded()
    ids = [r["coder"]["task_id"] for r in want["records"]]
    assert sorted(p.stem for p in (CASSETTE_ROOT / MODEL).glob("*.json")) == sorted(ids)

    async def go() -> RunSummary:
        async with AsyncSandboxdClient(sandboxd.socket) as c:
            return await run_tasks(
                c, ids, image=toy_image, trace_dir=tmp_path, model=MODEL, cassette="replay"
            )

    got = asyncio.run(go())
    assert got.solved == want["solved"]
    for rec, exp in zip(got.records, want["records"], strict=True):
        assert rec.cassette_error is None, rec.cassette_error
        c, e = rec.coder, exp["coder"]
        assert (c.task_id, c.outcome, c.turns) == (e["task_id"], e["outcome"], e["turns"])
        assert (c.input_tokens, c.output_tokens) == (e["input_tokens"], e["output_tokens"])
        assert c.cost_usd == pytest.approx(e["cost_usd"])
