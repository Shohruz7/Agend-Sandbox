"""Unit tests for the chaos harness: its checks, recovery times, wasted work and report, on
hand-built event stores (no Docker)."""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import chaos as ch  # noqa: E402

from agentsandbox.workflow.sqlite import SQLiteStore  # noqa: E402
from agentsandbox.workflow.store import StepKey  # noqa: E402

RUN = "run-c"
STEPS = [StepKey("setup", 1, 0), StepKey("coder", 1, 1), StepKey("predict", 1, 0)]


def finished_store(
    tmp_path: Path, patches: dict[str, str], *, outcome: str = "submitted", solved: bool = True
) -> SQLiteStore:
    """A run whose tasks each completed STEPS at t = 10, 20, 30 and wrote a prediction."""
    s = SQLiteStore(tmp_path / "store.db")
    s.create_run(RUN, {}, "sha", 1.0)
    s.add_tasks(RUN, list(patches))
    for task, patch in patches.items():
        lease = s.claim(RUN, "w1", 1000, 1.0, task)
        assert lease is not None
        for i, key in enumerate(STEPS):
            s.step_started(lease, key, "h", 10.0 * (i + 1) - 1)
            s.step_completed(lease, key, {}, 10.0 * (i + 1))
        s.write_prediction(lease, patch, "coder_only")
        grade = {"solved": solved, "error": None if solved else "1 test failed"}
        s.release(lease, "done", outcome, 40.0, result={"grade": grade})
    return s


REF = {
    "a": ch.Outcome("submitted", "patch-a", True),
    "b": ch.Outcome("submitted", "patch-b", True),
}
NO_LEAKS: dict[str, list[str]] = {"while_running": [], "after_shutdown": []}


def test_a_clean_run_passes_every_check(tmp_path: Path) -> None:
    s = finished_store(tmp_path, {"a": "patch-a", "b": "patch-b"})
    checks = ch.check_run(s, RUN, REF, NO_LEAKS)
    assert set(checks) == {
        "terminal",
        "matches_reference",
        "no_double_completion",
        "one_prediction",
        "no_leaks",
    }
    assert all(not v for v in checks.values())


def test_each_check_catches_its_failure(tmp_path: Path) -> None:
    s = finished_store(tmp_path, {"a": "patch-a", "b": "other"}, outcome="submitted")
    s.add_tasks(RUN, ["c"])  # never ran: not terminal, no prediction
    lease = s.claim(RUN, "w2", 1000, 50.0, "a")
    assert lease is None  # a is done; a duplicate completion is written by hand below
    conn = s._conn()
    conn.execute(
        "INSERT INTO events (run_id, task_id, type, payload_json, ts) VALUES (?,?,?,?,?)",
        (RUN, "a", "step_completed", json.dumps({"step": "coder/1/1"}), 60.0),
    )
    conn.commit()
    ref = REF | {"c": ch.Outcome("submitted", "patch-c", True)}
    leaks = {"while_running": ["sb-1"], "after_shutdown": []}
    checks = ch.check_run(s, RUN, ref, leaks)
    assert checks["terminal"] == ["c: pending"]
    assert checks["matches_reference"] == [
        "b: patch differs from the reference",
        "c: outcome None != submitted",
    ]
    assert checks["no_double_completion"] == ["a coder/1/1: completed 2 times"]
    assert checks["one_prediction"] == ["c: 0 predictions"]
    assert checks["no_leaks"] == ["while_running: sb-1"]
    assert ch.failed_tasks(checks) == {"a", "b", "c"}


def test_an_outcome_that_differs_is_caught(tmp_path: Path) -> None:
    s = finished_store(tmp_path, {"a": "patch-a", "b": "patch-b"}, outcome="error:sandbox")
    checks = ch.check_run(s, RUN, REF, NO_LEAKS)
    assert checks["matches_reference"] == [
        "a: outcome error:sandbox != submitted",
        "b: outcome error:sandbox != submitted",
    ]


def test_a_grade_that_differs_with_the_same_patch_is_caught(tmp_path: Path) -> None:
    """The same patch graded unsolved under chaos is a different final output."""
    s = finished_store(tmp_path, {"a": "patch-a", "b": "patch-b"}, solved=False)
    checks = ch.check_run(s, RUN, REF, NO_LEAKS)
    assert checks["matches_reference"] == [
        "a: solved False != True (grade error: 1 test failed)",
        "b: solved False != True (grade error: 1 test failed)",
    ]


def test_recovery_time_is_the_slowest_affected_task(tmp_path: Path) -> None:
    s = finished_store(tmp_path, {"a": "patch-a", "b": "patch-b"})
    done = ch.completions(s, RUN)
    assert done["a"] == [10.0, 20.0, 30.0, 40.0]  # the release counts as progress
    assert ch.recovery_time(12.0, ["a"], done) == pytest.approx(8.0)
    assert ch.recovery_time(25.0, ["a", "b"], done) == pytest.approx(5.0)
    assert ch.recovery_time(31.0, ["a"], done) == pytest.approx(9.0)  # only its release left
    assert ch.recovery_time(41.0, ["a"], done) is None  # no progress after it
    assert ch.recovery_time(12.0, [], done) is None  # affected nothing


