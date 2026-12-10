# Tied players are listed in reverse alphabetical order

The docstring says players with equal scores are listed alphabetically, but they come
out Z to A:

```python
>>> from leaderboard import rank
>>> rank({"carol": 5, "alice": 7, "bob": 7})
[(1, 'bob', 7), (1, 'alice', 7), (3, 'carol', 5)]
```

Expected `[(1, 'alice', 7), (1, 'bob', 7), (3, 'carol', 5)]`. `top()` has the same
problem when the cut falls inside a tie.
