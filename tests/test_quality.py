"""Measurement quality: parsing, plausibility hook, averages and their options."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from custom_components.ambientika_ventilation.analytics import (
    AnalyticsConfig,
    AnalyticsEngine,
)
from custom_components.ambientika_ventilation.analytics_manager import (
    analytics_config,
)
from custom_components.ambientika_ventilation.const import DOMAIN
from custom_components.ambientika_ventilation.coordinator import AmbientikaCoordinator
from custom_components.ambientika_ventilation.models import (
    parse_houses,
    parse_status,
)
from custom_components.ambientika_ventilation.sensor import SENSORS

from .analytics_helpers import Clock, snap, step
from .ha_testing import MockConfigEntry

MASTER = "AABBCCDDEEFF"


# ------------------------------------------------------------------ parsing


@pytest.mark.parametrize(
    ("raw", "shown", "kept"),
    [
        (55, 55, 55),
        (55.5, 55.5, 55.5),
        ("47.5", 47.5, 47.5),
        (130, 100, 130),
        (100.4, 100, 100.4),
        (0, 0, 0),
        (-3, -3, -3),
    ],
)
def test_humidity_saturates_at_100_and_keeps_the_raw_value(raw, shown, kept) -> None:
    status = parse_status({"humidity": raw}, MASTER)
    assert status.humidity == shown
    assert status.humidity_raw == kept


@pytest.mark.parametrize("raw", [True, "x", None, float("nan"), float("inf"), [1]])
def test_unusable_readings_become_unknown(raw) -> None:
    status = parse_status({"humidity": raw, "temperature": raw}, MASTER)
    assert status.humidity is None and status.humidity_raw is None
    assert status.temperature is None


@pytest.mark.parametrize("raw", [21, 21.5, "21.5", -4.25])
def test_temperature_floats_are_not_dropped(raw) -> None:
    assert parse_status({"temperature": raw}, MASTER).temperature == float(raw)


def test_integer_readings_stay_integers() -> None:
    assert isinstance(parse_status({"temperature": 21}, MASTER).temperature, int)


def test_humidity_raw_sensor_is_a_disabled_diagnostic() -> None:
    description = next(item for item in SENSORS if item.key == "humidity_raw")
    assert description.entity_registry_enabled_default is False
    assert description.entity_category == "diagnostic"
    status = parse_status({"humidity": 120}, MASTER)
    assert description.value_fn(status) == 120


# ------------------------------------------------------------- coordinator hook


@pytest.fixture
def coordinator(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    api = AsyncMock()
    api.async_houses_info.return_value = [
        {
            "houseId": 10,
            "devices": [
                {"id": 1, "serialNumber": MASTER, "name": "Master", "role": "Master"}
            ],
        }
    ]
    api.async_houses.return_value = []
    api.async_feature_flags.return_value = {"weeklyScheduler": False}
    api.packet = {"deviceSerialNumber": MASTER, "temperature": 21, "humidity": 60}
    api.async_house_devices_status.side_effect = lambda _house: {
        "zoneDevicesInfo": [{"statusPacket": dict(api.packet)}]
    }
    coordinator = AmbientikaCoordinator(hass, entry, api)
    coordinator._known_devices = parse_houses(api.async_houses_info.return_value)
    coordinator._last_discovery = datetime.now(UTC)
    return coordinator, api


async def test_hook_filters_values_but_keeps_the_raw_humidity(coordinator) -> None:
    coordinator, api = coordinator
    await coordinator.async_refresh()
    assert coordinator.data.devices[MASTER].status.humidity == 60

    api.packet = {**api.packet, "humidity": 6, "nightAlarm": False}
    await coordinator.async_refresh()
    status = coordinator.data.devices[MASTER].status
    assert status.humidity == 60  # the lone dry reading is held back
    assert status.humidity_raw == 6
    assert coordinator.reading_filter.is_held(MASTER)
    assert coordinator.reading_filter.total_held_back() == 1


async def test_saturated_humidity_reads_100(coordinator) -> None:
    coordinator, api = coordinator
    api.packet = {**api.packet, "humidity": 140}
    await coordinator.async_refresh()
    status = coordinator.data.devices[MASTER].status
    assert (status.humidity, status.humidity_raw) == (100, 140)
    assert coordinator.reading_filter.total_held_back() == 0


async def test_duplicate_packets_do_not_confirm_a_dry_reading(coordinator) -> None:
    coordinator, api = coordinator
    await coordinator.async_refresh()
    api.packet = {**api.packet, "humidity": 8, "nightAlarm": True}
    await coordinator.async_refresh()
    await coordinator.async_refresh()  # the same packet again
    assert coordinator.data.devices[MASTER].status.humidity == 60
    assert coordinator.reading_filter.total_held_back() == 1


async def test_carried_over_status_is_not_judged_twice(coordinator) -> None:
    coordinator, _api = coordinator
    await coordinator.async_refresh()
    old = coordinator.data
    filtered = coordinator._filter_readings({MASTER: old.devices[MASTER].status})
    assert filtered[MASTER] is old.devices[MASTER].status
    assert coordinator.reading_filter.total_held_back() == 0


# ------------------------------------------------------------------ analytics


def engine(**kwargs) -> AnalyticsEngine:
    return AnalyticsEngine(AnalyticsConfig(settle_s=0.0, **kwargs))


def test_average_follows_valid_readings() -> None:
    clock, eng = Clock(), engine()
    result = None
    for _ in range(6):
        result = step(eng, clock, snap(temperature=21, humidity=50))
        clock.advance(60)
    assert result.values["temperature_avg"] == 21.0
    assert result.values["humidity_avg"] == 50.0


def test_duct_readings_while_idle_never_enter_the_average() -> None:
    clock = Clock()
    eng = AnalyticsEngine(AnalyticsConfig(settle_s=300.0))
    running = snap(temperature=21, humidity=50)
    idle = snap(
        power=False, running=False, direction=None, coupling=None,
        temperature=15, humidity=85,
    )  # fmt: skip
    # 10 minutes of ventilation: valid after the 5 minute settle time
    for _ in range(11):
        out = step(eng, clock, running)
        clock.advance(60)
    assert out.values["measurement_valid"] is True
    # the unit stops: its sensors now read the duct
    for _ in range(5):
        out = step(eng, clock, idle)
        clock.advance(60)
    assert out.values["temperature_avg"] == 21.0
    assert out.values["humidity_avg"] == 50.0
    # a restart: still settling, the duct values stay out
    for _ in range(3):
        out = step(eng, clock, snap(temperature=14, humidity=80))
        clock.advance(60)
    assert out.values["temperature_avg"] in (None, 21.0)
    assert out.values["humidity_avg"] in (None, 50.0)


def test_the_average_is_held_after_the_ventilation_stops() -> None:
    clock, eng = Clock(), engine()
    for _ in range(5):
        step(eng, clock, snap(temperature=21, humidity=50))
        clock.advance(60)
    idle = snap(power=False, running=False, direction=None, coupling=None)
    out = None
    for _ in range(14):
        out = step(eng, clock, idle)
        clock.advance(60)
    # The live mean ended after its ten minutes: the last one is held.
    assert out.values["temperature_avg"] == 21.0
    assert out.values["humidity_avg"] == 50.0
    assert out.values["temperature_avg_held"] is True
    assert out.values["humidity_avg_held"] is True
    since = out.values["humidity_avg_held_since"]
    assert since is not None
    # The mark does not move while the value is held.
    clock.advance(3600)
    out = step(eng, clock, idle)
    assert out.values["humidity_avg_held_since"] == since
    assert out.values["humidity_avg"] == 50.0
    # Running again: live values replace the held ones, without a mark.
    for _ in range(4):
        out = step(eng, clock, snap(temperature=19, humidity=40))
        clock.advance(60)
    assert out.values["humidity_avg_held"] is False
    assert out.values["humidity_avg_held_since"] is None
    assert out.values["humidity_avg"] != 50.0


def test_the_held_average_goes_unknown_after_the_hold_time() -> None:
    clock = Clock()
    eng = engine(hold_max_age_s=3600.0)
    for _ in range(5):
        step(eng, clock, snap(temperature=21, humidity=50))
        clock.advance(60)
    idle = snap(power=False, running=False, direction=None, coupling=None)
    out = step(eng, clock, idle)
    clock.advance(3000)
    out = step(eng, clock, idle)
    assert out.values["temperature_avg"] == 21.0
    clock.advance(1200)
    out = step(eng, clock, idle)
    assert out.values["temperature_avg"] is None
    assert out.values["humidity_avg"] is None
    assert out.values["humidity_avg_held"] is None
    assert out.values["humidity_avg_held_since"] is None


def test_the_held_average_survives_a_restart() -> None:
    clock, eng = Clock(), engine()
    for _ in range(5):
        step(eng, clock, snap(temperature=21, humidity=50))
        clock.advance(60)
    state = eng.export_state()
    restored = engine()
    restored.import_state(state)
    idle = snap(power=False, running=False, direction=None, coupling=None)
    out = step(restored, clock, idle)
    assert out.values["temperature_avg"] == 21.0
    assert out.values["temperature_avg_held"] is True
    # Garbage in the store is ignored.
    state["devices"]["S1"]["average"] = {"temperature": {"value": "x"}, "humidity": 3}
    fresh = engine()
    fresh.import_state(state)
    assert step(fresh, clock, idle).values["temperature_avg"] is None


def test_the_comfort_follows_the_held_humidity() -> None:
    clock, eng = Clock(), engine()
    for _ in range(5):
        out = step(eng, clock, snap(temperature=21, humidity=50))
        clock.advance(60)
    assert out.values["comfort"] == "comfortable"
    idle = snap(power=False, running=False, direction=None, coupling=None)
    out = step(eng, clock, idle)
    assert out.values["measurement_valid"] is False
    assert out.values["comfort"] == "comfortable"  # like room_humidity


def test_held_back_readings_are_not_averaged() -> None:
    clock, eng = Clock(), engine()
    for _ in range(4):
        step(eng, clock, snap(temperature=21, humidity=50))
        clock.advance(60)
    out = None
    for _ in range(3):
        out = step(eng, clock, snap(temperature=21, humidity=50, readings_held=True))
        clock.advance(60)
    # only the valid time contributes; nothing new was added
    assert out.values["temperature_avg"] == 21.0


def test_average_respects_window_and_hysteresis() -> None:
    clock = Clock()
    eng = engine(average_window_s=300.0, humidity_avg_hysteresis=3.0)
    out = None
    for humidity in (50, 50, 50, 50, 50, 51, 51, 51):
        out = step(eng, clock, snap(temperature=21, humidity=humidity))
        clock.advance(60)
    assert out.values["humidity_avg"] == 50.0  # moved by less than 3 points
    for _ in range(9):
        out = step(eng, clock, snap(temperature=21, humidity=60))
        clock.advance(60)
    # the mean moved on, then stays within 3 points of the shown value
    assert 57.0 <= out.values["humidity_avg"] <= 60.0


def test_average_ignores_implausible_numbers() -> None:
    clock, eng = Clock(), engine()
    out = None
    for _ in range(4):
        out = step(eng, clock, snap(temperature=500, humidity=500))
        clock.advance(60)
    assert out.values["temperature_avg"] is None
    assert out.values["humidity_avg"] is None


# --------------------------------------------------------------------- options


def _entry(options) -> SimpleNamespace:
    return SimpleNamespace(options=options)


def test_average_options_become_engine_parameters() -> None:
    config = analytics_config(
        _entry(
            {
                "average_window_min": 45,
                "humidity_avg_hysteresis": 2.5,
                "temperature_avg_hysteresis": 0.5,
                "scan_interval": 90,
            }
        )
    )
    assert config.average_window_s == 2700.0
    assert config.humidity_avg_hysteresis == 2.5
    assert config.temperature_avg_hysteresis == 0.5
    assert config.poll_interval_s == 90.0


@pytest.mark.parametrize(
    ("raw", "window"), [(0, 60.0), (1000, 14400.0), ("x", 1800.0), (None, 1800.0)]
)
def test_average_options_are_clamped(raw, window) -> None:
    assert analytics_config(_entry({"average_window_min": raw})).average_window_s == (
        window
    )


def test_average_option_defaults() -> None:
    config = analytics_config(_entry({}))
    assert config.average_window_s == 1800.0
    assert config.humidity_avg_hysteresis == 0.0
    assert config.temperature_avg_hysteresis == 0.0
    assert config.poll_interval_s == 60.0
    nan = analytics_config(_entry({"average_window_min": float("nan")}))
    assert nan.average_window_s == 1800.0
