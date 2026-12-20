"""Scope totals, counters and throttle of the derived-data engine (deep review 10)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from custom_components.ambientika_ventilation.analytics import (
    SCOPE_GRACE_DAYS,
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


# ------------------------------------------------------------------ D7


def test_total_does_not_drop_when_a_unit_leaves_the_zone() -> None:
    clock = Clock()
    engine = two_units(clock)
    before = zone_energy(engine, clock)
    assert before > 0
    engine.forget("B")  # role set to NotConfigured: the engine loses its counters
    assert zone_energy(engine, clock) == pytest.approx(before)
    assert engine.house_values(clock.mono).values["house_units"] == 1


def test_total_does_not_jump_when_a_unit_joins_the_zone() -> None:
    clock = Clock()
    engine = AnalyticsEngine()
    run(engine, clock, snap(zone="z1"), 3600, serial="A")
    run(engine, clock, snap(zone="z2"), 3600, serial="B")
    z1 = zone_energy(engine, clock)
    # B moves into zone z1: the zone keeps its total, B adds only what follows
    step(engine, clock, snap(zone="z1"), serial="B")
    assert zone_energy(engine, clock) == pytest.approx(z1, abs=0.001)
    run(engine, clock, snap(zone="z1"), 3600, serial="B")
    grown = zone_energy(engine, clock) - z1
    assert grown == pytest.approx(0.0042, abs=0.0005)  # B's own hour (4.2 W)


def test_total_never_decreases_when_a_forgotten_unit_returns() -> None:
    clock = Clock()
    engine = two_units(clock)
    run(engine, clock, snap(physical_stage="high"), 3600, serial="B")
    values = []
    engine.forget("B")
    values.append(zone_energy(engine, clock))
    step(engine, clock, snap(physical_stage="high"), serial="B")
    values.append(zone_energy(engine, clock))
    run(engine, clock, snap(physical_stage="high"), 600, serial="B")
    values.append(zone_energy(engine, clock))
    assert values == sorted(values)
    assert values[-1] > values[0]  # the new counters add from zero


def test_house_totals_follow_the_same_rule() -> None:
    clock = Clock()
    engine = two_units(clock)
    before = house_energy(engine, clock)
    engine.forget("A")
    assert house_energy(engine, clock) == pytest.approx(before)


def test_totals_survive_a_restart_and_a_vanished_unit() -> None:
    clock = Clock()
    engine = two_units(clock)
    before = zone_energy(engine, clock)
    engine.forget("B")
    zone_energy(engine, clock)
    state = json.loads(json.dumps(engine.export_state()))
    assert state["version"] == 2

    restored = AnalyticsEngine()
    restored.import_state(state)
    assert restored.export_state() == state
    step(restored, clock, snap(physical_stage="high"), serial="A")
    assert zone_energy(restored, clock) >= before - 1e-9


def test_version_one_store_starts_the_totals_from_the_unit_counters() -> None:
    clock = Clock()
    engine = two_units(clock)
    state = json.loads(json.dumps(engine.export_state()))
    expected = zone_energy(engine, clock)
    state["version"] = 1
    del state["scopes"]

    migrated = AnalyticsEngine()
    migrated.import_state(state)
    step(migrated, clock, snap(physical_stage="high"), serial="A")
    step(migrated, clock, snap(physical_stage="high"), serial="B")
    assert zone_energy(migrated, clock) == pytest.approx(expected, abs=0.001)
    assert migrated.export_state()["version"] == 2


def test_units_away_longer_than_the_grace_period_are_forgotten() -> None:
    clock = Clock()
    engine = two_units(clock)
    zone_energy(engine, clock)
    engine.forget("B")
    zone_energy(engine, clock)
    scope = engine.export_state()["scopes"]["zone:z1"]
    assert "B" in scope["members"]
    clock.advance(SCOPE_GRACE_DAYS * 86400 + 3600)
    step(engine, clock, snap(physical_stage="high"), serial="A")
    zone_energy(engine, clock)
    assert "B" not in engine.export_state()["scopes"]["zone:z1"]["members"]


def test_scope_without_visits_is_dropped_after_the_grace_period() -> None:
    clock = Clock()
    engine = two_units(clock)
    zone_energy(engine, clock)
    step(engine, clock, snap(zone="z9"), serial="C")
    zone_energy(engine, clock, "z9")
    clock.advance(SCOPE_GRACE_DAYS * 86400 + 3600)
    step(engine, clock, snap(physical_stage="high"), serial="A")
    zone_energy(engine, clock)
    assert "zone:z9" not in engine.export_state()["scopes"]


# ------------------------------------------------------------------ D9


def test_partial_total_is_marked() -> None:
    clock = Clock()
    engine = AnalyticsEngine()
    step(engine, clock, snap(physical_stage="low"), serial="A")
    step(engine, clock, snap(physical_stage=None, fan_speed=None), serial="B")
    zone = engine.zone_values("z1", clock.mono).values
    assert zone["zone_airflow"] == 20
    assert zone["zone_airflow_partial"] is True
    assert zone["zone_power_partial"] is True
    step(engine, clock, snap(physical_stage="low"), serial="B")
    zone = engine.zone_values("z1", clock.mono).values
    assert zone["zone_airflow"] == 40
    assert zone["zone_airflow_partial"] is None


def test_all_unknown_total_is_unknown_not_partial() -> None:
    clock = Clock()
    engine = AnalyticsEngine()
    step(engine, clock, snap(physical_stage=None, fan_speed=None), serial="A")
    zone = engine.zone_values("z1", clock.mono).values
    assert zone["zone_airflow"] is None
    assert zone["zone_airflow_partial"] is None


def test_a_change_of_the_partial_mark_is_reported_at_once() -> None:
    clock = Clock()
    engine = AnalyticsEngine()
    step(engine, clock, snap(physical_stage="low"), serial="A")
    step(engine, clock, snap(physical_stage="low"), serial="B")
    engine.zone_values("z1", clock.mono)
    # B's stage becomes unknown; A's 20 stays, so the value is unchanged
    step(engine, clock, snap(physical_stage=None, fan_speed=None), serial="B")
    derived = engine.zone_values("z1", clock.mono + 1)
    assert derived.values["zone_airflow"] == 20  # 40 before: reported anyway
    step(engine, clock, snap(physical_stage="low"), serial="B")
    assert "zone_airflow" in engine.zone_values("z1", clock.mono + 2).changed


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


# ------------------------------------------------------------------ D10


def test_a_value_held_back_by_the_throttle_is_written_when_the_window_ends() -> None:
    clock = Clock()
    engine = AnalyticsEngine()
    first = step(engine, clock, snap(physical_stage="low"))
    assert first.changed["airflow"] == 20
    clock.advance(10)
    second = step(engine, clock, snap(physical_stage="high"))
    assert "airflow" not in second.changed  # inside the 60 s window
    assert engine.flush(clock.mono + 30) == {}
    flushed = engine.flush(clock.mono + 51)
    assert flushed["S1"]["airflow"] == 60
    assert engine.flush(clock.mono + 120) == {}  # written once


def test_a_value_that_flaps_back_is_not_flushed() -> None:
    clock = Clock()
    engine = AnalyticsEngine()
    step(engine, clock, snap(physical_stage="low"))
    clock.advance(10)
    step(engine, clock, snap(physical_stage="high"))
    clock.advance(10)
    step(engine, clock, snap(physical_stage="low"))
    flushed = engine.flush(clock.mono + 120)
    assert all("airflow" not in values for values in flushed.values())


def test_flush_writes_the_newest_value_only() -> None:
    clock = Clock()
    engine = AnalyticsEngine()
    step(engine, clock, snap(physical_stage="low"))
    clock.advance(10)
    step(engine, clock, snap(physical_stage="medium"))
    clock.advance(10)
    step(engine, clock, snap(physical_stage="high"))
    flushed = engine.flush(clock.mono + 60)
    assert [v["airflow"] for v in flushed.values() if "airflow" in v] == [60]
