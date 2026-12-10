from leaderboard import rank, top


def test_distinct_scores():
    assert rank({"a": 1, "b": 3, "c": 2}) == [(1, "b", 3), (2, "c", 2), (3, "a", 1)]


def test_shared_rank_skips_positions():
    ranks = [r for r, _, _ in rank({"a": 9, "b": 9, "c": 1})]
    assert ranks == [1, 1, 3]


def test_top_without_ties():
    assert top({"a": 1, "b": 3, "c": 2}, 2) == ["b", "c"]


def test_empty():
    assert rank({}) == []
