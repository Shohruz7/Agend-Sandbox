from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from agentsandbox.models.errors import PriceTableError, UnknownModelPrice
from agentsandbox.models.prices import PriceTable
from agentsandbox.models.types import Usage

RAW: dict[str, Any] = {
    "meta": {"currency": "USD"},
    "schedules": {
        "ds": {
            "weekdays": ["mon", "tue", "wed", "thu", "fri"],
            "peak_utc": [["01:00", "04:00"], ["06:00", "10:00"]],
        }
    },
    "models": {
        "m": {
            "provider": "p",
            "checked": "2026-12-09",
            "source": "x",
            "schedule": "ds",
            "peak": {"input_cache_hit": 2.0, "input_cache_miss": 10.0, "output": 100.0},
            "off_peak": {"input_cache_hit": 1.0, "input_cache_miss": 5.0, "output": 50.0},
        },
        "fake": {
            "provider": "fake",
            "checked": "2026-12-09",
            "source": "x",
            "flat": {"input_cache_hit": 0.0, "input_cache_miss": 0.0, "output": 0.0},
        },
    },
}
MILLION = Usage(input_cache_hit=1_000_000, input_cache_miss=1_000_000, output=1_000_000)
MON = datetime(2026, 12, 7, tzinfo=UTC)  # a Monday
SAT = datetime(2026, 12, 12, tzinfo=UTC)


def table() -> PriceTable:
    return PriceTable(copy.deepcopy(RAW))


@pytest.mark.parametrize(
    ("at", "window"),
    [
        (MON + timedelta(hours=0, minutes=59, seconds=59), "off_peak"),
        (MON + timedelta(hours=1), "peak"),
        (MON + timedelta(hours=3, minutes=59, seconds=59), "peak"),
        (MON + timedelta(hours=4), "off_peak"),
        (MON + timedelta(hours=5, minutes=59), "off_peak"),
        (MON + timedelta(hours=6), "peak"),
        (MON + timedelta(hours=9, minutes=59, seconds=59), "peak"),
        (MON + timedelta(hours=10), "off_peak"),
        (MON + timedelta(days=4, hours=2), "peak"),  # Friday
        (SAT + timedelta(hours=2), "off_peak"),
        (SAT + timedelta(days=1, hours=7), "off_peak"),  # Sunday
    ],
)
def test_window_edges(at: datetime, window: str) -> None:
    _, w = table().cost("m", MILLION, at)
    assert w == window


def test_window_uses_utc_whatever_the_input_zone() -> None:
    # 09:30 at UTC+8 is 01:30 UTC on Monday: peak.
    at = datetime(2026, 12, 7, 9, 30, tzinfo=timezone(timedelta(hours=8)))
    assert table().cost("m", MILLION, at)[1] == "peak"


def test_naive_time_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        table().cost("m", MILLION, datetime(2026, 12, 7, 2))


def test_cost_maths_per_window() -> None:
    u = Usage(input_cache_hit=500_000, input_cache_miss=200_000, output=10_000, reasoning=4_000)
    peak, _ = table().cost("m", u, MON + timedelta(hours=2))
    off, _ = table().cost("m", u, MON + timedelta(hours=12))
    assert peak == pytest.approx(0.5 * 2 + 0.2 * 10 + 0.01 * 100)
    assert off == pytest.approx(0.5 * 1 + 0.2 * 5 + 0.01 * 50)


def test_reasoning_tokens_are_not_billed_twice() -> None:
    with_reasoning = Usage(0, 0, output=1_000, reasoning=900)
    without = Usage(0, 0, output=1_000, reasoning=0)
    t = table()
    assert t.cost("m", with_reasoning, MON)[0] == t.cost("m", without, MON)[0]


def test_unknown_model_is_an_error_not_free() -> None:
    with pytest.raises(UnknownModelPrice, match="nope"):
        table().cost("nope", MILLION, MON)


def test_fake_is_flat_and_free() -> None:
    assert table().cost("fake", MILLION, MON) == (0.0, "flat")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r["models"]["m"].pop("checked"),
        lambda r: r["models"]["m"].__setitem__("checked", "Dec 9"),
        lambda r: r["models"]["m"].__setitem__("schedule", "missing"),
        lambda r: r["models"]["m"]["peak"].pop("output"),
        lambda r: r["models"]["m"]["peak"].__setitem__("output", -1),
        lambda r: r["models"]["m"]["peak"].__setitem__("output", "1.0"),
        lambda r: r["models"]["fake"].__setitem__("schedule", "ds"),
        lambda r: r["schedules"]["ds"].__setitem__("peak_utc", [["04:00", "01:00"]]),
        lambda r: r["schedules"]["ds"].__setitem__("peak_utc", [["1:00", "04:00"]]),
        lambda r: r["schedules"]["ds"].__setitem__("weekdays", ["monday"]),
        lambda r: r["meta"].__setitem__("currency", "EUR"),
        lambda r: r.pop("models"),
    ],
)
def test_malformed_tables_are_refused(mutate: Any) -> None:
    raw = copy.deepcopy(RAW)
    mutate(raw)
    with pytest.raises(PriceTableError):
        PriceTable(raw)


def test_as_dict_is_a_copy() -> None:
    t = table()
    d = t.as_dict()
    d["models"].clear()
    assert t.models() == ["fake", "m"]


def test_the_committed_table_loads_and_prices_deepseek() -> None:
    t = PriceTable.load()
    assert {"deepseek-flash", "deepseek-v4-pro", "fake"} <= set(t.models())
    # Off-peak is half of peak for DeepSeek, per its pricing page.
    peak, w1 = t.cost("deepseek-flash", MILLION, MON + timedelta(hours=2))
    off, w2 = t.cost("deepseek-flash", MILLION, SAT)
    assert (w1, w2) == ("peak", "off_peak")
    assert off == pytest.approx(peak / 2)
    assert t.as_dict()["models"]["deepseek-flash"]["checked"] == "2026-12-09"


def test_unreadable_file_is_a_price_table_error(tmp_path: Path) -> None:
    bad = tmp_path / "p.toml"
    bad.write_text("[meta\n")
    with pytest.raises(PriceTableError):
        PriceTable.load(bad)
    with pytest.raises(PriceTableError):
        PriceTable.load(tmp_path / "missing.toml")
