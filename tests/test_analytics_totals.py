"""Scope totals, counters and throttle of the derived-data engine (deep review 10)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from custom_components.ambientika_ventilation.analytics import (
    AnalyticsEngine,
)

from .analytics_helpers import Clock, run, snap, step


def zone_energy(engine: AnalyticsEngine, clock: Clock, zone: str = "z1") -> float:
    return float(engine.zone_values(zone, clock.mono).values["zone_energy"])


def house_energy(engine: AnalyticsEngine, clock: Clock) -> float:
    return float(engine.house_values(clock.mono).values["house_energy"])


def two_units(clock: Clock) -> AnalyticsEngine:
    engine = AnalyticsEngine()
    for _ in range(61):  # one hour at 6.7 W each
        step(engine, clock, snap(physical_stage="high"), serial="A")
        step(engine, clock, snap(physical_stage="high"), serial="B")
        clock.advance(60)
    return engine


# ------------------------------------------------------------------ D6


def test_commands_confirmed_never_decreases() -> None:
    clock = Clock()
    engine = AnalyticsEngine()
    engine.command_sent("S1", 1, clock.mono)
    engine.command_confirmed("S1", 1, clock.mono)
    before = step(engine, clock, snap()).values["commands_confirmed"]
    engine.command_rejected("S1", 1, clock.mono)
    after = step(engine, clock, snap()).values
    assert after["commands_confirmed"] >= before
    assert after["commands_rejected"] == 1


# ------------------------------------------------------------------ D8


def test_the_interval_over_midnight_is_split_between_the_days() -> None:
    tz = ZoneInfo("Europe/Berlin")
    clock = Clock(wall=datetime(2026, 11, 10, 23, 59, 0, tzinfo=tz))
    engine = AnalyticsEngine()
    step(engine, clock, snap())
    clock.advance(60)  # one poll: 23:59 to 00:00 ... then another 60 s
    step(engine, clock, snap())
    clock.advance(60)
    step(engine, clock, snap())
    # 23:59-00:00 belongs to the old day, 00:00-00:01 to the new one
    usage = engine.export_state()["devices"]["S1"]["usage"]
    assert usage["2026-11-10"] == pytest.approx(60.0)
    assert usage["2026-11-11"] == pytest.approx(60.0)


def test_a_long_interval_is_split_in_proportion() -> None:
    tz = ZoneInfo("Europe/Berlin")
    clock = Clock(wall=datetime(2026, 11, 10, 23, 58, 0, tzinfo=tz))
    engine = AnalyticsEngine()
    step(engine, clock, snap())
    clock.advance(240)  # 23:58 to 00:02, below the 300 s outage cap
    step(engine, clock, snap())
    usage = engine.export_state()["devices"]["S1"]["usage"]
    assert usage["2026-11-10"] == pytest.approx(120.0)
    assert usage["2026-11-11"] == pytest.approx(120.0)


def test_the_split_follows_the_local_midnight_on_a_dst_night() -> None:
    # Havana skips 00:00-01:00 on 2026-03-08: that local midnight does not exist,
    # the day starts at 05:00 UTC.
    tz = ZoneInfo("America/Havana")
    start = datetime(2026, 3, 7, 23, 58, tzinfo=tz)
    assert start.astimezone(UTC) == datetime(2026, 3, 8, 4, 58, tzinfo=UTC)
    clock = Clock(wall=start)
    engine = AnalyticsEngine()
    step(engine, clock, snap())
    clock.advance(240)
    step(engine, clock, snap())
    assert clock.wall.astimezone(UTC) == datetime(2026, 3, 8, 5, 2, tzinfo=UTC)
    usage = engine.export_state()["devices"]["S1"]["usage"]
    assert usage["2026-03-07"] == pytest.approx(120.0)
    assert usage["2026-03-08"] == pytest.approx(120.0)


