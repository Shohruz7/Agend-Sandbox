# `round_cents` rounds some halves down

The docstring promises that halves round away from zero, but some amounts round down:

```python
>>> from money import round_cents
>>> round_cents(2.675)
2.67     # expected 2.68
>>> round_cents(0.125)
0.12     # expected 0.13
>>> round_cents(-1.005)
-1.0     # expected -1.01
```

Amounts should round the way they're written, as a person would do it on paper.
