"""bench/cloud.py against a fake AWS: no call leaves this machine."""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cloud as cl  # noqa: E402

SHA = "a" * 40
ARN = "arn:aws:sts::1:assumed-role/AWSReservedSSO_Admin/me"


class Fake:
    """Answers the commands cloud.py runs. `fail` is a substring of a command that errors."""

    def __init__(
        self, *, fail: str | None = None, interrupt: str | None = None, files: int = 1
    ) -> None:
        self.calls: list[str] = []
        self.fail, self.interrupt, self.files = fail, interrupt, files
        self.stacks = {cl.BUDGET_STACK}
        self.status = "Success"

    def __call__(self, argv: Sequence[str]) -> str:
        line = " ".join(argv)
        self.calls.append(line)
        if self.interrupt and self.interrupt in line:
            raise KeyboardInterrupt
        if self.fail and self.fail in line:
            raise cl.CloudError("boom")
        if "get-caller-identity" in line:
            return json.dumps({"Arn": ARN})
        if argv[0] == "git":
            return {"status": "", "rev-parse": SHA, "branch": "origin/main"}.get(argv[1], "")
        if "cdk deploy" in line:
            self.stacks.add(cl.STACK)
        if "cdk destroy" in line:
            self.stacks.discard(cl.STACK)
        if "describe-stacks" in line:
            stack = argv[argv.index("--stack-name") + 1]
            if stack not in self.stacks:
                raise cl.CloudError(f"Stack with id {stack} does not exist")
            outputs = [
                {"OutputKey": "InstanceId", "OutputValue": "i-1"},
                {"OutputKey": "BucketName", "OutputValue": "b"},
                {"OutputKey": "OperatorRoleArn", "OutputValue": "arn:role/op"},
            ]
            return json.dumps({"Stacks": [{"Outputs": outputs}]})
        if "describe-instance-information" in line:
            return json.dumps({"InstanceInformationList": [{"PingStatus": "Online"}]})
        if "send-command" in line:
            return json.dumps({"Command": {"CommandId": "c1"}})
        if "get-command-invocation" in line:
            return json.dumps({"Status": self.status})
        if "s3 cp s3://b/results/" in line:
            for i in range(self.files):
                (Path(argv[4]) / f"r{i}.json").write_text("{}")
        return ""

    def ran(self, part: str) -> bool:
        return any(part in c for c in self.calls)


def session(fake: Fake, tmp_path: Path, *extra: str) -> int:
    cloud = cl.Cloud(fake, sleep=lambda _: None, results=tmp_path)
    return cl.main(["run", "--confirm", "--only", "exec", *extra], cloud)


def test_without_confirm_nothing_is_called(capsys: pytest.CaptureFixture[str]) -> None:
    fake = Fake()
    for action in ("run", "up"):
        assert cl.main([action], cl.Cloud(fake)) == 0
    assert fake.calls == []
    assert "costs money" in capsys.readouterr().out


def test_a_good_session_fetches_then_destroys(tmp_path: Path) -> None:
    fake = Fake()
    assert session(fake, tmp_path) == 0
    assert (tmp_path / "r0.json").read_text() == "{}"
    assert fake.ran("git checkout -q " + SHA) and fake.ran("cdk destroy")
    assert cl.STACK not in fake.stacks and cl.BUDGET_STACK in fake.stacks


@pytest.mark.parametrize("where", ["cdk deploy", "describe-instance-information", "send-command"])
def test_a_failure_still_destroys(where: str, tmp_path: Path) -> None:
    fake = Fake(fail=where)
    assert session(fake, tmp_path) == 1
    # A deploy that failed may have left a stack: down() looks before it destroys.
    assert cl.STACK not in fake.stacks
    assert fake.ran("cdk destroy") == (where != "cdk deploy")


def test_every_ssm_command_runs_as_the_operator_role(tmp_path: Path) -> None:
    fake = Fake()
    assert session(fake, tmp_path) == 0
    ssm = [c for c in fake.calls if " ssm " in c]
    assert ssm and all(c.startswith("env AWS_CONFIG_FILE=") for c in ssm)
    config = Path(ssm[0].split("AWS_CONFIG_FILE=")[1].split()[0]).read_text()
    assert "role_arn = arn:role/op" in config and "source_profile = " in config
    assert not any("cloudformation" in c for c in fake.calls if c.startswith("env "))


def test_an_existing_stack_is_left_alone(tmp_path: Path) -> None:
    fake = Fake()
    fake.stacks.add(cl.STACK)
    assert session(fake, tmp_path) == 1
    assert cl.main(["up", "--confirm"], cl.Cloud(fake)) == 1
    assert not fake.ran("cdk") and not fake.ran("s3 rm")


