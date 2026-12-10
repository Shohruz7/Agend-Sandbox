import pytest

from kvconf import ParseError, parse


def test_basic():
    assert parse("a = 1\nb=two\n") == {"a": "1", "b": "two"}


def test_comments_and_blank_lines():
    assert parse("# header\n\nname = x\n") == {"name": "x"}


def test_missing_equals_names_the_line():
    with pytest.raises(ParseError, match="line 2"):
        parse("a = 1\noops\n")


def test_empty_key():
    with pytest.raises(ParseError):
        parse(" = 3")
