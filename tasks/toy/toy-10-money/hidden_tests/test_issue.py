from money import round_cents, split_bill


def test_halves_round_up():
    assert round_cents(2.675) == 2.68
    assert round_cents(0.125) == 0.13
    assert round_cents(1.005) == 1.01


def test_negative_halves_round_away_from_zero():
    assert round_cents(-1.005) == -1.01
    assert round_cents(-0.125) == -0.13


def test_split_uses_rounded_total():
    assert split_bill(1.005, 2) == [0.51, 0.5]
