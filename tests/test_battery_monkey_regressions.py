"""Regression tests for faults found by the chaos driver (strict xfail until fixed)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from custom_components.ambientika_ventilation.analytics import AnalyticsEngine

from .analytics_helpers import WALL0, Clock, snap, step


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-MONKEY-01: the filter prediction overflows for a unit that ran "
        "only seconds in the last days"
    ),
)
def test_filter_prediction_with_almost_no_usage_does_not_raise() -> None:
    """A tiny usage gives a date beyond the calendar: no prediction, no exception.

    The engine update raises ``OverflowError`` instead, and the derived-data
    refresh of every unit after it stops with an error in the log.
    """
    engine = AnalyticsEngine()
    clock = Clock()
    today = WALL0.date()
    engine.import_state(
        {
            "version": 1,
            "devices": {
                "S1": {
                    "filter_s": 0,
                    "tracking_since": (WALL0 - timedelta(days=5)).isoformat(),
                    "usage": {(today - timedelta(days=2)).isoformat(): 5},
                }
            },
        }
    )
    out = step(engine, clock, snap(power=False, running=False, direction="stopped"))
    assert out.values["filter_alarm_predicted"] is None


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-MONKEY-02: a unit that is missing from one discovery answer loses "
        "its lifetime counters at once"
    ),
)
async def test_a_unit_missing_from_one_discovery_keeps_its_counters(
    hass, hass_storage, houses_payload, status_payload, freezer
) -> None:
    """Operating hours must survive a discovery answer that omits the unit.

    The stale-device rules keep such a unit for days; the derived-data engine
    forgets its counters (operating hours, filter hours, volume) on the first
    discovery without it, so the counters restart at zero when it returns.
    """
    from .battery_monkey_helpers import SECOND, Action, Monkey

    monkey = Monkey(
        hass,
        freezer,
        houses_payload,
        status_payload,
        seed=0,
        start="2027-01-10 11:00:00+00:00",
    )
    monkey.world.present.add(SECOND)
    try:
        await monkey.begin()
        entity = "sensor.bedroom_upper_unit_operating_hours"
        await monkey.run_actions([Action("advance", {"seconds": 7200})])
        before = float(hass.states.get(entity).state)
        assert before > 1.0
        await monkey.run_actions(
            [
                Action("cloud_topology", {"what": "second", "n": 0}),  # gone
                Action("advance", {"seconds": 8 * 3600}),  # a discovery runs
                Action("cloud_topology", {"what": "second", "n": 0}),  # back
                Action("advance", {"seconds": 8 * 3600}),
                Action("advance", {"seconds": 600}),
            ]
        )
        after = float(hass.states.get(entity).state)
        assert after >= before
        await monkey.end()
    finally:
        monkey.restore()


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-MONKEY-03: an empty discovery answer at setup is accepted and the "
        "stored lifetime counters of all units are dropped"
    ),
)
async def test_empty_discovery_at_start_keeps_the_counters(
    hass, hass_storage, houses_payload, status_payload, freezer
) -> None:
    """A restart while the cloud answers with an empty house list.

    The guard against an empty answer only works once devices are known, so
    the entry starts without units and the derived-data engine forgets what
    it had stored. When the cloud recovers, the counters begin at zero.
    """
    from .battery_monkey_helpers import SERIALS, Action, Monkey

    monkey = Monkey(
        hass,
        freezer,
        houses_payload,
        status_payload,
        seed=0,
        start="2027-01-10 11:00:00+00:00",
    )
    try:
        await monkey.begin()
        entity = "sensor.livingroom_living_room_operating_hours"
        await monkey.run_actions([Action("advance", {"seconds": 7200})])
        before = float(hass.states.get(entity).state)
        assert before > 1.0
        monkey.amnesty.update(SERIALS)  # the driver itself must not object
        await monkey.run_actions(
            [
                Action(
                    "cloud_fault",
                    {
                        "kind": "garbage",
                        "scope": "houses",
                        "code": 0,
                        "remaining": None,
                        "variant": 1,  # an empty list
                    },
                ),
                Action("restart", {"gap": 0}),
                Action("cloud_clear", {}),
                Action("advance", {"seconds": 1200}),
                Action("advance", {"seconds": 8 * 3600}),
            ]
        )
        assert float(hass.states.get(entity).state) >= before
        await monkey.end()
    finally:
        monkey.restore()
