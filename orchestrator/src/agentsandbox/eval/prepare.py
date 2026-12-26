"""Get SWE-bench tasks ready, before any model runs (ADR 0009). Runs no agent, so it may read
the hidden tests and the gold patch.

    fetch    dataset -> .cache/swebench/{agent,grader}/ (needs `datasets`, see `make images`)
    subset   write subsets/verified-50.txt and heldout-150.txt from their seeds
    images   pull and derive the images, and keep each repo's tracked files for the checks
    gold     write the gold patches as predictions, to check the grading with
    check    does each task work in our sandbox? Writes .cache/swebench/check/<id>.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from agentsandbox.client import AsyncSandboxdClient
from agentsandbox.devtools.sandboxd import spawn_sandboxd
from agentsandbox.eval.grading import write_predictions
from agentsandbox.eval.subset import (
    DATASET,
    HELDOUT_SEED,
    REVISION,
    SEEN,
    UNUSABLE,
    sample,
)
from agentsandbox.eval.swebench import (
    CACHE,
    DATASET_FILE,
    HELDOUT,
    REPO_DIR,
    SUBSET,
    SwebenchSuite,
    derived_image,
    subset_ids,
)
from agentsandbox.workflow.ops import INFRA_ERRORS, DockerOps, TestRun
from agentsandbox.workflow.pytests import FAILING, is_test_file, patch_paths

DOCKERFILE = Path(__file__).parent / "Dockerfile.swebench"
# The files git tracked, so build products stay out. The list was made before the image
# dropped the repo's history.
_TRACKED = (
    f"cd {REPO_DIR} && tar --null --no-recursion --ignore-failed-read -cf - -T /testbed.files"
)


def split_row(row: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """(what an agent may see, what it never may)."""
    agent = {
        "task_id": row["instance_id"],
        "repo": row["repo"],
        "image": row["image"],
        "issue": row["problem_statement"],
    }
    return agent, {"gold_patch": row["patch"], "test_patch": row["test_patch"]}


def fetch(cache: Path) -> None:
    from datasets import load_dataset  # type: ignore[import-not-found]  # `uv run --with`

    for part in ("agent", "grader", "repos"):
        (cache / part).mkdir(parents=True, exist_ok=True)
    rows = [dict(r) for r in load_dataset(DATASET, split="test", revision=REVISION)]
    DATASET_FILE.write_text(json.dumps(rows, default=str))
    for row in rows:
        for part, data in zip(("agent", "grader"), split_row(row), strict=True):
            (cache / part / f"{row['instance_id']}.json").write_text(json.dumps(data))


def write_subset(cache: Path) -> None:
    rows = [json.loads(p.read_text()) for p in sorted((cache / "agent").glob("*.json"))]
    repo_of = {r["task_id"]: r["repo"] for r in rows}
    ids = sample(repo_of, 50, unusable=UNUSABLE)
    SUBSET.write_text("\n".join(ids) + "\n")
    rest = {i: repo for i, repo in repo_of.items() if i not in {*ids, *SEEN}}
    held = sample(rest, 150, seed=HELDOUT_SEED, unusable=UNUSABLE)
    HELDOUT.write_text("\n".join(held) + "\n")


def images(cache: Path, ids: Sequence[str]) -> None:
    for task_id in ids:
        base = json.loads((cache / "agent" / f"{task_id}.json").read_text())["image"]
        tag = derived_image(task_id)
        subprocess.run(["docker", "pull", "-q", base], check=True)  # noqa: S603, S607
        look = ["docker", "image", "inspect", base, "--format", "{{index .RepoDigests 0}}"]
        digest = subprocess.run(look, check=True, capture_output=True, text=True)  # noqa: S603
        base = digest.stdout.strip()  # what ran, not a moving tag
        with DOCKERFILE.open() as f:
            build = ["docker", "build", "-q", "--build-arg", f"BASE={base}", "-t", tag, "-"]
            subprocess.run(build, stdin=f, check=True)  # noqa: S603
        run = ["docker", "run", "--rm", "--network", "none", tag, "bash", "-c", _TRACKED]
        with (cache / "repos" / f"{task_id}.tar").open("wb") as out:
            subprocess.run(run, stdout=out, check=True)  # noqa: S603


def gold(cache: Path, ids: Sequence[str]) -> None:
    """The gold patches as a run's predictions, to test the grading with."""
    (cache / "gold").mkdir(exist_ok=True)
    rows = ((i, json.loads((cache / "grader" / f"{i}.json").read_text())) for i in ids)
    write_predictions(cache / "gold", ((i, r["gold_patch"]) for i, r in rows))


