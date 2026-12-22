"""Battery T4: store round trip, old stores, corrupt stores, alarm restore."""

from __future__ import annotations

import copy
import json
import random
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from custom_components.ambientika_ventilation.analytics import AnalyticsEngine

from .analytics_helpers import snap
from .battery_analytics_helpers import (
    STORE_BETA1,
    STORE_BETA2,
    TI_KEYS,
    WallClock,
    check_derived,
    iterations,
    random_outdoor,
    sticky_snapshot,
)

SERIALS = ("AA0000000001", "AA0000000002")


def _fresh(data: dict[str, Any]) -> AnalyticsEngine:
    engine = AnalyticsEngine()
    engine.import_state(copy.deepcopy(data))
    return engine


# ------------------------------------------------------------ released stores


@pytest.mark.parametrize("store", [STORE_BETA1, STORE_BETA2], ids=["beta1", "beta2"])
def test_old_store_counters_continue_and_never_fall(store: dict[str, Any]) -> None:
    engine = _fresh(store)
    assert set(engine.serials) == set(SERIALS)
    stored = store["devices"][SERIALS[0]]
    clock = WallClock(utc=datetime(2026, 12, 1, 12, tzinfo=UTC))
    first = None
    for _ in range(20):
        for serial in SERIALS:
            derived = engine.update(serial, snap(), clock.mono, clock.wall)
            check_derived(derived)
            if serial == SERIALS[0] and first is None:
                first = derived
        clock.advance(60)
    assert first is not None
    # the first update after a restart credits nothing: the counters resume
    assert first.values["operating_hours"] == pytest.approx(
        stored["operating_s"] / 3600, abs=0.006
    )
    assert first.values["energy_estimate"] == pytest.approx(
        stored["energy_kwh"], abs=0.0006
    )
    assert derived.values["operating_hours"] > first.values["operating_hours"]
    # the means of an old store start unknown and no alarm is restored
    assert first.values["temperature_avg"] is None


def test_beta1_scopes_start_from_the_sum_of_unit_counters() -> None:
    engine = _fresh(STORE_BETA1)
    total = sum(d["energy_kwh"] for d in STORE_BETA1["devices"].values())
    clock = WallClock(utc=datetime(2026, 12, 1, 12, tzinfo=UTC))
    for serial in SERIALS:
        engine.update(serial, snap(), clock.mono, clock.wall)
    zone = engine.zone_values("z1", clock.mono).values["zone_energy"]
    house = engine.house_values(clock.mono).values["house_energy"]
    assert zone == pytest.approx(total, abs=0.0006)
    assert house == pytest.approx(total, abs=0.0006)


def test_beta2_scopes_keep_their_totals() -> None:
    engine = _fresh(STORE_BETA2)
    zone_stored = STORE_BETA2["scopes"]["zone:z1"]["totals"]["energy_kwh"]
    clock = WallClock(utc=datetime(2026, 12, 1, 12, tzinfo=UTC))
    for serial in SERIALS:
        engine.update(serial, snap(), clock.mono, clock.wall)
    zone = engine.zone_values("z1", clock.mono).values["zone_energy"]
    assert zone == pytest.approx(zone_stored, abs=0.0006)
    assert zone >= round(zone_stored, 3) - 1e-9


def test_store_missing_or_unusable_is_a_clean_start() -> None:
    for data in (None, {}, [], "x", {"version": 99, "devices": {}}, {"version": 2}):
        engine = AnalyticsEngine()
        engine.import_state(data)  # type: ignore[arg-type]
        assert engine.serials == ()
        engine.import_state({"version": 2, "devices": []})
        engine.import_state({"version": 2, "devices": {"S": 5, "T": None}})
        assert engine.serials == ()


# ------------------------------------------------------------------ round trip


@pytest.mark.parametrize("seed", range(iterations(4)))
def test_round_trip_is_idempotent_after_random_runs(seed: int) -> None:
    rng = random.Random(seed)
    clock = WallClock()
    engine = AnalyticsEngine()
    previous: dict[str, Any] = {s: None for s in SERIALS}
    for _ in range(150):
        clock.advance(rng.choice([5.0, 60.0, 60.0, 600.0]))
        outdoor = random_outdoor(rng)
        for serial in SERIALS:
            previous[serial] = sticky_snapshot(rng, previous[serial], "z1")
            engine.update(serial, previous[serial], clock.mono, clock.wall, outdoor)
        engine.zone_values("z1", clock.mono)
        engine.house_values(clock.mono, outdoor)
    first = json.loads(json.dumps(engine.export_state()))
    again = AnalyticsEngine()
    again.import_state(copy.deepcopy(first))
    second = json.loads(json.dumps(again.export_state()))
    assert second == first, f"seed={seed}"


