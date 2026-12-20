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


