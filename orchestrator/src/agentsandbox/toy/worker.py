"""A worker process (ADR 0003): claims the run's tasks from the store and runs them.

    python -m agentsandbox.toy.worker --store S --run R --sandboxd unix:///sock --name w1

Everything else (model, image, budgets, traces) comes from the run's spec in the store.
The scheduler starts these; a worker exits once every task of the run is done, and one
killed mid-task loses its tasks to the others when their leases expire.

`--hold-at POINT[@N]` is for crash tests only: at the N-th visit to an engine point the
task stops there (its heartbeat keeps the lease) and the worker writes
`<trace dir>/held-<name>.json`, so a test can kill it at exactly that point.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

from agentsandbox.client import AsyncSandboxdClient
from agentsandbox.toy.jobs import RunHooks, RunSpec, job_factory
from agentsandbox.workflow.engine import TaskEngine, TaskOutcome
from agentsandbox.workflow.sqlite import AsyncStore, SQLiteStore
from agentsandbox.workflow.store import Lease
from agentsandbox.workflow.worker import Worker

log = logging.getLogger("agentsandbox.toy.worker")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m agentsandbox.toy.worker")
    p.add_argument("--store", type=Path, required=True)
    p.add_argument("--run", required=True)
    p.add_argument("--sandboxd", required=True, help="unix:///path/to/socket")
    p.add_argument("--name", required=True)
    p.add_argument("--concurrency", type=int, default=1)
    p.add_argument("--hold-at", help=argparse.SUPPRESS)
    return p.parse_args(argv)


async def watch_parent(
    on_orphaned: Callable[[], None],
    *,
    getppid: Callable[[], int] = os.getppid,
    interval_s: float = 1.0,
) -> None:
    """Call `on_orphaned` once the process that started this worker is gone (it was
    killed without stopping its workers): nobody would supervise or summarise the run."""
    parent = getppid()
    while True:
        await asyncio.sleep(interval_s)
        if getppid() != parent:
            on_orphaned()
            return


def hold_hook(spec: str, path: Path) -> Callable[[str, TaskEngine], Awaitable[None]]:
    point, _, n = spec.rpartition("@") if "@" in spec else (spec, "", "1")
    want, seen = int(n), 0

    async def hook(at: str, engine: TaskEngine) -> None:
        nonlocal seen
        if at != point:
            return
        seen += 1
        if seen != want:
            return
        info = {
            "task": engine.lease.task_id,
            "sandbox": engine.sandbox_id,
            "point": at,
            "pid": os.getpid(),
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(info))
        tmp.replace(path)  # appears whole, never half-written
        await asyncio.Event().wait()  # until the process is killed

    return hook


async def amain(args: argparse.Namespace) -> int:
    if not args.sandboxd.startswith("unix://"):
        print("error: --sandboxd takes unix:///path/to/socket", file=sys.stderr)
        return 2
    store = AsyncStore(SQLiteStore(args.store))
    spec = RunSpec.from_json(await store.run_config(args.run))
    hooks = None
    if args.hold_at:
        held = Path(spec.trace_dir) / f"held-{args.name}.json"
        hooks = RunHooks(at_point=hold_hook(args.hold_at, held))

    async def on_result(lease: Lease, out: TaskOutcome | None, err: BaseException | None) -> None:
        if out is not None:
            log.info("%s: %s", lease.task_id, out.result.outcome)
        else:
            log.warning("%s: ended in this worker without a result: %r", lease.task_id, err)

    socket = args.sandboxd.removeprefix("unix://")
    async with AsyncSandboxdClient(socket, default_exec_timeout_s=120) as client:
        worker = Worker(
            store,
            args.run,
            args.name,
            concurrency=args.concurrency,
            lease_ttl_s=spec.lease_ttl_s,
            heartbeat_s=spec.heartbeat_s,
            poll_s=min(1.0, spec.lease_ttl_s / 4),
        )
        factory = job_factory(spec, args.run, client, store, hooks=hooks)
        me = asyncio.current_task()
        assert me is not None

        def orphaned() -> None:
            log.warning("the scheduler is gone; stopping (resume the run with --resume)")
            me.cancel()

        watch = asyncio.create_task(watch_parent(orphaned))
        try:
            await worker.run(factory, on_result, until_done=True)
        except asyncio.CancelledError:
            if not watch.done():
                raise
            return 3  # its tasks' leases expire and a resumed run takes them over
        finally:
            watch.cancel()
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    return asyncio.run(amain(parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