def test_a_failed_status_poll_is_retried_not_treated_as_a_failure() -> None:
    fake = Fake()
    polls = 0

    def flaky(argv: Sequence[str]) -> str:
        nonlocal polls
        if "get-command-invocation" in argv:
            polls += 1
            if polls < 3:
                raise cl.CloudError("Rate exceeded")
        return fake(argv)

    cl.Cloud(flaky, sleep=lambda _: None).command("i-1", "true", timeout_s=10)
    assert polls == 3


def test_a_lost_command_stops_the_matrix(tmp_path: Path) -> None:
    fake = Fake()
    fake.status = "Success"

    class Lost(cl.Cloud):
        def benchmark(self, instance: str, bucket: str, command: str, timeout_s: int) -> None:
            fake.calls.append(f"benchmark {command}")
            raise cl.CommandLost("gone")

    with pytest.raises(cl.CloudError, match="failed"):
        Lost(fake, sleep=lambda _: None, results=tmp_path).session(["start"], SHA, 1, None)
    assert sum(c.startswith("benchmark") for c in fake.calls) == 1 and fake.ran("cdk destroy")


def test_down_fetches_before_it_deletes(tmp_path: Path) -> None:
    fake = Fake()
    fake.stacks.add(cl.STACK)
    cl.Cloud(fake, results=tmp_path).down()
    assert (tmp_path / "r0.json").exists()
    broken = Fake(fail="s3 cp s3://b/results/")
    broken.stacks.add(cl.STACK)
    with pytest.raises(cl.CloudError):
        cl.Cloud(broken, results=tmp_path).down()
    assert not broken.ran("s3 rm") and not broken.ran("cdk destroy")
    cl.Cloud(broken, results=tmp_path).down(discard=True)
    assert broken.ran("cdk destroy")


def test_an_interrupt_still_destroys(tmp_path: Path) -> None:
    fake = Fake(interrupt="get-command-invocation")
    with pytest.raises(KeyboardInterrupt):
        session(fake, tmp_path)
    assert fake.ran("cdk destroy")


def test_a_failed_benchmark_or_missing_file_fails_the_session(tmp_path: Path) -> None:
    assert session(Fake(files=0), tmp_path) == 1
    cloud = cl.Cloud(fake := Fake(), sleep=lambda _: None)
    fake.status = "TimedOut"
    with pytest.raises(cl.CloudError, match="TimedOut"):
        cloud.command("i-1", "true", timeout_s=10)


def test_results_that_cannot_be_fetched_are_kept(tmp_path: Path) -> None:
    fake = Fake(fail="s3 cp s3://b/results/")
    with pytest.raises(cl.CloudError):
        cl.Cloud(fake, sleep=lambda _: None, results=tmp_path).session(["exec"], SHA, 1, None)
    assert fake.ran("terminate-instances") and not fake.ran("cdk destroy")
    assert not fake.ran("s3 rm")


def test_fetch_never_overwrites(tmp_path: Path) -> None:
    (tmp_path / "r0.json").write_text("mine")
    with pytest.raises(cl.CloudError, match="other content"):
        cl.Cloud(Fake(), results=tmp_path).fetch("b")
    assert (tmp_path / "r0.json").read_text() == "mine"


@pytest.mark.parametrize(
    ("answers", "message"),
    [
        ({"status": " M x"}, "commit them"),
        ({"branch": ""}, "push it"),
    ],
)
def test_only_a_clean_pushed_commit_runs(answers: dict[str, str], message: str) -> None:
    def run(argv: Sequence[str]) -> str:
        return answers.get(
            argv[1], SHA if argv[1] == "rev-parse" else "" if argv[1] != "branch" else "o/x"
        )

    with pytest.raises(cl.CloudError, match=message):
        cl.Cloud(run).commit()


def test_long_lived_keys_are_refused() -> None:
    cloud = cl.Cloud(lambda _: json.dumps({"Arn": "arn:aws:iam::1:user/me"}))
    with pytest.raises(cl.CloudError, match="long-lived"):
        cloud.check_identity()


def test_a_first_run_needs_a_budget_address() -> None:
    fake = Fake()
    fake.stacks.clear()
    with pytest.raises(cl.CloudError, match="budget"):
        cl.Cloud(fake).up(SHA, 1, None)
    assert not fake.ran("cdk deploy")


def test_the_chaos_kill_rate_can_be_set_for_a_slower_host(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "--interval-s 3 8'" in cl.matrix()["chaos"][0]
    monkeypatch.setattr(cl, "CHAOS_INTERVAL_S", "6 16")
    assert "--interval-s 6 16'" in cl.matrix()["chaos"][0]


def test_every_command_in_the_matrix_is_a_make_call() -> None:
    assert all(c.startswith("make ") for cs in cl.matrix().values() for c in cs)
