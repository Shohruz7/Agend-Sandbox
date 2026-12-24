from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from agentsandbox.trace import TraceWriter
from agentsandbox.trace.otlp import main, read_lines, to_otlp


def write_trace(path: Path) -> None:
    op = {"sandbox_id": "s1", "latency_s": 0.01, "error": None, "ok": True}
    call = {"role": "coder", "attempt": 1, "turn": 1}
    with TraceWriter(path, "run-1", "t1") as t:
        t.emit("sandbox_op", op="create", **op)
        time.sleep(0.1)  # setup ends well before the tool call starts
        t.emit(
            "model_call",
            **call,
            model_requested="m",
            model_returned="m",
            prompt_version="1",
            input_cache_hit=0,
            input_cache_miss=5,
            output_tokens=2,
            reasoning_tokens=0,
            cost_usd=0.0,
            price_window=None,
            latency_s=0.0,
            stop_reason="tool_calls",
            attempts=[],
            tool_calls=[],
            error=None,
        )
        t.emit("sandbox_op", op="exec", **op)
        t.emit(
            "tool_call",
            **call,
            call_id="c",
            tool="run",
            arguments={"cmd": "ls"},
            result_chars=1,
            truncated=False,
            is_error=True,
            error_text="boom",
            latency_s=0.05,
        )
        t.emit("submission", policy_case="approved", attempt=1)


def spans_by_name(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    spans = body["resourceSpans"][0]["scopeSpans"][0]["spans"]
    return {s["name"]: s for s in spans}


def test_the_span_tree(tmp_path: Path) -> None:
    write_trace(tmp_path / "t.jsonl")
    spans = spans_by_name(to_otlp(read_lines(tmp_path / "t.jsonl")))
    name_of = {s["spanId"]: n for n, s in spans.items()}
    parents = {n: name_of.get(s.get("parentSpanId", "")) for n, s in spans.items()}
    assert parents == {
        "task t1": None,
        "coder attempt 1": "task t1",
        "model m": "coder attempt 1",
        "tool run": "coder attempt 1",
        "sandbox exec": "tool run",
        "sandbox create": "task t1",  # before the stage started
    }
    assert spans["tool run"]["status"] == {"code": 2}
    assert [e["name"] for e in spans["task t1"]["events"]] == ["submission"]
    tool = {a["key"]: a["value"] for a in spans["tool run"]["attributes"]}
    assert tool["arguments"] == {"stringValue": '{"cmd": "ls"}'}
    assert int(spans["task t1"]["startTimeUnixNano"]) <= int(spans["tool run"]["startTimeUnixNano"])


class Collector(BaseHTTPRequestHandler):
    status = 200
    got: list[tuple[str, dict[str, Any]]] = []

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.got.append((self.path, json.loads(body)))
        self.send_response(self.status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def collector() -> Iterator[str]:
    Collector.got, Collector.status = [], 200
    with HTTPServer(("127.0.0.1", 0), Collector) as srv:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{srv.server_port}"
        srv.shutdown()


def test_it_posts_to_the_collector(tmp_path: Path, collector: str) -> None:
    write_trace(tmp_path / "t.jsonl")
    with (tmp_path / "t.jsonl").open("a") as f:
        f.write('{"v": 3, "cut off')  # a crash mid-write
    assert main([str(tmp_path / "t.jsonl"), "--endpoint", collector + "/"]) == 0
    [(path, body)] = Collector.got
    assert path == "/v1/traces"
    assert len(spans_by_name(body)) == 6


def test_failures_exit_1(
    tmp_path: Path, collector: str, capsys: pytest.CaptureFixture[str]
) -> None:
    write_trace(tmp_path / "t.jsonl")
    Collector.status = 500
    assert main([str(tmp_path / "t.jsonl"), "--endpoint", collector]) == 1
    assert main([str(tmp_path / "t.jsonl"), "--endpoint", "http://127.0.0.1:1"]) == 1
    (tmp_path / "old.jsonl").write_text('{"v": 2}\n')
    assert main([str(tmp_path / "old.jsonl"), "--endpoint", collector]) == 1
    assert "trace version 2" in capsys.readouterr().err
    assert main([str(tmp_path / "missing.jsonl"), "--endpoint", collector]) == 1
    assert len(Collector.got) == 1  # only the one the collector refused


def test_a_run_directory_is_one_tree_per_task(tmp_path: Path, collector: str) -> None:
    write_trace(tmp_path / "t1.jsonl")
    write_trace(tmp_path / "t1.grade.jsonl")
    # Sorted before the good files: neither may stop them.
    (tmp_path / "a-predictions.jsonl").write_text('{"instance_id": "x"}\n')
    files = [str(p) for p in sorted(tmp_path.glob("*.jsonl"))]
    assert main([*files, "--endpoint", collector]) == 0
    (tmp_path / "a-old.jsonl").write_text('{"v": 2}\n')
    assert main([str(tmp_path / "a-old.jsonl"), *files, "--endpoint", collector]) == 1
    assert len(Collector.got) == 2
    spans = Collector.got[0][1]["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert len({s["spanId"] for s in spans}) == len(spans)
    assert [s["name"] for s in spans if "parentSpanId" not in s] == ["task t1"]
