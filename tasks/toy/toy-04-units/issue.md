# Wrong results for miles and Fahrenheit

Two conversions give wrong numbers:

```python
>>> from units import convert
>>> convert(1, "mi", "km")
0.001609344        # expected about 1.609
>>> convert(212, "F", "C")
117.77777777777777  # expected 100.0
```

Kilometres, feet, kilograms, Celsius and Kelvin all look right. Converting from
Celsius *to* Fahrenheit also works.
