"""E4: chaos (SPEC §12.4, M5). Fake model, toy suite, many tasks at once; a driver kills a
random target at random times and every run is checked against a crash-free reference.

Targets: a sandbox (`docker kill`), a worker process (`SIGKILL`; the scheduler starts a
replacement) or sandboxd (`SIGKILL`, then started again under the same instance). A session
is one reference run, then chaos runs until the injection target has landed.

Checks per run: every task is done; each task's outcome, patch, grade and steps (each step
key and its status) equal the reference run's; no step was completed twice; one prediction
per task; no sandbox or volume is left (none while sandboxd keeps running past the
sandboxes' lease, none after it shuts down); the injector and the run ended cleanly; no
snapshot the store recorded is left. The crash-free reference run must also solve every task
and leave no sandbox and no snapshot file behind by itself, without the reaper. A snapshot
file the store never recorded (taken just before a crash, before its reference was written:
a known limit) is counted, not failed.

Kill rate: one injection every 3-8 s (uniform) across the run. ADR 0007 gives a step at
most 5 executions whatever restarted it; at one kill every 1-4 s a turn could be hit 5 times
before it finished (decided 2026-12-11: slow the rate, keep the ADR).

Affected: a sandbox kill affects its task if the task is running and the sandbox is its
current one (the coder sandbox on the task row, or the grader's while the grade step runs);
a worker kill, the running tasks it held; a sandboxd kill, every running task. Only
injections that affected a task count toward the target; a kill that missed (the container
was already gone) is not an injection. Every kind lands at least once: until it has, a kind
not seen yet is picked first.

Recovery time of an injection: from the kill to the first progress made by a step started
after it (a step completed, or the task's release) by each task it affected; the slowest of
them. A step already in flight that completes without noticing the kill doesn't count.

    make chaos RUNTIME=runsc                        # 200 injections, 32 tasks
    make chaos RUNTIME=runsc ARGS="--injections 6 --tasks 8"

Writes bench/results/chaos-<runtime>-<YYYYMMDD>-<shortsha>.json (never overwrites a file),
or to --out-dir. Exits 1 if any check fails; the report is written either way.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import shutil
import signal
import statistics
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sandbox_start import RESULTS, environment, percentile, sh

from agentsandbox.client import AsyncSandboxdClient, RetryPolicy
from agentsandbox.devtools.sandboxd import DEFAULT_BINARY, SandboxdProcess, leftovers
from agentsandbox.toy.runner import RunSummary, run_tasks
from agentsandbox.toy.suite import ToySuite
from agentsandbox.workflow.pipeline import PipelineConfig, config_names
from agentsandbox.workflow.scheduler import Scheduler
from agentsandbox.workflow.sqlite import SQLiteStore

SCHEMA_VERSION = 3
KINDS = ("sandbox", "worker", "sandboxd")
TOKENS_NOTE = "the fake model reports no token usage, so wasted tokens are measured but 0"


@dataclass(frozen=True)
class Config:
    runtime: str
    image: str = "agentsandbox/toy:1"
    injections: int = 200
    tasks: int = 32
    workers: int = 4
    concurrency: int = 8  # tasks at once per worker: workers x concurrency = tasks at once
    lease_s: float = 5.0  # task lease; a killed worker's tasks are taken over after it
    sandbox_ttl_s: int = 15  # sandbox lease; a dead worker's sandboxes are reaped after it
    interval_s: tuple[float, float] = (3.0, 8.0)  # between injections (see the docstring)
    down_s: tuple[float, float] = (0.5, 3.0)  # how long a killed sandboxd stays down
    seed: int = 0
    max_runs: int = 100
    capacity_sandboxes: int | None = None  # None: sandboxd's default
    run_timeout_s: float = 900.0  # a run still going after this has failed (it is stopped)
    pipeline: str = "coder"  # which agents run: orchestrator/config/<name>.toml
    binary: str = str(DEFAULT_BINARY)  # the sandboxd to start

    @property
    def heartbeat_s(self) -> float:
        return min(10.0, self.lease_s / 3)


@dataclass
class Injection:
    kind: str
    target: str
    at: float  # wall clock
    at_s: float  # since the run started
    affected: list[str]
    down_s: float | None = None
    role: str | None = None  # a sandbox kill: coder or grader
    recovery_s: float | None = None
    recovered: bool | None = None


@dataclass
class RunReport:
    run_id: str
    chaos: bool
    duration_s: float
    tasks: int
    solved: int
    injections: list[Injection] = field(default_factory=list)
    checks: dict[str, list[str]] = field(default_factory=dict)  # check -> failures
    wasted: dict[str, Any] = field(default_factory=dict)
    counters: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return all(not failures for failures in self.checks.values())


# --- pure parts (unit-tested without Docker) ---

# Checks about the run as a whole, not about one task: a failure in one marks every
# injection of the run unrecovered.
RUN_LEVEL = ("no_leaks", "run_finished", "injector", "task_count", "clean_at_end")


def pick_kind(
    rng: random.Random, available: Mapping[str, bool], landed: Mapping[str, int] | None = None
) -> str | None:
    """A kind with a target now, chosen uniformly; a kind that hasn't landed yet in the
    session comes first, so every kind lands. None if no kind has a target."""
    kinds = [k for k in KINDS if available.get(k)]
    unseen = [k for k in kinds if not (landed or {}).get(k)]
    pool = unseen or kinds
    return rng.choice(pool) if pool else None


def completions(store: SQLiteStore, run_id: str) -> dict[str, list[tuple[float, float]]]:
    """Each task's progress, in order, as (when the step started, when it completed): a
    step completed (started at its latest `step_started`), or the task's release."""
    started: dict[tuple[str, Any], float] = {}
    out: dict[str, list[tuple[float, float]]] = {}
    for e in store.events(run_id):
        if e.task_id is None:
            continue
        step = e.payload.get("step")
        if e.type == "step_started":
            started[(e.task_id, step)] = e.ts
        elif e.type == "step_completed":
            out.setdefault(e.task_id, []).append((started.get((e.task_id, step), e.ts), e.ts))
        elif e.type == "released":
            out.setdefault(e.task_id, []).append((e.ts, e.ts))
    return out


