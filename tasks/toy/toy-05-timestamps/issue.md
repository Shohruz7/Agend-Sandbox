# Afternoon timestamps are rejected

Log timestamps after noon can't be parsed, and formatting turns them into morning times:

```python
>>> from logtime import parse_ts, format_ts
>>> parse_ts("2024-03-05 17:30")
ValueError: time data '2024-03-05 17:30' does not match format ...
>>> from datetime import datetime
>>> format_ts(datetime(2024, 3, 5, 17, 30))
'2024-03-05 05:30'
```

Timestamps use a 24-hour clock.
