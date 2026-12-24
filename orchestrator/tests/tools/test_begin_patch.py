"""The `*** Begin Patch` format, applied with the real git to real files (no sandbox)."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from agentsandbox.tools.begin_patch import PatchFormatError, to_unified
from agentsandbox.tools.toolbox import ToolError, workspace_path

APP = "import os\n\n\ndef f():\n    x = 1\n    return x\n\n\ndef g():\n    x = 1\n    return x\n"


def unified(root: Path, patch: str) -> str:
    async def read(path: str) -> bytes:
        return (root / path).read_bytes()

    return asyncio.run(to_unified(patch, workspace_path, read))


def git_apply(root: Path, diff: str) -> subprocess.CompletedProcess[bytes]:
    cmd = ["git", "apply", "--recount", "--whitespace=nowarn", "-"]  # as `apply_patch` does
    return subprocess.run(cmd, cwd=root, input=diff.encode(), capture_output=True)


def apply(root: Path, body: str) -> None:
    r = git_apply(root, unified(root, f"*** Begin Patch\n{body}*** End Patch\n"))
    assert r.returncode == 0, r.stderr


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "app.py").write_text(APP)
    return tmp_path


def test_update_add_and_delete_in_one_patch(repo: Path) -> None:
    (repo / "old.txt").write_text("a\nb\n")
    apply(
        repo,
        "*** Update File: app.py\n@@\n import os\n+import sys\n \n"
        "*** Add File: pkg/new file.py\n+one\n+\n+two\n"
        "*** Delete File: /workspace/old.txt\n",
    )
    assert (repo / "app.py").read_text() == APP.replace("import os\n", "import os\nimport sys\n")
    assert (repo / "pkg/new file.py").read_text() == "one\n\ntwo\n"
    assert not (repo / "old.txt").exists()


def test_move_keeps_the_mode_with_and_without_changes(repo: Path) -> None:
    for name in ("a.sh", "b.sh"):
        (repo / name).write_text("one\ntwo\n")
        (repo / name).chmod(0o755)
    apply(
        repo,
        "*** Update File: a.sh\n*** Move to: bin/a.sh\n@@\n one\n-two\n+2\n"
        "*** Update File: b.sh\n*** Move to: bin/b.sh\n",
    )
    assert (repo / "bin/a.sh").read_text() == "one\n2\n"
    assert (repo / "bin/b.sh").read_text() == "one\ntwo\n"
    assert all((repo / "bin" / n).stat().st_mode & 0o100 for n in ("a.sh", "b.sh"))
    assert not (repo / "a.sh").exists() and not (repo / "b.sh").exists()


@pytest.mark.parametrize("header", ["@@ def g():", "@@ -9,3 +9,3 @@ def g():", "@@def g():"])
def test_a_header_says_which_of_two_places(repo: Path, header: str) -> None:
    apply(repo, f"*** Update File: app.py\n{header}\n-    x = 1\n+    x = 2\n")
    assert (repo / "app.py").read_text() == "x = 2".join(APP.rsplit("x = 1", 1))


def test_several_changes_in_order_and_in_two_sections(repo: Path) -> None:
    apply(
        repo,
        "*** Update File: app.py\n def f():\n-    x = 1\n+    x = 2\n@@\n def g():\n"
        "-    x = 1\n+    x = 3\n\n*** Update File: app.py\n@@\n-import os\n+import re\n",
    )
    want = APP.replace("import os", "import re").replace("x = 1", "x = 2", 1)
    assert (repo / "app.py").read_text() == want.replace("x = 1", "x = 3")


def test_nested_headers_and_a_pure_insertion(repo: Path) -> None:
    (repo / "c.py").write_text(
        "class A:\n    def m(self):\n        pass\nclass B:\n    def m(self):\n"
    )
    apply(repo, "*** Update File: c.py\n@@ class B:\n@@     def m(self):\n+        return 1\n")
    assert (repo / "c.py").read_text().endswith("class B:\n    def m(self):\n        return 1\n")


@pytest.mark.parametrize("before", ["a\nb", "a\nb\n", "a\r\nb\r\n", "a  \nb\n"])
def test_line_endings_and_trailing_spaces_stay(repo: Path, before: str) -> None:
    (repo / "t.txt").write_bytes(before.encode())
    apply(repo, "*** Update File: t.txt\n@@\n a\n+new\n b\n*** End of File\n")
    eol = "\r\n" if "\r" in before else "\n"
    assert (repo / "t.txt").read_bytes().decode() == before.replace(eol, f"{eol}new{eol}", 1)


def test_the_last_line_without_a_newline_can_change(repo: Path) -> None:
    (repo / "t.txt").write_text("a\nb")
    apply(repo, "*** Update File: t.txt\n@@\n-b\n+c\n")
    assert (repo / "t.txt").read_text() == "a\nc"


def test_empty_files(repo: Path) -> None:
    (repo / "e.txt").write_text("")
    (repo / "gone.txt").write_text("")
    apply(
        repo,
        "*** Update File: e.txt\n@@\n+x\n*** Add File: __init__.py\n*** Delete File: gone.txt\n",
    )
    assert (repo / "e.txt").read_text() == "x\n" and (repo / "__init__.py").read_text() == ""
    assert not (repo / "gone.txt").exists()


@pytest.mark.parametrize(
    ("body", "says"),
    [
        (
            "*** Update File: app.py\n@@\n-    x = 1\n+    x = 2\n",
            r"several places \(lines 5, 10\)",
        ),
        ("*** Update File: app.py\n@@\n-nope\n+yes\n", "not in the file as given:\nnope"),
        ("*** Update File: app.py\n@@ def h():\n-    x = 1\n", "no line 'def h"),
        ("*** Update File: app.py\n@@\n+x\n", "need some unchanged lines"),
        ("*** Update File: app.py\n@@\n import os\n", "changes nothing"),
        ("*** Update File: app.py\n@@\n-import os\n*bad\n", "must start with"),
        ("*** Add File: n.py\nno plus\n", "starts with '\\+'"),
        ("*** Add File: n.py\n+a\n\n+b\n", "empty line of a new file"),
        ("*** Delete File: app.py\n-import os\n", "takes no lines"),
        ("*** Add File: n.py\n+a\n*** Delete File: n.py\n", "twice"),
        ('*** Add File: a"b.py\n+a\n', "not a usable file name"),
        ("*** Delete File: .\n", "not a usable file name"),
        ("*** Add File: n.py\n+a\n*** End Patch\n*** Begin Patch\n", "one patch per call"),
    ],
)
def test_a_patch_that_cannot_be_read_or_placed_says_why(repo: Path, body: str, says: str) -> None:
    with pytest.raises(PatchFormatError, match=says):
        unified(repo, f"*** Begin Patch\n{body}*** End Patch")


@pytest.mark.parametrize("path", ["../x", "/etc/passwd", "a/../../x"])
@pytest.mark.parametrize(
    "op", ["*** Add File: {}\n+x\n", "*** Update File: app.py\n*** Move to: {}\n"]
)
def test_paths_outside_the_workspace_are_refused(repo: Path, op: str, path: str) -> None:
    with pytest.raises(ToolError, match="outside the workspace"):
        unified(repo, f"*** Begin Patch\n{op.format(path)}*** End Patch")


def test_a_binary_file_is_refused(repo: Path) -> None:
    (repo / "b.bin").write_bytes(b"\xff\xfe")
    with pytest.raises(PatchFormatError, match="not a UTF-8 text file"):
        unified(repo, "*** Update File: b.bin\n@@\n-a\n+b\n")


def test_adding_a_file_that_exists_changes_nothing(repo: Path) -> None:
    diff = unified(
        repo, "*** Update File: app.py\n@@\n-import os\n+import re\n*** Add File: app2.py\n+x\n"
    )
    (repo / "app2.py").write_text("mine\n")
    assert git_apply(repo, diff).returncode != 0
    assert (repo / "app.py").read_text() == APP and (repo / "app2.py").read_text() == "mine\n"


DIFF = "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n-import os\n+import re\n \n"


def test_a_unified_diff_loses_only_its_stray_markers(repo: Path) -> None:
    assert unified(repo, DIFF) == DIFF
    for stray in (f"{DIFF}*** End Patch\n", f"{DIFF}*** End Patch", f"*** Begin Patch\n{DIFF}"):
        assert unified(repo, stray).rstrip("\n") == DIFF.rstrip("\n")
        assert git_apply(repo, unified(repo, stray)).returncode == 0
        subprocess.run(["git", "apply", "-R", "-"], cwd=repo, input=DIFF.encode(), check=True)


def test_a_marker_inside_a_diff_is_left_alone(repo: Path) -> None:
    diff = "--- /dev/null\n+++ b/n.txt\n@@ -0,0 +1 @@\n+*** End Patch\n"
    assert unified(repo, diff) == diff
