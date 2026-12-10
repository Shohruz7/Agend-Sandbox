# Values that contain `=` crash the parser

A config line whose value contains an equals sign makes `parse` blow up with an
unhelpful error instead of keeping the value:

```python
>>> from kvconf.parser import parse
>>> parse("url = https://example.com/?a=1&b=2")
ValueError: too many values to unpack (expected 2)
```

Only the first `=` should separate the key from the value. Base64 tokens with `==`
padding hit the same problem.
