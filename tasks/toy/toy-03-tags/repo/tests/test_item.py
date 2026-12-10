import pytest

from tagged import Item


def test_add_and_check():
    item = Item("x", ["a"])
    item.add_tag(" B ")
    assert item.has_tag("b") and item.tags == ["a", "b"]


def test_no_duplicates():
    item = Item("x", ["a"])
    item.add_tag("A")
    assert item.tags == ["a"]


def test_empty_tag_rejected():
    with pytest.raises(ValueError):
        Item("x", ["a"]).add_tag("  ")
