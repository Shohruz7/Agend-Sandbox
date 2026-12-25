"""`agentsandbox fix <issue URL>`: issue -> clone -> dependency image -> the pipeline ->
report (ADR 0015). `--resume RUN_ID` continues from what the run directory records.

The GitHub token is taken out of this process's environment at once, so no child process
(git, docker, sandboxd, workers) ever has it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import sys
import tarfile
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from agentsandbox.client import AsyncSandboxdClient, SandboxdError
from agentsandbox.devtools.sandboxd import REPO_ROOT, SandboxdUnavailable, spawn_sandboxd
from agentsandbox.fix import FixError, build, publish, repo, report
from agentsandbox.fix.github import API, GitHub
from agentsandbox.fix.source import GitHubSource, Issue, parse_issue_url
from agentsandbox.fix.suite import ENV, PLAN, FixSuite, task_id
from agentsandbox.tools import SandboxFailure
from agentsandbox.toy.jobs import MODELS
from agentsandbox.toy.runner import RunError, RunSummary, check_model_setup, resume_run, run_tasks
from agentsandbox.toy.workspace import WorkspaceError
from agentsandbox.workflow.ops import AgentWorkspaceError
from agentsandbox.workflow.pipeline import PipelineConfig
from agentsandbox.workflow.pytests import TEST_TIMEOUT_S
from agentsandbox.workflow.runners import RUNNERS
from agentsandbox.workflow.scheduler import SchedulerError
from agentsandbox.workflow.sqlite import AsyncStore, SQLiteStore
from agentsandbox.workflow.store import StoreError

RUNS = REPO_ROOT / ".runs"


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="agentsandbox", allow_abbrev=False)
    fix = p.add_subparsers(dest="what", required=True).add_parser(
        "fix", allow_abbrev=False, help="a GitHub issue -> a report, or a draft pull request"
    )
    fix.add_argument("url", nargs="?", help="https://github.com/<owner>/<repo>/issues/<n>")
    fix.add_argument("--resume", metavar="RUN_ID")
    fix.add_argument("--config", help="default: full")
    fix.add_argument("--model", choices=MODELS, help="default: deepseek-flash")
    fix.add_argument("--max-usd", type=float, help="hard cap for the run; required if paid")
    fix.add_argument("--run-dir", type=Path, help="default: .runs/<run id>/")
    fix.add_argument("--sandboxd", help="unix:///path of a running sandboxd; default: start one")
    args = p.parse_args(argv)
    if bool(args.url) == bool(args.resume):
        p.error("give an issue URL, or --resume RUN_ID")
    if args.resume and (args.config or args.model or args.max_usd is not None):
        p.error("the config, model and cap are fixed when the run starts")
    return args


def _save(run_dir: Path, plan: dict[str, Any]) -> None:
    tmp = run_dir / f"{PLAN}.tmp"
    tmp.write_text(json.dumps(plan, indent=1))
    tmp.replace(run_dir / PLAN)


@contextmanager
def _sandboxd(args: argparse.Namespace, run_dir: Path, run_id: str) -> Iterator[str]:
    """A spawned daemon keeps its snapshots in the run directory under the run's name, so a
    resumed run finds them and cleans up what a killed one left."""
    if args.sandboxd:
        if not args.sandboxd.startswith("unix://"):
            raise FixError("--sandboxd takes unix:///path/to/socket")
        yield args.sandboxd.removeprefix("unix://")
        return
    env = {"ASBX_INSTANCE": run_id, "ASBX_SNAPSHOT_DIR": str(run_dir / "snapshots")}
    with spawn_sandboxd(extra_env=env) as daemon:
        yield daemon.socket


async def _isolated(client: AsyncSandboxdClient) -> None:
    health = await client.health()
    if not health.isolated:
        raise FixError(f"sandboxd runs {health.runtime}, which is not isolation")


async def _check_base(socket: str, image: str, run_dir: Path, command: str) -> None:
    """The repo's tests have to run on the base commit, offline, before any model is asked:
    by the repo's own command, and by the one the pipeline's checks use."""
    async with AsyncSandboxdClient(socket, default_exec_timeout_s=120) as client:
        await _isolated(client)  # before any of the repo's code runs
        ops = FixSuite(run_dir).ops(client, image, labels={"role": "check"})
        ws = await ops.create(from_snapshot=None, key=f"base-{uuid.uuid4().hex}")
        try:
            await ops.setup(ws, {})
            for argv in (["sh", "-c", command], RUNNERS["pytest"].command([])):
                r = await client.exec(ws.id, argv, env=ENV, timeout_s=TEST_TIMEOUT_S)
                # pytest: 0 passed, 1 some failed (the bug may have a failing test already).
                if r.killed or r.exit_code not in (0, 1):
                    why = r.killed or f"exit {r.exit_code}"
                    tail = (r.stdout + r.stderr)[-2000:]
                    raise FixError(f"the tests don't run on the base commit ({why}):\n{tail}")
            # Exit 1 alone could be a missing module: a test has to have reported.
            if not RUNNERS["pytest"].parse(r.stdout):
                tail = (r.stdout + r.stderr)[-2000:]
                raise FixError(f"the tests don't run on the base commit (none ran):\n{tail}")
        finally:
            await ops.destroy(ws.id)
            await ops.close()


async def _pipeline(
    socket: str, run_dir: Path, run_id: str, plan: dict[str, Any], task: str
) -> RunSummary:
    async with AsyncSandboxdClient(socket, default_exec_timeout_s=120) as client:
        await _isolated(client)
        store = run_dir / "store.db"
        if store.exists():
            if await AsyncStore(SQLiteStore(store)).tasks(run_id):
                return await resume_run(client, store, run_id, workers=0)
            store.unlink()  # killed before the task was added: nothing was spent
        return await run_tasks(
            client,
            [task],
            image=plan["image"],
            trace_dir=run_dir,
            model=plan["model"],
            pipeline=PipelineConfig.load(plan["config"]),
            max_usd=plan["max_usd"],
            run_id=run_id,
            suite_name="fix",
        )


async def _result(
    run_dir: Path, plan: dict[str, Any], summary: RunSummary, issue: Issue
) -> report.Result:
    if summary.unfinished or not summary.records:
        raise FixError("the run isn't finished; continue it with --resume")
    record = summary.records[0]
    pipeline = record.pipeline or {}
    number = pipeline.get("submitted_attempt")
    tests: list[dict[str, Any]] = []
    files: dict[str, str] = {}
    attempts = {a["attempt"]: a for a in pipeline.get("attempts", [])}
    if number and attempts[number]["evidence"]:
        store = AsyncStore(SQLiteStore(run_dir / "store.db"))
        verify = {
            s.key.attempt: s.output
            for s in await store.steps(summary.run_id, task_id(issue))
            if s.key.stage == "verify" and s.output is not None
        }
        # A patch carried over from an earlier attempt keeps that attempt's tests.
        out = verify[max(n for n in verify if n <= number)]
        tests, files = out["tests"], out.get("files", {})
    return report.Result(
        issue_url=issue.url,
        commit=plan["commit"],
        config=plan["config"],
        model=plan["model"],
        runtime=summary.runtime,
        cost_usd=summary.cost_usd,
        run_id=summary.run_id,
        trace=str(run_dir / f"{task_id(issue)}.jsonl"),
        outcome=record.coder.outcome,
        policy_case=pipeline.get("policy_case", "none"),
        patch=record.coder.patch,
        truncated=record.coder.patch_truncated,
        tests=tests,
        test_files=files,
    )


def _write_report(run_dir: Path, text: str, token: str) -> bool:
    """False if it was withheld for holding something shaped like a secret."""
    clean = not report.secrets_in(text, token, os.environ.get("DEEPSEEK_API_KEY", ""))
    if not clean:
        text = "# Report withheld\n\nIt held something shaped like a secret. See the trace."
    (run_dir / "report.md").write_text(text + "\n")
    print(f"report: {run_dir / 'report.md'}")
    return clean


class _Unpublished(Exception):
    """The run finished and its report is written; only publishing failed."""


def _report_or_fail(run_dir: Path, text: str, token: str) -> None:
    if not _write_report(run_dir, text, token):
        raise FixError("the result holds something shaped like a secret")


def fix(args: argparse.Namespace, token: str, run_dir: Path, run_id: str) -> None:
    api = os.environ.get("ASBX_GITHUB_API", API)
    if args.resume:
        plan = json.loads((run_dir / PLAN).read_text())
    else:
        model, config_name = args.model or "deepseek-flash", args.config or "full"
        check_model_setup(model, "off", args.max_usd, config_name)
        PipelineConfig.load(config_name)
        build.require_gvisor()
        github = GitHub(token, api)
        try:
            issue = GitHubSource(github).fetch(args.url)
        finally:
            github.close()
        run_dir.mkdir(parents=True)
        plan = {
            "run_id": run_id,
            "issue": asdict(issue),
            "config": config_name,
            "model": model,
            "max_usd": args.max_usd,
            "started": int(time.time()),  # the commits' date: the same on every retry
        }
        _save(run_dir, plan)
    issue = Issue(**plan["issue"])

    if "commit" in plan:
        checkout = repo.load(run_dir / "repo", plan["commit"])
    else:
        shutil.rmtree(run_dir / "repo", ignore_errors=True)  # a clone that was cut off
        base = os.environ.get("ASBX_GITHUB_GIT", "https://github.com")
        checkout = repo.clone(f"{base}/{issue.repo}.git", run_dir / "repo")
        plan["commit"] = checkout.commit
        _save(run_dir, plan)
    config = checkout.config()

    print(f"run {run_id}: {issue.url} at {checkout.commit[:12]}", flush=True)
    plan["image"] = build.build_image(
        run_id, f"{issue.repo}@{checkout.commit}", checkout.path, checkout.tracked, config
    )
    _save(run_dir, plan)

    with _sandboxd(args, run_dir, run_id) as socket:
        if not (run_dir / "store.db").exists():
            asyncio.run(_check_base(socket, plan["image"], run_dir, config.test))
        summary = asyncio.run(_pipeline(socket, run_dir, run_id, plan, task_id(issue)))

    result = asyncio.run(_result(run_dir, plan, summary, issue))
    failed = False
    why = report.refusal(result)
    if why:
        note = f"No pull request: {why}."
    elif url := plan.get("pull_request"):
        note = f"Draft pull request: {url}"
    elif not token:
        note = "No pull request: GITHUB_TOKEN is not set. The evidence is enough for one."
    else:
        # Written first: whatever happens while publishing, the result is on disk.
        _report_or_fail(run_dir, report.report(result, "No pull request yet."), token)
        try:
            with _sandboxd(args, run_dir, run_id) as socket:
                changes = asyncio.run(
                    publish.file_changes(socket, plan["image"], run_dir, result.patch)
                )
            publish.check_against(checkout, changes)
            github = GitHub(token, api)
            try:
                url = publish.publish(
                    github, issue, result, changes, plan["started"],
                    secrets=(token, os.environ.get("DEEPSEEK_API_KEY", "")),
                )  # fmt: skip
            finally:
                github.close()
            plan["pull_request"] = url
            _save(run_dir, plan)
            note = f"Draft pull request: {url}"
        except Exception as e:  # noqa: BLE001 - an odd answer must not lose the report
            failed, note = True, f"No pull request: {type(e).__name__}: {e}."
    _report_or_fail(run_dir, report.report(result, note), token)
    if failed:
        raise _Unpublished(note)
    print(note)


def _printable(text: str) -> str:
    return "".join(c for c in text if c.isprintable() or c in "\n\t")


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    token = os.environ.pop("GITHUB_TOKEN", "")
    logging.basicConfig(level=logging.WARNING, format="%(name)s %(levelname)s %(message)s")
    run_id = args.resume or f"fix-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    run_dir = (args.run_dir or RUNS / run_id).resolve()
    try:
        if args.url:
            parse_issue_url(args.url)
            if (run_dir / PLAN).exists():
                raise FixError(f"{run_dir} already holds a run; use --resume")
        elif not (run_dir / PLAN).exists():
            raise FixError(f"no run in {run_dir}")
        elif json.loads((run_dir / PLAN).read_text())["run_id"] != args.resume:
            raise FixError(f"{run_dir} holds another run than {args.resume}")
        fix(args, token, run_dir, run_id)
    except _Unpublished as e:
        print(f"error: {_printable(str(e))}\ntry again with --resume {run_id}", file=sys.stderr)
        return 1
    except (
        FixError,
        RunError,
        SandboxdUnavailable,
        SandboxdError,
        SchedulerError,
        StoreError,
        SandboxFailure,
        WorkspaceError,
        AgentWorkspaceError,
        tarfile.TarError,
        OSError,
        ValueError,
    ) as e:
        # The repo's output may be in it: no control characters reach the terminal.
        why = _printable(str(e))
        print(f"error: {why}", file=sys.stderr)
        # Not over another run's report: only the run that owns the folder writes one.
        plan = run_dir / PLAN
        if plan.exists() and json.loads(plan.read_text())["run_id"] == run_id:
            _write_report(run_dir, f"# Run {run_id}\n\nStopped: {report.fenced(why)}", token)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
