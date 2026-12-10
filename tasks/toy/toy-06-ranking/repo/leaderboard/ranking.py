"""Leaderboard ranking with shared ranks for ties ("1224" ranking)."""

from __future__ import annotations


def rank(scores: dict[str, int]) -> list[tuple[int, str, int]]:
    """(rank, name, score), best score first; equal scores share a rank and are listed
    alphabetically."""
    ordered = sorted(scores.items(), key=lambda kv: (kv[1], kv[0]), reverse=True)
    out: list[tuple[int, str, int]] = []
    for i, (name, score) in enumerate(ordered):
        if out and out[-1][2] == score:
            position = out[-1][0]
        else:
            position = i + 1
        out.append((position, name, score))
    return out


def top(scores: dict[str, int], n: int) -> list[str]:
    return [name for _, name, _ in rank(scores)[:n]]
