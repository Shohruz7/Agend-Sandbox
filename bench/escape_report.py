"""Escape suite report (SPEC §6.2, E5): run the attacks, print N/N contained, write the result.

Runs `cargo test -p sandboxd --test escape` on one runtime, collects each attack's evidence
(the tests append it to $ASBX_ESCAPE_EVIDENCE), and joins it with the test results. An attack
counts as contained only if its test passed AND it recorded evidence.

  make escape                  # print only (RUNTIME=runc|runsc)
  make escape-report           # also write bench/results/escape-<runtime>-<date>-<sha>.json

Results files are written only by this script and never edited by hand.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sandbox_start import REPO, RESULTS, environment, sh

SCHEMA_VERSION = 1
IMAGE = os.environ.get("ASBX_TEST_IMAGE", "python:3.12-slim")
VM = "asbx-gvisor"

# SPEC §6.2, in order. Test names in sandboxd/tests/escape/main.rs are these ids.
ATTACKS = [
    "outbound_tcp",
    "dns",
    "fork_bomb",
    "memory_hog",
    "disk_fill",
    "cpu_hog",
    "host_paths",
    "write_outside_workspace",
    "setuid",
    "proc_sys",
    "other_sandbox_procs",
    "docker_socket",
]

_RESULT_LINE = re.compile(r"^test (\w+) \.\.\. (ok|FAILED|ignored)\s*$", re.MULTILINE)
_FAILURE_HEADER = re.compile(r"^---- (\w+) stdout ----$", re.MULTILINE)


def parse_results(output: str) -> dict[str, str]:
    """Per-test outcome from cargo's libtest output: ok | FAILED | ignored."""
    return {m.group(1): m.group(2) for m in _RESULT_LINE.finditer(output)}


def parse_failures(output: str) -> dict[str, str]:
    """Failure message per failed test (the panic text from libtest's `---- x stdout ----`)."""
    out: dict[str, str] = {}
    heads = list(_FAILURE_HEADER.finditer(output))
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(output)
        body = output[m.end() : end]
        body = body.split("\nfailures:\n", 1)[0]
        out[m.group(1)] = body.strip()[:2000]
    return out


def parse_evidence(lines: list[str]) -> dict[str, Any]:
    """Evidence per attack id from the JSON lines the tests wrote."""
    ev: dict[str, Any] = {}
    for line in lines:
        if line.strip():
            rec = json.loads(line)
            ev[rec["id"]] = rec["evidence"]
    return ev


def build_report(
    runtime: str,
    results: dict[str, str],
    evidence: dict[str, Any],
    failures: dict[str, str],
) -> dict[str, Any]:
    """The per-attack table. Contained = the test passed and recorded its evidence."""
    attacks = []
    for a in ATTACKS:
        status = results.get(a, "not run")
        contained = status == "ok" and a in evidence
        row: dict[str, Any] = {"id": a, "contained": contained, "test": status}
        if contained:
            row["evidence"] = evidence[a]
        else:
            row["failure"] = failures.get(
                a, "passed without recording evidence" if status == "ok" else status
            )
        attacks.append(row)
    n = sum(r["contained"] for r in attacks)
    return {
        "suite": "escape",
        "runtime": runtime,
        "isolated": runtime == "runsc",
        "contained": n,
        "total": len(ATTACKS),
        "summary": f"{n}/{len(ATTACKS)} contained (runtime={runtime})",
        "attacks": attacks,
    }


def runsc_version() -> str:
    """`runsc --version` where Docker runs: locally on Linux, in the Lima VM on a Mac."""
    v = sh("runsc", "--version")
    if not v and sys.platform == "darwin":
        v = sh("limactl", "shell", VM, "runsc", "--version")
    return v.splitlines()[0] if v else ""


def docker_host_for(runtime: str) -> str | None:
    """Mirror the Makefile: on a Mac, runsc means the Lima VM's Docker."""
    if runtime == "runsc" and sys.platform == "darwin":
        return f"unix://{Path.home()}/.lima/{VM}/sock/docker.sock"
    return os.environ.get("DOCKER_HOST")


def output_path(runtime: str, sha: str) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%d")
    base = RESULTS / f"escape-{runtime}-{stamp}-{sha[:7] or 'nogit'}"
    path, i = base.with_suffix(".json"), 2
    while path.exists():  # results are never overwritten
        path = Path(f"{base}-{i}.json")
        i += 1
    return path


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument(
        "--runtime",
        choices=["runsc", "runc"],
        default=os.environ.get("ASBX_TEST_RUNTIME", "runc"),
    )
    ap.add_argument("--host-label", default="local-dev", help="e.g. 'gha-ubuntu-x86'")
    ap.add_argument("--no-write", action="store_true", help="print only, write no file")
    args = ap.parse_args()

    env = dict(os.environ)
    env.update(ASBX_TEST_RUNTIME=args.runtime, ASBX_REQUIRE_DOCKER="1")
    host = docker_host_for(args.runtime)
    if host:
        env["DOCKER_HOST"] = host
        os.environ["DOCKER_HOST"] = host  # for the environment() docker queries below

    with tempfile.TemporaryDirectory(prefix="asbx-escape-") as tmp:
        ev_path = Path(tmp) / "evidence.jsonl"
        env["ASBX_ESCAPE_EVIDENCE"] = str(ev_path)
        cmd = ["cargo", "test", "-p", "sandboxd", "--test", "escape", "--no-fail-fast"]
        t0 = time.monotonic()
        run = subprocess.run(cmd, env=env, cwd=REPO, capture_output=True, text=True, check=False)  # noqa: S603 - fixed argv
        duration_s = round(time.monotonic() - t0, 1)
        output = run.stdout + "\n" + run.stderr
        lines = ev_path.read_text().splitlines() if ev_path.exists() else []

    results = parse_results(output)
    if not results:
        sys.stdout.write(output[-4000:])
        raise SystemExit("escape suite did not run (build error or Docker unreachable?)")
    report = build_report(args.runtime, results, parse_evidence(lines), parse_failures(output))

    for r in report["attacks"]:
        mark = "contained" if r["contained"] else "NOT CONTAINED"
        print(f"  {r['id']:<26} {mark}")
    print(report["summary"])

    if args.no_write:
        print("--no-write: no results file written")
    else:
        result = {
            "schema_version": SCHEMA_VERSION,
            "benchmark": "escape",
            "description": "escape suite: real attacks from inside a sandbox (SPEC §6.2)",
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
            **report,
            "duration_s": duration_s,
            "environment": {
                **environment(IMAGE, args.host_label),
                "runsc_version": runsc_version() if args.runtime == "runsc" else None,
                "docker_host": "lima-vm" if host and "lima" in host else "local",
                "client_os": platform.system(),
            },
        }
        if args.runtime == "runc":
            result["note"] = "runtime is runc: NOT an isolation boundary (dev baseline, ADR 0001)"
        RESULTS.mkdir(parents=True, exist_ok=True)
        path = output_path(args.runtime, result["environment"]["git_commit"])
        path.write_text(json.dumps(result, indent=2) + "\n")
        print(f"wrote {path.relative_to(REPO)}")

    if report["contained"] != report["total"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
