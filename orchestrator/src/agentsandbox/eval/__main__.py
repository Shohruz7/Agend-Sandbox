"""Run SWE-bench tasks, then grade the patches and write the report.

    python -m agentsandbox.eval run --config full --sandboxd unix:///sock   # fake model, free
    python -m agentsandbox.eval run --model deepseek-flash --max-usd 5 --sandboxd unix:///sock
    python -m agentsandbox.eval run --resume RUN_ID --confirm --sandboxd unix:///sock
    python -m agentsandbox.eval grade DIR                 # official harness; report.html

A paid run starts with a pilot of 5 tasks, prints what the rest would cost, and stops. With
`--confirm` the same run goes on to the rest of its tasks, under the cap it started with.

`grade` runs untrusted patches outside the sandbox: only on a throwaway host (ADR 0009).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from agentsandbox.agents.prompt import load_prompt
from agentsandbox.client import AsyncSandboxdClient
from agentsandbox.devtools.sandboxd import SandboxdUnavailable
from agentsandbox.eval.grading import HARNESS, PREDICTIONS, grade, write_predictions
from agentsandbox.eval.report import html, results
from agentsandbox.eval.subset import DATASET, REVISION, UNUSABLE
from agentsandbox.eval.swebench import CACHE, SwebenchSuite, derived_image, subset_ids
from agentsandbox.toy.__main__ import REPO_ROOT, sandboxd_socket
from agentsandbox.toy.runner import (
    MODELS,
    RunError,
    RunSummary,
    check_model_setup,
    resume_run,
    run_tasks,
    write_results_doc,
)
from agentsandbox.workflow.pipeline import PipelineConfig, config_names
from agentsandbox.workflow.scheduler import SchedulerError
from agentsandbox.workflow.sqlite import AsyncStore, SQLiteStore
from agentsandbox.workflow.store import StoreError

PILOT, PLAN = 5, "plan.json"
ROLES = ("planner", "coder", "tester", "reviewer")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m agentsandbox.eval", allow_abbrev=False)
    sub = p.add_subparsers(dest="what", required=True)
    r = sub.add_parser("run", allow_abbrev=False)
    r.add_argument("--tasks", default="all", help="comma-separated ids; default: the subset")
    r.add_argument("--config", default="coder", choices=config_names())
    r.add_argument("--model", default="fake", choices=MODELS)
    r.add_argument("--max-usd", type=float, help="hard cap for the whole run; required if paid")
    r.add_argument("--confirm", action="store_true", help="with --resume: go past the pilot")
    r.add_argument("--workers", type=int, default=1)
    r.add_argument("--run-dir", type=Path, help="default: .runs/<run id>/")
    r.add_argument("--resume", metavar="RUN_ID")
    r.add_argument("--allow-runc", action="store_true", help="run without gVisor: NOT ISOLATED")
    where = r.add_mutually_exclusive_group(required=True)
    where.add_argument("--sandboxd", help="unix:///path/to/socket of a running sandboxd")
    where.add_argument("--spawn-sandboxd", action="store_true")
    g = sub.add_parser("grade", allow_abbrev=False)
    g.add_argument("dir", type=Path, help="holds predictions.jsonl")
    g.add_argument("--out", type=Path, help="also write the results file here (bench/results)")
    g.add_argument("--expect-resolved", action="store_true", help="exit 1 unless all are")
    return p.parse_args(argv)


def pilot_of(ids: Sequence[str]) -> list[str]:
    """Spread over the sorted ids, so over the repos."""
    return list(ids[:: max(1, len(ids) // PILOT)][:PILOT])


def projection(spent: Sequence[float], tasks: int) -> tuple[float, float]:
    """What `tasks` cost in all: at the pilot's mean, and if every task cost its maximum."""
    return sum(spent) / len(spent) * tasks, max(spent) * tasks


async def _confirm(run_dir: Path, run_id: str) -> None:
    """Add the rest of the planned tasks to the run, once."""
    if not (run_dir / "store.db").exists():
        raise RunError(f"no run in {run_dir}")
    store = AsyncStore(SQLiteStore(run_dir / "store.db"))
    rows = await store.tasks(run_id)
    left = [i for i in _plan(run_dir)["tasks"] if i not in {r.task_id for r in rows}]
    if not left:
        return
    if not rows or any(r.status != "done" for r in rows):
        raise RunError("the pilot isn't finished: resume it without --confirm first")
    cap = (await store.run_config(run_id))["max_usd"]
    mean, _ = projection([r.spend.usd for r in rows], len(rows) + len(left))
    if cap is not None and mean > cap:
        raise RunError(f"projected ${mean:.2f} is over the run's cap of ${cap:.2f}")
    await store.add_tasks(run_id, left)


def _images(ids: Sequence[str]) -> dict[str, str]:
    """Each task's image id and the official image it came from. Fails before anything is
    spent if a task isn't ready: a missing image would count as the config's failure."""
    out = {}
    look = [
        "docker",
        "image",
        "inspect",
        "--format",
        '{{.Id}} {{index .Config.Labels "asbx.base"}}',
    ]
    for i in ids:
        r = subprocess.run([*look, derived_image(i)], capture_output=True, text=True, check=False)  # noqa: S603
        if r.returncode != 0 or not (CACHE / "repos" / f"{i}.tar").is_file():
            raise RunError(f"{i} isn't ready: run `make images ARGS='--ids {i}'`")
        out[i] = r.stdout.strip()
    return out


def _head() -> str:
    cmd = ["git", "rev-parse", "HEAD"]
    r = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, check=True)  # noqa: S603
    return r.stdout.strip()