def recovery_time(
    at: float, affected: Sequence[str], done: Mapping[str, list[tuple[float, float]]]
) -> float | None:
    """Seconds from `at` until every affected task had made progress in a step started
    after `at`; None if one never did (or nothing was affected)."""
    if not affected:
        return None
    worst = 0.0
    for task in affected:
        after = [end for start, end in done.get(task, []) if start > at]
        if not after:
            return None
        worst = max(worst, min(after) - at)
    return worst


def released_before(store: SQLiteStore, run_id: str) -> dict[str, float]:
    """When each task was released (its run ended)."""
    return {
        e.task_id: e.ts
        for e in store.events(run_id)
        if e.type == "released" and e.task_id is not None
    }


@dataclass(frozen=True)
class Outcome:
    """What a task produced: compared with the reference run's."""

    outcome: str | None
    patch: str | None
    solved: bool | None  # the grade (None: not graded)
    grade_error: str | None = None  # why grading went wrong, if it did (not compared)
    steps: tuple[str, ...] = ()  # "<step key>=<status>", sorted: the path the task took


def outcomes(store: SQLiteStore, run_id: str) -> dict[str, Outcome]:
    """Each task's outcome, its prediction's patch, its grade and its steps."""
    patches = {p.task_id: p.patch for p in store.predictions(run_id)}
    out: dict[str, Outcome] = {}
    for t in store.tasks(run_id):
        grade = (t.result or {}).get("grade")
        solved = grade.get("solved") if isinstance(grade, dict) else None
        error = grade.get("error") if isinstance(grade, dict) else None
        steps = tuple(sorted(f"{r.key}={r.status}" for r in store.steps(run_id, t.task_id)))
        out[t.task_id] = Outcome(t.final_reason, patches.get(t.task_id), solved, error, steps)
    return out


def check_run(
    store: SQLiteStore,
    run_id: str,
    reference: Mapping[str, Outcome] | None,
    leaks: Mapping[str, Sequence[str]],
    expected_tasks: int | None = None,
) -> dict[str, list[str]]:
    """SPEC §12.4's assertions for one run; each maps to its failures (empty: passed)."""
    tasks = store.tasks(run_id)
    checks: dict[str, list[str]] = {
        "task_count": []
        if expected_tasks is None or len(tasks) == expected_tasks
        else [f"run: {len(tasks)} tasks, expected {expected_tasks}"],
        "terminal": [f"{t.task_id}: {t.status}" for t in tasks if t.status != "done"],
        "matches_reference": [],
        "same_steps": [],
        "no_double_completion": [],
        "one_prediction": [],
        "no_leaks": [f"{when}: {', '.join(ids)}" for when, ids in leaks.items() if ids],
    }
    got = outcomes(store, run_id)
    if reference is not None:
        for task, want in reference.items():
            have = got.get(task)
            if have is None:
                checks["matches_reference"].append(f"{task}: missing")
                continue
            if have.outcome != want.outcome:
                checks["matches_reference"].append(
                    f"{task}: outcome {have.outcome} != {want.outcome}"
                )
            elif have.patch != want.patch:
                checks["matches_reference"].append(f"{task}: patch differs from the reference")
            elif have.solved != want.solved:
                checks["matches_reference"].append(
                    f"{task}: solved {have.solved} != {want.solved} (grade error: "
                    f"{have.grade_error})"
                )
            if have.steps != want.steps:
                extra = sorted(set(have.steps) - set(want.steps))[:3]
                missing = sorted(set(want.steps) - set(have.steps))[:3]
                # How often the step it stopped at ran: 5 is ADR 0007's limit, so the kills
                # came faster than this host could finish the step.
                ran = [
                    f"; {r.key} ran {r.executions}x"
                    for r in store.steps(run_id, task)
                    if r.status != "completed"
                ]
                checks["same_steps"].append(
                    f"{task}: extra {extra}, missing {missing}{''.join(ran)}"
                )
    done = Counter(
        (e.task_id, e.payload.get("step"))
        for e in store.events(run_id)
        if e.type == "step_completed"
    )
    checks["no_double_completion"] = [
        f"{task} {step}: completed {n} times" for (task, step), n in sorted(done.items()) if n > 1
    ]
    preds = Counter(p.task_id for p in store.predictions(run_id))
    for t in tasks:
        if preds[t.task_id] != 1:
            checks["one_prediction"].append(f"{t.task_id}: {preds[t.task_id]} predictions")
    return checks