def test_export_is_plain_json_for_every_value() -> None:
    clock = WallClock()
    engine = AnalyticsEngine()
    rng = random.Random(5)
    previous = None
    for _ in range(80):
        clock.advance(60)
        previous = sticky_snapshot(rng, previous, "z1")
        engine.update("S1", previous, clock.mono, clock.wall)
        engine.command_sent("S1", "t", clock.mono)
    # json.dumps raises on non-serialisable values; NaN would be written as NaN
    text = json.dumps(engine.export_state(), allow_nan=False)
    assert "NaN" not in text


# ---------------------------------------------------------------- corrupt data

JUNK = [
    None,
    [],
    "text",
    "",
    7,
    -3,
    1.5,
    -1e9,
    True,
    {},
    {"x": [1]},
    [[]],
    {"a": {"b": {"c": 1}}},
    1e300,
    "2026-13-45T00:00:00+00:00",
    "NaN",
]


def _paths(node: Any, prefix: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    paths: list[tuple[Any, ...]] = [prefix]
    if isinstance(node, dict):
        for key, value in node.items():
            paths += _paths(value, (*prefix, key))
    return paths


def _set(root: Any, path: tuple[Any, ...], value: Any) -> None:
    node = root
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value


@pytest.mark.parametrize("seed", range(iterations(5)))
def test_corrupt_store_never_breaks_startup_or_updates(seed: int) -> None:
    rng = random.Random(seed)
    paths = [p for p in _paths(STORE_BETA2) if p]
    for _ in range(40):
        data = copy.deepcopy(STORE_BETA2)
        for _ in range(rng.randint(1, 4)):
            path = rng.choice(paths)
            try:
                _set(data, path, copy.deepcopy(rng.choice(JUNK)))
            except (KeyError, TypeError):
                continue
        engine = AnalyticsEngine()
        engine.import_state(data)
        clock = WallClock(utc=datetime(2026, 12, 1, 12, tzinfo=UTC))
        for _ in range(6):
            for serial in SERIALS:
                derived = engine.update(serial, snap(), clock.mono, clock.wall)
                check_derived(derived)
                for key in TI_KEYS["device"]:
                    assert derived.values[key] is None or derived.values[key] >= 0
            engine.zone_values("z1", clock.mono)
            engine.house_values(clock.mono)
            clock.advance(60)
        json.dumps(engine.export_state(), allow_nan=False)


def test_negative_and_non_finite_counters_in_a_store_are_clamped() -> None:
    data = copy.deepcopy(STORE_BETA2)
    for dev in data["devices"].values():
        dev["operating_s"] = -50.0
        dev["energy_kwh"] = float("inf")
        dev["volume_m3"] = float("nan")
    data["scopes"]["zone:z1"]["totals"]["energy_kwh"] = -1.0
    engine = _fresh(data)
    clock = WallClock()
    derived = engine.update(SERIALS[0], snap(), clock.mono, clock.wall)
    assert derived.values["operating_hours"] >= 0
    assert derived.values["energy_estimate"] >= 0
    assert derived.values["air_volume"] >= 0
    assert engine.zone_values("z1", clock.mono).values["zone_energy"] >= 0


NAIVE = "2026-11-10T12:00:00"
FAR_FUTURE = "9999-12-31T23:59:59+00:00"
TIME_FIELDS = [
    ("filter_reset",),
    ("tracking_since",),
    ("timed_started",),
    ("held", "at"),
    ("alarm_starts", "saved_at"),
    ("alarm_starts", "humidity"),
    ("average", "temperature", "at"),
]


def _with_field(path: tuple[str, ...], value: Any) -> dict[str, Any]:
    data = copy.deepcopy(STORE_BETA2)
    dev = data["devices"][SERIALS[0]]
    dev.setdefault("alarm_starts", {"humidity": None, "night": None, "saved_at": None})
    dev.setdefault(
        "average", {"temperature": {"value": 20.0, "at": None}, "humidity": {}}
    )
    node = dev
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return data


BAD_TIMESTAMP_BUG = {
    (("filter_reset",), FAR_FUTURE),
    (("tracking_since",), NAIVE),
    (("tracking_since",), FAR_FUTURE),
    (("held", "at"), NAIVE),
    (("alarm_starts", "saved_at"), NAIVE),
    (("average", "temperature", "at"), NAIVE),
}
"""Cases that raise today (analytics.py lines 1107, 1159, 1452, 1486, 1508)."""


def _timestamp_params() -> list[Any]:
    params = []
    for path in TIME_FIELDS:
        for name, value in (("naive", NAIVE), ("far_future", FAR_FUTURE)):
            marks = []
            if (path, value) in BAD_TIMESTAMP_BUG:
                marks.append(
                    pytest.mark.xfail(
                        strict=True,
                        reason="BUG-ANALYTICS-02: a bad timestamp in the store "
                        "makes every update of the unit raise",
                    )
                )
            params.append(
                pytest.param(path, value, marks=marks, id=f"{'.'.join(path)}-{name}")
            )
    return params


@pytest.mark.parametrize(("path", "value"), _timestamp_params())
def test_store_with_a_bad_timestamp_does_not_break_updates(
    path: tuple[str, ...], value: str
) -> None:
    """A hand-edited store with a bad timestamp must not stop the derived data."""
    engine = _fresh(_with_field(path, value))
    clock = WallClock()
    for _ in range(3):
        derived = engine.update(SERIALS[0], snap(), clock.mono, clock.wall)
        check_derived(derived)
        clock.advance(60)


@pytest.mark.xfail(
    strict=True,
    reason="BUG-ANALYTICS-02: an integer too large for a float in the store "
    "raises OverflowError on import (analytics.py _number)",
)
def test_store_with_a_huge_integer_is_ignored() -> None:
    data = json.loads(
        json.dumps(STORE_BETA2).replace('"on_s": ', '"on_s": ' + "9" * 400 + ', "x": ')
    )
    engine = AnalyticsEngine()
    engine.import_state(data)


# ---------------------------------------------------------------- alarm restore


def _alarm_store(
    start_ago: float, saved_gap: float
) -> tuple[dict[str, Any], WallClock]:
    """Run an alarm for ``start_ago`` s, save, and return the store + restart clock."""
    clock = WallClock(utc=datetime(2026, 12, 1, 12, tzinfo=UTC))
    engine = AnalyticsEngine()
    for _ in range(int(start_ago // 60) + 1):
        engine.update(
            "S1", snap(humidity_alarm=True, night_alarm=True), clock.mono, clock.wall
        )
        clock.advance(60)
    clock.advance(-60)
    started = clock.wall - timedelta(seconds=start_ago)
    store = json.loads(json.dumps(engine.export_state()))
    assert store["devices"]["S1"]["alarm_starts"]["saved_at"] is not None
    restart = WallClock(utc=clock.utc + timedelta(seconds=saved_gap), mono=3.0)
    store["_started"] = started.isoformat()
    return store, restart


@pytest.mark.parametrize(
    ("gap", "restored"),
    [(0, True), (60, True), (899, True), (900, True), (901, False), (3600, False)],
)
def test_alarm_start_is_restored_only_within_fifteen_minutes(
    gap: float, restored: bool
) -> None:
    store, restart = _alarm_store(1200.0, gap)
    started = datetime.fromisoformat(store.pop("_started"))
    engine = AnalyticsEngine()
    engine.import_state(store)
    derived = engine.update(
        "S1", snap(humidity_alarm=True, night_alarm=True), restart.mono, restart.wall
    )
    current = derived.values["humidity_alarm_current"]
    assert current is not None
    if restored:
        assert abs((current - started).total_seconds()) <= 60  # rounded to the minute
    else:
        assert abs((current - restart.wall).total_seconds()) <= 60


def test_alarm_start_is_not_restored_when_the_alarm_is_over() -> None:
    store, restart = _alarm_store(1200.0, 120.0)
    store.pop("_started")
    engine = AnalyticsEngine()
    engine.import_state(store)
    derived = engine.update(
        "S1", snap(humidity_alarm=False, night_alarm=False), restart.mono, restart.wall
    )
    assert derived.values["humidity_alarm_current"] is None
    assert derived.values["night_alarm_current"] is None
    # an alarm that starts later starts fresh
    restart.advance(60)
    derived = engine.update(
        "S1", snap(humidity_alarm=True, night_alarm=False), restart.mono, restart.wall
    )
    assert (
        abs((derived.values["humidity_alarm_current"] - restart.wall).total_seconds())
        <= 60
    )


def test_alarm_start_survives_two_restarts_before_the_first_update() -> None:
    """Export before the first update keeps the stored start (no data loss)."""
    store, _restart = _alarm_store(1200.0, 120.0)
    store.pop("_started")
    engine = AnalyticsEngine()
    engine.import_state(store)
    again = AnalyticsEngine()
    again.import_state(json.loads(json.dumps(engine.export_state())))
    assert (
        again.export_state()["devices"]["S1"]["alarm_starts"]
        == store["devices"]["S1"]["alarm_starts"]
    )


def test_alarm_restore_with_clock_before_the_saved_time_is_ignored() -> None:
    store, restart = _alarm_store(1200.0, -600.0)
    store.pop("_started")
    engine = AnalyticsEngine()
    engine.import_state(store)
    derived = engine.update("S1", snap(humidity_alarm=True), restart.mono, restart.wall)
    assert (
        abs((derived.values["humidity_alarm_current"] - restart.wall).total_seconds())
        <= 60
    )


def test_alarm_durations_continue_over_a_restart() -> None:
    store, restart = _alarm_store(600.0, 60.0)
    store.pop("_started")
    before = store["devices"]["S1"]["humidity_alarm_s"]
    engine = AnalyticsEngine()
    engine.import_state(store)
    engine.update("S1", snap(humidity_alarm=True), restart.mono, restart.wall)
    restart.advance(120)
    derived = engine.update("S1", snap(humidity_alarm=True), restart.mono, restart.wall)
    assert derived.values["humidity_alarm_duration"] * 3600 == pytest.approx(
        before + 120, abs=19
    )
