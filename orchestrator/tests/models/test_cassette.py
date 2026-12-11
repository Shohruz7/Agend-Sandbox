from __future__ import annotations

import asyncio
import json
import logging
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import KEY, OFF_PEAK, Recorder, completion, ok

from agentsandbox.models import (
    AssistantMessage,
    Params,
    PriceTable,
    ToolResultMessage,
    UserMessage,
)
from agentsandbox.models.cassette import (
    Cassette,
    CassetteError,
    CassetteExhausted,
    CassetteMismatch,
    first_difference,
    normalise,
    recording_model,
    replay_model,
)
from agentsandbox.models.openai_compat import DEEPSEEK_FLASH

PYTEST_OUT = (
    "============================= test session starts ==============================\n"
    "platform linux -- Python 3.12.7, pytest-8.3.3, pluggy-1.5.0\n"
    "rootdir: /tmp/pytest-of-agent/pytest-3/test_issue0\n"
    "collected 3 items\n\n"
    "tests/test_calc.py ..F                                                   [100%]\n"
    "E       AssertionError: <Calc object at 0x7f3a9c2b1d90> != 3\n"
    "=========================== short test summary info ============================\n"
    "FAILED tests/test_calc.py::test_div - AssertionError\n"
    "========================= 1 failed, 2 passed in 0.07s ==========================\n"
)
PYTEST_OUT_RERUN = (
    PYTEST_OUT.replace("pytest-3", "pytest-11")
    .replace("0x7f3a9c2b1d90", "0x7f12aa001e40")
    .replace("0.07s", "1.33s")
)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def convo(tool_output: str, turns: int = 0) -> list[Any]:
    """A request for turn `turns`: it carries that many assistant replies."""
    replies = [AssistantMessage(text=f"reply {i}") for i in range(turns)]
    return [UserMessage("fix the bug"), *replies, ToolResultMessage("call_1", tool_output)]


def record(tmp_path: Path, replies: list[httpx.Response], requests: list[list[Any]]) -> Path:
    path = tmp_path / "cassettes" / "toy-01.json"
    rec = Recorder(replies)
    model, _ = recording_model(
        DEEPSEEK_FLASH,
        PriceTable.load(),
        path,
        transport=httpx.MockTransport(rec),
        now=lambda: OFF_PEAK,
    )
    for msgs in requests:
        run(model.complete(msgs, [], Params()))
    return path


def test_record_then_replay_gives_the_same_responses_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    replies = [ok(completion(content="one")), ok(completion(content="two", hit=5, miss=6, out=7))]
    path = record(tmp_path, replies, [convo("a"), convo("b")])
    recorded = json.loads(path.read_text())
    assert recorded["version"] == 1 and len(recorded["steps"]) == 2

    def no_network(*a: Any, **k: Any) -> None:
        raise AssertionError("replay tried to reach the network")

    # Block every way out without breaking the event loop's own self-pipe.
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.delenv("DEEPSEEK_API_KEY")  # replay needs no key
    model, cassette = replay_model(DEEPSEEK_FLASH, PriceTable.load(), path, now=lambda: OFF_PEAK)
    r1 = run(model.complete(convo("a"), [], Params()))
    r2 = run(model.complete(convo("b"), [], Params()))
    assert (r1.message.text, r2.message.text) == ("one", "two")
    assert r2.usage.input_cache_hit == 5 and r2.cost_usd > 0
    cassette.assert_complete()


def test_noise_in_tool_output_does_not_break_replay(tmp_path: Path) -> None:
    path = record(tmp_path, [ok(completion())], [convo(PYTEST_OUT)])
    model, cassette = replay_model(DEEPSEEK_FLASH, PriceTable.load(), path)
    run(model.complete(convo(PYTEST_OUT_RERUN), [], Params()))
    cassette.assert_complete()


