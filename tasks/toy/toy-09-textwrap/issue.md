# Accented text wraps too early

Lines with accented or other non-ASCII letters get wrapped before they reach the width,
and padding comes out too short:

```python
>>> from textfmt import wrap, pad
>>> wrap("café crème", 10)
['café', 'crème']          # "café crème" is exactly 10 characters
>>> pad("né", 4)
'né '                      # expected 'né  ' (4 characters)
```

Plain ASCII text works fine.
