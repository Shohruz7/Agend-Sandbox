# The last page goes missing

When the number of items isn't an exact multiple of the page size, the last page can't
be reached.

```python
>>> from pager import paginate
>>> items = list(range(25))
>>> paginate(items, 3, per_page=10)
ValueError: page 3 out of range 1..2
>>> paginate(items, 2, per_page=10).has_next
False
```

There are 25 items, so I expect 3 pages: 10, 10 and 5 items, with `has_next` true on
page 2. `page_count(1, 10)` also returns 0, but one item still needs a page.
