"""Convert between units of the same dimension."""

from __future__ import annotations

from units.table import LENGTH, MASS, TEMPERATURE


class UnitError(ValueError):
    pass


def _to_kelvin(value: float, unit: str) -> float:
    if unit == "K":
        return value
    if unit == "C":
        return value + 273.15
    return value * 5 / 9 + 273.15


def _from_kelvin(value: float, unit: str) -> float:
    if unit == "K":
        return value
    if unit == "C":
        return value - 273.15
    return (value - 273.15) * 9 / 5 + 32


def convert(value: float, from_unit: str, to_unit: str) -> float:
    for table in (LENGTH, MASS):
        if from_unit in table and to_unit in table:
            return value * table[from_unit] / table[to_unit]
    if from_unit in TEMPERATURE and to_unit in TEMPERATURE:
        return _from_kelvin(_to_kelvin(value, from_unit), to_unit)
    raise UnitError(f"can't convert {from_unit!r} to {to_unit!r}")
