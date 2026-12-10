"""Cost from a dated, versioned price table (ADR 0008).

The window (peak or off-peak) is chosen by the start time of the request, in UTC.
A model missing from the table raises `UnknownModelPrice`: cost is never assumed.
"""

from __future__ import annotations

import copy
import re
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any

from agentsandbox.models.errors import PriceTableError, UnknownModelPrice
from agentsandbox.models.types import PriceWindow, Usage

DEFAULT_PATH = Path(__file__).resolve().parents[3] / "config" / "prices.toml"

_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_RATE_KEYS = ("input_cache_hit", "input_cache_miss", "output")


@dataclass(frozen=True)
class Rates:
    """USD per million tokens."""

    input_cache_hit: float
    input_cache_miss: float
    output: float

    def cost(self, usage: Usage) -> float:
        return (
            usage.input_cache_hit * self.input_cache_hit
            + usage.input_cache_miss * self.input_cache_miss
            + usage.output * self.output
        ) / 1_000_000


@dataclass(frozen=True)
class Schedule:
    weekdays: frozenset[int]  # 0 = Monday
    peak: tuple[tuple[time, time], ...]  # [start, end) in UTC

    def is_peak(self, at: datetime) -> bool:
        if at.weekday() not in self.weekdays:
            return False
        t = at.time()
        return any(start <= t < end for start, end in self.peak)


@dataclass(frozen=True)
class ModelPrice:
    provider: str
    checked: str
    schedule: Schedule | None
    peak: Rates | None
    off_peak: Rates | None
    flat: Rates | None


class PriceTable:
    def __init__(self, raw: dict[str, Any]) -> None:
        self._raw = raw
        self._models = _parse(raw)

    @classmethod
    def load(cls, path: Path = DEFAULT_PATH) -> PriceTable:
        try:
            raw = tomllib.loads(path.read_text())
        except (OSError, tomllib.TOMLDecodeError) as e:
            raise PriceTableError(f"can't read price table {path}: {e}") from e
        return cls(raw)

    def models(self) -> list[str]:
        return sorted(self._models)

    def cost(self, model: str, usage: Usage, started_at: datetime) -> tuple[float, PriceWindow]:
        """USD for `usage` on `model`, and the window that priced it."""
        price = self._models.get(model)
        if price is None:
            raise UnknownModelPrice(f"no price for model {model!r} in the price table")
        if started_at.tzinfo is None:
            raise ValueError("started_at must be timezone-aware")
        if price.flat is not None:
            return price.flat.cost(usage), "flat"
        assert price.schedule is not None and price.peak is not None and price.off_peak is not None
        if price.schedule.is_peak(started_at.astimezone(UTC)):
            return price.peak.cost(usage), "peak"
        return price.off_peak.cost(usage), "off_peak"

    def as_dict(self) -> dict[str, Any]:
        """The table as loaded, for copying into results files."""
        return copy.deepcopy(self._raw)


def _parse(raw: dict[str, Any]) -> dict[str, ModelPrice]:
    meta = raw.get("meta")
    if not isinstance(meta, dict) or meta.get("currency") != "USD":
        raise PriceTableError('price table needs [meta] with currency = "USD"')
    schedules = {name: _schedule(name, s) for name, s in raw.get("schedules", {}).items()}
    models = raw.get("models")
    if not isinstance(models, dict) or not models:
        raise PriceTableError("price table has no [models.*] entries")
    return {name: _model(name, m, schedules) for name, m in models.items()}


def _schedule(name: str, s: Any) -> Schedule:
    if not isinstance(s, dict):
        raise PriceTableError(f"schedule {name!r} must be a table")
    days = s.get("weekdays")
    ranges = s.get("peak_utc")
    if not isinstance(days, list) or not days or any(d not in _WEEKDAYS for d in days):
        raise PriceTableError(f"schedule {name!r}: weekdays must be a list of {_WEEKDAYS}")
    if not isinstance(ranges, list) or not ranges:
        raise PriceTableError(f"schedule {name!r}: peak_utc must list [start, end] pairs")
    peak = []
    for r in ranges:
        if not (isinstance(r, list) and len(r) == 2 and all(_is_hhmm(x) for x in r)):
            raise PriceTableError(
                f'schedule {name!r}: bad peak range {r!r}, want ["HH:MM", "HH:MM"]'
            )
        start, end = time.fromisoformat(r[0]), time.fromisoformat(r[1])
        if not start < end:
            raise PriceTableError(f"schedule {name!r}: range {r!r} must have start < end")
        peak.append((start, end))
    return Schedule(frozenset(_WEEKDAYS.index(d) for d in days), tuple(peak))


def _model(name: str, m: Any, schedules: dict[str, Schedule]) -> ModelPrice:
    if not isinstance(m, dict):
        raise PriceTableError(f"model {name!r} must be a table")
    for key in ("provider", "checked", "source"):
        if not isinstance(m.get(key), str) or not m[key]:
            raise PriceTableError(f"model {name!r} needs {key!r}")
    if not _DATE.match(m["checked"]):
        raise PriceTableError(f"model {name!r}: checked must be YYYY-MM-DD")
    if "flat" in m:
        if any(k in m for k in ("schedule", "peak", "off_peak")):
            raise PriceTableError(f"model {name!r}: use either flat or schedule/peak/off_peak")
        return ModelPrice(
            m["provider"], m["checked"], None, None, None, _rates(name, "flat", m["flat"])
        )
    sched_name = m.get("schedule")
    if sched_name not in schedules:
        raise PriceTableError(f"model {name!r}: unknown schedule {sched_name!r}")
    return ModelPrice(
        m["provider"],
        m["checked"],
        schedules[sched_name],
        _rates(name, "peak", m.get("peak")),
        _rates(name, "off_peak", m.get("off_peak")),
        None,
    )


def _rates(model: str, which: str, r: Any) -> Rates:
    if not isinstance(r, dict) or set(r) != set(_RATE_KEYS):
        raise PriceTableError(f"model {model!r}: {which} must have exactly {_RATE_KEYS}")
    vals = []
    for k in _RATE_KEYS:
        v = r[k]
        if isinstance(v, bool) or not isinstance(v, int | float) or v < 0:
            raise PriceTableError(f"model {model!r}: {which}.{k} must be a number >= 0")
        vals.append(float(v))
    return Rates(*vals)


def _is_hhmm(x: Any) -> bool:
    return isinstance(x, str) and _HHMM.match(x) is not None
