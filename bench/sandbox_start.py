"""E3: sandbox start latency through sandboxd, cold or from a warm pool (SPEC §12.3, M1/M3).

Closed loop: `--concurrency` workers each create → destroy until N creates are done, after a
warmup. Each worker waits for its own request, so the offered load adapts to the daemon and
coordinated omission doesn't apply; latencies are per create, throughput is reported too.

With `--pool`, the private daemon keeps a warm pool for the image (target = concurrency by
default) and each run starts from a full pool. Hits and misses are reported separately: a miss
is a cold create, so the mix is part of the result.

    make bench NAME=sandbox_start            # builds release sandboxd, starts it, 3 x 200
    uv run python sandbox_start.py --pool --concurrency 16 --n 1000
    uv run python sandbox_start.py --socket /tmp/asbx/sandboxd.sock   # use a running daemon

Writes bench/results/sandbox-start-<YYYYMMDD>-<shortsha>.json (never overwrites a file).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agentsandbox.client import SandboxdClient, TransportError

REPO = Path(__file__).resolve().parents[1]
RESULTS = REPO / "bench" / "results"
SCHEMA_VERSION = 1


def sh(*cmd: str) -> str:
    """Run a command and return stripped stdout, or '' if it fails."""
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, check=False, cwd=REPO)  # noqa: S603 - fixed argv from this script
    except FileNotFoundError:
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def percentile(xs: list[float], p: float) -> float:
    """Linear-interpolation percentile (same as numpy's default)."""
    s = sorted(xs)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * p / 100
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def summarize(xs: list[float]) -> dict[str, float]:
    return {
        "n": len(xs),
        "min": min(xs),
        "p50": percentile(xs, 50),
        "p90": percentile(xs, 90),
        "p99": percentile(xs, 99),
        "max": max(xs),
        "mean": statistics.fmean(xs),
        "stdev": statistics.stdev(xs) if len(xs) > 1 else 0.0,
    }


def cpu_model() -> str:
    if sys.platform == "darwin":
        return sh("sysctl", "-n", "machdep.cpu.brand_string")
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor()


def environment(image: str, host_label: str) -> dict[str, Any]:
    docker_info = sh("docker", "info", "--format", "{{json .}}")
    info: dict[str, Any] = json.loads(docker_info) if docker_info else {}
    return {
        "git_commit": sh("git", "rev-parse", "HEAD"),
        "git_dirty": bool(sh("git", "status", "--porcelain", "--untracked-files=no")),
        "host_label": host_label,
        "os": platform.system(),
        "os_release": platform.release(),
        "arch": platform.machine(),
        "cpu_model": cpu_model(),
        "cpu_count": os.cpu_count(),
        "python": platform.python_version(),
        "rustc": sh("rustc", "--version"),
        "docker": {
            "server_version": info.get("ServerVersion"),
            "operating_system": info.get("OperatingSystem"),
            "kernel": info.get("KernelVersion"),
            "cgroup_version": info.get("CgroupVersion"),
            "storage_driver": info.get("Driver"),
            "default_runtime": info.get("DefaultRuntime"),
            "ncpu": info.get("NCPU"),
            "mem_total_bytes": info.get("MemTotal"),
        },
        "image": image,
        # sandboxd's workspace storage (ADR 0005); the daemons these scripts start inherit it.
        "workspace": os.environ.get("ASBX_WORKSPACE", "volume"),
        "image_id": sh("docker", "image", "inspect", image, "--format", "{{.Id}}"),
    }


@contextmanager
def daemon(
    binary: Path, runtime: str, instance: str, pool: str | None, capacity: int = 256
) -> Iterator[str]:
    """Start a private sandboxd on a temporary socket, on an explicit runtime, optionally with
    one warm pool. Capacity is raised so it never limits the benchmark."""
    tmp = tempfile.mkdtemp(prefix="asbx-bench-", dir="/tmp")  # noqa: S108 - short socket path
    sock = os.path.join(tmp, "sd.sock")
    env = {
        **os.environ,
        "ASBX_LISTEN": f"unix://{sock}",
        "ASBX_LOG": "error",
        "ASBX_RUNTIME": runtime,
        # Own instance: startup reconciliation only removes this daemon's leftovers, never
        # another sandboxd's sandboxes on the same Docker (ADR 0011).
        "ASBX_INSTANCE": instance,
        "ASBX_CAPACITY_SANDBOXES": str(capacity),
        "ASBX_CAPACITY_MEM_MB": str(1024 * 1024),
        "ASBX_CAPACITY_DISK_MB": str(1024 * 1024),
        "ASBX_CAPACITY_THREADS": str(1024 * 1024),
    }
    env["ASBX_SNAPSHOT_DIR"] = os.path.join(tmp, "snapshots")  # removed with the daemon
    if pool:
        env["ASBX_POOLS"] = pool
    proc = subprocess.Popen([str(binary)], env=env)  # noqa: S603 - our own binary
    try:
        deadline = time.monotonic() + 15
        while True:
            try:
                with SandboxdClient(sock, timeout=2) as c:
                    c.health()
                break
            except TransportError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise SystemExit("sandboxd did not start") from None
                time.sleep(0.05)
        yield sock
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        shutil.rmtree(tmp, ignore_errors=True)


# create ms (client), start_ms (server), destroy ms, source
Sample = tuple[float, float, float, str]


def closed_loop(
    cycle: Callable[[], Sample], total: int, concurrency: int
) -> tuple[list[Sample], float]:
    """Run `cycle` `total` times on `concurrency` workers; return samples and wall seconds."""
    lock = threading.Lock()
    left = [total]
    out: list[Sample] = []

    def worker() -> None:
        while True:
            with lock:
                if left[0] == 0:
                    return
                left[0] -= 1
            s = cycle()
            with lock:
                out.append(s)

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        for f in [ex.submit(worker) for _ in range(concurrency)]:
            f.result()  # re-raise a worker's error
    return out, time.perf_counter() - t0


def wait_pool_full(c: SandboxdClient, timeout_s: float = 300) -> None:
    deadline = time.monotonic() + timeout_s
    while True:
        pools = c.pool_stats()["pools"]
        if all(p["ready"] >= p["target"] and p["creating"] == 0 for p in pools):
            return
        if time.monotonic() > deadline:
            raise SystemExit(f"pool did not fill: {pools}")
        time.sleep(0.2)


def one_run(
    c: SandboxdClient,
    image: str,
    n: int,
    warmup: int,
    label: str,
    concurrency: int,
    pooled: bool,
    think_s: float = 0.0,
) -> dict[str, Any]:
    labels = {"bench": label}

    def cycle() -> Sample:
        t0 = time.perf_counter()
        info = c.create(image, labels=labels)
        t1 = time.perf_counter()
        c.destroy(info.id)
        t2 = time.perf_counter()
        if not pooled:
            assert info.source == "cold", info
        time.sleep(think_s)  # the pool refills while the caller "thinks"
        return (t1 - t0) * 1000, float(info.start_ms), (t2 - t1) * 1000, info.source

    closed_loop(cycle, warmup, concurrency)
    if pooled:
        wait_pool_full(c)  # every run starts from a full pool
    samples, wall_s = closed_loop(cycle, n, concurrency)
    client_ms = [s[0] for s in samples]
    server_ms = [s[1] for s in samples]
    destroy_ms = [s[2] for s in samples]
    sources = [s[3] for s in samples]
    summary: dict[str, Any] = {
        "create_client_ms": summarize(client_ms),
        "create_server_start_ms": summarize(server_ms),
        "destroy_client_ms": summarize(destroy_ms),
        "creates_per_s": n / wall_s,
        "sources": {src: sources.count(src) for src in sorted(set(sources))},
    }
    if pooled:
        summary["hit_rate"] = sources.count("pool") / n
        for src in ("pool", "cold"):
            xs = [ms for ms, s in zip(client_ms, sources, strict=True) if s == src]
            if xs:
                summary[f"create_client_ms_{src}"] = summarize(xs)
    return {
        "summary": summary,
        "samples": {
            "create_client_ms": client_ms,
            "create_server_start_ms": server_ms,
            "destroy_client_ms": destroy_ms,
            "source": sources,
        },
    }


def leaked(label: str, instance: str | None) -> list[str]:
    """Sandboxes this run left: by its label, and (private daemon) anything of its instance,
    idle pool entries included."""
    ids = set(sh("docker", "ps", "-aq", "--filter", f"label=asbx.user.bench={label}").split())
    if instance:
        ids |= set(sh("docker", "ps", "-aq", "--filter", f"label=asbx.instance={instance}").split())
    return sorted(ids)


def output_path(sha: str, tag: str, name: str = "sandbox-start") -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%d")
    base = RESULTS / f"{name}-{tag}-{stamp}-{sha[:7] or 'nogit'}"
    path, i = base.with_suffix(".json"), 2
    while path.exists():  # results are never overwritten
        path = Path(f"{base}-{i}.json")
        i += 1
    return path


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--socket", help="use an already running sandboxd instead of starting one")
    ap.add_argument("--image", default="python:3.12-slim")
    ap.add_argument("--n", type=int, default=200, help="measured creates per run")
    ap.add_argument("--warmup", type=int, default=10)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--host-label", default="local-dev", help="e.g. 'ec2-c7i.4xlarge'")
    ap.add_argument(
        "--runtime",
        choices=["runsc", "runc"],
        default=os.environ.get("ASBX_TEST_RUNTIME", "runc"),
        help="container runtime for the private sandboxd (make bench passes RUNTIME)",
    )
    ap.add_argument("--concurrency", type=int, default=1, help="closed-loop workers")
    ap.add_argument("--pool", action="store_true", help="private daemon with a warm pool")
    ap.add_argument("--pool-target", type=int, help="idle entries to keep (default: concurrency)")
    ap.add_argument("--pool-max", type=int, help="pool max size (default: 2 x target)")
    ap.add_argument(
        "--think-ms",
        type=float,
        default=0.0,
        help="pause after each destroy, so the pool refills as it would between real calls",
    )
    ap.add_argument("--no-write", action="store_true", help="smoke test: print, write no file")
    args = ap.parse_args()
    if args.pool and args.socket:
        raise SystemExit("--pool needs the private daemon (no --socket)")
    if args.concurrency < 1:
        raise SystemExit("--concurrency must be >= 1")
    target = args.pool_target or args.concurrency
    pool_max = args.pool_max or 2 * target
    pool = f"image={args.image},target={target},max={pool_max}" if args.pool else None
    instance = None if args.socket else f"bench-{uuid.uuid4().hex[:12]}"

    if not sh("docker", "image", "inspect", args.image, "--format", "{{.Id}}"):
        raise SystemExit(f"image {args.image} not present; run: docker pull {args.image}")

    env = environment(args.image, args.host_label)
    label = uuid.uuid4().hex[:12]

    @contextmanager
    def socket() -> Iterator[str]:
        if args.socket:
            yield args.socket
            return
        subprocess.run(
            ["cargo", "build", "--release", "-q", "-p", "sandboxd"],  # noqa: S607
            cwd=REPO,
            check=True,
        )
        assert instance is not None
        with daemon(REPO / "target" / "release" / "sandboxd", args.runtime, instance, pool) as s:
            yield s

    runs: list[dict[str, Any]] = []
    with socket() as sock, SandboxdClient(sock, timeout=60) as c:
        health = c.health()
        for r in range(args.runs):
            print(
                f"run {r + 1}/{args.runs}: {args.warmup} warmup + {args.n} creates "
                f"at concurrency {args.concurrency} ...",
                flush=True,
            )
            runs.append(
                one_run(
                    c,
                    args.image,
                    args.n,
                    args.warmup,
                    label,
                    args.concurrency,
                    args.pool,
                    args.think_ms / 1000,
                )
            )
            rs = runs[-1]["summary"]
            s = rs["create_client_ms"]
            hit = f"  hit_rate={rs['hit_rate']:.3f}" if args.pool else ""
            print(
                f"  create p50={s['p50']:.1f} ms  p99={s['p99']:.1f} ms  "
                f"{rs['creates_per_s']:.1f}/s{hit}",
                flush=True,
            )

    left = leaked(label, instance)  # after the private daemon's graceful shutdown
    p50s = [r["summary"]["create_client_ms"]["p50"] for r in runs]
    median_idx = sorted(range(len(runs)), key=lambda i: p50s[i])[len(runs) // 2]
    result = {
        "schema_version": SCHEMA_VERSION,
        "benchmark": "sandbox-start",
        "description": "sandbox create latency via sandboxd (create -> destroy, closed loop)",
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "config": {
            "image": args.image,
            "n_per_run": args.n,
            "warmup_per_run": args.warmup,
            "runs": args.runs,
            "concurrency": args.concurrency,
            "loop": "closed",
            "think_ms": args.think_ms,
            "limits": "sandboxd defaults",
            "source": "pool" if args.pool else "cold",
            "pool": {"target": target, "max": pool_max} if args.pool else None,
        },
        "sandboxd": {
            "version": health.version,
            "runtime": health.runtime,
            "isolated": health.isolated,
        },
        "environment": env,
        "leaked_sandboxes": len(left),
        "median_run_index": median_idx,
        "median_run_summary": runs[median_idx]["summary"],
        "spread": {
            "create_client_p50_ms": {"min": min(p50s), "max": max(p50s)},
            "create_client_p99_ms": {
                "min": min(r["summary"]["create_client_ms"]["p99"] for r in runs),
                "max": max(r["summary"]["create_client_ms"]["p99"] for r in runs),
            },
        },
        "runs": runs,
    }
    if not health.isolated:
        result["note"] = "runtime is runc: NOT an isolation boundary (dev measurement, ADR 0001)"

    m = result["median_run_summary"]["create_client_ms"]
    print(
        f"median run: create p50={m['p50']:.1f} ms p99={m['p99']:.1f} ms "
        f"(runtime={health.runtime}, leaked={len(left)})"
    )
    if args.no_write:
        print("--no-write: no results file written")
    else:
        RESULTS.mkdir(parents=True, exist_ok=True)
        tag = f"{'pool' if args.pool else 'cold'}-{health.runtime}-c{args.concurrency}"
        path = output_path(env["git_commit"], tag)
        path.write_text(json.dumps(result, indent=2) + "\n")
        print(f"wrote {path.relative_to(REPO)}")
    if left:
        raise SystemExit(f"LEAKED {len(left)} sandboxes: {left}")


if __name__ == "__main__":
    main()
