"""E4: chaos (SPEC §12.4, M5). Fake model, toy suite, many tasks at once; a driver kills a
random target at random times and every run is checked against a crash-free reference.

Targets: a sandbox (`docker kill`), a worker process (`SIGKILL`; the scheduler starts a
replacement) or sandboxd (`SIGKILL`, then started again under the same instance). A session
is one reference run, then chaos runs until the injection target has landed.

Checks per run: every task is done; each task's outcome and patch equal the reference run's;
no step was completed twice; one prediction per task; no sandbox or volume is left (none
while sandboxd keeps running past the sandboxes' lease, none after it shuts down).

Kill rate: one injection every 3-8 s (uniform) across the run. ADR 0007 gives a step at
most 5 executions whatever restarted it; at one kill every 1-4 s a turn could be hit 5 times
before it finished (decided 2026-12-11: slow the rate, keep the ADR).

Recovery time of an injection: from the kill to the first progress afterwards (a step
completed, or the task's release) by each task it affected; the slowest of them. An
injection that affected no running task is counted but has no recovery time.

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
from agentsandbox.devtools.sandboxd import SandboxdProcess, leftovers
from agentsandbox.toy.runner import RunSummary, run_tasks
from agentsandbox.toy.suite import ToySuite
from agentsandbox.workflow.scheduler import Scheduler
from agentsandbox.workflow.sqlite import SQLiteStore

SCHEMA_VERSION = 1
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


def pick_kind(rng: random.Random, available: Mapping[str, bool]) -> str | None:
    """A kind chosen uniformly among those with a target now; None if none has one."""
    kinds = [k for k in KINDS if available.get(k)]
    return rng.choice(kinds) if kinds else None


def completions(store: SQLiteStore, run_id: str) -> dict[str, list[float]]:
    """When each task made progress, in order: a step completed, or the task released
    (a task killed after its last step has only its release left)."""
    out: dict[str, list[float]] = {}
    for e in store.events(run_id):
        if e.type in ("step_completed", "released") and e.task_id is not None:
            out.setdefault(e.task_id, []).append(e.ts)
    return out


def recovery_time(
    at: float, affected: Sequence[str], done: Mapping[str, list[float]]
) -> float | None:
    """Seconds from `at` until every affected task had completed a step again; None if one
    never did (or nothing was affected)."""
    if not affected:
        return None
    worst = 0.0
    for task in affected:
        after = [t for t in done.get(task, []) if t > at]
        if not after:
            return None
        worst = max(worst, min(after) - at)
    return worst


@dataclass(frozen=True)
class Outcome:
    """What a task produced: compared with the reference run's."""

    outcome: str | None
    patch: str | None
    solved: bool | None  # the grade (None: not graded)
    grade_error: str | None = None  # why grading went wrong, if it did (not compared)


def outcomes(store: SQLiteStore, run_id: str) -> dict[str, Outcome]:
    """Each task's outcome, its prediction's patch and its grade."""
    patches = {p.task_id: p.patch for p in store.predictions(run_id)}
    out: dict[str, Outcome] = {}
    for t in store.tasks(run_id):
        grade = (t.result or {}).get("grade")
        solved = grade.get("solved") if isinstance(grade, dict) else None
        error = grade.get("error") if isinstance(grade, dict) else None
        out[t.task_id] = Outcome(t.final_reason, patches.get(t.task_id), solved, error)
    return out


