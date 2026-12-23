"""Run SWE-bench tasks, then grade the patches.

    python -m agentsandbox.eval run --tasks ID,ID --spawn-sandboxd   # writes predictions.jsonl
    python -m agentsandbox.eval run --resume RUN_ID --sandboxd unix:///sock
    python -m agentsandbox.eval grade DIR                            # official harness

`grade` runs untrusted patches outside the sandbox: only on a throwaway host (ADR 0009).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from agentsandbox.client import AsyncSandboxdClient
from agentsandbox.eval.grading import PREDICTIONS, grade, write_predictions
from agentsandbox.eval.swebench import SwebenchSuite, subset_ids
from agentsandbox.toy.__main__ import REPO_ROOT, sandboxd_socket
from agentsandbox.toy.runner import RunSummary, resume_run, run_tasks
from agentsandbox.workflow.pipeline import PipelineConfig, config_names


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m agentsandbox.eval", allow_abbrev=False)
    sub = p.add_subparsers(dest="what", required=True)
    r = sub.add_parser("run", allow_abbrev=False)
    r.add_argument("--tasks", default="all", help="comma-separated ids; default: the subset")
    r.add_argument("--config", default="coder", choices=config_names())
    # Paid models come with the cost guard (pilot, projection, --confirm).
    r.add_argument("--model", default="fake", choices=("fake",))
    r.add_argument("--workers", type=int, default=1)
    r.add_argument("--run-dir", type=Path, help="default: .runs/<run id>/")
    r.add_argument("--resume", metavar="RUN_ID")
    where = r.add_mutually_exclusive_group(required=True)
    where.add_argument("--sandboxd", help="unix:///path/to/socket of a running sandboxd")
    where.add_argument("--spawn-sandboxd", action="store_true")
    g = sub.add_parser("grade", allow_abbrev=False)
    g.add_argument("dir", type=Path, help="holds predictions.jsonl")
    g.add_argument("--expect-resolved", action="store_true", help="exit 1 unless all are")
    return p.parse_args(argv)


async def _run(args: argparse.Namespace, socket: str) -> tuple[Path, RunSummary]:
    run_id = args.resume or f"swe-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    run_dir = (args.run_dir or REPO_ROOT / ".runs" / run_id).resolve()
    url = f"unix://{socket}"
    async with AsyncSandboxdClient(socket, default_exec_timeout_s=120) as client:
        if args.resume:
            return run_dir, await resume_run(
                client, run_dir / "store.db", run_id, workers=args.workers, sandboxd=url
            )
        ids = subset_ids() if args.tasks == "all" else args.tasks.split(",")
        for i in ids:
            SwebenchSuite().repo(i)  # an unknown id fails before anything starts
        return run_dir, await run_tasks(
            client,
            ids,
            image="agentsandbox/swebench",
            trace_dir=run_dir,
            model=args.model,
            pipeline=PipelineConfig.load(args.config),
            run_id=run_id,
            workers=args.workers,
            sandboxd=url,
            suite_name="swebench",
        )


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
        return 1 if args.expect_resolved and resolved < len(ids) else 0
    with sandboxd_socket(args) as socket:
        run_dir, summary = asyncio.run(_run(args, socket))
    # Every task gets a line: one without a patch is graded as a failure, not left out.
    patches = [(r.coder.task_id, r.coder.patch) for r in summary.records]
    write_predictions(run_dir, patches)
    for r in summary.records:
        print(f"{r.coder.task_id:36} {r.coder.outcome:26} ${r.coder.cost_usd:.4f}")
    print(f"runtime {summary.runtime}; predictions in {run_dir / PREDICTIONS}")
    if summary.unfinished:
        print(f"unfinished: {', '.join(summary.unfinished)}; use --resume", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
