import pytest

from bluepowmon.estimate import estimate

NOW = 100_000.0


def steady(current, ages=(60, 30, 0)):
    return [(NOW - age, current) for age in ages]


@pytest.mark.parametrize(("readings", "remaining", "full", "expected"), [
    (steady(9.5), 231.0, 300.0, {"kind": "to_full", "hours": 7.3}),
    (steady(-2.1), 170.0, 300.0, {"kind": "to_empty", "hours": 81.0}),
    (steady(0.3), 170.0, 300.0, None),
    (steady(-0.3), 170.0, 300.0, None),
    (steady(0.5), 299.0, 300.0, {"kind": "to_full", "hours": 2.0}),
    (steady(9.5, (30, 0)), 231.0, 300.0, None),  # two readings
    (steady(9.5, (260, 230, 200)), 231.0, 300.0, None),  # the newest too old
    (steady(9.5, (240, 210, 180)), 231.0, 300.0, {"kind": "to_full", "hours": 7.3}),
    (steady(9.5, (700, 601, 0)), 231.0, 300.0, None),  # only one within the window
    (steady(-1.0), 800.0, 900.0, None),  # 800 h
    (steady(-1.0), 720.0, 900.0, {"kind": "to_empty", "hours": 720.0}),
    (steady(9.5), None, 300.0, None),
    (steady(9.5), 231.0, None, None),
    (steady(-9.5), 231.0, None, None),
    (steady(9.5), 301.0, 300.0, None),  # more in it than it holds
    ([], 231.0, 300.0, None),
])
def test_estimate(readings, remaining, full, expected):
    assert estimate(readings, remaining, full, NOW) == expected


def test_the_current_is_averaged_over_the_window():
    readings = [(NOW - 900, -100.0), (NOW - 600, 2.0), (NOW - 30, 4.0), (NOW, 6.0)]
    assert estimate(readings, 100.0, 140.0, NOW) == {"kind": "to_full", "hours": 10.0}
