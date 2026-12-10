from datetime import datetime

from logtime import format_ts, minutes_between, parse_ts


def test_parse_morning():
    assert parse_ts("2024-03-05 09:30") == datetime(2024, 3, 5, 9, 30)


def test_format_morning():
    assert format_ts(datetime(2024, 12, 1, 8, 5)) == "2024-12-01 08:05"


def test_minutes_between():
    assert minutes_between("2024-03-05 09:00", "2024-03-05 10:15") == 75