def check_run(
    store: SQLiteStore,
    run_id: str,
    reference: Mapping[str, Outcome] | None,
    leaks: Mapping[str, Sequence[str]],
) -> dict[str, list[str]]:
    """SPEC §12.4's assertions for one run; each maps to its failures (empty: passed)."""
    tasks = store.tasks(run_id)
    checks: dict[str, list[str]] = {
        "terminal": [f"{t.task_id}: {t.status}" for t in tasks if t.status != "done"],
        "matches_reference": [],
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
            elif have.outcome != want.outcome:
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
    """The tasks a check named (failures read `<task>: ...` or `<task> <step>: ...`)."""
    out: set[str] = set()
    for name, failures in checks.items():
        if name in ("no_leaks", "run_finished"):
            continue
        out |= {f.split(":", 1)[0].split(" ", 1)[0] for f in failures}
    return out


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
    """Lines in the worker logs about a busy SQLite store (writer contention)."""
    n = 0
    for path in log_dir.glob("worker-*.log"):
        for line in path.read_text(errors="replace").splitlines():
            if "database is locked" in line or "OperationalError" in line:
                n += 1
    return n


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
    by_kind = Counter(i.kind for i in inj)
    affecting = [i for i in inj if i.affected]
    recovered = [i for i in affecting if i.recovered]
    times = [i.recovery_s for i in affecting if i.recovery_s is not None]
    kinds_missing = [k for k in KINDS if by_kind[k] == 0]
    totals: Counter[str] = Counter()
    for r in runs:
        for k, v in r.wasted.items():
            if isinstance(v, int):
                totals[k] += v
    return {
        "passed": reference.passed
        and all(r.passed for r in runs)
        and len(inj) >= cfg.injections
        and not kinds_missing,
        "reference_passed": reference.passed,
        "runs": len(runs),
        "runs_passed": sum(r.passed for r in runs),
        "injections": len(inj),
        "injections_target": cfg.injections,
        "injections_by_kind": {k: by_kind[k] for k in KINDS},
        "kinds_missing": kinds_missing,
        "injections_affecting_tasks": len(affecting),
        "injections_affecting_no_task": len(inj) - len(affecting),
        "recovery_rate": len(recovered) / len(affecting) if affecting else None,
        "recovery_s": stats(times),
        "recovery_s_by_kind": {
            k: stats([i.recovery_s for i in affecting if i.kind == k and i.recovery_s is not None])
            for k in KINDS
        },
        "wasted": dict(totals),
        "wasted_tokens_note": TOKENS_NOTE,
        "leak_failures": sum(len(r.checks.get("no_leaks", [])) for r in [reference, *runs]),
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
            "recovery_s": "kill to the first step each affected task completed (or its "
            "release) afterwards; the slowest of them",
            "recovered": "every task the injection affected passed every check",
            "affected": "sandbox: its task, if running; worker: the running tasks it held; "
            "sandboxd: every running task",
        },
        "summary": summarize(reference, runs, cfg),
        "reference": run_json(reference),
        "runs": [run_json(r) for r in runs],
    }


# --- the driver (needs Docker, the toy image and a built sandboxd) ---


def parse_ps(out: str) -> list[tuple[str, str]]:
    """`docker ps --format '{{.ID}} {{.Label "asbx.user.task"}}'` -> (id, task) pairs."""
    rows = [line.split(" ", 1) for line in out.splitlines() if line.strip()]
    return [(r[0], r[1].strip() if len(r) > 1 else "") for r in rows]


