from datetime import datetime

from logtime import format_ts, minutes_between, parse_ts


def test_parse_afternoon():
    assert parse_ts("2024-03-05 17:30") == datetime(2024, 3, 5, 17, 30)


def test_format_afternoon():
    assert format_ts(datetime(2024, 3, 5, 17, 30)) == "2024-03-05 17:30"


def test_minutes_across_noon():
    assert minutes_between("2024-03-05 11:30", "2024-03-05 13:00") == 90


def test_midnight_hour():
    assert parse_ts("2024-03-05 00:15") == datetime(2024, 3, 5, 0, 15)
