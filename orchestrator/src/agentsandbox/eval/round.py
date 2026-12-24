"""The steps of one round on GitHub runners (ADR 0012): one job per (config, task).

    matrix   the jobs, the grading groups, and the most the round can cost
    check    did this job give a result? If not, it may be re-run once
    scan     is there a key in the files about to be uploaded?
    grade    grade one group's patches (no key on this machine)
    merge    one results file per config; refuses incomplete or mixed rounds

A job's directory is `eval run`'s run directory plus `job.json` ({config, task, attempt}).
Files are found by `job.json`, whatever folders the artifacts were downloaded into.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from agentsandbox.eval.grading import GRADES, HARNESS, PREDICTIONS, grade
from agentsandbox.eval.report import html, results
from agentsandbox.eval.subset import UNUSABLE
from agentsandbox.eval.swebench import subset_ids
from agentsandbox.toy.runner import write_results_doc
from agentsandbox.workflow.budgets import Budgets
from agentsandbox.workflow.pipeline import config_names

JOB = "job.json"
CAP_USD = Budgets().cost_usd  # per job; a lower one is the same for every config (ADR 0012)
GRADE_GROUPS = 10
RETRYABLE = ("error:model", "error:sandbox")
_KEY_SHAPED = re.compile(rb"sk-[A-Za-z0-9_-]{16,}")


class RoundError(RuntimeError):
    pass


def matrix(
    configs: str, tasks: str, *, cap: float = CAP_USD, max_total: float = math.inf
) -> dict[str, Any]:
    """Jobs ordered by task, then config, so the configs run interleaved. Refuses a round
    whose jobs could together spend more than `max_total`."""
    known, subset = config_names(), subset_ids()
    names = known if configs == "all" else configs.split(",")
    ids = subset if tasks == "all" else tasks.split(",")
    for what, got, allowed in (("config", names, known), ("task", ids, subset)):
        if bad := [x for x in got if x not in allowed]:
            raise RoundError(f"unknown {what}: {', '.join(map(repr, bad))}")
        if len(set(got)) != len(got):
            raise RoundError(f"the same {what} is named twice")
    if not 0 < cap <= CAP_USD:
        raise RoundError(f"the cap per job must be above 0 and at most ${CAP_USD:.2f}")
    if (worst := len(names) * len(ids) * cap) > max_total + 1e-9:
        raise RoundError(f"the round could cost ${worst:.2f}, over the limit of ${max_total:.2f}")
    groups = min(GRADE_GROUPS, len(ids))
    return {
        "jobs": [{"config": c, "task": t} for t in ids for c in names],
        "groups": [",".join(ids[i::groups]) for i in range(groups)],
        "cap": cap,
        "configs": ",".join(names),
        "tasks": ",".join(ids),
    }


def _load(path: Path) -> Any:
    return json.loads(path.read_text())


def _record(job_dir: Path) -> dict[str, Any] | None:
    """The job's one finished task, if it got that far."""
    path = job_dir / "summary.json"
    records = _load(path)["records"] if path.is_file() else []
    return records[0] if records else None


def check(job_dir: Path) -> None:
    record = _record(job_dir)
    if record is None:
        raise RoundError("the task has no result")
    if record["coder"]["outcome"] in RETRYABLE:
        raise RoundError(f"the task ended {record['coder']['outcome']}")


def scan(directory: Path, key: str) -> list[Path]:
    """Files holding the key, or text shaped like one."""
    found = []
    for path in sorted(p for p in directory.rglob("*") if p.is_file()):
        data = path.read_bytes()
        if (key and key.encode() in data) or _KEY_SHAPED.search(data):
            found.append(path)
    return found


def _jobs(root: Path) -> list[tuple[dict[str, Any], Path]]:
    return [(_load(p), p.parent) for p in sorted(root.rglob(JOB))]


def _prune() -> None:
    subprocess.run(["docker", "image", "prune", "-af"], check=True, capture_output=True)  # noqa: S607


