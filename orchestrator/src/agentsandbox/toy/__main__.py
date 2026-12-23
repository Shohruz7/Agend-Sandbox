"""python -m agentsandbox.toy: run a pipeline on toy tasks, grade them, print a summary.

    python -m agentsandbox.toy --spawn-sandboxd                       # all tasks, fake model
    python -m agentsandbox.toy --config full --spawn-sandboxd         # all four agents
    python -m agentsandbox.toy --tasks toy-01-pagination --spawn-sandboxd
    python -m agentsandbox.toy --model deepseek-flash --cassette replay --sandboxd unix:///path
    python -m agentsandbox.toy --resume RUN_ID --sandboxd unix:///path   # finish a run

A real model without `--cassette replay` makes paid API calls: only with the human's OK,
and only with `--max-usd`.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import signal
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
    resume_run,
    run_tasks,
    write_results,
)
from agentsandbox.toy.suite import ToySuite
from agentsandbox.workflow.budgets import Budgets
from agentsandbox.workflow.pipeline import PipelineConfig, config_names

REPO_ROOT = Path(__file__).resolve().parents[4]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="python -m agentsandbox.toy",
        description=__doc__.split("\n")[0],
        allow_abbrev=False,  # `--resume` checks flags by their full names
    )
    p.add_argument("--tasks", default="all", help="'all' or comma-separated task ids")
    p.add_argument("--config", default="coder", choices=config_names(), help="pipeline config")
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
    p.add_argument("--max-turns", type=int, default=Budgets.turns, help="turns per coder session")
    p.add_argument(
        "--max-active-s",
        type=float,
        default=Budgets.time_s,
        help="per-task active-time budget, in seconds (ADR 0007)",
    )
    p.add_argument(
        "--workers",
        type=int,
        default=1,
        help="worker processes (0: run in this process); a dead one is replaced",
    )
    p.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="tasks at once per worker; beyond sandboxd's capacity they wait their turn",
    )
    p.add_argument("--resume", metavar="RUN_ID", help="finish an earlier run from its store")
    p.add_argument("--lease-s", type=float, default=30.0, help=argparse.SUPPRESS)  # tests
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


# What a run is made of: fixed when it starts, so `--resume` refuses to change it.
RUN_DEFINING = (
    "--tasks",
    "--config",
    "--model",
    "--cassette",
    "--cassette-dir",
    "--image",
    "--trace-dir",
    "--max-usd",
    "--max-turns",
    "--max-active-s",
    "--lease-s",
)


def resume_conflicts(argv: list[str]) -> list[str]:
    given = {a.split("=", 1)[0] for a in argv if a.startswith("--")}
    return [f for f in RUN_DEFINING if f in given]


async def _run(args: argparse.Namespace, socket: str, ids: list[str]) -> RunSummary:
    # SIGTERM cancels the run like Ctrl-C, so the scheduler stops its workers on the way
    # out instead of leaving them running unsupervised.
    me = asyncio.current_task()
    assert me is not None
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, me.cancel)
    async with AsyncSandboxdClient(socket, default_exec_timeout_s=120) as client:
        if args.resume:
            store = args.store or REPO_ROOT / ".runs" / args.resume / "store.db"
            return await resume_run(
                client,
                store,
                args.resume,
                workers=args.workers,
                concurrency=args.concurrency,
                sandboxd=f"unix://{socket}",
            )
        run_id = f"toy-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
        return await run_tasks(
            client,
            ids,
            image=args.image,
            trace_dir=args.trace_dir or REPO_ROOT / ".runs" / run_id,
            model=args.model,
            cassette=args.cassette,
            cassette_dir=args.cassette_dir,
            pipeline=PipelineConfig.load(args.config),
            budgets=Budgets(turns=args.max_turns, time_s=args.max_active_s),
            max_usd=args.max_usd,
            run_id=run_id,
            concurrency=args.concurrency,
            store_path=args.store,
            workers=args.workers,
            sandboxd=f"unix://{socket}",
            lease_ttl_s=args.lease_s,
            heartbeat_s=min(10.0, args.lease_s / 3),
        )


def main(argv: list[str] | None = None) -> int:
    raw = sys.argv[1:] if argv is None else argv
    args = parse_args(raw)
    suite = ToySuite()
    ids = suite.ids() if args.tasks == "all" else [t.strip() for t in args.tasks.split(",")]
    try:
        if args.resume and (conflicts := resume_conflicts(raw)):
            raise RunError(f"--resume keeps the run as it started; drop {', '.join(conflicts)}")
        if args.resume and args.spawn_sandboxd:
            raise RunError(
                "--resume needs the sandboxd the run used (--sandboxd unix:///...): a new one"
                " has none of the run's snapshots, so every started task would fail"
            )
        if args.workers < 0 or args.concurrency < 1:
            raise RunError("--workers must be 0 or more, --concurrency at least 1")
        for t in ids:
            suite.agent_task(t)  # unknown ids fail before anything starts
        if not args.resume:
            check_model_setup(args.model, args.cassette, args.max_usd, args.config)
        if not args.resume and args.model != "fake" and args.cassette != "replay":
            print(
                f"paid run: hard cap ${args.max_usd} for the run. It is checked before and"
                " after each model call, so each task running can go over it by one call.",
                file=sys.stderr,
            )
        with sandboxd_socket(args) as socket:
            try:
                summary = asyncio.run(_run(args, socket, ids))
            except (KeyboardInterrupt, asyncio.CancelledError):
                print("interrupted: finish the run with --resume RUN_ID", file=sys.stderr)
                return 130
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
