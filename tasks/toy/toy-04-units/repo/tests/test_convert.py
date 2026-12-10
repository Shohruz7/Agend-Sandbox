import pytest

from units import UnitError, convert


def test_length():
    assert convert(1500, "m", "km") == pytest.approx(1.5)
    assert convert(1, "ft", "in") == pytest.approx(12)


def test_mass():
    assert convert(1, "lb", "g") == pytest.approx(453.59237)


def test_celsius_kelvin():
    assert convert(0, "C", "K") == pytest.approx(273.15)
    assert convert(100, "C", "F") == pytest.approx(212)


def test_mixed_dimensions_rejected():
    with pytest.raises(UnitError):
        convert(1, "kg", "m")