def grade_group(
    root: Path,
    ids: Sequence[str],
    out: Path,
    *,
    grader: Callable[..., Mapping[str, Any]] = grade,
    after_task: Callable[[], None] = _prune,
) -> None:
    """Grade every job of these tasks, one task at a time so the images fit the disk.
    Writes `<out>/<job>/{job.json,grades.json}`."""
    jobs = _jobs(root)
    for task in ids:
        for job, job_dir in jobs:
            path = job_dir / PREDICTIONS
            if job["task"] != task or not path.is_file() or not path.read_text().strip():
                continue
            name = f"{job['config']}.{task}.{job['attempt']}"
            grades = grader(job_dir, [task], name)
            (out / name).mkdir(parents=True, exist_ok=True)
            shutil.copy(job_dir / JOB, out / name / JOB)
            (out / name / GRADES).write_text(json.dumps({i: asdict(g) for i, g in grades.items()}))
        after_task()


def _choose(
    attempts: Mapping[int, Path], last: int, cap: float, where: str
) -> tuple[Path, float, bool]:
    """The job directory whose result stands, the spend of the others, and whether some of
    that is only an upper bound (an attempt that left no record counts as its full cap)."""
    with_result = [n for n in sorted(attempts) if _record(attempts[n]) is not None]
    if not with_result:
        raise RoundError(f"{where}: no result; re-run it")
    if len(with_result) > 2:
        raise RoundError(f"{where}: run {len(with_result)} times; only one re-run is allowed")
    first = _record(attempts[with_result[0]])
    assert first is not None
    if len(with_result) == 2 and first["coder"]["outcome"] not in RETRYABLE:
        raise RoundError(f"{where}: two final results; the first one could not be re-run")
    chosen = with_result[-1]
    lost, bound = 0.0, False
    for n in range(1, last + 1):
        if n == chosen:
            continue
        summary = attempts[n] / "summary.json" if n in attempts else None
        if summary is not None and summary.is_file():
            lost += _load(summary)["cost_usd"]
        elif n < chosen:  # it failed and left nothing
            lost, bound = lost + cap, bound or cap > 0
    return attempts[chosen], lost, bound


def _same(what: str, values: Iterable[Any], where: str) -> None:
    if len({json.dumps(v, sort_keys=True) for v in values}) > 1:
        raise RoundError(f"{where}: the jobs differ in {what}")