def _plan(run_dir: Path) -> dict[str, Any]:
    plan: dict[str, Any] = json.loads((run_dir / PLAN).read_text())
    return plan


async def _run(args: argparse.Namespace, socket: str) -> tuple[Path, RunSummary]:
    run_id = args.resume or f"swe-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    run_dir = (args.run_dir or REPO_ROOT / ".runs" / run_id).resolve()
    url = f"unix://{socket}"
    async with AsyncSandboxdClient(socket, default_exec_timeout_s=120) as client:
        health = await client.health()
        if not health.isolated and not args.allow_runc:
            raise RunError(f"sandboxd runs {health.runtime}, which is not isolation: --allow-runc")
        if args.resume:
            started = _plan(run_dir)["runtime"]
            if started != health.runtime:
                raise RunError(f"the run started under {started}, not {health.runtime}")
            if args.confirm:
                await _confirm(run_dir, run_id)
            return run_dir, await resume_run(
                client, run_dir / "store.db", run_id, workers=args.workers, sandboxd=url
            )
        ids = subset_ids() if args.tasks == "all" else args.tasks.split(",")
        for i in ids:
            SwebenchSuite().repo(i)  # an unknown id fails before anything starts
        if (run_dir / "store.db").exists():
            raise RunError(f"{run_dir} already holds a run; use --resume")
        plan = {"tasks": ids, "git_commit": _head(), "runtime": health.runtime}
        plan["images"] = await asyncio.to_thread(_images, ids)
        plan["prompts"] = {role: load_prompt(role).version for role in ROLES}
        plan["dataset"] = {"name": DATASET, "revision": REVISION}
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / PLAN).write_text(json.dumps(plan))
        return run_dir, await run_tasks(
            client,
            ids if args.model == "fake" else pilot_of(ids),
            image="agentsandbox/swebench",
            trace_dir=run_dir,
            model=args.model,
            pipeline=PipelineConfig.load(args.config),
            max_usd=args.max_usd,
            run_id=run_id,
            workers=args.workers,
            sandboxd=url,
            suite_name="swebench",
        )


def _report(run_dir: Path, grades: dict[str, dict[str, object]], out: Path | None) -> None:
    summary = json.loads((run_dir / "summary.json").read_text())
    lines = (run_dir / PREDICTIONS).read_text().splitlines()
    patches = {p["instance_id"]: p["model_patch"] for p in map(json.loads, lines)}
    res = results(summary, grades, patches)
    (run_dir / "report.html").write_text(html(summary, res))
    print(f"report: {run_dir / 'report.html'}")
    if out is not None:
        plan = _plan(run_dir)
        # `solved` is the toy grader's; `records` becomes the official result.
        doc = {k: v for k, v in summary.items() if k not in ("solved", "solved_count", "tasks")}
        doc |= {
            "run_git_commit": plan["git_commit"],
            "harness": HARNESS,
            "dataset": {"name": DATASET, "revision": REVISION, "replaced": dict(UNUSABLE)},
            "planned_tasks": len(plan["tasks"]),
            "images": plan["images"],
            "pipeline_records": summary["records"],
            **res,
        }
        print(f"results: {write_results_doc('swebench', doc, out)}")


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.what == "grade":
        lines = (args.dir / PREDICTIONS).read_text().splitlines()
        ids = [json.loads(x)["instance_id"] for x in lines]
        grades = grade(args.dir, ids, args.dir.resolve().name)
        for i, g in grades.items():
            print(f"{i:36} {g.status:12} {g.reason or ''}")
        resolved = sum(g.status == "resolved" for g in grades.values())
        print(f"resolved {resolved}/{len(ids)}")
        if (args.dir / "summary.json").exists():
            _report(args.dir, {i: asdict(g) for i, g in grades.items()}, args.out)
        return 1 if args.expect_resolved and resolved < len(ids) else 0
    try:
        if args.resume and args.spawn_sandboxd:
            raise RunError("--resume needs the sandboxd that holds the run's snapshots")
        if args.confirm and not args.resume:
            raise RunError("--confirm goes with --resume: the pilot comes first")
        if args.resume and args.max_usd is not None:
            raise RunError("the cap is fixed when the run starts")
        if not args.resume:
            check_model_setup(args.model, "off", args.max_usd, args.config)
        with sandboxd_socket(args) as socket:
            run_dir, summary = asyncio.run(_run(args, socket))
    except (RunError, SandboxdUnavailable, SchedulerError, StoreError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    # Every task gets a line: one without a patch is graded as a failure, not left out.
    patches = [(r.coder.task_id, r.coder.patch) for r in summary.records]
    write_predictions(run_dir, patches)
    for r in summary.records:
        print(f"{r.coder.task_id:36} {r.coder.outcome:26} ${r.coder.cost_usd:.4f}")
    print(f"runtime {summary.runtime}; predictions in {run_dir / PREDICTIONS}")
    if summary.unfinished:
        print(f"unfinished: {', '.join(summary.unfinished)}; use --resume", file=sys.stderr)
        return 1
    total, done = len(_plan(run_dir)["tasks"]), len(summary.records)
    if done < total:
        mean, worst = projection([r.coder.cost_usd for r in summary.records], total)
        print(f"pilot: {done} of {total} tasks, ${summary.cost_usd:.4f} of ${summary.max_usd:.2f}")
        print(f"projected for all {total}: ${mean:.2f}; ${worst:.2f} if each cost the most so far")
        where = f" --run-dir {run_dir}" if args.run_dir else ""
        print(f"to go on: --resume {summary.run_id} --confirm{where}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
