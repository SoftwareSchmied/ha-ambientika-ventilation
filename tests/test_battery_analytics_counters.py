"""Battery T4: counters never fall (restart, midnight, DST, clock steps, unload)."""

from __future__ import annotations

import json
import random
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from custom_components.ambientika_ventilation.analytics import (
    AnalyticsConfig,
    AnalyticsEngine,
    Snapshot,
)

from .analytics_helpers import snap
from .battery_analytics_helpers import (
    BERLIN,
    TI_KEYS,
    WallClock,
    check_derived,
    iterations,
    random_outdoor,
    sticky_snapshot,
)

DT_CHOICES = (
    0.5,
    5.0,
    30.0,
    60.0,
    60.0,
    60.0,
    70.0,
    299.0,
    300.0,
    301.0,
    900.0,
    7200.0,
)
RESETTABLE = frozenset({"filter_hours"})  # drops to 0 at a filter reset (documented)
SERIALS = ("AA0000000001", "AA0000000002", "AA0000000003")
ZONES = {"AA0000000001": "z1", "AA0000000002": "z1", "AA0000000003": "z2"}
STARTS = (
    datetime(2026, 3, 28, 22, 0, tzinfo=UTC),  # night before the spring DST change
    datetime(2026, 10, 24, 21, 0, tzinfo=UTC),  # night before the autumn DST change
    datetime(2026, 12, 31, 22, 0, tzinfo=UTC),  # new year in Berlin
)


def _roundtrip(engine: AnalyticsEngine) -> AnalyticsEngine:
    other = AnalyticsEngine(engine.config)
    other.import_state(json.loads(json.dumps(engine.export_state())))
    return other


def _campaign(seed: int, steps: int, *, clock_steps: bool) -> None:
    rng = random.Random(seed)
    clock = WallClock(utc=rng.choice(STARTS))
    # a small filter limit keeps BUG-ANALYTICS-01 (prediction overflow) out of the way
    engine = AnalyticsEngine(AnalyticsConfig(filter_limit_h=20.0))
    last: dict[tuple[str, str], float] = {}
    last_changed: dict[tuple[str, str], float] = {}
    previous: dict[str, Snapshot | None] = {s: None for s in SERIALS}
    for index in range(steps):
        clock.advance(rng.choice(DT_CHOICES) * rng.choice([1.0, 1.0, 1.0, 0.37]))
        if clock_steps and rng.random() < 0.03:
            clock.jump_wall(rng.choice([-86400.0, -3600.0, -5.0, 5.0, 3600.0, 86400.0]))
        if rng.random() < 0.02:
            # restart: new monotonic origin, counters from the stored JSON
            engine = _roundtrip(engine)
            clock.mono = rng.uniform(10.0, 100.0)
            previous = {s: None for s in SERIALS}
        outdoor = random_outdoor(rng)
        for serial in SERIALS:
            if rng.random() < 0.2:
                continue
            snapshot = sticky_snapshot(rng, previous[serial], ZONES[serial])
            previous[serial] = snapshot
            derived = engine.update(serial, snapshot, clock.mono, clock.wall, outdoor)
            check_derived(derived)
            _assert_monotonic(seed, index, serial, "device", derived.values, last)
            _assert_monotonic(
                seed, index, serial, "device", derived.changed, last_changed
            )
        for zone in ("z1", "z2"):
            derived = engine.zone_values(zone, clock.mono)
            check_derived(derived)
            _assert_monotonic(seed, index, f"zone:{zone}", "zone", derived.values, last)
        derived = engine.house_values(clock.mono, outdoor)
        check_derived(derived)
        _assert_monotonic(seed, index, "house", "house", derived.values, last)
        # a throttled trailing value must not be older than the last written one
        for scope_id, changed in engine.flush(
            clock.mono, force=rng.random() < 0.1
        ).items():
            kind = "device" if scope_id in SERIALS else scope_id.split(":")[0]
            _assert_monotonic(seed, index, scope_id, kind, changed, last_changed)


def _assert_monotonic(
    seed: int,
    index: int,
    scope_id: str,
    kind: str,
    values: dict[str, Any],
    last: dict[tuple[str, str], float],
) -> None:
    for key in TI_KEYS[kind]:
        value = values.get(key)
        if value is None:
            continue
        slot = (scope_id, key)
        if slot in last and key not in RESETTABLE:
            assert value >= last[slot] - 1e-9, (
                f"seed={seed} step={index} {scope_id}.{key}: {last[slot]} -> {value}"
            )
        last[slot] = value


