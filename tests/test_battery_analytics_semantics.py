"""Battery T4: validity, held values, averages, totals and commands by specification."""

from __future__ import annotations

import itertools
import random
from datetime import timedelta
from typing import Any

import pytest
from custom_components.ambientika_ventilation.analytics import (
    AnalyticsEngine,
    Derived,
    Snapshot,
)

from .analytics_helpers import snap
from .battery_analytics_helpers import WallClock, check_derived, iterations

H = 3600.0


def feed(
    engine: AnalyticsEngine,
    clock: WallClock,
    snapshot: Snapshot,
    seconds: float,
    *,
    every: float = 60.0,
    serial: str = "S1",
) -> Derived:
    derived = engine.update(serial, snapshot, clock.mono, clock.wall)
    elapsed = 0.0
    while elapsed < seconds - 1e-9:
        step = min(every, seconds - elapsed)
        clock.advance(step)
        elapsed += step
        derived = engine.update(serial, snapshot, clock.mono, clock.wall)
    return derived


STOPPED = snap(
    power=False,
    running=False,
    direction="stopped",
    coupling="idle",
    operating_mode="Off",
    temperature=15,
    humidity=80,
)


# ---------------------------------------------------------------- validity


@pytest.mark.parametrize(("seconds", "valid"), [(299, False), (300, True), (301, True)])
def test_measurement_becomes_valid_after_exactly_five_minutes(
    seconds: float, valid: bool
) -> None:
    clock = WallClock()
    engine = AnalyticsEngine()
    derived = engine.update("S1", snap(), clock.mono, clock.wall)
    assert derived.values["measurement_valid"] is False
    assert derived.values["measurement_context"] == "settling"
    clock.advance(seconds)
    derived = engine.update("S1", snap(), clock.mono, clock.wall)
    assert derived.values["measurement_valid"] is valid


def test_idle_and_unknown_snapshots_restart_the_settle_time() -> None:
    clock = WallClock()
    engine = AnalyticsEngine()
    feed(engine, clock, snap(), 600)
    for gap in (STOPPED, snap(power=None, running=None, direction=None)):
        derived = feed(engine, clock, gap, 60)
        assert derived.values["measurement_valid"] is False
        derived = feed(engine, clock, snap(), 240)
        assert derived.values["measurement_valid"] is False  # 4 minutes only
        derived = feed(engine, clock, snap(), 60)
        assert derived.values["measurement_valid"] is True


def test_duct_air_readings_never_reach_the_room_values() -> None:
    clock = WallClock()
    engine = AnalyticsEngine()
    derived = feed(engine, clock, STOPPED, 3600)
    for key in (
        "room_temperature",
        "room_humidity",
        "dew_point",
        "absolute_humidity",
        "comfort",
        "temperature_avg",
        "humidity_avg",
        "humidity_setpoint_distance",
    ):
        assert derived.values[key] is None, key
    derived = feed(
        engine, clock, snap(temperature=22, humidity=45, direction="reversing"), 400
    )


def test_room_values_are_held_for_twelve_hours_then_unknown() -> None:
    clock = WallClock()
    engine = AnalyticsEngine()
    feed(engine, clock, snap(temperature=22, humidity=45), 600)
    derived = feed(engine, clock, STOPPED, 12 * H - 1800, every=300)
    assert derived.values["room_temperature"] == 22
    assert derived.values["room_humidity"] == 45
    assert derived.values["comfort"] == "comfortable"  # from the held humidity
    assert derived.values["dew_point"] == pytest.approx(9.5, abs=0.1)
    derived = feed(engine, clock, STOPPED, 2 * 1800, every=300)
    for key in (
        "room_temperature",
        "room_humidity",
        "comfort",
        "dew_point",
        "absolute_humidity",
    ):
        assert derived.values[key] is None, key


@pytest.mark.xfail(
    strict=True,
    reason="BUG-ANALYTICS-03: one shared timestamp keeps a stale humidity (or "
    "temperature) alive while the other reading keeps arriving "
    "(analytics.py _validity: held_at is set for either reading)",
)
def test_a_humidity_that_stays_invalid_expires_after_twelve_hours() -> None:
    clock = WallClock()
    engine = AnalyticsEngine()
    feed(engine, clock, snap(temperature=22, humidity=45), 600)
    # the humidity sensor fails (unknown), the temperature keeps arriving
    derived = feed(
        engine, clock, snap(temperature=22, humidity=None), 13 * H, every=300
    )
    assert derived.values["room_temperature"] == 22
    assert derived.values["room_humidity"] is None
    assert derived.values["comfort"] is None
    assert derived.values["dew_point"] is None


