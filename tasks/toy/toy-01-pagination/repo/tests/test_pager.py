import pytest

from pager import page_count, paginate


def test_exact_multiple():
    items = list(range(20))
    assert page_count(20, 10) == 2
    p = paginate(items, 2, per_page=10)
    assert p.items == list(range(10, 20))
    assert not p.has_next and p.has_previous


def test_first_page():
    p = paginate(list("abcdefghijkl"), 1, per_page=5)
    assert p.items == list("abcde") and p.has_next and not p.has_previous


def test_bad_arguments():
    with pytest.raises(ValueError):
        page_count(10, 0)
    with pytest.raises(ValueError):
        paginate([1, 2, 3], 0, per_page=2)


def test_empty_sequence_has_one_empty_page():
    p = paginate([], 1)
    assert p.items == [] and not p.has_next
