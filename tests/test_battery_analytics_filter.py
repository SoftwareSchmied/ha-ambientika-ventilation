"""Battery T4: filter prediction and maintenance dates."""

from __future__ import annotations

from datetime import timedelta

import pytest
from custom_components.ambientika_ventilation.analytics import AnalyticsEngine

from .analytics_helpers import snap
from .battery_analytics_helpers import WallClock


@pytest.mark.xfail(
    strict=True,
    reason="BUG-ANALYTICS-01: filter_alarm_predicted overflows for a unit that "
    "ran only a few seconds in the usage window (analytics.py _predict)",
)
def test_prediction_survives_a_barely_used_unit() -> None:
    """A unit that ran for 1 s in a week must not break the whole update."""
    clock = WallClock()
    engine = AnalyticsEngine()
    engine.update("S1", snap(), clock.mono, clock.wall)
    clock.advance(1)
    engine.update(
        "S1",
        snap(power=False, running=False, direction="stopped"),
        clock.mono,
        clock.wall,
    )
    for _ in range(7 * 24):  # one update per hour for a week, unit idle
        clock.advance(3600)
        derived = engine.update(
            "S1",
            snap(power=False, running=False, direction="stopped"),
            clock.mono,
            clock.wall,
        )
    # either no prediction or a far future date, but never an exception
    predicted = derived.values["filter_alarm_predicted"]
    assert predicted is None or predicted > clock.wall + timedelta(days=365)


def test_prediction_uses_the_observed_usage_rate() -> None:
    """Ten hours a day ventilating: 3000 h limit is reached in about 300 days."""
    clock = WallClock()
    engine = AnalyticsEngine()
    derived = None
    for _ in range(3 * 24 * 12):  # three days in 5 minute steps
        hour = clock.wall.hour
        running = 8 <= hour < 18
        derived = engine.update(
            "S1",
            snap(
                power=running,
                running=running,
                direction="exhaust" if running else "stopped",
                coupling="opposite" if running else "idle",
            ),
            clock.mono,
            clock.wall,
        )
        clock.advance(300)
    assert derived is not None
    predicted = derived.values["filter_alarm_predicted"]
    assert predicted is not None
    days = (predicted - clock.wall).total_seconds() / 86400
    remaining_h = derived.values["filter_remaining_hours"]
    assert 2700 < remaining_h < 3000
    assert days == pytest.approx(remaining_h / 10 * 1.0, rel=0.15)
