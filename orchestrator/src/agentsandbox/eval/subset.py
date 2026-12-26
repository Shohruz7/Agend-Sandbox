"""Which tasks to evaluate (ADR 0009): proportional per repo, fixed seed, no judgement calls."""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Mapping

DATASET = "SWE-bench/SWE-bench_Verified"
REVISION = "78f471bf655a3137b2e8a75af1501690ec009ec3"
SEED = "verified-50"
HELDOUT_SEED = "heldout-150"
# Outside the 50, but a run of ours has seen it (the M7 spike), so it isn't held out.
SEEN = ("pallets__flask-5014",)
# Failed `eval.prepare check` for a reason that isn't ours, before any model ran.
UNUSABLE: Mapping[str, str] = {
    "psf__requests-1724": "its hidden test needs httpbin.org; sandboxes have no network",
    "sphinx-doc__sphinx-7985": "its hidden tests need google.com; sandboxes have no network",
    "psf__requests-1766": "its hidden tests need httpbin.org; sandboxes have no network",
    "django__django-10097": "the official harness doesn't resolve its own gold patch",
    "django__django-7530": "the official harness resolves it with a patch that fixes nothing",
}


def quotas(sizes: Mapping[str, int], n: int) -> dict[str, int]:
    """`n` places shared by size; what rounding leaves goes to the largest remainders."""
    total = sum(sizes.values())
    out = {repo: n * size // total for repo, size in sizes.items()}
    left = sorted(sizes, key=lambda r: (-(n * sizes[r] % total), r))[: n - sum(out.values())]
    return {repo: k + (repo in left) for repo, k in out.items()}


def sample(
    repo_of: Mapping[str, str], n: int, seed: str = SEED, unusable: Collection[str] = ()
) -> list[str]:
    """Sorted ids. An `unusable` id is replaced by the next one of the same repo; the other
    choices don't move."""
    by_repo: dict[str, list[str]] = {}
    for task_id, repo in repo_of.items():
        by_repo.setdefault(repo, []).append(task_id)
    out: list[str] = []
    for repo, k in quotas({r: len(ids) for r, ids in by_repo.items()}, n).items():
        order = sorted(by_repo[repo], key=lambda i: hashlib.sha256(f"{seed}:{i}".encode()).digest())
        usable = [i for i in order if i not in unusable][:k]
        if len(usable) < k:
            raise ValueError(f"{repo}: only {len(usable)} usable tasks for {k} places")
        out += usable
    return sorted(out)
