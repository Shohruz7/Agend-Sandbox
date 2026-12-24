"""One real SWE-bench task through the whole pipeline with the fake model, for free. Needs its
image (`make images`), so it runs only when ASBX_SWEBENCH_ID names the task."""

from __future__ import annotations

import json
import os
import platform
import re
from pathlib import Path

import pytest

from agentsandbox.eval.__main__ import main
from agentsandbox.eval.grading import GRADES, PREDICTIONS
from agentsandbox.eval.swebench import CACHE, DATASET_FILE, SwebenchSuite

pytestmark = [pytest.mark.docker, pytest.mark.e2e]
ID = os.environ.get("ASBX_SWEBENCH_ID", "")


@pytest.mark.skipif(not ID, reason="ASBX_SWEBENCH_ID is not set")
def test_run_grade_and_nothing_hidden_leaks(tmp_path: Path) -> None:
    assert main(["run", "--tasks", ID, "--spawn-sandboxd", "--run-dir", str(tmp_path)]) == 0
    (line,) = (tmp_path / PREDICTIONS).read_text().splitlines()
    assert "asbx_fake.txt" in json.loads(line)["model_patch"]
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["records"][0]["coder"]["outcome"] == "submitted"
    assert summary["records"][0]["grade_error"] is None and summary["snapshots_left"] == 0

    hidden = json.loads((CACHE / "grader" / f"{ID}.json").read_text())
    issue = json.loads((CACHE / "agent" / f"{ID}.json").read_text())["issue"]
    secrets = {
        x[1:].strip()
        for patch in hidden.values()
        for x in patch.splitlines()
        if x.startswith("+") and not x.startswith("+++") and len(x.strip()) > 25
    }
    row = next(r for r in json.loads(DATASET_FILE.read_text()) if r["instance_id"] == ID)
    names = row["FAIL_TO_PASS"]
    repo = b"".join(SwebenchSuite().agent_task(ID).files.values()).decode(errors="replace")
    for test in json.loads(names) if isinstance(names, str) else names:
        name = re.split(r"::|[ \[]", test.split("[")[0].split(" (")[0])[-1]
        if len(name) > 8 and name not in repo:
            secrets.add(name)
    secrets = {json.dumps(x)[1:-1] for x in secrets if x not in issue}
    written = b"".join(p.read_bytes() for p in tmp_path.iterdir() if p.is_file()).decode(
        errors="replace"
    )
    assert secrets and "search" in written
    assert [x for x in secrets if x in written] == []

    if platform.machine() in ("x86_64", "AMD64"):  # the harness's images are x86 only
        assert main(["grade", str(tmp_path)]) == 0
        assert json.loads((tmp_path / GRADES).read_text())[ID]["status"] == "unresolved"
