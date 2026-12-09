"""E3 (partial): cold sandbox start latency through sandboxd (SPEC §12.3, task M1).

Closed loop at concurrency 1: create → destroy, N times, after a warmup. With one request
in flight at a time there is no queueing, so coordinated omission doesn't apply.

    make bench NAME=sandbox_start            # builds release sandboxd, starts it, 3 x 200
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
import time
import uuid
from collections.abc import Iterator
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
        "image_id": sh("docker", "image", "inspect", image, "--format", "{{.Id}}"),
    }


@contextmanager
def daemon(binary: Path, runtime: str) -> Iterator[str]:
    """Start a private sandboxd on a temporary socket, on an explicit runtime."""
    tmp = tempfile.mkdtemp(prefix="asbx-bench-", dir="/tmp")  # noqa: S108 - short socket path
    sock = os.path.join(tmp, "sd.sock")
    env = {
        **os.environ,
        "ASBX_LISTEN": f"unix://{sock}",
        "ASBX_LOG": "error",
        "ASBX_RUNTIME": runtime,
        # Own instance: startup reconciliation only removes this daemon's leftovers, never
        # another sandboxd's sandboxes on the same Docker (ADR 0011).
        "ASBX_INSTANCE": f"bench-{uuid.uuid4().hex[:12]}",
    }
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


def one_run(c: SandboxdClient, image: str, n: int, warmup: int, label: str) -> dict[str, Any]:
    labels = {"bench": label}
    for _ in range(warmup):
        c.destroy(c.create(image, labels=labels).id)
    client_ms: list[float] = []
    server_ms: list[float] = []
    destroy_ms: list[float] = []
    for _ in range(n):
        t0 = time.perf_counter()
        info = c.create(image, labels=labels)
        t1 = time.perf_counter()
        c.destroy(info.id)
        t2 = time.perf_counter()
        assert info.source == "cold", info
        client_ms.append((t1 - t0) * 1000)
        server_ms.append(float(info.start_ms))
        destroy_ms.append((t2 - t1) * 1000)
    return {
        "summary": {
            "create_client_ms": summarize(client_ms),
            "create_server_start_ms": summarize(server_ms),
            "destroy_client_ms": summarize(destroy_ms),
        },
        "samples": {
            "create_client_ms": client_ms,
            "create_server_start_ms": server_ms,
            "destroy_client_ms": destroy_ms,
        },
    }


def leaked(label: str) -> list[str]:
    out = sh(
        "docker",
        "ps",
        "-aq",
        "--filter",
        "label=asbx.managed=true",
        "--filter",
        f"label=asbx.user.bench={label}",
    )
    return out.split()


def output_path(sha: str) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%d")
    base = RESULTS / f"sandbox-start-{stamp}-{sha[:7] or 'nogit'}"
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
    ap.add_argument("--no-write", action="store_true", help="smoke test: print, write no file")
    args = ap.parse_args()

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
        with daemon(REPO / "target" / "release" / "sandboxd", args.runtime) as s:
            yield s

    runs: list[dict[str, Any]] = []
    with socket() as sock, SandboxdClient(sock, timeout=60) as c:
        health = c.health()
        for r in range(args.runs):
            print(
                f"run {r + 1}/{args.runs}: {args.warmup} warmup + {args.n} creates ...", flush=True
            )
            runs.append(one_run(c, args.image, args.n, args.warmup, label))
            s = runs[-1]["summary"]["create_client_ms"]
            print(f"  create p50={s['p50']:.1f} ms  p99={s['p99']:.1f} ms", flush=True)

    left = leaked(label)
    p50s = [r["summary"]["create_client_ms"]["p50"] for r in runs]
    median_idx = sorted(range(len(runs)), key=lambda i: p50s[i])[len(runs) // 2]
    result = {
        "schema_version": SCHEMA_VERSION,
        "benchmark": "sandbox-start",
        "description": "cold sandbox create latency via sandboxd (create -> destroy, closed loop)",
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "config": {
            "image": args.image,
            "n_per_run": args.n,
            "warmup_per_run": args.warmup,
            "runs": args.runs,
            "concurrency": 1,
            "loop": "closed",
            "limits": "sandboxd defaults",
            "source": "cold",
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
        path = output_path(env["git_commit"])
        path.write_text(json.dumps(result, indent=2) + "\n")
        print(f"wrote {path.relative_to(REPO)}")
    if left:
        raise SystemExit(f"LEAKED {len(left)} sandboxes: {left}")


if __name__ == "__main__":
    main()