def test_a_real_change_fails_naming_the_step_and_path(tmp_path: Path) -> None:
    path = record(tmp_path, [ok(completion()), ok(completion())], [convo("a"), convo("b")])
    model, _ = replay_model(DEEPSEEK_FLASH, PriceTable.load(), path)
    run(model.complete(convo("a"), [], Params()))
    with pytest.raises(CassetteMismatch) as ei:
        run(model.complete(convo("1 failed, 2 passed"), [], Params()))
    msg = str(ei.value)
    assert "request 2 differs" in msg
    assert "$.messages[1].content" in msg
    assert 'recorded: "b"' in msg and 'live:     "1 failed, 2 passed"' in msg


def test_warn_mode_logs_and_serves(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = record(tmp_path, [ok(completion(content="rec"))], [convo("a")])
    model, _ = replay_model(DEEPSEEK_FLASH, PriceTable.load(), path, drift="warn")
    with caplog.at_level(logging.WARNING):
        r = run(model.complete(convo("different"), [], Params()))
    assert r.message.text == "rec"
    assert "cassette drift" in caplog.text


def test_extra_and_unused_steps_fail(tmp_path: Path) -> None:
    path = record(tmp_path, [ok(completion()), ok(completion())], [convo("a"), convo("b")])
    model, cassette = replay_model(DEEPSEEK_FLASH, PriceTable.load(), path)
    run(model.complete(convo("a"), [], Params()))
    with pytest.raises(CassetteMismatch, match="1 recorded step"):
        cassette.assert_complete()
    run(model.complete(convo("b"), [], Params()))
    with pytest.raises(CassetteExhausted, match="request 3 but only 2 recorded"):
        run(model.complete(convo("c", turns=1), [], Params()))  # turn 1 was never recorded


def test_only_successful_responses_are_recorded(tmp_path: Path) -> None:
    replies = [httpx.Response(503, json={"error": {"message": "busy"}}), ok(completion())]
    path = record(tmp_path, replies, [convo("a")])
    assert len(json.loads(path.read_text())["steps"]) == 1


def test_recording_never_stores_headers_or_the_key(tmp_path: Path) -> None:
    path = record(tmp_path, [ok(completion())], [convo("a")])
    text = path.read_text()
    assert KEY not in text
    assert "authorization" not in text.lower()


def test_re_recording_needs_overwrite(tmp_path: Path) -> None:
    path = record(tmp_path, [ok(completion())], [convo("a")])
    with pytest.raises(FileExistsError):
        Cassette.new(path, "deepseek", "deepseek-flash")
    assert Cassette.new(path, "deepseek", "deepseek-flash", overwrite=True).steps == []


def test_version_and_model_are_checked(tmp_path: Path) -> None:
    path = record(tmp_path, [ok(completion())], [convo("a")])
    data = json.loads(path.read_text())
    data["version"] = 2
    bad = tmp_path / "v2.json"
    bad.write_text(json.dumps(data))
    with pytest.raises(CassetteError, match="not a version 1"):
        Cassette.load(bad)
    from dataclasses import replace

    with pytest.raises(CassetteMismatch, match="recorded with deepseek/deepseek-flash"):
        replay_model(replace(DEEPSEEK_FLASH, model="deepseek-v4-pro"), PriceTable.load(), path)


def test_no_half_written_cassette_files(tmp_path: Path) -> None:
    path = record(tmp_path, [ok(completion())], [convo("a")])
    assert [p.name for p in path.parent.iterdir()] == ["toy-01.json"]


@pytest.mark.parametrize(
    ("raw", "norm"),
    [
        ("1 failed, 2 passed in 0.07s", "1 failed, 2 passed in <dur>"),
        ("in 75.43s (0:01:15)", "in <dur> (<dur>)"),
        ("took 120 ms", "took <dur>"),
        ("Ran 4 tests in 0.002 seconds", "Ran 4 tests in <dur>"),
        ("rootdir: /tmp/pytest-of-a/pytest-3/t0\n", "rootdir: /tmp/<tmp>\n"),
        ("<Calc object at 0x7f3a9c2b1d90>", "<Calc object at 0x<addr>>"),
        ("container 3f2a9b8c7d6e5f40 ready", "container <hex> ready"),
        # Long decimal numbers are real values, never noise.
        ("assert 1234567890123 == 1234567890124", "assert 1234567890123 == 1234567890124"),
        # rg output keeps its line number and match after a temp path.
        ("/tmp/w/a.py:12:    x = 1", "/tmp/<tmp>:12:    x = 1"),  # noqa: S108
        ("at 2026-12-10T09:41:07.123Z done", "at <ts> done"),
        ("2026-12-10 09:41:07+00:00", "<ts>"),
        # Not noise: short numbers, short hex, ordinary words.
        ("x = 1s2", "x = 1s2"),
        ("sha abc123 and 3 items", "sha abc123 and 3 items"),
        ("def test_seconds(): pass", "def test_seconds(): pass"),
    ],
)
def test_normalisation_rules(raw: str, norm: str) -> None:
    assert normalise(raw) == norm


def test_normalise_walks_nested_json() -> None:
    assert normalise({"a": ["in 0.1s", {"b": 3}]}) == {"a": ["in <dur>", {"b": 3}]}


def test_first_difference() -> None:
    assert first_difference({"a": [1, 2]}, {"a": [1, 2]}) is None
    assert first_difference({"a": [1, 2]}, {"a": [1, 3]}) == ("$.a[1]", "2", "3")
    assert first_difference({"a": [1]}, {"a": [1, 2]}) == ("$.a.length", "1", "2")
    assert first_difference({"a": 1}, {"b": 1}) == ("$.a", "1", "<missing>")


def test_rules_on_a_real_tool_output_sample() -> None:
    # git log and a timestamped log line, as an agent's `run` tool would return them.
    sample = (
        "commit 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b\n"
        "Date:   2026-12-10T09:41:07+00:00\n"
        "2026-12-10 09:41:07.512 INFO worker started in 0.42s\n"
        "ERROR at line 1234567890123\n"
    )
    assert normalise(sample) == (
        "commit <hex>\nDate:   <ts>\n"
        "<ts> INFO worker started in <dur>\nERROR at line 1234567890123\n"
    )


def test_recording_a_gzip_reply_works_and_replays(tmp_path: Path) -> None:
    import gzip

    body = json.dumps(completion(content="zipped")).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-encoding": "gzip", "content-type": "application/json"},
            stream=httpx.ByteStream(gzip.compress(body)),
        )

    path = tmp_path / "gz.json"
    model, _ = recording_model(
        DEEPSEEK_FLASH, PriceTable.load(), path, transport=httpx.MockTransport(handler)
    )
    assert run(model.complete(convo("a"), [], Params())).message.text == "zipped"
    replayed, _ = replay_model(DEEPSEEK_FLASH, PriceTable.load(), path)
    assert run(replayed.complete(convo("a"), [], Params())).message.text == "zipped"


