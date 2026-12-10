import pytest

from money import round_cents, split_bill


def test_plain_rounding():
    assert round_cents(1.234) == 1.23
    assert round_cents(1.236) == 1.24


def test_split_adds_up():
    shares = split_bill(10, 3)
    assert shares == [3.34, 3.33, 3.33]
    assert round(sum(shares), 2) == 10


def test_split_needs_people():
    with pytest.raises(ValueError):
        split_bill(5, 0)
