"""Exercise the registered commands in a disposable repository without a model."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class Hooks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        source = Path(__file__).resolve().parent
        self.hooks = json.loads((source.parent / "hooks.json").read_text())["hooks"]
        (self.root / ".codex/hooks").mkdir(parents=True)
        shutil.copy(source / "project.py", self.root / ".codex/hooks")
        (self.root / "orchestrator").mkdir()
        self.env = {"PATH": f"{self.root}:{os.environ['PATH']}", "HOME": str(self.root)}

    def stub(self, name, body):
        path = self.root / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)

    def invoke(self, event, command="", tool="apply_patch", status=0):
        data = {
            "session_id": "fixture",
            "cwd": str(self.root),
            "tool_name": tool,
            "tool_input": {"command": command},
        }
        result = subprocess.run(
            self.hooks[event][0]["hooks"][0]["command"],
            shell=True,
            check=False,
            cwd=self.root,
            env=self.env,
            input=json.dumps(data),
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, status, result.stderr)
        return result

    def test_direct_shell_operations(self):
        for cmd in (
            "git push",
            "git -C repo push origin main",
            "cat sub/.env.local",
            'cat ".env"',
            "echo data > bench/results/run.json",
        ):
            self.invoke("PreToolUse", cmd, "Bash", 2)
        for cmd in ("git status", "cat bench/results/run.json"):
            self.invoke("PreToolUse", cmd, "Bash")

    def test_patch_checks_all_paths_and_moves(self):
        for line in (
            "Delete File: .env",
            "Move to: bench/results/a",
            "Add File: sub/.env.local",
            "Update File: bench/results/b",
        ):
            self.invoke("PreToolUse", "*** Update File: a\n*** " + line, status=2)
        self.invoke("PreToolUse", "*** Update File: orchestrator/a.py")

    def test_only_changed_sources_are_formatted_and_errors_do_not_block(self):
        for name in ("rustfmt", "uv"):
            self.stub(name, 'echo "$@" >> "$HOME/log"; exit 1')
        for file in (
            "a.rs",
            "orchestrator/a b.py",
            "orchestrator/other.py",
            "other.py",
        ):
            (self.root / file).touch()
        self.invoke(
            "PostToolUse",
            """*** Begin Patch
*** Update File: a.rs
*** Update File: old.py
*** Move to: orchestrator/a b.py
*** Add File: other.py
*** Delete File: gone.rs
*** End Patch""",
        )
        log = (self.root / "log").read_text().splitlines()
        self.assertEqual(len(log), 2)
        self.assertTrue(log[0].endswith("/a.rs"))
        self.assertTrue(log[1].endswith("/orchestrator/a b.py"))

    def test_stop_skips_docs_retries_twice_and_resets(self):
        self.stub("make", 'echo "$1" >> log; echo failed; exit 1')
        subprocess.run(["git", "add", ".codex"], cwd=self.root, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=test@example.org",
                "commit",
                "-qm",
                "fixture",
            ],
            cwd=self.root,
            check=True,
        )
        (self.root / "README.md").touch()
        self.invoke("Stop")
        self.assertFalse((self.root / "log").exists())
        (self.root / "new.py").touch()
        for attempt in (1, 2):
            response = json.loads(self.invoke("Stop").stdout)
            self.assertEqual(response["decision"], "block")
            self.assertIn(f"{attempt}/3", response["reason"])
        self.assertIn("Human review", self.invoke("Stop").stderr)
        self.assertIn("1/3", self.invoke("Stop").stdout)
        self.stub("make", 'test "$1" = test-fast')
        self.assertFalse(self.invoke("Stop").stdout)
        self.assertFalse(list((self.root / ".codex/state").iterdir()))


if __name__ == "__main__":
    unittest.main()