def test_wasted_work_counts_reexecutions_cached_turns_and_extra_calls(tmp_path: Path) -> None:
    s = SQLiteStore(tmp_path / "store.db")
    s.create_run(RUN, {}, "sha", 1.0)
    s.add_tasks(RUN, ["a"])
    lease = s.claim(RUN, "w1", 1000, 1.0, "a")
    assert lease is not None
    key = StepKey("coder", 1, 1)
    s.step_started(lease, key, "h", 2.0)
    s.step_started(lease, key, "h", 3.0)  # re-executed after a crash
    s.step_completed(lease, key, {}, 4.0, tokens_in=7, tokens_out=3, cached=True)
    w = ch.wasted_work(s, RUN, {"a": 5}, {"a": 3}, step_restarts=1)
    assert w == {
        "step_reexecutions": 1,
        "step_restart_events": 1,
        "cached_turns": 1,
        "cached_turn_tokens": 10,
        "extra_model_calls": 2,
    }
    assert ch.wasted_work(s, RUN, {"a": 5}, None)["extra_model_calls"] is None


def test_model_calls_are_read_from_traces_and_survive_a_cut_off_line(tmp_path: Path) -> None:
    lines = [
        {"event": "step_restart"},
        {"event": "model_call", "cached": False},
        {"event": "model_call", "cached": True},
        {"event": "tool_call"},
        {"event": "model_call", "cached": False},
    ]
    (tmp_path / "a.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + '\n{"event": "mo')
    (tmp_path / "a.grade.jsonl").write_text(json.dumps({"event": "model_call"}) + "\n")
    assert ch.model_calls(tmp_path) == {"a": 2}
    assert ch.trace_counts(tmp_path)["a"]["step_restart"] == 1


def test_docker_ps_lines_give_the_container_and_its_task() -> None:
    out = "e03362244fc5 toy-01-pagination~2\nabc123 \n\n"
    assert ch.parse_ps(out) == [("e03362244fc5", "toy-01-pagination~2"), ("abc123", "")]


def test_store_busy_lines_are_counted(tmp_path: Path) -> None:
    (tmp_path / "worker-w1.log").write_text("ok\nsqlite3.OperationalError: database is locked\n")
    (tmp_path / "worker-w2.log").write_text("database is locked\n")
    assert ch.store_busy_lines(tmp_path) == 2


def test_pick_kind_is_seeded_and_skips_kinds_without_a_target() -> None:
    rng = random.Random(7)  # noqa: S311
    a = [ch.pick_kind(rng, dict.fromkeys(ch.KINDS, True)) for _ in range(30)]
    rng = random.Random(7)  # noqa: S311
    assert a == [ch.pick_kind(rng, dict.fromkeys(ch.KINDS, True)) for _ in range(30)]
    assert set(a) == set(ch.KINDS)
    only = {"sandbox": False, "worker": False, "sandboxd": True}
    assert {ch.pick_kind(rng, only) for _ in range(10)} == {"sandboxd"}
    assert ch.pick_kind(rng, dict.fromkeys(ch.KINDS, False)) is None


def _run(passed: bool, injections: list[ch.Injection]) -> ch.RunReport:
    r = ch.RunReport("r", True, 10.0, 4, 4, injections=injections)
    r.checks = {"terminal": [] if passed else ["a: running"], "no_leaks": []}
    r.wasted = {"step_reexecutions": 2, "extra_model_calls": 1}
    return r


def _inj(kind: str, affected: list[str], recovery: float | None, ok: bool) -> ch.Injection:
    i = ch.Injection(kind, "t", 0.0, 0.0, affected)
    i.recovery_s, i.recovered = recovery, ok
    return i


def test_summary_counts_kinds_recovery_and_passes_only_when_everything_did() -> None:
    cfg = ch.Config(runtime="runc", injections=4)
    ref = ch.RunReport("ref", False, 5.0, 4, 4, checks={"terminal": []})
    runs = [
        _run(True, [_inj("sandbox", ["a"], 1.0, True), _inj("worker", [], None, False)]),
        _run(True, [_inj("sandboxd", ["a", "b"], 3.0, True), _inj("worker", ["b"], 6.0, True)]),
    ]
    s = ch.summarize(ref, runs, cfg)
    assert s["passed"] and s["injections"] == 4
    assert s["injections_by_kind"] == {"sandbox": 1, "worker": 2, "sandboxd": 1}
    assert s["injections_affecting_no_task"] == 1 and s["recovery_rate"] == 1.0
    assert s["recovery_s"] is not None and s["recovery_s"]["mean"] == pytest.approx(10 / 3)
    assert s["recovery_s_by_kind"]["worker"]["n"] == 1
    assert s["wasted"] == {"step_reexecutions": 4, "extra_model_calls": 2}
    # A failed run, too few injections, or a kind that never landed: not passed.
    assert not ch.summarize(ref, [*runs, _run(False, [])], cfg)["passed"]
    assert not ch.summarize(ref, runs, ch.Config(runtime="runc", injections=5))["passed"]
    one_kind = [_run(True, [_inj("worker", ["a"], 1.0, True)] * 4)]
    s1 = ch.summarize(ref, one_kind, cfg)
    assert not s1["passed"] and s1["kinds_missing"] == ["sandbox", "sandboxd"]


def test_report_is_json_and_output_never_overwrites(tmp_path: Path) -> None:
    cfg = ch.Config(runtime="runsc", injections=1)
    ref = ch.RunReport("ref", False, 5.0, 4, 4, checks={"terminal": []})
    runs = [_run(True, [_inj("sandbox", ["a"], 1.0, True)])]
    report = ch.build_report(cfg, {"git_commit": "abc"}, ref, runs)
    text = json.dumps(report)
    assert json.loads(text)["config"]["heartbeat_s"] == pytest.approx(5 / 3)
    assert report["runs"][0]["passed"] and report["summary"]["injections"] == 1
    first = ch.output_path(tmp_path, "runsc", "abcdef123")
    first.write_text("{}")
    second = ch.output_path(tmp_path, "runsc", "abcdef123")
    assert first.name.startswith("chaos-runsc-") and first.name.endswith("-abcdef1.json")
    assert second != first and second.name.endswith("-abcdef1-2.json")
