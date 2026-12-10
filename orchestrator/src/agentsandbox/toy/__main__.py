"""python -m agentsandbox.toy: run the coder on toy tasks, grade them, print a summary.

    python -m agentsandbox.toy --spawn-sandboxd                       # all tasks, fake model
    python -m agentsandbox.toy --tasks toy-01-pagination --spawn-sandboxd
    python -m agentsandbox.toy --model deepseek-flash --cassette replay --sandboxd unix:///path

A real model without `--cassette replay` makes paid API calls: only with the human's OK,
and only with `--max-usd`.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import sys
import time
from collections.abc import Iterator
from pathlib import Path

from agentsandbox.client import AsyncSandboxdClient
from agentsandbox.devtools.sandboxd import SandboxdUnavailable, spawn_sandboxd
from agentsandbox.toy.runner import (
    MODELS,
    RunError,
    RunSummary,
    check_model_setup,
    run_tasks,
    write_results,
)
from agentsandbox.toy.suite import ToySuite
from agentsandbox.workflow.budgets import Budgets

REPO_ROOT = Path(__file__).resolve().parents[4]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="python -m agentsandbox.toy", description=__doc__.split("\n")[0]
    )
    p.add_argument("--tasks", default="all", help="'all' or comma-separated task ids")
    p.add_argument("--model", default="fake", choices=MODELS)
    p.add_argument("--cassette", default="off", choices=("off", "record", "replay"))
    p.add_argument("--cassette-dir", type=Path, help="default: tests/cassettes/toy/<model>")
    where = p.add_mutually_exclusive_group(required=True)
    where.add_argument("--sandboxd", help="unix:///path/to/socket of a running sandboxd")
    where.add_argument("--spawn-sandboxd", action="store_true", help="run a private sandboxd")
    p.add_argument("--image", default=os.environ.get("ASBX_TOY_IMAGE", "agentsandbox/toy:1"))
    p.add_argument("--trace-dir", type=Path, help="default: .runs/<run id>/")
    p.add_argument(
        "--max-usd", type=float, help="hard USD cap for the whole run (required for a paid run)"
    )
    p.add_argument("--max-turns", type=int, default=Budgets.turns, help="per-task turn budget")
    p.add_argument(
        "--max-active-s",
        type=float,
        default=Budgets.time_s,
        help="per-task active-time budget, in seconds (ADR 0007)",
    )
    p.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="tasks run at once; keep it within sandboxd's capacity (waiting it out is M5b)",
    )
    p.add_argument("--store", type=Path, help="event store file; default: <trace dir>/store.db")
    p.add_argument(
        "--out", type=Path, help="also write the results file into this directory (bench/results)"
    )
    p.add_argument("--expect-solved", type=int, help="exit 1 if fewer tasks are solved")
    return p.parse_args(argv)


@contextlib.contextmanager
def sandboxd_socket(args: argparse.Namespace) -> Iterator[str]:
    if args.sandboxd:
        if not args.sandboxd.startswith("unix://"):
            raise RunError("--sandboxd takes unix:///path/to/socket")
        yield args.sandboxd.removeprefix("unix://")
        return
    with spawn_sandboxd() as daemon:
        print(f"sandboxd: runtime {daemon.runtime}, instance {daemon.instance}", file=sys.stderr)
        yield daemon.socket


async def _run(args: argparse.Namespace, socket: str, ids: list[str]) -> RunSummary:
    run_id = f"toy-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    async with AsyncSandboxdClient(socket, default_exec_timeout_s=120) as client:
        return await run_tasks(
            client,
            ids,
            image=args.image,
            trace_dir=args.trace_dir or REPO_ROOT / ".runs" / run_id,
            model=args.model,
            cassette=args.cassette,
            cassette_dir=args.cassette_dir,
            budgets=Budgets(turns=args.max_turns, time_s=args.max_active_s),
            max_usd=args.max_usd,
            run_id=run_id,
            concurrency=args.concurrency,
            store_path=args.store,
        )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    suite = ToySuite()
    ids = suite.ids() if args.tasks == "all" else [t.strip() for t in args.tasks.split(",")]
    try:
        for t in ids:
            suite.agent_task(t)  # unknown ids fail before anything starts
        check_model_setup(args.model, args.cassette, args.max_usd)
        if args.model != "fake" and args.cassette != "replay":
            print(
                f"paid run: hard cap ${args.max_usd} for the run. It is checked before and"
                " after each model call, so each task running can go over it by one call.",
                file=sys.stderr,
            )
        with sandboxd_socket(args) as socket:
            summary = asyncio.run(_run(args, socket, ids))
    except (RunError, SandboxdUnavailable, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(summary.table())
    if args.out:
        print(f"results: {write_results(summary, args.out)}")
    if args.expect_solved is not None and len(summary.solved) < args.expect_solved:
        print(f"expected at least {args.expect_solved} solved", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
