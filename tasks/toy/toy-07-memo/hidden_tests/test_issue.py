from memo.cache import memoize
from memo.pricing import price


def test_keyword_arguments_are_part_of_the_key():
    assert price(100) == 100.0
    assert price(100, discount=0.2) == 80.0
    assert price(100, discount=0.2, tax=0.1) == 88.0


def test_same_keywords_still_cached():
    calls = []

    @memoize
    def f(x, *, y=0):
        calls.append((x, y))
        return x + y

    assert f(1, y=2) == 3 and f(1, y=2) == 3 and f(1) == 1
    assert calls == [(1, 2), (1, 0)]