@pytest.mark.parametrize("seed", range(iterations(4)))
def test_counters_never_fall_without_clock_steps(seed: int) -> None:
    _campaign(seed, 400, clock_steps=False)


@pytest.mark.parametrize("seed", range(iterations(4)))
def test_counters_never_fall_with_clock_steps(seed: int) -> None:
    _campaign(1000 + seed, 400, clock_steps=True)


def _ti_values(
    engine: AnalyticsEngine, clock: WallClock, serial: str
) -> dict[str, float]:
    derived = engine.update(serial, snap(), clock.mono, clock.wall)
    return {k: derived.values[k] for k in TI_KEYS["device"]}


def test_counters_survive_dst_night_in_berlin() -> None:
    """A unit running across the 02:00 -> 03:00 and 03:00 -> 02:00 changes."""
    for start in (
        datetime(2026, 3, 28, 22, 0, tzinfo=UTC),
        datetime(2026, 10, 24, 21, 0, tzinfo=UTC),
    ):
        clock = WallClock(utc=start)
        engine = AnalyticsEngine()
        previous: dict[str, float] = {}
        total = 0.0
        for _ in range(24 * 60):  # 24 h at one update per minute
            derived = engine.update("S1", snap(), clock.mono, clock.wall)
            for key in TI_KEYS["device"]:
                value = derived.values[key]
                assert value >= previous.get(key, 0.0)
                previous[key] = value
            clock.advance(60)
            total += 60
        # the engine integrates monotonic time: 24 h of updates give ~24 h
        assert previous["operating_hours"] == pytest.approx(24.0, abs=0.02)
        assert derived.values["operating_hours_today"] <= 25.0


def test_midnight_split_matches_the_oracle_over_dst_days() -> None:
    """Per-day operating time equals the independent sum per local date."""
    rng = random.Random(7)
    clock = WallClock(utc=datetime(2026, 10, 23, 20, 0, tzinfo=UTC))
    engine = AnalyticsEngine()
    per_day: dict[str, float] = {}
    last: tuple[float, datetime] | None = None
    for _ in range(5 * 24 * 12):
        derived = engine.update("S1", snap(), clock.mono, clock.wall)
        today = clock.wall.date().isoformat()
        if last is not None:
            dt_eff = min(clock.mono - last[0], 300.0)
            # the interval belongs to the dates it spans, by real elapsed time
            span = (clock.utc - last[1]).total_seconds()
            start_wall = last[1].astimezone(BERLIN)
            if start_wall.date() == clock.wall.date():
                per_day[today] = per_day.get(today, 0.0) + dt_eff
            else:
                midnight = datetime.combine(
                    clock.wall.date(), datetime.min.time(), tzinfo=BERLIN
                )
                share = (midnight.astimezone(UTC) - last[1]).total_seconds() / span
                per_day[start_wall.date().isoformat()] = (
                    per_day.get(start_wall.date().isoformat(), 0.0) + dt_eff * share
                )
                per_day[today] = per_day.get(today, 0.0) + dt_eff * (1 - share)
        assert derived.values["operating_hours_today"] == pytest.approx(
            per_day.get(today, 0.0) / 3600.0, abs=0.006
        )
        last = (clock.mono, clock.utc)
        clock.advance(rng.choice([60.0, 240.0, 300.0]))
    # the day with 25 h (2026-10-25) must not exceed 25 h of operation
    assert per_day["2026-10-25"] / 3600.0 <= 25.0


def test_unload_reload_chain_never_loses_counters() -> None:
    """Export/import after every step (an unload on every update) is lossless."""
    rng = random.Random(3)
    clock = WallClock()
    engine = AnalyticsEngine()
    reference = AnalyticsEngine()
    for _ in range(300):
        clock.advance(rng.choice([30.0, 60.0, 120.0]))
        snapshot = snap(physical_stage=rng.choice(["low", "medium", "high"]))
        a = engine.update("S1", snapshot, clock.mono, clock.wall, None)
        b = reference.update("S1", snapshot, clock.mono, clock.wall, None)
        for key in TI_KEYS["device"]:
            assert a.values[key] >= 0
        engine = _roundtrip(engine)
        # the restored engine has no live moment: the interval of the restart is lost
        # (documented), so it can only be behind the uninterrupted one
        for key in TI_KEYS["device"]:
            assert a.values[key] <= b.values[key] + 1e-9


