# Cached results ignore keyword arguments

After `price(100)` has been called once, later calls with a discount return the
undiscounted price:

```python
>>> from memo.pricing import price
>>> price(100)
100.0
>>> price(100, discount=0.2)
100.0       # expected 80.0
```

It looks like the `memoize` cache treats calls that differ only in keyword arguments as
the same call. Repeated identical calls should still be served from the cache.
