"""Battery T4: timestamps of alarms and timers across the Europe/Berlin DST changes."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from custom_components.ambientika_ventilation.analytics import AnalyticsEngine

from .analytics_helpers import snap
from .battery_analytics_helpers import WallClock


def _alarm_since(start_utc: datetime, hours: float) -> tuple[datetime, datetime]:
    """Run a night alarm from ``start_utc`` for ``hours``; return (reported, true)."""
    clock = WallClock(utc=start_utc)
    engine = AnalyticsEngine()
    derived = None
    for _ in range(int(hours * 60) + 1):
        derived = engine.update("S1", snap(night_alarm=True), clock.mono, clock.wall)
        clock.advance(60)
    assert derived is not None
    reported = derived.values["night_alarm_current"]
    assert reported is not None
    return reported, start_utc


BUG = pytest.mark.xfail(
    strict=True,
    reason="BUG-ANALYTICS-04: *_alarm_current is computed with wall-clock "
    "arithmetic (analytics.py _started/_alarms: wall - timedelta) and is an "
    "hour off when a DST change happened during the alarm",
)


@pytest.mark.parametrize(
    ("start", "hours"),
    [
        pytest.param(datetime(2026, 3, 28, 22, 0, tzinfo=UTC), 1.5, id="before_spring"),
        pytest.param(
            datetime(2026, 3, 29, 0, 30, tzinfo=UTC), 3.0, id="across_spring", marks=BUG
        ),
        pytest.param(
            datetime(2026, 10, 24, 22, 30, tzinfo=UTC),
            3.0,
            id="across_autumn",
            marks=BUG,
        ),
        pytest.param(datetime(2026, 11, 10, 22, 0, tzinfo=UTC), 3.0, id="ordinary"),
    ],
)
def test_alarm_start_is_the_real_start_even_across_a_dst_change(
    start: datetime, hours: float
) -> None:
    reported, true_start = _alarm_since(start, hours)
    assert abs((reported - true_start).total_seconds()) <= 60


def test_alarm_start_in_the_store_is_the_real_start_across_a_dst_change() -> None:
    """The stored start is an ISO string with its offset: no hour is lost."""
    import json

    clock = WallClock(utc=datetime(2026, 10, 24, 22, 30, tzinfo=UTC))
    engine = AnalyticsEngine()
    for _ in range(90):
        engine.update("S1", snap(night_alarm=True), clock.mono, clock.wall)
        clock.advance(60)
    stored = json.loads(json.dumps(engine.export_state()))
    started = datetime.fromisoformat(stored["devices"]["S1"]["alarm_starts"]["night"])
    assert (
        abs((started - datetime(2026, 10, 24, 22, 30, tzinfo=UTC)).total_seconds())
        <= 60 + 1
    )
