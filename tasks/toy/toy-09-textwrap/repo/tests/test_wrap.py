import pytest

from textfmt import pad, wrap


def test_wrap_ascii():
    assert wrap("the quick brown fox jumps", 10) == ["the quick", "brown fox", "jumps"]


def test_long_word_gets_own_line():
    assert wrap("a supercalifragilistic b", 5) == ["a", "supercalifragilistic", "b"]


def test_pad_ascii():
    assert pad("ab", 4) == "ab  " and pad("abcdef", 4) == "abcdef"


def test_bad_width():
    with pytest.raises(ValueError):
        wrap("x", 0)