def merge(
    root: Path,
    configs: Sequence[str],
    tasks: Sequence[str],
    *,
    run_id: str,
    cap: float,
    out: Path,
) -> list[Path]:
    """One results file and one report per config, in `out`. Nothing is written unless every
    (config, task) has exactly one result that stands and all of them ran the same setup."""
    attempts: dict[tuple[str, str], dict[int, Path]] = {}
    grades: dict[tuple[str, str, int], Path] = {}
    for job, job_dir in _jobs(root):
        key = (job["config"], job["task"])
        if key[0] not in configs or key[1] not in tasks:
            raise RoundError(f"unexpected job {key[0]} {key[1]}")
        n = int(job["attempt"])
        if (job_dir / "plan.json").is_file() or not (job_dir / GRADES).is_file():
            if n in attempts.setdefault(key, {}):
                raise RoundError(f"{key[0]} {key[1]}: attempt {n} appears twice")
            attempts[key][n] = job_dir
        else:  # the grading job's copy
            grades[(*key, n)] = job_dir / GRADES

    chosen: dict[str, list[dict[str, Any]]] = {c: [] for c in configs}
    for config in configs:
        for task in tasks:
            where = f"{config} {task}"
            mine = attempts.get((config, task))
            if not mine:
                raise RoundError(f"{where}: no result; re-run it")
            job_dir, lost, bound = _choose(mine, max(mine), cap, where)
            n = next(k for k, v in mine.items() if v == job_dir)
            summary, plan = _load(job_dir / "summary.json"), _load(job_dir / "plan.json")
            record = summary["records"][0]
            if (summary["config"]["name"], record["coder"]["task_id"]) != (config, task):
                raise RoundError(f"{where}: the files are of another job")
            path = grades.get((config, task, n))
            if path is None:
                raise RoundError(f"{where}: not graded; re-run its grading job")
            line = _load(job_dir / PREDICTIONS)
            chosen[config].append(
                {
                    "summary": summary,
                    "plan": plan,
                    "record": record,
                    "grade": _load(path)[task],
                    "patch": line["model_patch"],
                    "lost": lost,
                    "bound": bound,
                }
            )

    every = [j for jobs in chosen.values() for j in jobs]
    for field in ("git_commit", "runtime", "prompts", "dataset"):
        _same(field, (j["plan"][field] for j in every), "the round")
    for field in ("model", "budgets"):
        _same(field, (j["summary"][field] for j in every), "the round")
    for i, task in enumerate(tasks):
        _same("images", (jobs[i]["plan"]["images"] for jobs in chosen.values()), task)
    for config, jobs in chosen.items():
        _same("config", (j["summary"]["config"] for j in jobs), config)

    out.mkdir(parents=True, exist_ok=True)
    written = []
    for jobs in chosen.values():
        first, plan = jobs[0]["summary"], jobs[0]["plan"]
        summary = {k: v for k, v in first.items() if k not in ("solved", "solved_count", "tasks")}
        summary |= {
            "run_id": run_id,
            "records": [j["record"] for j in jobs],
            "unfinished": [],
            "cost_usd": sum(j["summary"]["cost_usd"] for j in jobs),
            "trace_dir": "",
            "max_usd": cap * len(jobs),
        }
        res = results(
            summary,
            {t: j["grade"] for t, j in zip(tasks, jobs, strict=True)},
            {t: j["patch"] for t, j in zip(tasks, jobs, strict=True)},
        )
        doc = summary | {
            "run_git_commit": plan["git_commit"],
            "harness": HARNESS,
            "dataset": {**plan["dataset"], "replaced": dict(UNUSABLE)},
            "prompts": plan["prompts"],
            "planned_tasks": len(tasks),
            "images": {t: j["plan"]["images"][t] for t, j in zip(tasks, jobs, strict=True)},
            "lost_spend_usd": sum(j["lost"] for j in jobs),
            "lost_spend_is_upper_bound": any(j["bound"] for j in jobs),
            "pipeline_records": summary["records"],
            **res,
        }
        written.append(write_results_doc("swebench", doc, out))
        (out / f"{written[-1].stem}.html").write_text(html(summary, res))
    return written


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m agentsandbox.eval.round", allow_abbrev=False)
    sub = p.add_subparsers(dest="what", required=True)
    m = sub.add_parser("matrix", allow_abbrev=False)
    m.add_argument("--configs", required=True)
    m.add_argument("--tasks", required=True)
    m.add_argument("--cap", type=float, default=CAP_USD, help="USD per job")
    m.add_argument("--max-total", type=float, default=math.inf, help="USD for the round")
    for name in ("check", "scan"):
        sub.add_parser(name, allow_abbrev=False).add_argument("dir", type=Path)
    g = sub.add_parser("grade", allow_abbrev=False)
    g.add_argument("dir", type=Path)
    g.add_argument("--ids", required=True)
    g.add_argument("--out", type=Path, required=True)
    r = sub.add_parser("merge", allow_abbrev=False)
    r.add_argument("dir", type=Path)
    for name in ("--configs", "--tasks", "--run-id"):
        r.add_argument(name, required=True)
    r.add_argument("--cap", type=float, required=True, help="each job's cap; 0 for the fake model")
    r.add_argument("--out", type=Path, required=True)
    return p.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    a = parse_args(argv)
    try:
        if a.what == "matrix":
            doc = matrix(a.configs, a.tasks, cap=a.cap, max_total=a.max_total)
            # GitHub job outputs: `name=<json>` lines.
            for k, v in doc.items():
                print(f"{k}={json.dumps(v) if isinstance(v, list) else v}")
            print(
                f"jobs: {len(doc['jobs'])}, at most ${len(doc['jobs']) * a.cap:.2f} if paid",
                file=sys.stderr,
            )
        elif a.what == "check":
            check(a.dir)
        elif a.what == "scan":
            found = scan(a.dir, os.environ.get("DEEPSEEK_API_KEY", ""))
            if found:
                raise RoundError(f"a key or key-shaped text in: {', '.join(map(str, found))}")
        elif a.what == "grade":
            grade_group(a.dir, a.ids.split(","), a.out)
        else:
            for path in merge(
                a.dir,
                a.configs.split(","),
                a.tasks.split(","),
                run_id=a.run_id,
                cap=a.cap,
                out=a.out,
            ):
                print(path)
    except (RoundError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
