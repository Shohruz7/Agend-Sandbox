"""The dashboard asks only for metrics that one of the two services exports."""

from __future__ import annotations

import json
import re
from pathlib import Path

from agentsandbox.metrics.exporter import METRICS

OBSERVABILITY = Path(__file__).resolve().parents[3] / "observability"
SUFFIXES = {"counter": ("_total",), "gauge": ("",), "histogram": ("_bucket", "_sum", "_count")}


def test_every_queried_metric_is_exported() -> None:
    # Kept equal to what sandboxd writes by a Rust test.
    listed = (OBSERVABILITY / "sandboxd-metrics.txt").read_text().splitlines()
    exported = {
        name + suffix for name, kind in map(str.split, listed) for suffix in SUFFIXES[kind]
    } | set(METRICS)

    dashboard = json.loads((OBSERVABILITY / "dashboard.json").read_text())
    queried = {
        name
        for panel in dashboard["panels"]
        for target in panel["targets"]
        for name in re.findall(r"asbx_\w+", target["expr"])
    }
    assert queried, "the dashboard queries nothing"
    assert queried <= exported, sorted(queried - exported)
