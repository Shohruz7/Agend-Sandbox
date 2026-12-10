from tagged import Item


def test_items_do_not_share_default_tags():
    a, b = Item("a"), Item("b")
    a.add_tag("urgent")
    assert not b.has_tag("urgent")
    assert Item("c").tags == []


def test_callers_list_is_not_modified():
    mine = ["x"]
    item = Item("a", mine)
    item.add_tag("y")
    assert mine == ["x"]
    assert item.tags == ["x", "y"]


def test_explicit_tags_still_work():
    assert Item("a", ["p", "q"]).has_tag("q")
