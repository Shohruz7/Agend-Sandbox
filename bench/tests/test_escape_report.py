"""Unit tests for the escape report: cargo output parsing and the report shape (no Docker)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import escape_report as er  # noqa: E402

CARGO_OUTPUT = """
running 12 tests
test dns ... ok
test outbound_tcp ... ok
test fork_bomb ... FAILED
test setuid ... ok

failures:

---- fork_bomb stdout ----

thread 'fork_bomb' panicked at sandboxd/tests/escape/main.rs:162:5:
limit held (70 forks > 64)

failures:
    fork_bomb

test result: FAILED. 11 passed; 1 failed; 0 ignored
"""


def test_parses_per_test_results() -> None:
    assert er.parse_results(CARGO_OUTPUT) == {
        "dns": "ok",
        "outbound_tcp": "ok",
        "fork_bomb": "FAILED",
        "setuid": "ok",
    }


def test_parses_failure_messages() -> None:
    f = er.parse_failures(CARGO_OUTPUT)
    assert list(f) == ["fork_bomb"]
    assert "limit held (70 forks > 64)" in f["fork_bomb"]


def test_contained_needs_a_pass_and_evidence() -> None:
    results = {a: "ok" for a in er.ATTACKS} | {"fork_bomb": "FAILED"}
    evidence, problems = er.parse_evidence(
        [json.dumps({"id": a, "runtime": "runsc", "evidence": {"x": 1}}) for a in er.ATTACKS]
        + [""],
        "runsc",
    )
    assert problems == []
    del evidence["setuid"]  # passed, but recorded nothing: not counted
    r = er.build_report("runsc", results, evidence, {"fork_bomb": "boom"})

    assert r["total"] == 12 and r["contained"] == 10
    assert r["summary"] == "10/12 contained (runtime=runsc)"
    assert r["isolated"] is True
    rows = {row["id"]: row for row in r["attacks"]}
    assert [row["id"] for row in r["attacks"]] == er.ATTACKS
    assert rows["dns"] == {"id": "dns", "contained": True, "test": "ok", "evidence": {"x": 1}}
    assert rows["fork_bomb"]["contained"] is False and rows["fork_bomb"]["failure"] == "boom"
    assert rows["setuid"]["failure"] == "passed without recording evidence"


def test_missing_attack_is_not_contained() -> None:
    r = er.build_report("runc", {}, {}, {})
    assert r["contained"] == 0 and r["isolated"] is False
    assert all(row["test"] == "not run" for row in r["attacks"])


def test_attack_ids_match_the_suite() -> None:
    suite = (er.REPO / "sandboxd" / "tests" / "escape" / "main.rs").read_text()
    tests = [
        line.split("fn ", 1)[1].split("(", 1)[0]
        for prev, line in zip(suite.splitlines(), suite.splitlines()[1:], strict=False)
        if prev.strip() == "#[tokio::test]"
    ]
    assert tests == er.ATTACKS


def test_bad_or_foreign_evidence_counts_as_none() -> None:
    lines = [
        '{"id": "dns", "runtime": "runsc", "evid',  # torn line
        json.dumps({"id": "setuid", "runtime": "runc", "evidence": {}}),  # other runtime
        json.dumps({"id": "proc_sys", "runtime": "runsc", "evidence": {"ok": True}}),
    ]
    ev, problems = er.parse_evidence(lines, "runsc")
    assert ev == {"proc_sys": {"ok": True}}
    assert len(problems) == 2
    assert "unreadable" in problems[0] and "recorded under runc" in problems[1]


def test_output_path_never_overwrites(tmp_path: Path) -> None:
    first = er.output_path(tmp_path, "runsc", "abcdef123")
    first.write_text("{}")
    second = er.output_path(tmp_path, "runsc", "abcdef123")
    assert first.name.startswith("escape-runsc-") and first.name.endswith("-abcdef1.json")
    assert second != first and second.name.endswith("-abcdef1-2.json")