def test_replay_prices_each_call_at_its_recorded_time(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    peak = datetime(2026, 12, 7, 2, 0, tzinfo=UTC)  # Monday 02:00 UTC
    path = tmp_path / "t.json"
    model, _ = recording_model(
        DEEPSEEK_FLASH,
        PriceTable.load(),
        path,
        transport=httpx.MockTransport(Recorder([ok(completion())])),
        now=lambda: peak,
    )
    live = run(model.complete(convo("a"), [], Params()))
    replayed, _ = replay_model(DEEPSEEK_FLASH, PriceTable.load(), path)  # no `now` given
    r = run(replayed.complete(convo("a"), [], Params()))
    assert (r.cost_usd, r.price_window) == (live.cost_usd, "peak")


def test_a_rule_added_later_does_not_break_old_cassettes(tmp_path: Path) -> None:
    from agentsandbox.models.cassette import digest

    path = record(tmp_path, [ok(completion())], [convo("a")])
    data = json.loads(path.read_text())
    # As if recorded before the duration rule existed: the raw text was stored.
    step = data["steps"][0]
    step["request"]["messages"][1]["content"] = "1 passed in 0.07s"
    step["request_sha256"] = digest(step["request"])
    path.write_text(json.dumps(data))
    model, _ = replay_model(DEEPSEEK_FLASH, PriceTable.load(), path)
    run(model.complete(convo("1 passed in 2.50s"), [], Params()))


def test_an_edited_cassette_is_refused(tmp_path: Path) -> None:
    path = record(tmp_path, [ok(completion())], [convo("a")])
    data = json.loads(path.read_text())
    data["steps"][0]["request"]["messages"][1]["content"] = "tampered"
    path.write_text(json.dumps(data))
    with pytest.raises(CassetteError, match="step 1 was edited"):
        Cassette.load(path)


def test_unreadable_cassettes_are_cassette_errors(tmp_path: Path) -> None:
    with pytest.raises(CassetteError, match="can't read"):
        Cassette.load(tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(CassetteError, match="can't read"):
        Cassette.load(bad)


def test_long_string_differences_show_the_changed_part() -> None:
    from agentsandbox.models.cassette import first_difference

    a = "x" * 3000 + "PASSED" + "y" * 500
    b = "x" * 3000 + "FAILED" + "y" * 500
    path, rec, live = first_difference({"c": a}, {"c": b}) or ("", "", "")
    assert path == "$.c (character 3000)"
    assert "PASSED" in rec and "FAILED" in live
    assert len(rec) < 200


def test_a_failed_save_keeps_the_old_file_and_leaves_no_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agentsandbox.models.cassette as cassette_mod

    path = record(tmp_path, [ok(completion())], [convo("a")])
    before = path.read_text()
    c = Cassette.load(path)

    def boom(*a: Any, **k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(cassette_mod.json, "dump", boom)
    with pytest.raises(OSError, match="disk full"):
        c.save()
    assert path.read_text() == before
    assert [p.name for p in path.parent.iterdir()] == ["toy-01.json"]


def test_replay_follows_the_turn_so_a_resumed_task_is_served_its_turn(tmp_path: Path) -> None:
    replies = [ok(completion(content=t)) for t in ("t0", "t1", "t2")]
    path = record(tmp_path, replies, [convo("a", 0), convo("b", 1), convo("c", 2)])
    model, cassette = replay_model(DEEPSEEK_FLASH, PriceTable.load(), path)
    assert run(model.complete(convo("a", 0), [], Params())).message.text == "t0"
    assert run(model.complete(convo("b", 1), [], Params())).message.text == "t1"
    # A crash after turn 1's reply: the resumed task asks for turn 1 again.
    assert run(model.complete(convo("b", 1), [], Params())).message.text == "t1"
    assert run(model.complete(convo("c", 2), [], Params())).message.text == "t2"
    cassette.assert_complete()
    # A fresh process resuming at turn 2 starts there; earlier turns stay unserved.
    fresh, tape = replay_model(DEEPSEEK_FLASH, PriceTable.load(), path)
    assert run(fresh.complete(convo("c", 2), [], Params())).message.text == "t2"
    with pytest.raises(CassetteMismatch, match="2 recorded step"):
        tape.assert_complete()
    # Told the task asked for 3 turns over its sessions, the earlier ones count as served.
    tape.assert_complete(turns_requested=3)
    # A task that ended a turn short of the recording is still caught.
    short, tape2 = replay_model(DEEPSEEK_FLASH, PriceTable.load(), path)
    run(short.complete(convo("b", 1), [], Params()))
    with pytest.raises(CassetteMismatch, match="1 recorded step"):
        tape2.assert_complete(turns_requested=2)


def test_a_recorded_retry_within_a_turn_is_served_in_order(tmp_path: Path) -> None:
    # Two 200s for the same turn, as when an `aborted` reply was retried.
    replies = [ok(completion(content="first try")), ok(completion(content="second try"))]
    path = record(tmp_path, replies, [convo("a", 0), convo("a", 0)])
    model, cassette = replay_model(DEEPSEEK_FLASH, PriceTable.load(), path)
    assert run(model.complete(convo("a", 0), [], Params())).message.text == "first try"
    assert run(model.complete(convo("a", 0), [], Params())).message.text == "second try"
    cassette.assert_complete()
