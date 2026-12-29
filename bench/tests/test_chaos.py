"""Unit tests for the chaos harness: its checks, recovery times, wasted work and report, on
hand-built event stores (no Docker)."""

from __future__ import annotations

import asyncio
import json
import random
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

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


NO_LEAKS: dict[str, list[str]] = {"while_running": [], "after_shutdown": []}


@pytest.fixture
def REF(tmp_path_factory: pytest.TempPathFactory) -> dict[str, ch.Outcome]:
    """The reference: a clean run of tasks a and b."""
    s = finished_store(tmp_path_factory.mktemp("ref"), {"a": "patch-a", "b": "patch-b"})
    return ch.outcomes(s, RUN)


def test_a_clean_run_passes_every_check(tmp_path: Path, REF: dict[str, ch.Outcome]) -> None:
    s = finished_store(tmp_path, {"a": "patch-a", "b": "patch-b"})
    checks = ch.check_run(s, RUN, REF, NO_LEAKS, expected_tasks=2)
    assert set(checks) == {
        "task_count",
        "terminal",
        "matches_reference",
        "same_steps",
        "no_double_completion",
        "one_prediction",
        "no_leaks",
    }
    assert all(not v for v in checks.values())
    assert REF["a"].steps == ("coder/1/1=completed", "predict/1/0=completed", "setup/1/0=completed")


def test_a_different_task_count_or_path_is_caught(
    tmp_path: Path, REF: dict[str, ch.Outcome]
) -> None:
    """Same patch, but a turn more (or fewer) than the reference: the task took another
    path, so completed steps weren't replayed as they should be."""
    s = finished_store(tmp_path, {"a": "patch-a", "b": "patch-b"})
    conn = s._conn()
    conn.execute("DELETE FROM steps WHERE task_id='b' AND stage='coder'")
    conn.commit()
    checks = ch.check_run(s, RUN, REF, NO_LEAKS, expected_tasks=3)
    assert checks["task_count"] == ["run: 2 tasks, expected 3"]
    assert checks["same_steps"] == ["b: extra [], missing ['coder/1/1=completed']"]
    assert ch.failed_tasks(checks) == {"b"}  # task_count is about the run, not a task


def test_each_check_catches_its_failure(tmp_path: Path, REF: dict[str, ch.Outcome]) -> None:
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


def test_a_step_that_never_finished_says_how_often_it_ran(
    tmp_path: Path, REF: dict[str, ch.Outcome]
) -> None:
    s = finished_store(tmp_path, {"a": "patch-a", "b": "patch-b"})
    conn = s._conn()
    conn.execute("UPDATE steps SET status='failed', executions=5 WHERE task_id='b' AND seq=1")
    conn.commit()
    assert ch.check_run(s, RUN, REF, NO_LEAKS)["same_steps"] == [
        "b: extra ['coder/1/1=failed'], missing ['coder/1/1=completed']; coder/1/1 ran 5x"
    ]


def test_an_outcome_that_differs_is_caught(tmp_path: Path, REF: dict[str, ch.Outcome]) -> None:
    s = finished_store(tmp_path, {"a": "patch-a", "b": "patch-b"}, outcome="error:sandbox")
    checks = ch.check_run(s, RUN, REF, NO_LEAKS)
    assert checks["matches_reference"] == [
        "a: outcome error:sandbox != submitted",
        "b: outcome error:sandbox != submitted",
    ]


def test_a_grade_that_differs_with_the_same_patch_is_caught(
    tmp_path: Path, REF: dict[str, ch.Outcome]
) -> None:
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
    # (started, completed); the release counts as progress
    assert done["a"] == [(9.0, 10.0), (19.0, 20.0), (29.0, 30.0), (40.0, 40.0)]
    assert ch.recovery_time(12.0, ["a"], done) == pytest.approx(8.0)
    # A step in flight at the kill that completes without noticing it doesn't count.
    assert ch.recovery_time(9.5, ["a"], done) == pytest.approx(10.5)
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


def test_docker_ps_lines_give_the_container_its_sandbox_role_and_task() -> None:
    out = "e03362244fc5\tasbx-1\tcoder\ttoy-01-pagination~2\nabc123\tasbx-2\t\t\n\n"
    assert ch.parse_ps(out) == [
        ch.Container("e03362244fc5", "asbx-1", "coder", "toy-01-pagination~2"),
        ch.Container("abc123", "asbx-2", "", ""),
    ]


