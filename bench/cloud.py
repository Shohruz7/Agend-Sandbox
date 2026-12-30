"""The EC2 bench host, end to end (SPEC §8.1, ADR 0014). THIS COSTS MONEY.

    make bench-cloud                                   # print the plan; touch nothing
    make bench-cloud ARGS="--confirm --budget-email you@example.com"
    make bench-cloud ARGS="--confirm --only throughput"
    make bench-up ARGS=--confirm                       # create and set up only
    make bench-down                                    # empty the bucket, destroy the stack

`run` creates the stack, sets the host up at the current commit, runs the benchmarks through
SSM, copies their result files unchanged into bench/results/ and destroys the stack, also
after a failure or Ctrl-C. The commit must be clean and pushed. Sign in first with
`aws sso login`; long-lived keys are refused.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sandbox_start import REPO, RESULTS

STACK, BUDGET_STACK = "AgentSandboxBench", "AgentSandboxBudget"
INSTANCE_TYPE = "c7i.4xlarge"
REPO_URL = "https://github.com/Shohruz7/Agend-Sandbox.git"
CLONE = "/opt/asbx"
HOST_LABEL = f"ec2-{INSTANCE_TYPE}"
# Seconds between kills. A slower host needs more, or a step takes more kills than ADR 0007's
# 5 executions before it can finish (bench.yml sets GitHub's).
CHAOS_INTERVAL_S = "3 8"
COMMIT = re.compile(r"[0-9a-f]{40}")

# Everything a benchmark on the host needs. The daemons inherit ASBX_*.
HOST_ENV = (
    "export HOME=/root PATH=/root/.cargo/bin:/root/.local/bin:$PATH:/snap/bin "
    "ASBX_LOCK_DIR=/var/lib/asbx/lock ASBX_REAL_XFS=1"
)


def matrix() -> dict[str, list[str]]:
    """Name -> make commands. Each command writes exactly one result file."""
    start = f"make bench NAME=sandbox_start ARGS='--host-label={HOST_LABEL} --n 1000"
    perf = f"make bench NAME=sandbox_perf ARGS='--host-label={HOST_LABEL}"
    return {
        "start": [
            f"{start} --runtime {r} --concurrency {c}'" for r in ("runc", "runsc") for c in (1, 16)
        ]
        + [f"{start} --runtime runsc --pool --concurrency {c}'" for c in (1, 16)]
        + [f"{start} --runtime runsc --pool --concurrency 1 --think-ms 500'"],
        "exec": [f"{perf} --what exec --runtimes runc,runsc'"],
        "density": [
            f"{perf} --what density --runtimes {r} --step 25 --max 500'" for r in ("runc", "runsc")
        ],
        "snapshot": [f"{perf} --what snapshot --runtimes {r}'" for r in ("runc", "runsc")],
        "chaos": [
            f"make chaos RUNTIME=runsc ARGS='--host-label={HOST_LABEL} "
            f"--injections 500 --max-runs 400 --interval-s {CHAOS_INTERVAL_S}'"
        ],
        "throughput": [
            f"make bench NAME=throughput ARGS='--host-label={HOST_LABEL} --runtime runsc'"
        ],
    }


class CloudError(RuntimeError):
    pass


class CommandLost(CloudError):
    """A command on the host may still be running: nothing else may be started."""


@contextmanager
def uninterruptible() -> Iterator[None]:
    """A second Ctrl-C (or hang-up) must not stop a teardown half way."""
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    before = {s: signal.signal(s, signal.SIG_IGN) for s in signals}
    try:
        yield
    finally:
        for s, handler in before.items():
            signal.signal(s, handler)


Runner = Callable[[Sequence[str]], str]


def shell(argv: Sequence[str]) -> str:
    """Run a command from the repo root (cdk from infra/); stdout, or CloudError."""
    cwd = REPO / "infra" if argv[0] == "npx" else REPO
    done = subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, check=False)  # noqa: S603
    if done.returncode != 0:
        raise CloudError(f"{' '.join(argv[:4])}: {done.stderr.strip()[-2000:]}")
    return done.stdout


@dataclass
class Cloud:
    run: Runner
    sleep: Callable[[float], None] = time.sleep
    results: Path = RESULTS

    def __post_init__(self) -> None:
        self.operator: list[str] = []  # argv prefix: run the AWS CLI as the stack's operator
        self.had = {p.name for p in self.results.glob("*.json")}

    def aws(self, *args: str, prefix: Sequence[str] = ()) -> Any:
        out = self.run([*prefix, "aws", *args, "--output", "json"])
        return json.loads(out) if out.strip() else None

    def as_operator(self, role_arn: str) -> None:
        """Run SSM commands as the stack's operator role, through a private copy of the AWS
        config: SSM refuses them from an `aws login` session. The CLI handles the keys."""
        own = Path(os.environ.get("AWS_CONFIG_FILE", Path.home() / ".aws/config"))
        source = os.environ.get("AWS_PROFILE", "default")
        config = Path(tempfile.mkdtemp(prefix="asbx-aws-")) / "config"
        config.write_text(
            (own.read_text() if own.exists() else "")
            + f"\n[profile asbx-operator]\nrole_arn = {role_arn}\nsource_profile = {source}\n"
        )
        self.operator = ["env", f"AWS_CONFIG_FILE={config}", "AWS_PROFILE=asbx-operator"]

    # --- before anything is created ---

    def commit(self) -> str:
        """The commit the host will run: clean here, and on GitHub."""
        if self.run(["git", "status", "--porcelain"]).strip():
            raise CloudError("the working tree has changes: commit them first")
        sha = self.run(["git", "rev-parse", "HEAD"]).strip()
        self.run(["git", "fetch", "-q", "origin"])
        if not self.run(["git", "branch", "-r", "--contains", sha]).strip():
            raise CloudError(f"{sha[:7]} is not on GitHub: push it first")
        return sha

    def check_identity(self) -> None:
        arn = self.aws("sts", "get-caller-identity")["Arn"]
        if ":assumed-role/" not in arn:
            raise CloudError(f"{arn} looks like long-lived keys; use `aws sso login` (ADR 0014)")

    def require_no_stack(self) -> None:
        """A second run would redeploy over a live host, or destroy kept results."""
        if self.outputs() is not None:
            raise CloudError(f"{STACK} already exists: `make bench-down` first (it fetches)")

    # --- the stacks ---

    def outputs(self, stack: str = STACK) -> dict[str, str] | None:
        """The stack's outputs, or None if there is no such stack."""
        try:
            found = self.aws("cloudformation", "describe-stacks", "--stack-name", stack)
        except CloudError as e:
            if "does not exist" in str(e):
                return None
            raise
        return {o["OutputKey"]: o["OutputValue"] for o in found["Stacks"][0].get("Outputs", [])}

    def deploy(self, construct: str, *extra: str) -> None:
        self.run(["npx", "cdk", "deploy", construct, "--require-approval", "never", *extra])

    def up(self, sha: str, max_hours: int, budget_email: str | None) -> tuple[str, str]:
        """Create the stacks and set the host up. Returns (instance id, bucket)."""
        if budget_email:
            self.deploy("BenchBudget", "--parameters", f"BudgetEmail={budget_email}")
        elif self.outputs(BUDGET_STACK) is None:
            raise CloudError("there is no budget yet: pass --budget-email once")
        self.deploy("BenchStack", "-c", f"maxHours={max_hours}")
        out = self.outputs()
        if out is None:
            raise CloudError(f"{STACK} is not there after the deploy")
        instance, bucket = out["InstanceId"], out["BucketName"]
        self.as_operator(out["OperatorRoleArn"])
        self.wait_online(instance)
        if not COMMIT.fullmatch(sha):
            raise CloudError(f"not a commit hash: {sha!r}")
        self.command(
            instance,
            f"export HOME=/root; cloud-init status --wait >/dev/null || true; "
            f"snap install aws-cli --classic && "
            f"apt-get install -y -qq git && git clone -q {REPO_URL} {CLONE} && cd {CLONE} && "
            f"git checkout -q {sha} && sh bench/host_setup.sh",
            timeout_s=3600,
        )
        return instance, bucket

    def down(self, *, discard: bool = False) -> None:
        """Fetch what the bucket holds, empty it and destroy the stack."""
        out = self.outputs()
        if out is None:
            print(f"{STACK}: nothing to destroy")
            return
        if bucket := out.get("BucketName"):
            if not discard:
                print(f"fetched: {self.fetch(bucket)}")  # raises: nothing is deleted
            self.run(["aws", "s3", "rm", f"s3://{bucket}", "--recursive", "--only-show-errors"])
        self.run(["npx", "cdk", "destroy", "BenchStack", "--force"])
        if self.outputs() is not None:
            raise CloudError(f"{STACK} still exists: check CloudFormation now, it may cost money")
        print(f"{STACK}: destroyed")

    # --- on the host ---

    def wait_online(self, instance: str, tries: int = 60) -> None:
        error = ""
        for _ in range(tries):
            try:
                found = self.aws(
                    "ssm",
                    "describe-instance-information",
                    "--filters",
                    f"Key=InstanceIds,Values={instance}",
                    prefix=self.operator,
                )
                if any(i["PingStatus"] == "Online" for i in found["InstanceInformationList"]):
                    return
            except CloudError as e:
                error = str(e)  # a new role takes some seconds to work everywhere
            self.sleep(10)
        raise CloudError(f"{instance} never came online in SSM. {error}")

    def command(self, instance: str, script: str, *, timeout_s: int) -> None:
        """Run `script` on the host and wait for it. CloudError unless it succeeds."""
        parameters = json.dumps(
            {"commands": [f"set -e; {script}"], "executionTimeout": [str(timeout_s)]}
        )
        sent = self.aws(
            "ssm",
            "send-command",
            "--instance-ids",
            instance,
            "--document-name",
            "AWS-RunShellScript",
            "--parameters",
            parameters,
            prefix=self.operator,
        )
        command_id = sent["Command"]["CommandId"]
        error = ""
        # A failed poll (throttling, network, laptop asleep) says nothing about the command.
        for _ in range(timeout_s // 10 + 30):
            self.sleep(10)
            try:
                got = self.aws(
                    "ssm",
                    "get-command-invocation",
                    "--command-id",
                    command_id,
                    "--instance-id",
                    instance,
                    prefix=self.operator,
                )
            except CloudError as e:
                error = str(e)
                continue
            if got["Status"] in ("Pending", "InProgress", "Delayed", "Cancelling"):
                continue
            print(got.get("StandardOutputContent", "")[-3000:])
            if got["Status"] != "Success":
                error = got.get("StandardErrorContent", "")[-2000:]
                status = got.get("StatusDetails", got["Status"])  # says AccessDenied, not Failed
                raise CloudError(f"command {command_id}: {status}: {error}")
            return
        raise CommandLost(f"command {command_id}: no result after {timeout_s}s. {error}")

    def benchmark(self, instance: str, bucket: str, command: str, timeout_s: int) -> None:
        """One benchmark, then upload whatever result files are new, also if it failed."""
        self.command(
            instance,
            f"{HOST_ENV}; cd {CLONE}; rc=0; {command} || rc=$?; {upload(bucket)}; exit $rc",
            timeout_s=timeout_s,
        )

    def fetch(self, bucket: str) -> list[str]:
        """Copy the bucket's result files into bench/results/, never over an existing one."""
        with tempfile.TemporaryDirectory() as tmp:
            self.run(
                [
                    "aws",
                    "s3",
                    "cp",
                    f"s3://{bucket}/results/",
                    tmp,
                    "--recursive",
                    "--only-show-errors",
                ]
            )
            new = []
            for path in sorted(Path(tmp).glob("*.json")):
                target = self.results / path.name
                if not target.exists():
                    shutil.copyfile(path, target)
                    new.append(path.name)
                elif target.read_bytes() != path.read_bytes():
                    raise CloudError(f"{target} exists with other content; move it and fetch again")
            return new

    # --- the whole thing ---

    def session(self, names: Sequence[str], sha: str, max_hours: int, email: str | None) -> None:
        commands = [c for name in names for c in matrix()[name]]
        bucket = instance = None
        failures: list[str] = []
        fetched: list[str] | None = None
        self.require_no_stack()  # before the `try`: an existing stack isn't ours to destroy
        try:
            instance, bucket = self.up(sha, max_hours, email)
            for command in commands:
                print(f"--- {command}", flush=True)
                try:
                    self.benchmark(instance, bucket, command, max_hours * 3600)
                except CommandLost as e:
                    print(e)
                    failures.append(command)
                    break  # it may still be running: a second one would spoil both
                except CloudError as e:
                    print(e)
                    failures.append(command)
        finally:
            with uninterruptible():
                self.teardown(instance, bucket)
        fetched = sorted(p.name for p in self.results.glob("*.json"))
        missing = len(commands) - len(set(fetched) - self.had)
        if failures or missing > 0:
            raise CloudError(f"{len(failures)} benchmarks failed, {missing} result files missing")

    def teardown(self, instance: str | None, bucket: str | None) -> None:
        if instance and bucket:
            try:  # once more, for an upload that failed after its benchmark
                self.command(
                    instance,
                    f"{HOST_ENV}; cd {CLONE}; rc=0; {upload(bucket)}; exit $rc",
                    timeout_s=600,
                )
            except CloudError as e:
                print(f"last upload: {e}")
        try:
            self.down()
        except CloudError as e:
            if not instance:
                raise
            # Keep the results, stop the spend. Say so first: the next call may fail too.
            print(
                f"error: {e}\nNOT destroyed: results may be in s3://{bucket}/results/. "
                f"Terminating {instance}; check it, then `make bench-down`.",
                flush=True,
            )
            self.aws("ec2", "terminate-instances", "--instance-ids", instance)
            raise


def upload(bucket: str) -> str:
    """Shell that copies the host's new result files to the bucket; sets rc=1 on failure."""
    return (
        "for f in $(git ls-files --others --exclude-standard bench/results); do "
        f'aws s3 cp "$f" "s3://{bucket}/results/" --only-show-errors || rc=1; done'
    )


def plan(names: Sequence[str], max_hours: int) -> str:
    lines = [
        f"Would create {STACK}: one {INSTANCE_TYPE}, two 100 GiB gp3 disks, a results bucket.",
        f"The host terminates itself after {max_hours} h. {BUDGET_STACK} (budget alerts) stays.",
        "Would run:",
        *(f"  {c}" for name in names for c in matrix()[name]),
        "Nothing was called. Add --confirm to do it (it costs money).",
    ]
    return "\n".join(lines)


def _interrupt(signum: int, frame: object) -> None:
    raise KeyboardInterrupt  # so `finally` destroys the stack on kill and hang-up too


def main(argv: Sequence[str] | None = None, cloud: Cloud | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("action", choices=["run", "up", "down"])
    ap.add_argument("--confirm", action="store_true", help="really do it: this costs money")
    ap.add_argument("--only", default=",".join(matrix()), help="comma-separated benchmarks")
    ap.add_argument("--max-hours", type=int, default=12, help="the host's lifetime, 1-24")
    ap.add_argument("--budget-email", help="where budget alerts go (needed once)")
    ap.add_argument("--discard", action="store_true", help="down: delete results not fetched")
    args = ap.parse_args(argv)
    names = args.only.split(",")
    if unknown := set(names) - set(matrix()):
        ap.error(f"unknown benchmarks {sorted(unknown)}; choose from {sorted(matrix())}")
    if not 1 <= args.max_hours <= 24:
        ap.error("--max-hours must be 1-24")
    cloud = cloud or Cloud(shell)
    if args.action != "down" and not args.confirm:
        print(plan(names, args.max_hours))
        return 0
    try:
        cloud.check_identity()
        if args.action == "down":
            cloud.down(discard=args.discard)
            return 0
        sha = cloud.commit()
        if args.action == "up":
            cloud.require_no_stack()
            try:
                instance, bucket = cloud.up(sha, args.max_hours, args.budget_email)
            except BaseException:
                print("The stack may be up and costing money: run `make bench-down`.")
                raise
            print(f"{instance} is ready; results bucket {bucket}. `make bench-down` when done.")
        else:
            signal.signal(signal.SIGTERM, _interrupt)
            signal.signal(signal.SIGHUP, _interrupt)
            cloud.session(names, sha, args.max_hours, args.budget_email)
    except CloudError as e:
        print(f"error: {e}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