def failed_tasks(checks: Mapping[str, Sequence[str]]) -> set[str]:
    """The tasks a per-task check named (failures read `<task>: ...` or `<task> <step>: ...`)."""
    out: set[str] = set()
    for name, failures in checks.items():
        if name in RUN_LEVEL:
            continue
        out |= {f.split(":", 1)[0].split(" ", 1)[0] for f in failures}
    return out


def settle_injections(
    injections: Sequence[Injection],
    checks: Mapping[str, Sequence[str]],
    done: Mapping[str, list[tuple[float, float]]],
    released: Mapping[str, float],
) -> None:
    """After a run: drop affected tasks that had already finished when the kill landed (the
    task list was read just before), then each injection's recovery time and whether it was
    recovered (every task it affected passed every check, and the run as a whole did)."""
    bad = failed_tasks(checks)
    run_failed = any(checks.get(name) for name in RUN_LEVEL)
    for i in injections:
        i.affected = [t for t in i.affected if released.get(t, float("inf")) > i.at]
        i.recovery_s = recovery_time(i.at, i.affected, done)
        if not i.affected:
            i.recovered = None
        else:
            i.recovered = (
                not run_failed and not (set(i.affected) & bad) and i.recovery_s is not None
            )


def trace_counts(trace_dir: Path) -> dict[str, Counter[str]]:
    """Per task, from its trace: model calls made (not served from the cache) as
    `model_call`, and `step_restart` lines."""
    out: dict[str, Counter[str]] = {}
    for path in trace_dir.glob("*.jsonl"):
        if path.name.endswith(".grade.jsonl"):
            continue
        n: Counter[str] = Counter()
        for line in path.read_text().splitlines():
            try:
                x = json.loads(line)
            except json.JSONDecodeError:
                continue  # a line cut off by a kill
            if x.get("event") == "model_call" and not x.get("cached"):
                n["model_call"] += 1
            elif x.get("event") == "step_restart":
                n["step_restart"] += 1
        out[path.stem] = n
    return out


def model_calls(trace_dir: Path) -> dict[str, int]:
    return {task: n["model_call"] for task, n in trace_counts(trace_dir).items()}


def wasted_work(
    store: SQLiteStore,
    run_id: str,
    calls: Mapping[str, int],
    reference_calls: Mapping[str, int] | None,
    step_restarts: int = 0,
) -> dict[str, Any]:
    reexecuted = cached = cached_tokens = 0
    for t in store.tasks(run_id):
        for r in store.steps(run_id, t.task_id):
            reexecuted += max(0, r.executions - 1)
            if r.cached:
                cached += 1
                cached_tokens += r.tokens_in + r.tokens_out
    extra = None
    if reference_calls is not None:
        extra = sum(max(0, n - reference_calls.get(task, 0)) for task, n in calls.items())
    return {
        "step_reexecutions": reexecuted,
        "step_restart_events": step_restarts,
        "cached_turns": cached,
        "cached_turn_tokens": cached_tokens,
        "extra_model_calls": extra,
    }


def store_busy_lines(log_dir: Path) -> int:
    """Times the worker logs report a busy SQLite store (writer contention)."""
    n = 0
    for path in log_dir.glob("worker-*.log"):
        n += path.read_text(errors="replace").count("database is locked")
    return n


_LOCK_WAIT = re.compile(r"store lock wait ([0-9.]+) ms")


def lock_waits(log_dir: Path) -> dict[str, float]:
    """Waits for the store's write lock that the worker logs report (ADR 0004 checkpoint)."""
    ms = [
        float(m)
        for path in log_dir.glob("worker-*.log")
        for m in _LOCK_WAIT.findall(path.read_text(errors="replace"))
    ]
    return {
        "lock_waits": len(ms),
        "lock_wait_total_ms": sum(ms),
        "lock_wait_max_ms": max(ms, default=0.0),
    }


LOCK_WAIT_NOTE = "worker processes only; only waits of at least 10 ms are logged"


def stats(xs: Sequence[float]) -> dict[str, float] | None:
    if not xs:
        return None
    return {
        "n": len(xs),
        "mean": statistics.fmean(xs),
        "p50": percentile(list(xs), 50),
        "p95": percentile(list(xs), 95),
        "max": max(xs),
    }


