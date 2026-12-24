"""The exporter's sums equal the store's own after workers are killed mid-task."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

from harness import RUN, Harness, priced
from memworld import Injector
from test_attempts import call, write

from agentsandbox.metrics.exporter import Exporter
from agentsandbox.models.types import Usage


def total(text: str, name: str) -> float:
    return sum(float(x.rsplit(" ", 1)[1]) for x in text.splitlines() if x.startswith(name + "{"))


def test_totals_match_the_store_after_killed_workers(tmp_path: Path) -> None:
    usage = Usage(0, 100, 10)
    script = [replace(step, usage=usage) for step in (write("app.py", "fixed\n"), call("submit"))]
    injector = Injector({1}, only="after_record_call")
    h = Harness(tmp_path / "run-1", model_factory=priced(script), injector=injector)
    asyncio.run(h.run())
    assert h.crashes, "no worker was killed"

    spend = h.sync.spend(RUN, h.task.task_id)
    text = Exporter(tmp_path).render()
    assert total(text, "asbx_model_tokens_total") == spend.tokens_in + spend.tokens_out > 0
    assert abs(total(text, "asbx_cost_usd_total") - h.sync.run_spent(RUN)) < 1e-9
    assert 'stage="coder"' in text and 'stage="unattributed"' not in text
    assert f"asbx_recoveries_total {len(h.crashes)}" in text.splitlines()
