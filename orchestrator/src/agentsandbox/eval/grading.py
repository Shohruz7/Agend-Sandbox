"""Grade predictions with the official SWE-bench harness (ADR 0009). Ours is only the adapter:
it writes the predictions, runs the pinned harness and reads its report.

The harness runs untrusted patches outside sandboxd, with network. So this runs only on a
throwaway host, and the harness gets none of our environment (no API keys).
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from agentsandbox.eval.swebench import DATASET_FILE

HARNESS = "swebench==5.0.2"
NAME = "agentsandbox"  # the harness calls it the model's name; ours is in the run's summary
PREDICTIONS, GRADES = "predictions.jsonl", "grades.json"
_KEEP_ENV = ("PATH", "HOME", "DOCKER_HOST")
_APPLY_FAILED = ">>>>> Patch Apply Failed"


@dataclass(frozen=True)
class Grade:
    """`status`: resolved, unresolved, empty, apply_failed, timeout, or error (the harness couldn't
    grade it). Everything but `resolved` counts as a failure."""

    status: str
    reason: str | None = None  # the harness's guess at an infrastructure failure
    fail_to_pass_failed: tuple[str, ...] = ()
    pass_to_pass_failed: tuple[str, ...] = ()


Harness = Callable[[Path, Sequence[str], str, Path], None]


def write_predictions(out: Path, patches: Iterable[tuple[str, str]]) -> Path:
    path, tmp = out / PREDICTIONS, out / f"{PREDICTIONS}.tmp"
    tmp.write_text(
        "".join(
            json.dumps({"instance_id": i, "model_name_or_path": NAME, "model_patch": p}) + "\n"
            for i, p in patches
        )
    )
    tmp.replace(path)
    return path


def run_harness(predictions: Path, ids: Sequence[str], run_id: str, work: Path) -> None:
    cmd = ["uv", "run", "--no-project", "-p", "3.12", "--with", HARNESS, "python", "-m"]
    cmd += ["swebench.harness.run_evaluation", "-d", str(DATASET_FILE), "-id", run_id]
    cmd += ["-p", str(predictions), "--max_workers", "2", "-i", *ids]
    env = {k: os.environ[k] for k in _KEEP_ENV if k in os.environ}
    subprocess.run(cmd, cwd=work, env=env, check=True)  # noqa: S603


def read_report(work: Path, run_id: str, ids: Sequence[str]) -> dict[str, Grade]:
    report = json.loads((work / f"{NAME}.{run_id}.json").read_text())
    reasons = report.get("failure_reasons", {})
    return {i: _grade(work, run_id, i, report, reasons.get(i)) for i in ids}


def _grade(work: Path, run_id: str, task_id: str, report: Any, reason: str | None) -> Grade:
    if task_id in report["empty_patch_ids"]:
        return Grade("empty")
    logs = work / "logs" / "run_evaluation" / run_id / NAME / task_id
    if task_id in report["resolved_ids"]:
        return Grade("resolved")
    if task_id in report["unresolved_ids"]:
        tests = json.loads((logs / "report.json").read_text())[task_id].get("tests_status", {})
        f2p, p2p = (tests.get(k, {}).get("failure", ()) for k in ("FAIL_TO_PASS", "PASS_TO_PASS"))
        return Grade("unresolved", reason, tuple(f2p), tuple(p2p))
    log = logs / "run_instance.log"
    if log.is_file() and _APPLY_FAILED in log.read_text(errors="replace"):
        return Grade("apply_failed")
    if reason == "tests_timed_out":  # the harness reports nothing then; mostly the patch
        return Grade("timeout", reason)
    return Grade("error", reason or "the harness reported no result")


def _tuple(v: Any) -> Any:
    return tuple(v) if isinstance(v, list) else v


def grade(
    run_dir: Path, ids: Sequence[str], run_id: str, *, harness: Harness = run_harness
) -> dict[str, Grade]:
    """Every id gets a grade. A harness failure is tried once more. Started again after a
    crash, the harness skips what it has already graded; a finished grading is reused."""
    done = run_dir / GRADES
    saved = json.loads(done.read_text()) if done.is_file() else {}
    if set(ids) <= set(saved):  # not after `--confirm` has added tasks
        return {i: Grade(**{k: _tuple(v) for k, v in saved[i].items()}) for i in ids}
    run_dir = run_dir.resolve()
    predictions = run_dir / PREDICTIONS
    harness(predictions, ids, run_id, run_dir)
    grades = read_report(run_dir, run_id, ids)
    report = json.loads((run_dir / f"{NAME}.{run_id}.json").read_text())
    infra = set(report.get("infra_failure_ids", ()))
    again = [i for i in ids if grades[i].status == "error" or i in infra]
    if again:
        harness(predictions, again, f"{run_id}-retry", run_dir)
        grades |= read_report(run_dir, f"{run_id}-retry", again)
    tmp = done.with_suffix(".tmp")
    tmp.write_text(json.dumps({i: asdict(g) for i, g in grades.items()}, indent=1))
    tmp.replace(done)
    return grades