def summarize(reference: RunReport, runs: Sequence[RunReport], cfg: Config) -> dict[str, Any]:
    inj = [i for r in runs for i in r.injections]
    affecting = [i for i in inj if i.affected]
    by_kind = Counter(i.kind for i in affecting)
    recovered = [i for i in affecting if i.recovered]
    times = [i.recovery_s for i in affecting if i.recovery_s is not None]
    kinds_missing = [k for k in KINDS if by_kind[k] == 0]
    totals: Counter[str] = Counter()
    for r in runs:
        for k, v in r.wasted.items():
            if isinstance(v, int):
                totals[k] += v
    reference_ok = reference.passed and reference.solved == reference.tasks == cfg.tasks
    return {
        "passed": reference_ok
        and all(r.passed for r in runs)
        and len(affecting) >= cfg.injections
        and not kinds_missing,
        "reference_passed": reference_ok,
        "reference_solved": reference.solved,
        "runs": len(runs),
        "runs_passed": sum(r.passed for r in runs),
        "injections": len(affecting),
        "injections_target": cfg.injections,
        "injections_by_kind": {k: by_kind[k] for k in KINDS},
        "kinds_missing": kinds_missing,
        "injections_affecting_no_task": len(inj) - len(affecting),
        "missed_kills": sum(int(r.counters.get("missed_kills") or 0) for r in runs),
        "recovery_rate": len(recovered) / len(affecting) if affecting else None,
        "recovery_s": stats(times),
        "recovery_s_by_kind": {
            k: stats([i.recovery_s for i in affecting if i.kind == k and i.recovery_s is not None])
            for k in KINDS
        },
        "wasted": dict(totals),
        "wasted_tokens_note": TOKENS_NOTE,
        "leak_failures": sum(len(r.checks.get("no_leaks", [])) for r in [reference, *runs]),
        "sandboxes_left_at_run_end": sum(
            int(r.counters.get("sandboxes_left_at_run_end") or 0) for r in runs
        ),
        "unrecorded_snapshot_files": sum(
            int(r.counters.get("unrecorded_snapshot_files") or 0) for r in runs
        ),
        "lock_wait": {
            "count": sum(int(r.counters.get("lock_waits") or 0) for r in [reference, *runs]),
            "total_ms": sum(
                r.counters.get("lock_wait_total_ms") or 0.0 for r in [reference, *runs]
            ),
            "max_ms": max(r.counters.get("lock_wait_max_ms") or 0.0 for r in [reference, *runs]),
            "note": LOCK_WAIT_NOTE,
        },
        "tasks_run": sum(r.tasks for r in runs),
        "duration_s": sum(r.duration_s for r in [reference, *runs]),
    }


def output_path(out_dir: Path, runtime: str, sha: str) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%d")
    base = out_dir / f"chaos-{runtime}-{stamp}-{sha[:7] or 'nogit'}"
    path, i = base.with_suffix(".json"), 2
    while path.exists():  # results are never overwritten
        path = Path(f"{base}-{i}.json")
        i += 1
    return path


def build_report(
    cfg: Config, env: Mapping[str, Any], reference: RunReport, runs: Sequence[RunReport]
) -> dict[str, Any]:
    def run_json(r: RunReport) -> dict[str, Any]:
        d = asdict(r)
        d["passed"] = r.passed
        return d

    return {
        "schema_version": SCHEMA_VERSION,
        "benchmark": "E4 chaos (SPEC §12.4)",
        "created_at": datetime.now(UTC).isoformat(),
        "config": asdict(cfg) | {"heartbeat_s": cfg.heartbeat_s},
        "environment": dict(env),
        "definitions": {
            "injections": "kills that affected a running task; kills that hit nothing are "
            "counted apart (injections_affecting_no_task), and kills of a container already "
            "gone are not injections (missed_kills)",
            "affected": "sandbox: its task, if running and it is the task's current coder "
            "sandbox or its grader's during the grade step; worker: the running tasks it "
            "held; sandboxd: every running task; tasks already released when the kill "
            "landed are dropped",
            "recovery_s": "kill to the first progress (a step completed, or the release) "
            "made by a step started after the kill, for each affected task; the slowest",
            "recovered": "every task the injection affected passed every check, the run as "
            "a whole passed its run-level checks, and each made progress after the kill",
        },
        "summary": summarize(reference, runs, cfg),
        "reference": run_json(reference),
        "runs": [run_json(r) for r in runs],
    }


SNAPSHOT_SUFFIX = ".tar.zst"  # sandboxd's snapshot file name: <id><suffix>


def recorded_snapshots(store: SQLiteStore, run_id: str) -> set[str]:
    """Every snapshot id the run's store knows: on a step, or referenced for cleanup."""
    c = store._conn()
    ids = {
        str(r[0])
        for r in c.execute(
            "SELECT snapshot_id FROM steps WHERE run_id=? AND snapshot_id IS NOT NULL", (run_id,)
        )
    }
    ids |= {
        str(r[0])
        for r in c.execute("SELECT snapshot_id FROM snapshot_refs WHERE run_id=?", (run_id,))
    }
    return ids