@pytest.mark.xfail(
    strict=True,
    reason="BUG-ANALYTICS-03: same shared timestamp for the temperature",
)
def test_a_temperature_that_stays_invalid_expires_after_twelve_hours() -> None:
    clock = WallClock()
    engine = AnalyticsEngine()
    feed(engine, clock, snap(temperature=22, humidity=45), 600)
    derived = feed(
        engine, clock, snap(temperature=None, humidity=45), 13 * H, every=300
    )
    assert derived.values["room_humidity"] == 45
    assert derived.values["room_temperature"] is None
    assert derived.values["dew_point"] is None


# ----------------------------------------------------------------- averages


def test_average_is_live_ten_minutes_then_held_up_to_twelve_hours() -> None:
    clock = WallClock()
    engine = AnalyticsEngine()
    derived = feed(engine, clock, snap(temperature=21, humidity=50), 1800)
    assert derived.values["temperature_avg"] == 21.0
    assert derived.values["temperature_avg_held"] is False
    assert derived.values["temperature_avg_held_since"] is None
    live_until = clock.wall
    derived = feed(engine, clock, STOPPED, 540, every=60)
    assert derived.values["temperature_avg_held"] is False  # still live (< 10 min)
    derived = feed(engine, clock, STOPPED, 600, every=60)
    assert derived.values["temperature_avg"] == 21.0
    assert derived.values["temperature_avg_held"] is True
    since = derived.values["temperature_avg_held_since"]
    assert since is not None
    assert abs((since - live_until).total_seconds()) <= 600
    derived = feed(engine, clock, STOPPED, 12 * H, every=300)
    assert derived.values["temperature_avg"] is None
    assert derived.values["temperature_avg_held"] is None
    assert derived.values["temperature_avg_held_since"] is None


def test_held_mean_survives_a_restart_and_expires_on_time() -> None:
    import json

    clock = WallClock()
    engine = AnalyticsEngine()
    feed(engine, clock, snap(temperature=21, humidity=50), 1800)
    feed(engine, clock, STOPPED, 1500, every=60)
    restored = AnalyticsEngine()
    restored.import_state(json.loads(json.dumps(engine.export_state())))
    clock.mono = 10.0
    derived = restored.update("S1", STOPPED, clock.mono, clock.wall)
    assert derived.values["humidity_avg"] == 50.0
    assert derived.values["humidity_avg_held"] is True
    clock.advance(12 * H)
    derived = restored.update("S1", STOPPED, clock.mono, clock.wall)
    assert derived.values["humidity_avg"] is None


def test_readings_held_back_by_the_filter_never_enter_the_average() -> None:
    clock = WallClock()
    engine = AnalyticsEngine()
    feed(engine, clock, snap(temperature=21, humidity=50), 1200)
    derived = feed(
        engine, clock, snap(temperature=21, humidity=99, readings_held=True), 1200
    )
    assert derived.values["humidity_avg"] == pytest.approx(50.0, abs=0.1)
    assert derived.values["room_humidity"] in (50, 99)


# ------------------------------------------------------------ zone totals


def test_zone_totals_with_a_partly_failed_unit() -> None:
    clock = WallClock()
    engine = AnalyticsEngine()
    for _ in range(10):
        engine.update("A", snap(physical_stage="high"), clock.mono, clock.wall)
        engine.update("B", snap(physical_stage="low"), clock.mono, clock.wall)
        clock.advance(60)
    zone = engine.zone_values("z1", clock.mono).values
    assert zone["zone_airflow"] == 80 and zone["zone_power"] == pytest.approx(10.9)
    assert zone["zone_running_units"] == 2 and zone["zone_units"] == 2
    # B reports nothing known any more (stage, direction and power gone)
    blind = snap(
        power=None,
        running=None,
        direction=None,
        coupling=None,
        physical_stage=None,
        fan_speed=None,
        operating_mode=None,
    )
    engine.update("A", snap(physical_stage="high"), clock.mono, clock.wall)
    engine.update("B", blind, clock.mono, clock.wall)
    result = engine.zone_values("z1", clock.mono)
    zone = result.values
    assert zone["zone_airflow"] == 60
    assert zone["zone_airflow_partial"] is True
    assert zone["zone_running_units"] == 1
    assert zone["zone_units"] == 2
    # both blind: unknown, not zero
    engine.update("A", blind, clock.mono, clock.wall)
    zone = engine.zone_values("z1", clock.mono).values
    assert zone["zone_airflow"] is None and zone["zone_power"] is None
    assert zone["zone_airflow_partial"] is None
    assert zone["zone_running_units"] == 0