def test_wall_clock_step_back_does_not_reduce_counters() -> None:
    clock = WallClock()
    engine = AnalyticsEngine()
    for _ in range(10):
        engine.update("S1", snap(), clock.mono, clock.wall)
        clock.advance(60)
    before = engine.update("S1", snap(), clock.mono, clock.wall).values
    clock.jump_wall(-3 * 86400)
    after = engine.update("S1", snap(), clock.mono + 60, clock.wall).values
    for key in TI_KEYS["device"]:
        assert after[key] >= before[key]


def test_restart_never_credits_the_outage() -> None:
    clock = WallClock()
    engine = AnalyticsEngine()
    for _ in range(5):
        engine.update("S1", snap(), clock.mono, clock.wall)
        clock.advance(60)
    stored = json.loads(json.dumps(engine.export_state()))
    before = stored["devices"]["S1"]["operating_s"]
    restored = AnalyticsEngine()
    restored.import_state(stored)
    clock.jump_wall(7 * 86400)  # HA was down for a week
    clock.mono = 12.0
    derived = restored.update("S1", snap(), clock.mono, clock.wall)
    assert derived.values["operating_hours"] * 3600 == pytest.approx(before, abs=19)
    # the first interval after the restart is credited to nothing at all
    clock.advance(60)
    derived = restored.update("S1", snap(), clock.mono, clock.wall)
    assert derived.values["operating_hours"] * 3600 == pytest.approx(
        before + 60, abs=19
    )


def test_filter_hours_only_fall_at_a_filter_reset() -> None:
    rng = random.Random(11)
    clock = WallClock()
    engine = AnalyticsEngine()
    previous = 0.0
    for _ in range(400):
        clock.advance(rng.choice([30.0, 60.0, 300.0]))
        # status never goes Medium/Bad -> Good: no reset can happen
        status = rng.choice(["Good", "Good", "Medium", "Bad"]) if _ < 300 else "Bad"
        derived = engine.update(
            "S1", snap(filter_status=status), clock.mono, clock.wall
        )
        value = derived.values["filter_hours"]
        if derived.values["filter_last_reset"] is None:
            assert value >= previous - 1e-9
        previous = value


# ---------------------------------------------------------------- scope totals


def _scope_campaign(seed: int, steps: int) -> None:
    """Units hop between zones and houses, vanish, return, and the engine restarts."""
    rng = random.Random(seed)
    clock = WallClock(utc=rng.choice(STARTS))
    engine = AnalyticsEngine()
    serials = ("U1", "U2", "U3", "U4")
    previous: dict[str, Snapshot | None] = {s: None for s in serials}
    zone_of = {s: rng.choice(["z1", "z2"]) for s in serials}
    house_of = {s: rng.choice(["H1", "H2"]) for s in serials}
    last: dict[tuple[str, str], float] = {}
    for index in range(steps):
        clock.advance(rng.choice([30.0, 60.0, 60.0, 120.0, 400.0]))
        roll = rng.random()
        if roll < 0.04:
            serial = rng.choice(serials)
            zone_of[serial] = rng.choice(["z1", "z2", "z3"])
        elif roll < 0.06:
            serial = rng.choice(serials)
            house_of[serial] = rng.choice(["H1", "H2"])
        elif roll < 0.08:
            engine.forget(rng.choice(serials))  # role set to NotConfigured
        elif roll < 0.10:
            engine = _roundtrip(engine)
            clock.mono = rng.uniform(10.0, 50.0)
        for serial in serials:
            if rng.random() < 0.25:
                continue  # the unit is absent from this update
            snapshot = sticky_snapshot(rng, previous[serial], zone_of[serial])
            snapshot = replace(snapshot, house=house_of[serial])
            previous[serial] = snapshot
            engine.update(serial, snapshot, clock.mono, clock.wall, random_outdoor(rng))
        for zone in ("z1", "z2", "z3"):
            values = engine.zone_values(zone, clock.mono).values
            _assert_monotonic(seed, index, f"zone:{zone}", "zone", values, last)
        for house in ("H1", "H2"):
            values = engine.house_values(clock.mono, None, house).values
            _assert_monotonic(seed, index, f"house:{house}", "house", values, last)
        values = engine.house_values(clock.mono).values
        _assert_monotonic(seed, index, "house", "house", values, last)


@pytest.mark.parametrize("seed", range(iterations(6)))
def test_zone_and_house_totals_never_fall_when_units_move_vanish_and_return(
    seed: int,
) -> None:
    _scope_campaign(2000 + seed, 250)
