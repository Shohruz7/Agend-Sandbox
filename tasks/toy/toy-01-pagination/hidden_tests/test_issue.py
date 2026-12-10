import pytest

from pager import page_count, paginate


def test_partial_last_page_is_reachable():
    items = list(range(25))
    last = paginate(items, 3, per_page=10)
    assert last.items == [20, 21, 22, 23, 24]
    assert last.total_pages == 3 and not last.has_next


def test_has_next_before_partial_page():
    assert paginate(list(range(25)), 2, per_page=10).has_next


def test_page_count_rounds_up():
    assert page_count(1, 10) == 1
    assert page_count(11, 10) == 2
    assert page_count(30, 10) == 3


def test_past_the_end_still_rejected():
    with pytest.raises(ValueError):
        paginate(list(range(25)), 4, per_page=10)