@pytest.mark.parametrize("seed", range(iterations(4)))
def test_house_equals_sum_of_zones_for_live_values(seed: int) -> None:
    rng = random.Random(seed)
    clock = WallClock()
    engine = AnalyticsEngine()
    zones = {"A": "z1", "B": "z1", "C": "z2", "D": "z3"}
    for round_ in range(60):
        clock.advance(60)
        for serial, zone in zones.items():
            if round_ and rng.random() < 0.15:
                continue
            stage = rng.choice(["night", "low", "medium", "high", None])
            engine.update(
                serial,
                snap(
                    zone=zone,
                    physical_stage=stage,
                    fan_speed=None,
                    operating_mode=rng.choice(["Smart", "Night", None]),
                ),
                clock.mono,
                clock.wall,
            )
        house = engine.house_values(clock.mono).values
        parts = [engine.zone_values(z, clock.mono).values for z in ("z1", "z2", "z3")]
        for key in ("airflow", "power"):
            known = [p[f"zone_{key}"] for p in parts if p[f"zone_{key}"] is not None]
            if known:
                assert house[f"house_{key}"] == pytest.approx(sum(known), abs=0.06)
            else:
                assert house[f"house_{key}"] is None
        assert house["house_units"] == 4
        assert house["house_running_units"] == sum(
            p["zone_running_units"] for p in parts
        )


# ----------------------------------------------------------------- commands


@pytest.mark.parametrize("seed", range(iterations(8)))
def test_command_counters_obey_their_invariants(seed: int) -> None:
    rng = random.Random(seed)
    engine = AnalyticsEngine()
    now = 100.0
    tokens = itertools.count()
    live: list[int] = []
    previous = (0, 0, 0, 0)
    for _ in range(300):
        now += rng.choice([0.5, 5.0, 30.0, 59.9, 60.0, 61.0])
        action = rng.choice(
            ["send", "send", "confirm_c", "confirm_l", "reject", "tick"]
        )
        if action == "send":
            token = next(tokens)
            live.append(token)
            engine.command_sent("S1", token, now)
        elif action.startswith("confirm") and live:
            engine.command_confirmed(
                "S1",
                rng.choice(live),
                now,
                "cloud" if action.endswith("c") else "local",
            )
        elif action == "reject" and live:
            engine.command_rejected("S1", rng.choice(live), now)
        else:
            engine.expire_commands("S1", now)
        values = engine.update("S1", snap(), now, WallClock().wall).values
        counts = tuple(
            values[k]
            for k in (
                "commands_sent",
                "commands_confirmed",
                "commands_unconfirmed",
                "commands_rejected",
            )
        )
        assert all(c >= p for c, p in zip(counts, previous, strict=True)), (
            seed,
            counts,
        )
        assert counts[1] <= counts[0] and counts[2] <= counts[0]
        assert counts[1] + counts[2] <= counts[0]  # confirmed and expired never both
        average = values["command_latency_average"]
        assert average is None or average >= 0
        previous = counts


def test_unconfirmed_after_sixty_seconds_and_late_confirmation_is_ignored() -> None:
    engine = AnalyticsEngine()
    engine.command_sent("S1", 1, 0.0)
    assert engine.command_confirmed("S1", 1, 59.9) is not None
    engine.command_sent("S1", 2, 100.0)
    assert engine.command_confirmed("S1", 2, 160.0) is None  # exactly at the timeout
    values = engine.update("S1", snap(), 161.0, WallClock().wall).values
    assert values["commands_sent"] == 2
    assert values["commands_confirmed"] == 1
    assert values["commands_unconfirmed"] == 1


# --------------------------------------------------------- state matrix


MATRIX = list(
    itertools.product(
        (True, False, None),
        (True, False, None),
        ("exhaust", "intake", "stopped", None),
        ("opposite", "same", "idle", None),
        ("Smart", "Auto", "ManualHeatRecovery", "Night", "Off", "TimedExpulsion", None),
        (None, "low", "turbo"),
    )
)


def test_every_state_combination_gives_consistent_values() -> None:
    """Power x running x direction x coupling x mode x stage (2 268 combinations)."""
    for power, running, direction, coupling, mode, stage in MATRIX:
        clock = WallClock()
        engine = AnalyticsEngine()
        snapshot = snap(
            power=power,
            running=running,
            direction=direction,
            coupling=coupling,
            operating_mode=mode,
            physical_stage=stage,
            fan_speed="High" if stage is None else None,
        )
        engine.update("S1", snapshot, clock.mono, clock.wall)
        clock.advance(60)
        derived = engine.update("S1", snapshot, clock.mono, clock.wall)
        check_derived(derived)
        values: dict[str, Any] = derived.values
        label = (power, running, direction, coupling, mode, stage)
        airflow, fresh = values["airflow"], values["fresh_air_flow"]
        assert airflow is None or airflow in (0, 10, 20, 60), label
        if airflow is None:
            assert fresh is None, label
        else:
            assert 0 <= fresh <= airflow, label
        watts = values["power_estimate"]
        assert watts is None or watts >= 0.5 - 1e-9, label
        if airflow == 0:
            assert watts == pytest.approx(0.5), label  # standby only
        # the minute just credited
        assert values["operating_hours"] <= values["operating_hours_today"] + 0.01
        assert airflow is None or values["air_volume"] <= airflow / 60 + 0.051, label
        assert values["energy_estimate"] * 3.6e6 / 60 <= 6.7 + 0.01, label
        assert values["measurement_context"] in {
            "stopped",
            "settling",
            "exhaust",
            "intake",
            "reversing",
            "running",
            "unknown",
        }, label
        assert values["damper_state"] in (None, "closed", "opening", "open", "closing")
        assert values["smart_behaviour"] in (
            None,
            "idle",
            "heat_recovery",
            "night_heat_recovery",
            "free_cooling",
        ), label
        if mode != "Smart" and mode != "Off":
            assert values["smart_behaviour"] is None, label
        if mode not in ("Smart", None):
            assert values["free_cooling_active"] is False, label
        # a unit that is off cannot be exhausting or reducing for the night
        if power is False and mode not in (None,):
            assert values["timed_exhaust_active"] is False, label
            assert values["humidity_exhaust_active"] in (False, None), label
    assert timedelta(0) == timedelta(0)