def test_a_sandbox_kill_affects_its_task_only_if_the_task_uses_it_now() -> None:
    running = {"a": SimpleNamespace(sandbox_id="asbx-1"), "b": SimpleNamespace(sandbox_id=None)}
    coder = ch.Container("c1", "asbx-1", "coder", "a")
    assert ch.sandbox_affects(coder, running, set()) == ["a"]
    orphan = ch.Container("c2", "asbx-9", "coder", "a")  # a dead worker's, not the current one
    assert ch.sandbox_affects(orphan, running, set()) == []
    grader = ch.Container("c3", "asbx-3", "grader", "b")
    assert ch.sandbox_affects(grader, running, {"b"}) == ["b"]
    assert ch.sandbox_affects(grader, running, set()) == []  # not grading now: a leftover
    done = ch.Container("c4", "asbx-4", "coder", "z")  # its task isn't running
    assert ch.sandbox_affects(done, running, set()) == []


def test_settling_drops_finished_tasks_and_fails_injections_of_a_failed_run() -> None:
    done = {"a": [(11.0, 12.0)], "b": [(11.0, 13.0)]}
    hit = ch.Injection("sandbox", "c1", 10.0, 1.0, ["a"])
    late = ch.Injection("worker", "w1", 10.0, 1.0, ["b", "c"])  # c had already finished
    idle = ch.Injection("worker", "w2", 10.0, 1.0, [])
    ch.settle_injections([hit, late, idle], {"terminal": []}, done, {"c": 9.0, "b": 14.0})
    assert hit.recovered is True and hit.recovery_s == pytest.approx(2.0)
    assert late.affected == ["b"] and late.recovered is True
    assert idle.recovered is None and idle.recovery_s is None
    # A leak (a run-level check) leaves no injection of the run recovered.
    ch.settle_injections([hit], {"no_leaks": ["after_shutdown: x"]}, done, {})
    assert hit.recovered is False


class _FakeStore:
    def tasks(self, run_id: str) -> list[Any]:
        return [
            SimpleNamespace(task_id="a", status="running", sandbox_id="asbx-1", lease_owner="w1")
        ]

    def steps(self, run_id: str, task_id: str) -> list[Any]:
        return []


def test_a_kill_that_missed_is_not_an_injection(monkeypatch: pytest.MonkeyPatch) -> None:
    """`docker kill` of a container already gone: counted as missed, not as an injection."""
    results = iter([False, False, True])

    async def containers(instance: str) -> list[ch.Container]:
        return [ch.Container("c1", "asbx-1", "coder", "a")]

    async def kill(container: str) -> bool:
        return next(results)

    monkeypatch.setattr(ch, "_containers", containers)
    monkeypatch.setattr(ch, "_docker_kill", kill)
    cfg = ch.Config(runtime="runc", interval_s=(0.0, 0.0))
    daemon = SimpleNamespace(instance="py-x")
    landed: Counter[str] = Counter({"worker": 1, "sandboxd": 1})  # so sandbox is picked
    inj = ch.Injector(cfg, random.Random(1), daemon, _FakeStore(), [], 1, 0.0, landed)  # type: ignore[arg-type]  # noqa: S311
    inj.run_id = "r"
    asyncio.run(inj.loop())
    assert inj.missed == 2 and len(inj.injections) == 1
    assert inj.injections[0].affected == ["a"] and inj.injections[0].role == "coder"
    assert landed["sandbox"] == 1


def test_snapshot_files_left_are_split_into_recorded_and_unrecorded(tmp_path: Path) -> None:
    """A recorded snapshot left behind is a cleanup bug; one never recorded is the known
    crash window (taken just before a crash, before its reference was written)."""
    s = SQLiteStore(tmp_path / "store.db")
    s.create_run(RUN, {}, "sha", 1.0)
    s.add_tasks(RUN, ["a"])
    lease = s.claim(RUN, "w1", 1000, 1.0, "a")
    assert lease is not None
    s.step_started(lease, StepKey("setup", 1, 0), "h", 2.0)
    s.step_completed(lease, StepKey("setup", 1, 0), {}, 3.0, snapshot_id="aa" * 32)
    recorded = ch.recorded_snapshots(s, RUN)
    assert recorded == {"aa" * 32}
    files = [f"{'aa' * 32}.tar.zst", f"{'bb' * 32}.tar.zst", ".tmp-x"]
    assert ch.snapshot_leftovers(files, recorded) == (
        [f"{'aa' * 32}.tar.zst"],
        [f"{'bb' * 32}.tar.zst", ".tmp-x"],
    )