async def _containers(instance: str) -> list[tuple[str, str]]:
    """(container id, task) for the instance's running sandboxes. No `-q`: Docker ignores
    `--format` when it's given."""
    proc = await asyncio.create_subprocess_exec(
        "docker",
        "ps",
        "--filter",
        f"label=asbx.instance={instance}",
        "--format",
        '{{.ID}} {{.Label "asbx.user.task"}}',
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    return parse_ps(out.decode())


async def _docker_kill(container: str) -> None:
    proc = await asyncio.create_subprocess_exec(
        "docker",
        "kill",
        container,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()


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
    ) -> None:
        self.cfg, self.rng, self.daemon, self.store = cfg, rng, daemon, store
        self.schedulers, self.budget, self.t0 = schedulers, budget, t0
        self.injections: list[Injection] = []
        self.run_id: str | None = None

    def _running(self) -> list[Any]:
        if self.run_id is None:
            return []
        try:
            return [t for t in self.store.tasks(self.run_id) if t.status == "running"]
        except Exception:  # noqa: BLE001 - a busy store: try again next time
            return []

    async def loop(self) -> None:
        lo, hi = self.cfg.interval_s
        while len(self.injections) < self.budget:
            await asyncio.sleep(self.rng.uniform(lo, hi))
            running = await asyncio.to_thread(self._running)
            if not running:
                continue  # none claimed yet, or the last ones are done
            containers = await _containers(self.daemon.instance)
            live = (
                sorted(n for n, p in self.schedulers[0].live.items() if p.returncode is None)
                if self.schedulers
                else []
            )
            kind = pick_kind(
                self.rng, {"sandbox": bool(containers), "worker": bool(live), "sandboxd": True}
            )
            at = time.time()
            ids = {t.task_id for t in running}
            if kind == "sandbox":
                cid, task = self.rng.choice(sorted(containers))
                await _docker_kill(cid)
                self._add(kind, cid, at, [task] if task in ids else [])
            elif kind == "worker":
                name = self.rng.choice(live)
                proc = self.schedulers[0].live.get(name)
                if proc is None or proc.returncode is not None:
                    continue
                held = [t.task_id for t in running if t.lease_owner == name]
                proc.send_signal(signal.SIGKILL)
                self._add(kind, name, at, held)
            else:
                down = self.rng.uniform(*self.cfg.down_s)
                await asyncio.to_thread(self.daemon.kill)
                self._add("sandboxd", self.daemon.instance, at, sorted(ids), down)
                await asyncio.sleep(down)
                await asyncio.to_thread(self.daemon.start)

    def _add(
        self, kind: str, target: str, at: float, affected: list[str], down: float | None = None
    ) -> None:
        self.injections.append(Injection(kind, target, at, at - self.t0, affected, down))


async def one_run(
    cfg: Config,
    rng: random.Random,
    work: Path,
    index: int,
    budget: int,
    reference: Mapping[str, Outcome] | None,
    reference_calls: Mapping[str, int] | None,
    log: Callable[[str], None],
) -> tuple[RunReport, dict[str, Outcome], dict[str, int]]:
    env = {"ASBX_LOG": "error"}
    if cfg.capacity_sandboxes is not None:
        env["ASBX_CAPACITY_SANDBOXES"] = str(cfg.capacity_sandboxes)
    daemon = SandboxdProcess(runtime=cfg.runtime, extra_env=env)
    trace_dir = work / f"run-{index:03d}"
    store_file = trace_dir / "store.db"
    suite = ToySuite()
    ids = suite.copies(cfg.tasks)
    schedulers: list[Scheduler] = []
    await asyncio.to_thread(daemon.start)
    t0 = time.time()
    summary: RunSummary | None = None
    run_error: str | None = None
    leaks: dict[str, list[str]] = {}
    injector: Injector | None = None
    try:
        async with AsyncSandboxdClient(daemon.socket) as client:
            # The run's own calls (health, the end-of-run sweep) wait out a restart too.
            client.retry = RetryPolicy(window_s=120.0)
            run = asyncio.create_task(
                run_tasks(
                    client,
                    ids,
                    image=cfg.image,
                    trace_dir=trace_dir,
                    suite=suite,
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
                    cfg, rng, daemon, SQLiteStore(store_file), schedulers, budget, t0
                )
                injector.run_id = await asyncio.to_thread(_run_id, store_file)
                chaos = asyncio.create_task(injector.loop())
            try:
                finished, _ = await asyncio.wait({run}, timeout=cfg.run_timeout_s)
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
                if chaos is not None:
                    chaos.cancel()
                    await asyncio.gather(chaos, return_exceptions=True)
                if daemon.proc is None or daemon.proc.poll() is not None:
                    await asyncio.to_thread(daemon.start)  # cancelled while it was down
        # With sandboxd still up, everything a crash left must go by itself within the
        # sandboxes' lease (plus the reaper's interval).
        left: list[str] = []
        for _ in range(cfg.sandbox_ttl_s + 10):  # one check a second
            left = await asyncio.to_thread(leftovers, daemon.instance)
            if not left:
                break
            await asyncio.sleep(1)
        leaks["while_running"] = left
    finally:
        await asyncio.to_thread(daemon.stop)
        leaks["after_shutdown"] = await asyncio.to_thread(leftovers, daemon.instance)
        await asyncio.to_thread(daemon.cleanup)
    duration = time.time() - t0
    store = SQLiteStore(store_file)
    run_id = summary.run_id if summary is not None else _run_id(store_file)
    checks = check_run(store, run_id, reference, leaks)
    checks["run_finished"] = [] if run_error is None else [f"run: {run_error}"]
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
            "takeovers": sum(t.lease_epoch - 1 for t in store.tasks(run_id)),
            "worker_restarts": schedulers[0].restarts if schedulers else 0,
            "snapshots_left": summary.snapshots_left if summary is not None else None,
            "store_busy_log_lines": store_busy_lines(trace_dir),
        },
    )
    if injector is not None:
        done = completions(store, run_id)
        bad = failed_tasks(checks)
        for i in injector.injections:
            i.recovery_s = recovery_time(i.at, i.affected, done)
            i.recovered = bool(i.affected) and not (set(i.affected) & bad)
        report.injections = injector.injections
    log(
        f"run {index}: {len(report.injections)} injections, {report.solved}/{report.tasks} "
        f"solved, {report.duration_s:.0f}s, {'passed' if report.passed else 'FAILED'}"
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
    rng = random.Random(cfg.seed)  # noqa: S311 - chaos schedule, not crypto
    reference, ref_out, ref_calls = await one_run(cfg, rng, work, 0, 0, None, None, log)
    runs: list[RunReport] = []
    landed = 0
    while landed < cfg.injections and len(runs) < cfg.max_runs:
        r, _, _ = await one_run(
            cfg, rng, work, len(runs) + 1, cfg.injections - landed, ref_out, ref_calls, log
        )
        runs.append(r)
        landed += len(r.injections)
    return reference, runs


def print_summary(summary: Mapping[str, Any], path: Path) -> None:
    print(f"\nE4 chaos: {'PASSED' if summary['passed'] else 'FAILED'}")
    print(
        f"  injections   {summary['injections']}/{summary['injections_target']} "
        f"{summary['injections_by_kind']}"
    )
    print(
        f"  runs passed  {summary['runs_passed']}/{summary['runs']} "
        f"(reference {'ok' if summary['reference_passed'] else 'FAILED'})"
    )
    rate = summary["recovery_rate"]
    print(
        f"  recovery     {'n/a' if rate is None else f'{rate:.1%}'} of "
        f"{summary['injections_affecting_tasks']} injections that affected a task"
    )
    rec = summary["recovery_s"]
    if rec:
        print(
            f"  recovery s   mean {rec['mean']:.2f}  p50 {rec['p50']:.2f}  "
            f"p95 {rec['p95']:.2f}  max {rec['max']:.2f}"
        )
    print(f"  wasted       {summary['wasted']}")
    print(f"  report       {path}")


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument(
        "--runtime", choices=["runsc", "runc"], default=os.environ.get("ASBX_TEST_RUNTIME", "runc")
    )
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
    )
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
    report = build_report(cfg, environment(cfg.image, args.host_label), reference, runs)
    report["environment"]["runtime"] = cfg.runtime
    args.out_dir.mkdir(parents=True, exist_ok=True)
    path = output_path(args.out_dir, cfg.runtime, sh("git", "rev-parse", "HEAD"))
    path.write_text(json.dumps(report, indent=2) + "\n")
    print_summary(report["summary"], path)
    return 0 if report["summary"]["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