# ------------------------------------------------- differential oracle (docs)

FLOW = {"night": 10.0, "low": 20.0, "medium": 40.0, "high": 60.0, "turbo": 60.0}
WATT = {"night": 3.9, "low": 4.2, "medium": 5.5, "high": 6.7, "turbo": 6.7}
STANDBY = 0.5
DUTY = 60.0 / 70.0


def _classes(stage: str) -> dict[str, Snapshot]:
    base: dict[str, Any] = {
        "operating_mode": "ManualHeatRecovery",
        "physical_stage": stage,
        "fan_speed": None,
        "temperature": None,
        "humidity": None,
    }
    return {
        "exhaust": snap(
            power=True, running=True, direction="exhaust", coupling="opposite", **base
        ),
        "intake": snap(
            power=True, running=True, direction="intake", coupling="opposite", **base
        ),
        "reversing": snap(
            power=True, running=False, direction="stopped", coupling="opposite", **base
        ),
        "off": snap(
            power=False,
            running=False,
            direction="stopped",
            coupling="idle",
            **{**base, "operating_mode": "Off", "physical_stage": None},
        ),
        "cloud": snap(
            power=True,
            running=True,
            direction=None,
            coupling=None,
            **{**base, "physical_stage": None, "fan_speed": stage.capitalize()},
        ),
    }


@pytest.mark.parametrize("seed", range(iterations(10)))
def test_counters_match_an_independent_integration_of_the_documented_model(
    seed: int,
) -> None:
    rng = random.Random(seed)
    clock = WallClock()
    engine = AnalyticsEngine()
    operating = on = volume = energy = 0.0
    directions: dict[str, float] = {}
    previous: tuple[str, str] | None = None
    last_mono: float | None = None
    for _ in range(300):
        stage = rng.choice(list(FLOW))
        kind = rng.choice(["exhaust", "intake", "reversing", "off", "cloud"])
        dt = rng.choice([10.0, 60.0, 70.0, 299.0, 300.0, 301.0, 1000.0])
        clock.advance(dt)
        if previous is not None and last_mono is not None:
            credited = min(clock.mono - last_mono, 300.0)
            kind0, stage0 = previous
            if kind0 != "off":
                on += credited
                operating += credited
            if kind0 in ("exhaust", "intake"):
                volume += FLOW[stage0] * credited / 3600
                energy += WATT[stage0] * credited / 3.6e6
            elif kind0 == "cloud":
                volume += FLOW[stage0] * DUTY * credited / 3600
                energy += (
                    (DUTY * WATT[stage0] + (1 - DUTY) * STANDBY) * credited / 3.6e6
                )
            else:
                energy += STANDBY * credited / 3.6e6
            key = {
                "exhaust": "exhaust",
                "intake": "intake",
                "reversing": "stopped",
                "off": "stopped",
            }.get(kind0)
            if key:
                directions[key] = directions.get(key, 0.0) + credited
        snapshot = _classes(stage)[kind]
        derived = engine.update("S1", snapshot, clock.mono, clock.wall)
        previous, last_mono = (kind, stage), clock.mono
        values = derived.values
        assert values["operating_hours"] == pytest.approx(
            operating / 3600, abs=0.006
        ), seed
        assert values["on_hours"] == pytest.approx(on / 3600, abs=0.006), seed
        assert values["air_volume"] == pytest.approx(volume, abs=0.051), seed
        assert values["energy_estimate"] == pytest.approx(energy, abs=0.0006), seed
        for key, seconds in directions.items():
            assert values[f"runtime_direction_{key}"] == pytest.approx(
                seconds / 3600, abs=0.006
            ), (seed, key)