def verdict(
    imported: str, base: TestRun, broken: TestRun, fixed: TestRun, history: str = ""
) -> dict[str, Any]:
    """`base`: the hidden test files as they were; `broken`: with the hidden tests; `fixed`:
    and the gold patch."""
    before, after = broken.statuses, fixed.statuses
    gained = [t for t, s in after.items() if s == "PASSED" and before.get(t) != "PASSED"]
    lost = [t for t, s in before.items() if s == "PASSED" and after.get(t) != "PASSED"]
    problems = []
    if history:
        problems.append(f"the image still holds git history: {history[:200]}")
    if not imported.startswith("/workspace/"):
        problems.append(f"imports {imported or 'nothing'}, not the workspace copy")
    if not gained:
        problems.append("the gold patch makes no test pass")
    if lost:
        problems.append(f"{len(lost)} tests fail only with the gold patch: {sorted(lost)[:5]}")
    if killed := base.killed or broken.killed or fixed.killed:
        problems.append(f"a test run was cut short: {killed}")
    counts = {
        name: {s: list(r.statuses.values()).count(s) for s in ("PASSED", *FAILING)}
        for name, r in (("base", base), ("broken", broken), ("fixed", fixed))
    }
    return {"ok": not problems, "problems": problems, "gained": len(gained), **counts}


async def check_one(suite: SwebenchSuite, ops: DockerOps, cache: Path, task_id: str) -> Any:
    hidden = json.loads((cache / "grader" / f"{task_id}.json").read_text())
    files = suite.agent_task(task_id).files
    tests = sorted(p for p in patch_paths(hidden["test_patch"]) if is_test_file(p))
    package = suite.repo(task_id).package
    where = f"import os, {package}; print(os.path.realpath({package}.__file__))"
    ws = await ops.create(from_snapshot=None, key=f"check-{task_id}-1")
    try:
        await ops.setup(ws, files)
        r = await ops.client.exec(ws.id, ["python", "-c", where], env=ops.env, timeout_s=120)
        find = ["find", REPO_DIR, "-name", ".git"]
        history = await ops.client.exec(ws.id, find, env=ops.env, timeout_s=120)
        base = await ws.run_tests([t for t in tests if t in files], 0)
        problem = await ws.apply_patch(hidden["test_patch"])
        broken = await ws.run_tests(tests, 0)
        problem = problem or await ws.apply_patch(hidden["gold_patch"])
        fixed = await ws.run_tests(tests, 0)
    finally:
        await ops.destroy(ws.id)
    if problem:
        return {"ok": False, "problems": [f"a patch doesn't apply: {problem}"]}
    out = verdict(r.stdout.strip(), base, broken, fixed, history.stdout.strip())
    return out if out["ok"] else {**out, "output": fixed.output[-3000:], "import": r.stderr[-500:]}


async def check(cache: Path, ids: Sequence[str]) -> bool:
    suite, ok, out = SwebenchSuite(cache), True, cache / "check"
    out.mkdir(exist_ok=True)
    with spawn_sandboxd() as daemon:
        async with AsyncSandboxdClient(daemon.socket) as client:
            for task_id in ids:
                ops = suite.ops(client, task_id, labels={"role": "check", "task": task_id})
                try:
                    report = await check_one(suite, ops, cache, task_id)
                except INFRA_ERRORS as e:
                    report = {"ok": False, "problems": [f"{type(e).__name__}: {e}"]}
                finally:
                    await ops.close()
                ok = ok and report["ok"]
                doc = {"task_id": task_id, "runtime": daemon.runtime, "revision": REVISION}
                (out / f"{task_id}.json").write_text(json.dumps({**doc, **report}, indent=1))
                print(task_id, json.dumps(report), flush=True)
    return ok


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agentsandbox.eval.prepare")
    p.add_argument("what", choices=("fetch", "subset", "images", "check", "gold"))
    p.add_argument("--ids", help="comma-separated task ids; default: the subset")
    args = p.parse_args(argv)
    if args.what == "fetch":
        fetch(CACHE)
    elif args.what == "subset":
        write_subset(CACHE)
    else:
        ids = args.ids.split(",") if args.ids else subset_ids()
        if args.what == "check":
            return 0 if asyncio.run(check(CACHE, ids)) else 1
        (images if args.what == "images" else gold)(CACHE, ids)
    return 0


if __name__ == "__main__":
    sys.exit(main())
