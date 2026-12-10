# Tagging one item tags all of them

Items created without tags seem to share their tags:

```python
>>> from tagged import Item
>>> a, b = Item("a"), Item("b")
>>> a.add_tag("urgent")
>>> b.has_tag("urgent")
True
```

`b` was never tagged. A related problem: when I pass my own list, adding a tag to the
item also changes my list.
