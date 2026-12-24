"""E3 beyond start latency (SPEC §12.3): exec overhead, density, snapshot latency.

    make bench NAME=sandbox_perf ARGS="--what exec --runtimes runc,runsc"
    make bench NAME=sandbox_perf ARGS="--what density"
    make bench NAME=sandbox_perf ARGS="--what snapshot"

Writes bench/results/sandbox-perf-<what>-<runtimes>-<YYYYMMDD>-<shortsha>.json (never
overwrites a file). Needs the toy image (`make toy-image`).
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import subprocess
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sandbox_start import REPO, RESULTS, daemon, environment, leaked, output_path, summarize

from agentsandbox.client import Capacity, Limits, SandboxdClient, SandboxdError

SCHEMA_VERSION = 1
TOY_REPO = REPO / "tasks" / "toy" / "toy-01-pagination" / "repo"
# Many small syscalls: where a user-space kernel costs the most.
# It times itself, so the HTTP round trip and Python's startup don't dilute the ratio.
SYSCALL_LOOP = """import os, time
t = time.perf_counter()
for _ in range(20000):
    os.close(os.open('/dev/null', os.O_RDONLY))
print((time.perf_counter() - t) * 1000)
"""
TTL_S = 3600  # nothing here renews a lease


@contextmanager
def client(runtime: str, capacity: int = 256) -> Iterator[tuple[SandboxdClient, str]]:
    """A private sandboxd on `runtime`, and a label for this session's sandboxes. Fails if
    any sandbox is left once the daemon has shut down."""
    instance = f"bench-{uuid.uuid4().hex[:12]}"
    label = uuid.uuid4().hex[:12]
    binary = REPO / "target" / "release" / "sandboxd"
    with (
        daemon(binary, runtime, instance, None, capacity) as sock,
        SandboxdClient(sock, timeout=300) as c,
    ):
        health = c.health()
        if health.runtime != runtime:
            raise SystemExit(f"asked for {runtime}, sandboxd runs {health.runtime}")
        yield c, label
    left = leaked(label, instance)
    if left:
        raise SystemExit(f"LEAKED {len(left)} sandboxes: {left}")


class ExecFailed(RuntimeError):
    pass


def run_ok(c: SandboxdClient, sandbox: str, cmd: list[str]) -> tuple[float, str]:
    """Exec `cmd`, require exit 0; return the client-side milliseconds and stdout."""
    t0 = time.perf_counter()
    r = c.exec(sandbox, cmd, cwd="/workspace", timeout_s=300)
    ms = (time.perf_counter() - t0) * 1000
    if not r.ok:
        raise ExecFailed(f"{cmd[:3]}: exit {r.exit_code} killed={r.killed}: {r.stderr[-500:]}")
    return ms, r.stdout


def exec_overhead(image: str, runtimes: list[str], n: int) -> dict[str, Any]:
    workloads = {
        "syscalls": ["python3", "-c", SYSCALL_LOOP],
        # The toy repo has a bug but its existing tests pass.
        "pytest": ["python3", "-m", "pytest", "-q", "-p", "no:cacheprovider"],
    }
    by_runtime: dict[str, dict[str, Any]] = {}
    loop_ms: dict[str, dict[str, Any]] = {}
    for runtime in runtimes:
        with client(runtime) as (c, label):
            box = c.create(image, ttl_s=TTL_S, labels={"bench": label}).id
            for path in sorted(TOY_REPO.rglob("*")):
                if path.is_file() and "__pycache__" not in path.parts:
                    c.write_file(box, str(path.relative_to(TOY_REPO)), path.read_bytes())
            times = {}
            for name, cmd in workloads.items():
                run_ok(c, box, cmd)  # warm up
                got = [run_ok(c, box, cmd) for _ in range(n)]
                times[name] = summarize([ms for ms, _ in got])
                if name == "syscalls":
                    loop_ms[runtime] = summarize([float(out) for _, out in got])
            by_runtime[runtime] = times
            c.destroy(box)
    ratios = None
    if {"runc", "runsc"} <= set(by_runtime):
        ratios = {
            "syscalls": loop_ms["runsc"]["p50"] / loop_ms["runc"]["p50"],
            "pytest": by_runtime["runsc"]["pytest"]["p50"] / by_runtime["runc"]["pytest"]["p50"],
        }
    return {
        "exec_client_ms": by_runtime,
        "syscall_loop_in_sandbox_ms": loop_ms,
        "runsc_over_runc_p50": ratios,
    }


def stop_reason(p99: float, baseline_p99: float, count: int, limit: int) -> str | None:
    """Why the density ramp ends at `count` sandboxes, or None to go on."""
    if p99 > 2 * baseline_p99:
        return "exec p99 passed 2x the baseline"
    return "reached --max" if count >= limit else None


def mem_available_mb() -> float | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024
    except OSError:
        pass
    return None  # not Linux: the containers are in a VM whose memory we can't read


def density(image: str, runtime: str, step: int, limit: int, probes: int) -> dict[str, Any]:
    """Idle density: sandboxes that do nothing, probed one exec at a time."""
    limits = Limits(mem_mb=512)
    steps: list[dict[str, Any]] = []
    boxes: list[str] = []
    stopped = None
    # Capacity above --max, so sandboxd's own limit is never what gets measured.
    with client(runtime, capacity=limit + 8) as (c, label):
        before = mem_available_mb()
        try:
            want = 1  # the baseline is a host with one sandbox
            while stopped is None:
                try:
                    while len(boxes) < want:
                        info = c.create(image, limits=limits, ttl_s=TTL_S, labels={"bench": label})
                        boxes.append(info.id)
                    # Spread the probes over old and new sandboxes.
                    every = max(1, len(boxes) // probes)
                    targets = itertools.islice(itertools.cycle(boxes[::every]), probes)
                    cmd = ["python3", "-c", "pass"]
                    ms = summarize([run_ok(c, b, cmd)[0] for b in targets])
                except Capacity as e:
                    raise SystemExit(f"invalid run, sandboxd's capacity was hit: {e}") from e
                except (SandboxdError, ExecFailed) as e:
                    stopped = f"the host failed: {e}"
                    break
                now = mem_available_mb()
                per_box = None if before is None or now is None else (before - now) / len(boxes)
                steps.append(
                    {"sandboxes": len(boxes), "exec_client_ms": ms, "mem_per_idle_mb": per_box}
                )
                print(f"  {len(boxes)} sandboxes: exec p99 {ms['p99']:.1f} ms", flush=True)
                stopped = stop_reason(ms["p99"], steps[0]["exec_client_ms"]["p99"], want, limit)
                want = min(want + step if want > 1 else step, limit)
        finally:
            for box in boxes:
                c.destroy(box)
    return {
        "kind": "idle sandboxes, one exec at a time",
        "mem_limit_mb": 512,
        "steps": steps,
        "stopped": stopped,
    }


def snapshots(image: str, runtime: str, sizes_mb: list[int], n: int) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    with client(runtime) as (c, label):
        for size in sizes_mb:
            limits = Limits(mem_mb=1024, disk_mb=2 * size + 64)
            take: list[float] = []
            restore: list[float] = []
            stored = 0
            for _ in range(n):
                box = c.create(image, limits=limits, ttl_s=TTL_S, labels={"bench": label}).id
                # Random data: the worst case for compression.
                run_ok(c, box, ["sh", "-c", f"head -c {size}M /dev/urandom > blob"])
                t0 = time.perf_counter()
                snap = c.snapshot(box)
                t1 = time.perf_counter()
                c.destroy(box)
                t2 = time.perf_counter()
                again = c.create(
                    image,
                    limits=limits,
                    ttl_s=TTL_S,
                    labels={"bench": label},
                    from_snapshot=snap.snapshot_id,
                )
                t3 = time.perf_counter()
                c.destroy(again.id)
                c.delete_snapshot(snap.snapshot_id)
                take.append((t1 - t0) * 1000)
                restore.append((t3 - t2) * 1000)
                stored = snap.size_bytes
            rows.append(
                {
                    "workspace_mb": size,
                    "stored_bytes": stored,
                    "snapshot_client_ms": summarize(take),
                    "create_from_snapshot_client_ms": summarize(restore),
                }
            )
            print(f"  {size} MiB: snapshot p50 {summarize(take)['p50']:.0f} ms", flush=True)
    return {"data": "random bytes", "sizes": rows}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--what", required=True, choices=["exec", "density", "snapshot"])
    ap.add_argument(
        "--runtimes",
        default=os.environ.get("ASBX_TEST_RUNTIME", "runc"),
        help="comma-separated; exec compares them, the others take one",
    )
    ap.add_argument("--image", default=os.environ.get("ASBX_TOY_IMAGE", "agentsandbox/toy:1"))
    ap.add_argument("--n", type=int, default=20, help="repeats per exec workload or size")
    ap.add_argument("--step", type=int, default=10, help="density: sandboxes added per step")
    ap.add_argument("--max", type=int, default=200, help="density: stop here at the latest")
    ap.add_argument("--probes", type=int, default=100, help="density: execs timed per step")
    ap.add_argument("--sizes-mb", default="1,10,100", help="snapshot: workspace sizes")
    ap.add_argument("--host-label", default="local-dev", help="e.g. 'ec2-c7i.4xlarge'")
    ap.add_argument("--no-write", action="store_true", help="smoke test: print, write no file")
    args = ap.parse_args(argv)
    runtimes = args.runtimes.split(",")
    if not set(runtimes) <= {"runc", "runsc"} or (args.what != "exec" and len(runtimes) != 1):
        ap.error("--runtimes: runc and/or runsc; density and snapshot take exactly one")

    env = environment(args.image, args.host_label)
    if not env["image_id"]:
        raise SystemExit(f"image {args.image} not present; run: make toy-image")
    subprocess.run(
        ["cargo", "build", "--release", "-q", "-p", "sandboxd"],  # noqa: S607
        cwd=REPO,
        check=True,
    )
    if args.what == "exec":
        measured = exec_overhead(args.image, runtimes, args.n)
    elif args.what == "density":
        measured = density(args.image, runtimes[0], args.step, args.max, args.probes)
    else:
        sizes = [int(s) for s in args.sizes_mb.split(",")]
        measured = snapshots(args.image, runtimes[0], sizes, args.n)

    result = {
        "schema_version": SCHEMA_VERSION,
        "benchmark": f"E3 {args.what} (SPEC §12.3)",
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "config": {k: v for k, v in vars(args).items() if k not in ("no_write", "host_label")},
        "environment": env,
        "isolated": "runc" not in runtimes,  # runc is not an isolation boundary (ADR 0001)
        "leaked_sandboxes": 0,  # `client` exits before this if any were
        "result": measured,
    }
    if args.no_write:
        print(json.dumps(measured, indent=2))
        print("--no-write: no results file written")
        return
    RESULTS.mkdir(parents=True, exist_ok=True)
    tag = f"{args.what}-{'-'.join(runtimes)}"
    path = output_path(env["git_commit"], tag, "sandbox-perf")
    path.write_text(json.dumps(result, indent=2) + "\n")
    print(f"wrote {path.relative_to(REPO)}")


if __name__ == "__main__":
    main()
