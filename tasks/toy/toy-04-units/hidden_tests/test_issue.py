import pytest

from units import convert


def test_miles():
    assert convert(1, "mi", "km") == pytest.approx(1.609344)
    assert convert(5280, "ft", "mi") == pytest.approx(1)


def test_fahrenheit_to_celsius():
    assert convert(212, "F", "C") == pytest.approx(100)
    assert convert(32, "F", "K") == pytest.approx(273.15)


def test_round_trip():
    assert convert(convert(-40, "C", "F"), "F", "C") == pytest.approx(-40)
