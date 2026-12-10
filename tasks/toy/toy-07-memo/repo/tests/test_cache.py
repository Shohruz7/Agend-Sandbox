from memo.cache import memoize


def test_positional_calls_are_cached():
    calls = []

    @memoize
    def double(x):
        calls.append(x)
        return 2 * x

    assert double(2) == 4 and double(2) == 4 and double(3) == 6
    assert calls == [2, 3]


def test_cache_clear():
    @memoize
    def one():
        return object()

    first = one()
    one.cache_clear()
    assert one() is not first
