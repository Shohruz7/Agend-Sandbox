"""E6: tasks per hour against concurrency, fake model on the toy suite (SPEC §12.6).

The fake model answers at once, so this measures the scheduler, the store and the sandboxes.
One run is `--tasks` tasks through worker processes, `concurrency` of them at a time; its
time includes starting the workers, not starting sandboxd or the checks afterwards.

    make bench NAME=throughput ARGS="--runtime runsc --host-label=ec2-c7i.4xlarge"

Writes bench/results/throughput-<runtime>-<YYYYMMDD>-<shortsha>.json (never overwrites a
file). Needs the toy image (`make toy-image`).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import shutil
import statistics
import subprocess
import tempfile
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import chaos as ch
from sandbox_start import REPO, RESULTS, environment, output_path

SCHEMA_VERSION = 1
MAX_WORKERS = 4


def shape(concurrency: int) -> tuple[int, int]:
    """(worker processes, tasks at once in each) that run `concurrency` tasks at once."""
    workers = next(w for w in range(min(MAX_WORKERS, concurrency), 0, -1) if concurrency % w == 0)
    return workers, concurrency // workers


def row(concurrency: int, runs: Sequence[ch.RunReport]) -> dict[str, Any]:
    failures = [f for r in runs for fs in r.checks.values() for f in fs]
    failures += [f"{r.run_id}: {r.solved}/{r.tasks} solved" for r in runs if r.solved != r.tasks]
    rates = [3600 * r.tasks / r.counters["run_s"] for r in runs if r.counters.get("run_s")]
    return {
        "concurrency": concurrency,
        "passed": not failures and len(rates) == len(runs),
        "failures": failures,
        "tasks_per_hour": {
            "median": statistics.median(rates),
            "min": min(rates),
            "max": max(rates),
        }
        if rates
        else None,
        "lock_wait": {
            "count": sum(int(r.counters.get("lock_waits") or 0) for r in runs),
            "total_ms": sum(r.counters.get("lock_wait_total_ms") or 0.0 for r in runs),
            "max_ms": max(r.counters.get("lock_wait_max_ms") or 0.0 for r in runs),
            "note": ch.LOCK_WAIT_NOTE,
        },
        "runs": [asdict(r) for r in runs],
    }


async def measure(args: argparse.Namespace, binary: Path, work: Path) -> list[dict[str, Any]]:
    rows = []
    for level, concurrency in enumerate(int(c) for c in args.concurrency.split(",")):
        workers, each = shape(concurrency)
        cfg = ch.Config(
            runtime=args.runtime,
            image=args.image,
            tasks=args.tasks,
            workers=workers,
            concurrency=each,
            lease_s=30.0,  # nothing is killed here: don't take tasks over under load
            sandbox_ttl_s=60,
            capacity_sandboxes=256,
            binary=str(binary),
        )
        runs = []
        for i in range(args.runs):
            report, _, _ = await ch.one_run(
                cfg,
                random.Random(0),  # noqa: S311 - nothing random without injections
                work,
                level * args.runs + i,
                0,
                None,
                None,
                Counter(),
                lambda msg: print(msg, flush=True),
            )
            runs.append(report)
        rows.append(row(concurrency, runs))
        rate = rows[-1]["tasks_per_hour"]
        print(f"concurrency {concurrency}: {rate and round(rate['median'])} tasks/hour", flush=True)
    return rows


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument(
        "--runtime", choices=["runsc", "runc"], default=os.environ.get("ASBX_TEST_RUNTIME", "runc")
    )
    ap.add_argument("--image", default=os.environ.get("ASBX_TOY_IMAGE", "agentsandbox/toy:1"))
    ap.add_argument("--concurrency", default="1,4,8,16,32", help="comma-separated levels")
    ap.add_argument("--tasks", type=int, default=32, help="tasks per run")
    ap.add_argument("--runs", type=int, default=3, help="runs per level")
    ap.add_argument("--host-label", default="local-dev", help="e.g. 'ec2-c7i.4xlarge'")
    ap.add_argument("--no-write", action="store_true", help="smoke test: print, write no file")
    args = ap.parse_args(argv)

    subprocess.run(
        ["cargo", "build", "--release", "-q", "-p", "sandboxd"],  # noqa: S607
        cwd=REPO,
        check=True,
    )
    # Capacity must never be what limits a level. The private daemons inherit these.
    for name in ("ASBX_CAPACITY_MEM_MB", "ASBX_CAPACITY_DISK_MB", "ASBX_CAPACITY_THREADS"):
        os.environ.setdefault(name, str(1024 * 1024))
    env = environment(args.image, args.host_label) | {"runtime": args.runtime}
    work = Path(tempfile.mkdtemp(prefix="asbx-throughput-"))
    try:
        rows = asyncio.run(measure(args, REPO / "target" / "release" / "sandboxd", work))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    result = {
        "schema_version": SCHEMA_VERSION,
        "benchmark": "E6 throughput (SPEC §12.6)",
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "config": {
            "model": "fake",
            "tasks_per_run": args.tasks,
            "runs_per_level": args.runs,
            "max_workers": MAX_WORKERS,
        },
        "environment": env,
        "passed": all(r["passed"] for r in rows),
        "levels": rows,
    }
    if args.no_write:
        print("--no-write: no results file written")
    else:
        RESULTS.mkdir(parents=True, exist_ok=True)
        path = output_path(env["git_commit"], args.runtime, "throughput")
        path.write_text(json.dumps(result, indent=2) + "\n")
        print(f"wrote {path}")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
