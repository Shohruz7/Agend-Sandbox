import pytest

from agentsandbox.fix import report
from agentsandbox.fix.report import Result, refusal

TEST = {"id": "tests/test_a.py::test_a", "base": "fail", "patched": "pass", "discriminating": True}
PATCH = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
GOOD = dict(
    issue_url="https://github.com/me/demo/issues/1", commit="c" * 40, config="full", model="fake",
    runtime="runsc", cost_usd=0.0123, run_id="fix-1", trace="/runs/fix-1/issue-1.jsonl",
    outcome="submitted", policy_case="approved", patch=PATCH, truncated=False, tests=[TEST],
    test_files={"tests/test_a.py": "def test_a(): pass\n"},
)  # fmt: skip


def _result(**changes: object) -> Result:
    return Result(**{**GOOD, **changes})  # type: ignore[arg-type]


def test_verified_evidence_may_open_a_pull_request() -> None:
    assert refusal(_result()) is None


@pytest.mark.parametrize("policy_case", ["best_evidence", "none", "something_new"])
def test_only_an_approved_patch(policy_case: str) -> None:
    assert "didn't approve" in str(refusal(_result(policy_case=policy_case)))


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"outcome": "budget_exceeded:cost"}, "didn't approve"),
        ({"patch": " "}, "no whole patch"),
        ({"truncated": True}, "no whole patch"),
        ({"tests": []}, "no new test"),
        ({"tests": [{**TEST, "discriminating": False}]}, "no new test"),
        ({"test_files": {}}, "no new test"),
        ({"patch": PATCH.replace("a.py", ".github/workflows/ci.yml")}, ".github"),
        ({"patch": 'diff --git "a/.github/x y" "b/.github/x y"\n'}, ".github"),
        ({"test_files": {".github/test_x.py": ""}}, ".github"),
    ],
)
def test_everything_else_is_refused(changes: dict[str, object], why: str) -> None:
    assert why in str(refusal(_result(**changes)))


def test_names_that_only_look_like_it_are_fine() -> None:
    for name in ("a.github/x.py", ".githubx/y", "docs/.github.md"):
        assert refusal(_result(patch=PATCH.replace("a.py", name))) is None, name


def test_the_report_names_what_a_reviewer_needs() -> None:
    text = report.report(_result(), "note")
    for want in ("c" * 40, "`full`", "`fake`", "`runsc`", "$0.0123", "issue-1.jsonl", PATCH.strip(),
                 "no hidden tests", "tests/test_a.py::test_a"):  # fmt: skip
        assert want in text


def test_untrusted_text_stays_inside_its_block() -> None:
    block = report.fenced("a\n```\n````\n# not a heading")
    assert block.startswith("`````\n") and block.endswith("\n`````")


@pytest.mark.parametrize(
    "text", ["sk-" + "a" * 32, "ghp_" + "A" * 36, "github_pat_" + "A1_" * 20, "x the-token y"]
)
def test_secrets_are_found(text: str) -> None:
    assert report.secrets_in(text, "the-token")


def test_ordinary_text_has_none() -> None:
    assert not report.secrets_in("task-" + "a" * 40 + " ghp_short", "", "")
