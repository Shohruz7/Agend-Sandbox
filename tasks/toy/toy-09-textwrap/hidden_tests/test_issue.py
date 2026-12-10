from textfmt import pad, wrap


def test_wrap_counts_characters():
    assert wrap("café crème", 10) == ["café crème"]
    assert wrap("naïve résumé über", 12) == ["naïve résumé", "über"]


def test_pad_counts_characters():
    assert pad("né", 4) == "né  "
    assert len(pad("ñandú", 8)) == 8


def test_ascii_unchanged():
    assert wrap("aa bb cc", 5) == ["aa bb", "cc"]