def test_store_busy_lines_are_counted(tmp_path: Path) -> None:
    (tmp_path / "worker-w1.log").write_text("ok\nsqlite3.OperationalError: database is locked\n")
    (tmp_path / "worker-w2.log").write_text("database is locked\n")
    assert ch.store_busy_lines(tmp_path) == 2


def test_lock_waits_are_summed_from_worker_logs(tmp_path: Path) -> None:
    (tmp_path / "worker-w1.log").write_text("x WARNING store lock wait 12.5 ms\nok\n")
    (tmp_path / "worker-w2.log").write_text("store lock wait 40.0 ms\n")
    assert ch.lock_waits(tmp_path) == {
        "lock_waits": 2,
        "lock_wait_total_ms": 52.5,
        "lock_wait_max_ms": 40.0,
    }
    ref = ch.RunReport("ref", False, 5.0, 4, 4, counters=ch.lock_waits(tmp_path))
    run = ch.RunReport("r", True, 5.0, 4, 4, counters=ch.lock_waits(tmp_path / "none"))
    got = ch.summarize(ref, [run], ch.Config(runtime="runc"))["lock_wait"]
    assert (got["count"], got["total_ms"], got["max_ms"]) == (2, 52.5, 40.0)


def test_pick_kind_picks_a_kind_not_landed_yet_first() -> None:
    rng = random.Random(3)  # noqa: S311
    landed = {"sandbox": 4, "worker": 2}
    assert {ch.pick_kind(rng, dict.fromkeys(ch.KINDS, True), landed) for _ in range(10)} == {
        "sandboxd"
    }
    no_target = {"sandbox": True, "worker": True, "sandboxd": False}
    assert ch.pick_kind(rng, no_target, landed) in ("sandbox", "worker")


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
    cfg = ch.Config(runtime="runc", injections=3, tasks=4)
    ref = ch.RunReport("ref", False, 5.0, 4, 4, checks={"terminal": []})
    runs = [
        _run(True, [_inj("sandbox", ["a"], 1.0, True), _inj("worker", [], None, False)]),
        _run(True, [_inj("sandboxd", ["a", "b"], 3.0, True), _inj("worker", ["b"], 6.0, True)]),
    ]
    s = ch.summarize(ref, runs, cfg)
    assert s["passed"] and s["injections"] == 3  # only the ones that affected a task
    assert s["injections_by_kind"] == {"sandbox": 1, "worker": 1, "sandboxd": 1}
    assert s["injections_affecting_no_task"] == 1 and s["recovery_rate"] == 1.0
    assert s["recovery_s"] is not None and s["recovery_s"]["mean"] == pytest.approx(10 / 3)
    assert s["recovery_s_by_kind"]["worker"]["n"] == 1
    assert s["wasted"] == {"step_reexecutions": 4, "extra_model_calls": 2}
    # A failed run, too few injections, or a kind that never landed: not passed.
    assert not ch.summarize(ref, [*runs, _run(False, [])], cfg)["passed"]
    assert not ch.summarize(ref, runs, ch.Config(runtime="runc", injections=4, tasks=4))["passed"]
    # A reference that didn't solve every task: nothing to trust a match against.
    weak = ch.RunReport("ref", False, 5.0, 4, 3, checks={"terminal": []})
    s0 = ch.summarize(weak, runs, cfg)
    assert not s0["passed"] and not s0["reference_passed"]
    one_kind = [_run(True, [_inj("worker", ["a"], 1.0, True)] * 3)]
    s1 = ch.summarize(ref, one_kind, cfg)
    assert not s1["passed"] and s1["kinds_missing"] == ["sandbox", "sandboxd"]


def test_report_is_json_and_output_never_overwrites(tmp_path: Path) -> None:
    cfg = ch.Config(runtime="runsc", injections=1, tasks=4)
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
