"""THROWAWAY M7 spike (docs/tasks/M7.md, step 1): does one SWE-bench instance work in our
sandbox? No agent runs here, so using the gold and test patches is safe. Delete after ADR 0009.

    python swebench_spike.py instance.json derived-image original-image
"""

import asyncio
import json
import sys
import time
from typing import Any

from agentsandbox.client import AsyncSandboxdClient, Limits
from agentsandbox.devtools.sandboxd import spawn_sandboxd
from agentsandbox.toy.workspace import WORKSPACE_ENV
from agentsandbox.workflow.pytests import command, parse_statuses

BIN = "/opt/miniconda3/envs/testbed/bin"
ENV = {**WORKSPACE_ENV, "PATH": f"{BIN}:/usr/local/bin:/usr/bin:/bin"}
LIMITS = Limits(cpus=2, mem_mb=2048, disk_mb=2048)
COPY = (
    "set -e; cd /testbed.orig; tar cf - --exclude=./.git . | tar xf - -C /workspace; cd /workspace;"
    " git init -q; git add -A -f; git commit -qm base; du -sm --exclude=.git . | cut -f1"
)


async def main(row: dict[str, Any], derived: str, original: str) -> bool:
    out: dict[str, Any] = {"instance": row["instance_id"]}
    package = row["repo"].split("/")[1]
    where = f"import {package}, os; print(os.path.realpath({package}.__file__))"
    f2p, p2p = (json.loads(v) if isinstance(v, str) else v for v in _tests(row))
    files = sorted({t.split("::")[0] for t in f2p})
    with spawn_sandboxd() as daemon:
        out["runtime"] = daemon.runtime
        async with AsyncSandboxdClient(daemon.socket, default_exec_timeout_s=300) as client:

            async def sh(sb: str, *cmd: str, stdin: str | None = None) -> Any:
                r = await client.exec(sb, list(cmd), env=ENV, stdin=stdin, timeout_s=300)
                if not r.ok:
                    print(f"exit {r.exit_code}: {cmd[:4]}\n{r.stdout[-1500:]}\n{r.stderr[-1500:]}")
                return r

            async with client.sandbox(original, limits=LIMITS) as sb:
                out["import_without_link"] = (await sh(sb.id, "python", "-c", where)).stdout.strip()
                out["tools"] = (
                    await sh(sb.id, "sh", "-c", "id -u; which git rg pytest python")
                ).stdout.split()
                log = "git config --global --add safe.directory /testbed; cd /testbed;"
                r = await sh(
                    sb.id, "sh", "-c", f"{log} git log --all --format='%h %ad %s' | head -5"
                )
                out["git_history_in_image"] = r.stdout.splitlines()

            async with client.sandbox(derived, limits=LIMITS) as sb:
                t = time.monotonic()
                out["repo_mb"] = (await sh(sb.id, "sh", "-c", COPY)).stdout.strip()
                out["setup_s"] = round(time.monotonic() - t, 2)
                t = time.monotonic()
                snap = await client.snapshot(sb.id)
                out["snapshot_s"] = round(time.monotonic() - t, 2)
                out["import_with_link"] = (await sh(sb.id, "python", "-c", where)).stdout.strip()

                async def tests(*cmd: str) -> dict[str, str]:
                    return parse_statuses((await sh(sb.id, *cmd)).stdout)

                plain = ("python", "-m", "pytest", "-rA", "-p", "no:cacheprovider", *files)
                before = await tests(*plain)
                out["existing_tests"] = _count(before)
                out["existing_tests_m6_command"] = _count(await tests(*command(files)))
                await sh(sb.id, "git", "apply", "-", stdin=row["test_patch"])
                broken = await tests(*plain)
                await sh(sb.id, "git", "apply", "-", stdin=row["patch"])
                fixed = await tests(*plain)
                out["f2p_before_gold"] = [broken.get(x) for x in f2p]
                out["f2p_after_gold"] = [fixed.get(x) for x in f2p]
                out["p2p_not_passing_after_gold"] = [x for x in p2p if fixed.get(x) != "PASSED"][
                    :10
                ]
            t = time.monotonic()
            async with client.sandbox(derived, limits=LIMITS, from_snapshot=snap.snapshot_id) as sb:
                out["restore_and_create_s"] = round(time.monotonic() - t, 2)
            await client.delete_snapshot(snap.snapshot_id)
    checks = {
        "imports the workspace copy": out["import_with_link"].startswith("/workspace/"),
        "gold patch flips the failing tests": all(s != "PASSED" for s in out["f2p_before_gold"])
        and all(s == "PASSED" for s in out["f2p_after_gold"]),
        "no other test breaks": not out["p2p_not_passing_after_gold"],
    }
    print("SPIKE " + json.dumps({**out, "checks": checks}, indent=1))
    return all(checks.values())


def _tests(row: dict[str, Any]) -> tuple[Any, Any]:
    return row["FAIL_TO_PASS"], row["PASS_TO_PASS"]


def _count(statuses: dict[str, str]) -> dict[str, int]:
    return {s: list(statuses.values()).count(s) for s in sorted(set(statuses.values()))}


if __name__ == "__main__":
    with open(sys.argv[1]) as f:
        ok = asyncio.run(main(json.load(f), sys.argv[2], sys.argv[3]))
    sys.exit(0 if ok else 1)