def snapshot_leftovers(files: Sequence[str], recorded: set[str]) -> tuple[list[str], list[str]]:
    """Snapshot files left after the run, split into those the store recorded (cleanup
    should have deleted them: a bug) and those it never did (taken just before a crash, before
    the reference was written: a known limit, M5 followups) or that aren't snapshots."""
    known: list[str] = []
    unknown: list[str] = []
    for name in files:
        sid = name.removesuffix(SNAPSHOT_SUFFIX)
        (known if name.endswith(SNAPSHOT_SUFFIX) and sid in recorded else unknown).append(name)
    return known, unknown


def failed_run(index: int, chaos: bool, tasks: int, error: BaseException) -> RunReport:
    """A run the harness itself couldn't finish (sandboxd wouldn't start, no store...)."""
    return RunReport(
        run_id=f"run-{index:03d}",
        chaos=chaos,
        duration_s=0.0,
        tasks=tasks,
        solved=0,
        checks={"run_finished": [f"run: harness: {type(error).__name__}: {error}"[:500]]},
    )


# --- the driver (needs Docker, the toy image and a built sandboxd) ---


@dataclass(frozen=True)
class Container:
    id: str
    name: str  # the sandbox id
    role: str
    task: str


PS_FORMAT = '{{.ID}}\t{{.Names}}\t{{.Label "asbx.user.role"}}\t{{.Label "asbx.user.task"}}'


def parse_ps(out: str) -> list[Container]:
    """`docker ps --format PS_FORMAT` -> containers."""
    rows = []
    for line in out.splitlines():
        if not line.strip():
            continue
        cid, name, role, task = (line.split("\t") + ["", "", ""])[:4]
        rows.append(Container(cid.strip(), name.strip(), role.strip(), task.strip()))
    return rows


