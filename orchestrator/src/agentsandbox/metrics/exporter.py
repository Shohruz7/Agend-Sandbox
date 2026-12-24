"""Serve the sums of every run store under a directory as Prometheus text (ADR 0013).

The stores are read on each scrape and never written: counts survive killed workers
and count a re-run step once.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections import Counter
from collections.abc import Iterable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from agentsandbox.workflow.sqlite import StoreTotals, read_totals
from agentsandbox.workflow.store import StoreError

log = logging.getLogger(__name__)

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
STATES = ("pending", "running", "done")
# name -> (type, help); the dashboard test reads the names.
METRICS = {
    "asbx_tasks": ("gauge", "Tasks in the run stores, by state"),
    "asbx_model_tokens_total": ("counter", "Model tokens paid for"),
    "asbx_cost_usd_total": ("counter", "Model spend in USD"),
    "asbx_step_retries_total": ("counter", "Step executions after the first"),
    "asbx_recoveries_total": ("counter", "Tasks taken over from a worker that stopped"),
    "asbx_exporter_unreadable_stores": ("gauge", "Stores the last scrape could not read"),
}


class Exporter:
    def __init__(self, runs: Path) -> None:
        self.runs = runs
        # The last good sums per store: a store that is briefly locked must not drop
        # out, or Prometheus would read the dip as a counter reset.
        self._last: dict[Path, StoreTotals] = {}

    def render(self) -> str:
        unreadable = 0
        current: dict[Path, StoreTotals] = {}
        for path in sorted(self.runs.glob("*/store.db")):
            try:
                current[path] = read_totals(path)
            except (sqlite3.Error, StoreError, OSError, ValueError, KeyError) as e:
                log.warning("skipping %s: %s", path, e)
                unreadable += 1
                if path in self._last:
                    current[path] = self._last[path]
        self._last = current
        return _text(current.values(), unreadable)


def _text(stores: Iterable[StoreTotals], unreadable: int) -> str:
    tasks: Counter[str] = Counter({s: 0 for s in STATES})
    tokens: Counter[tuple[str, str, str]] = Counter()
    cost: dict[tuple[str, str], float] = {}
    retries: Counter[str] = Counter()
    recoveries = 0
    for t in stores:
        # update, not +=, which would drop the states at zero.
        tasks.update(t.tasks)
        tokens.update(t.tokens)
        retries.update(t.step_retries)
        recoveries += t.recoveries
        for key, usd in t.cost_usd.items():
            cost[key] = cost.get(key, 0.0) + usd

    samples: dict[str, list[tuple[Mapping[str, str], float]]] = {
        "asbx_tasks": [({"state": s}, n) for s, n in sorted(tasks.items())],
        "asbx_model_tokens_total": [
            ({"model": m, "stage": s, "direction": d}, n) for (m, s, d), n in sorted(tokens.items())
        ],
        "asbx_cost_usd_total": [
            ({"model": m, "stage": s}, usd) for (m, s), usd in sorted(cost.items())
        ],
        "asbx_step_retries_total": [({"stage": s}, n) for s, n in sorted(retries.items())],
        "asbx_recoveries_total": [({}, recoveries)],
        "asbx_exporter_unreadable_stores": [({}, unreadable)],
    }
    lines = []
    for name, (kind, help_text) in METRICS.items():
        lines += [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"]
        for labels, value in samples[name]:
            # JSON string escaping is a superset of what a label value needs for the
            # quote, backslash and newline.
            inner = ",".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in labels.items())
            lines.append(f"{name}{{{inner}}} {value}" if inner else f"{name} {value}")
    return "\n".join(lines) + "\n"


def server(exporter: Exporter, port: int) -> ThreadingHTTPServer:
    """Loopback only: the sums need no token, so nothing else may reach them."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != "/metrics":
                self.send_error(404)
                return
            body = exporter.render().encode()
            self.send_response(200)
            self.send_header("Content-Type", CONTENT_TYPE)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass  # one line per scrape says nothing

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
