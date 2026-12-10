from leaderboard import rank, top


def test_ties_are_alphabetical():
    assert rank({"carol": 5, "alice": 7, "bob": 7}) == [
        (1, "alice", 7),
        (1, "bob", 7),
        (3, "carol", 5),
    ]


def test_top_cuts_inside_tie_alphabetically():
    assert top({"zed": 4, "amy": 4, "max": 4, "low": 1}, 2) == ["amy", "max"]


def test_scores_still_descending():
    assert [s for _, _, s in rank({"a": 1, "b": 5, "c": 3, "d": 5})] == [5, 5, 3, 1]