async def _containers(instance: str) -> list[Container]:
    """The instance's running sandboxes. No `-q`: Docker ignores `--format` when it's given."""
    proc = await asyncio.create_subprocess_exec(
        "docker",
        "ps",
        "--filter",
        f"label=asbx.instance={instance}",
        "--format",
        PS_FORMAT,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    return parse_ps(out.decode())


async def _docker_kill(container: str) -> bool:
    """Whether the kill landed (False: the container was already gone)."""
    proc = await asyncio.create_subprocess_exec(
        "docker",
        "kill",
        container,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    return await proc.wait() == 0


def sandbox_affects(c: Container, running: Mapping[str, Any], grading: set[str]) -> list[str]:
    """The task a sandbox kill affects: its coder sandbox now, or its grader's mid-grade."""
    task = running.get(c.task)
    if task is None:
        return []
    if c.role == "coder" and task.sandbox_id == c.name:
        return [c.task]
    if c.role == "grader" and c.task in grading:
        return [c.task]
    return []


class Injector:
    def __init__(
        self,
        cfg: Config,
        rng: random.Random,
        daemon: SandboxdProcess,
        store: SQLiteStore,
        schedulers: list[Scheduler],
        budget: int,
        t0: float,
        landed: Counter[str],
    ) -> None:
        self.cfg, self.rng, self.daemon, self.store = cfg, rng, daemon, store
        self.schedulers, self.budget, self.t0, self.landed = schedulers, budget, t0, landed
        self.injections: list[Injection] = []
        self.missed = 0
        self.run_id: str | None = None
        self.stop = asyncio.Event()

    def _state(self) -> tuple[dict[str, Any], set[str]]:
        """The running tasks, and those whose grade step is running."""
        if self.run_id is None:
            return {}, set()
        try:
            running = {t.task_id: t for t in self.store.tasks(self.run_id) if t.status == "running"}
            grading = {
                task
                for task in running
                if any(
                    r.key.stage == "grade" and r.status == "started"
                    for r in self.store.steps(self.run_id, task)
                )
            }
        except Exception:  # noqa: BLE001 - a busy store: try again next time
            return {}, set()
        return running, grading

    def affecting(self) -> int:
        return sum(1 for i in self.injections if i.affected)

    async def _pause(self, seconds: float) -> bool:
        """Sleep; False if told to stop meanwhile."""
        try:
            await asyncio.wait_for(self.stop.wait(), timeout=seconds)
        except TimeoutError:
            return True
        return False

    async def loop(self) -> None:
        """Inject until the budget of affecting injections is spent or `stop` is set. Never
        cancelled mid-injection: a kill and a sandboxd restart always finish."""
        lo, hi = self.cfg.interval_s
        while self.affecting() < self.budget:
            if not await self._pause(self.rng.uniform(lo, hi)):
                return
            running, grading = await asyncio.to_thread(self._state)
            if not running:
                continue  # none claimed yet, or the last ones are done
            containers = await _containers(self.daemon.instance)
            live = (
                sorted(n for n, p in self.schedulers[0].live.items() if p.returncode is None)
                if self.schedulers
                else []
            )
            kind = pick_kind(
                self.rng,
                {"sandbox": bool(containers), "worker": bool(live), "sandboxd": True},
                self.landed,
            )
            at = time.time()
            if kind == "sandbox":
                c = self.rng.choice(sorted(containers, key=lambda x: x.id))
                if not await _docker_kill(c.id):
                    self.missed += 1
                    continue
                self._add(kind, c.id, at, sandbox_affects(c, running, grading), role=c.role)
            elif kind == "worker":
                name = self.rng.choice(live)
                proc = self.schedulers[0].live.get(name)
                if proc is None or proc.returncode is not None:
                    continue
                held = [t for t, row in running.items() if row.lease_owner == name]
                try:
                    proc.send_signal(signal.SIGKILL)
                except ProcessLookupError:
                    self.missed += 1
                    continue
                self._add(kind, name, at, sorted(held))
            else:
                down = self.rng.uniform(*self.cfg.down_s)
                self._add("sandboxd", self.daemon.instance, at, sorted(running), down=down)
                await asyncio.to_thread(self.daemon.kill)
                await asyncio.sleep(down)
                await asyncio.to_thread(self.daemon.start)

    def _add(
        self,
        kind: str,
        target: str,
        at: float,
        affected: list[str],
        *,
        down: float | None = None,
        role: str | None = None,
    ) -> None:
        self.injections.append(Injection(kind, target, at, at - self.t0, affected, down, role=role))
        if affected:
            self.landed[kind] += 1


def _files(path: Path) -> list[str]:
    return sorted(str(p.relative_to(path)) for p in path.rglob("*") if p.is_file())


async def one_run(
    cfg: Config,
    rng: random.Random,
    work: Path,
    index: int,
    budget: int,
    reference: Mapping[str, Outcome] | None,
    reference_calls: Mapping[str, int] | None,
    landed: Counter[str],
    log: Callable[[str], None],
) -> tuple[RunReport, dict[str, Outcome], dict[str, int]]:
    env = {"ASBX_LOG": "error"}
    if cfg.capacity_sandboxes is not None:
        env["ASBX_CAPACITY_SANDBOXES"] = str(cfg.capacity_sandboxes)
    daemon = SandboxdProcess(binary=Path(cfg.binary), runtime=cfg.runtime, extra_env=env)
    trace_dir = work / f"run-{index:03d}"
    store_file = trace_dir / "store.db"
    suite = ToySuite()
    ids = suite.copies(cfg.tasks)
    schedulers: list[Scheduler] = []
    t0 = time.time()
    summary: RunSummary | None = None
    run_error: str | None = None
    run_s = 0.0  # the run alone: no daemon start, leak wait or checks
    injector_error: str | None = None
    leaks: dict[str, list[str]] = {}
    left_at_end: list[str] = []
    snapshot_files: list[str] = []
    injector: Injector | None = None
    try:
        await asyncio.to_thread(daemon.start)
        async with AsyncSandboxdClient(daemon.socket) as client:
            # The run's own calls (health, the end-of-run sweep) wait out a restart too.
            client.retry = RetryPolicy(window_s=120.0)
            run_started = time.monotonic()
            run = asyncio.create_task(
                run_tasks(
                    client,
                    ids,
                    image=cfg.image,
                    trace_dir=trace_dir,
                    suite=suite,
                    pipeline=PipelineConfig.load(cfg.pipeline),
                    workers=cfg.workers,
                    concurrency=cfg.concurrency,
                    sandboxd=f"unix://{daemon.socket}",
                    lease_ttl_s=cfg.lease_s,
                    heartbeat_s=cfg.heartbeat_s,
                    sandbox_ttl_s=cfg.sandbox_ttl_s,
                    max_worker_restarts=10**6,
                    on_scheduler=schedulers.append,
                )
            )
            chaos: asyncio.Task[None] | None = None
            if budget > 0:
                for _ in range(600):  # the run creates its store at once; 30 s at most
                    if store_file.exists() or run.done():
                        break
                    await asyncio.sleep(0.05)
                injector = Injector(
                    cfg, rng, daemon, SQLiteStore(store_file), schedulers, budget, t0, landed
                )
                injector.run_id = await asyncio.to_thread(_run_id, store_file)
                chaos = asyncio.create_task(injector.loop())
            try:
                finished, _ = await asyncio.wait({run}, timeout=cfg.run_timeout_s)
                run_s = time.monotonic() - run_started
                if run in finished:
                    error = run.exception()
                    if error is not None:
                        run_error = f"{type(error).__name__}: {error}"[:500]
                    else:
                        summary = run.result()
                else:
                    run_error = f"timed out after {cfg.run_timeout_s:.0f}s"
                    run.cancel()  # the scheduler stops its workers on the way out
                    await asyncio.gather(run, return_exceptions=True)
            finally:
                if chaos is not None and injector is not None:
                    injector.stop.set()  # an injection in progress finishes first
                    try:
                        await asyncio.wait_for(asyncio.shield(chaos), timeout=120)
                    except TimeoutError:
                        injector_error = "the injector didn't stop within 120 s"
                        chaos.cancel()
                        await asyncio.gather(chaos, return_exceptions=True)
                    except Exception as e:  # noqa: BLE001 - recorded as a failed check
                        injector_error = f"{type(e).__name__}: {e}"[:500]
                if daemon.proc is None or daemon.proc.poll() is not None:
                    await asyncio.to_thread(daemon.start)  # stopped while it was down
        # What the run itself left: the reference run (no crashes) must leave nothing for
        # the reaper; after crashes, orphans are the reaper's job and only counted here.
        left_at_end = await asyncio.to_thread(leftovers, daemon.instance)
        snapshot_files = await asyncio.to_thread(_files, daemon.snapshot_dir)
        # With sandboxd still up, everything a crash left must go by itself within the
        # sandboxes' lease (plus the reaper's interval).
        left: list[str] = left_at_end
        for _ in range(cfg.sandbox_ttl_s + 10):  # one check a second
            if not left:
                break
            await asyncio.sleep(1)
            left = await asyncio.to_thread(leftovers, daemon.instance)
        leaks["while_running"] = left
    finally:
        await asyncio.to_thread(daemon.stop)
        try:
            leaks["after_shutdown"] = await asyncio.to_thread(leftovers, daemon.instance)
        finally:
            await asyncio.to_thread(daemon.cleanup)
    duration = time.time() - t0
    store = SQLiteStore(store_file)
    run_id = summary.run_id if summary is not None else _run_id(store_file)
    checks = check_run(store, run_id, reference, leaks, expected_tasks=len(ids))
    checks["run_finished"] = [] if run_error is None else [f"run: {run_error}"]
    checks["injector"] = [] if injector_error is None else [f"run: injector: {injector_error}"]
    clean: list[str] = []
    if summary is not None and summary.snapshots_left:
        clean.append(f"run: {summary.snapshots_left} snapshots not deleted")
    known, unknown = snapshot_leftovers(snapshot_files, recorded_snapshots(store, run_id))
    if known:
        clean.append(f"run: recorded snapshots left in the store: {', '.join(known[:5])}")
    if budget == 0 and unknown:
        clean.append(f"run: snapshot files left after a run without crashes: {unknown[:5]}")
    if budget == 0 and left_at_end:
        clean.append(f"run: sandboxes left for the reaper: {', '.join(left_at_end)}")
    checks["clean_at_end"] = clean
    got = outcomes(store, run_id)
    counts = trace_counts(trace_dir)
    calls = {task: n["model_call"] for task, n in counts.items()}
    restarts = sum(n["step_restart"] for n in counts.values())
    report = RunReport(
        run_id=run_id,
        chaos=budget > 0,
        duration_s=duration,
        tasks=len(ids),
        solved=sum(o.solved is True for o in got.values()),
        checks=checks,
        wasted=wasted_work(store, run_id, calls, reference_calls, restarts),
        counters={
            "run_s": run_s,
            "takeovers": sum(t.lease_epoch - 1 for t in store.tasks(run_id)),
            "worker_restarts": schedulers[0].restarts if schedulers else 0,
            "snapshots_left": summary.snapshots_left if summary is not None else None,
            "sandboxes_left_at_run_end": len(left_at_end),
            "unrecorded_snapshot_files": len(unknown),
            "missed_kills": injector.missed if injector is not None else 0,
            "store_busy_log_lines": store_busy_lines(trace_dir),
            **lock_waits(trace_dir),
        },
    )
    if injector is not None:
        settle_injections(
            injector.injections,
            checks,
            completions(store, run_id),
            released_before(store, run_id),
        )
        report.injections = injector.injections
    affecting = sum(1 for i in report.injections if i.affected)
    log(
        f"run {index}: {affecting} injections ({len(report.injections) - affecting} hit "
        f"nothing), {report.solved}/{report.tasks} solved, {report.duration_s:.0f}s, "
        f"{'passed' if report.passed else 'FAILED'}"
    )
    return report, got, calls


def _run_id(store_file: Path) -> str:
    deadline = time.monotonic() + 30
    while True:
        try:
            row = SQLiteStore(store_file)._conn().execute("SELECT run_id FROM runs").fetchone()
        except Exception:  # noqa: BLE001 - the store is being created
            row = None
        if row is not None:
            return str(row[0])
        if time.monotonic() > deadline:
            raise RuntimeError(f"no run in {store_file}")
        time.sleep(0.05)


async def session(
    cfg: Config, work: Path, log: Callable[[str], None]
) -> tuple[RunReport, list[RunReport]]:
    """The reference run, then chaos runs until the target of affecting injections has
    landed. A run the harness can't finish is recorded as failed; the session goes on (or,
    for the reference, stops: there is nothing to compare with)."""
    rng = random.Random(cfg.seed)  # noqa: S311 - chaos schedule, not crypto
    landed: Counter[str] = Counter()
    try:
        reference, ref_out, ref_calls = await one_run(cfg, rng, work, 0, 0, None, None, landed, log)
    except Exception as e:  # noqa: BLE001 - recorded in the report
        log(f"run 0: harness failed: {e}")
        return failed_run(0, False, cfg.tasks, e), []
    runs: list[RunReport] = []
    affecting = 0
    while affecting < cfg.injections and len(runs) < cfg.max_runs:
        index = len(runs) + 1
        try:
            r, _, _ = await one_run(
                cfg, rng, work, index, cfg.injections - affecting, ref_out, ref_calls, landed, log
            )
        except Exception as e:  # noqa: BLE001 - recorded in the report
            log(f"run {index}: harness failed: {e}")
            r = failed_run(index, True, cfg.tasks, e)
        runs.append(r)
        affecting += sum(1 for i in r.injections if i.affected)
    return reference, runs


def print_summary(summary: Mapping[str, Any], path: Path) -> None:
    print(f"\nE4 chaos: {'PASSED' if summary['passed'] else 'FAILED'}")
    print(
        f"  injections   {summary['injections']}/{summary['injections_target']} "
        f"{summary['injections_by_kind']}; {summary['injections_affecting_no_task']} hit "
        f"nothing, {summary['missed_kills']} kills missed"
    )
    print(
        f"  runs passed  {summary['runs_passed']}/{summary['runs']} "
        f"(reference {'ok' if summary['reference_passed'] else 'FAILED'})"
    )
    rate = summary["recovery_rate"]
    print(f"  recovery     {'n/a' if rate is None else f'{rate:.1%}'}")
    rec = summary["recovery_s"]
    if rec:
        print(
            f"  recovery s   mean {rec['mean']:.2f}  p50 {rec['p50']:.2f}  "
            f"p95 {rec['p95']:.2f}  max {rec['max']:.2f}"
        )
    print(f"  wasted       {summary['wasted']}")
    print(f"  lock waits   {summary['lock_wait']}")
    print(f"  report       {path}")


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument(
        "--runtime", choices=["runsc", "runc"], default=os.environ.get("ASBX_TEST_RUNTIME", "runc")
    )
    ap.add_argument("--config", default="coder", choices=config_names(), help="pipeline config")
    ap.add_argument("--image", default=os.environ.get("ASBX_TOY_IMAGE", "agentsandbox/toy:1"))
    ap.add_argument("--injections", type=int, default=200)
    ap.add_argument("--tasks", type=int, default=32)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--lease-s", type=float, default=5.0)
    ap.add_argument("--sandbox-ttl-s", type=int, default=15)
    ap.add_argument("--interval-s", type=float, nargs=2, default=(3.0, 8.0), metavar=("MIN", "MAX"))
    ap.add_argument("--down-s", type=float, nargs=2, default=(0.5, 3.0), metavar=("MIN", "MAX"))
    ap.add_argument("--seed", type=int, default=None, help="default: random (recorded)")
    ap.add_argument("--max-runs", type=int, default=100)
    ap.add_argument("--capacity-sandboxes", type=int, default=None)
    ap.add_argument("--run-timeout-s", type=float, default=900.0)
    ap.add_argument("--host-label", default="dev-mac")
    ap.add_argument("--out-dir", type=Path, default=RESULTS)
    ap.add_argument("--work-dir", type=Path, default=None, help="default: a new temp dir")
    ap.add_argument("--keep-work", action="store_true", help="keep the runs' stores and traces")
    args = ap.parse_args(argv)
    if args.workers * args.concurrency < args.tasks:
        ap.error("workers x concurrency must cover --tasks (all tasks run at once)")
    cfg = Config(
        runtime=args.runtime,
        image=args.image,
        injections=args.injections,
        tasks=args.tasks,
        workers=args.workers,
        concurrency=args.concurrency,
        lease_s=args.lease_s,
        sandbox_ttl_s=args.sandbox_ttl_s,
        interval_s=tuple(args.interval_s),
        down_s=tuple(args.down_s),
        seed=args.seed if args.seed is not None else random.SystemRandom().randrange(2**31),
        max_runs=args.max_runs,
        capacity_sandboxes=args.capacity_sandboxes,
        run_timeout_s=args.run_timeout_s,
        pipeline=args.config,
    )
    env = environment(cfg.image, args.host_label) | {
        "runtime": cfg.runtime,
        "sandboxd_binary": str(DEFAULT_BINARY),
        "sandboxd_build": DEFAULT_BINARY.parent.name,  # debug or release
    }
    if args.work_dir is not None:
        args.work_dir.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="asbx-chaos-", dir=args.work_dir))
    else:
        work = Path(tempfile.mkdtemp(prefix="asbx-chaos-"))
    print(
        f"chaos: {cfg.injections} injections, {cfg.tasks} tasks, runtime {cfg.runtime}, "
        f"seed {cfg.seed}; work dir {work}",
        flush=True,
    )

    def log(msg: str) -> None:
        print(msg, flush=True)

    try:
        reference, runs = asyncio.run(session(cfg, work, log))
    finally:
        if not args.keep_work:
            shutil.rmtree(work, ignore_errors=True)
    report = build_report(cfg, env, reference, runs)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    path = output_path(args.out_dir, cfg.runtime, sh("git", "rev-parse", "HEAD"))
    path.write_text(json.dumps(report, indent=2) + "\n")
    print_summary(report["summary"], path)
    return 0 if report["summary"]["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
