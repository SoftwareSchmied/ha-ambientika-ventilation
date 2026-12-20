"""Per-unit averaging options and the reported-value sensors."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from custom_components.ambientika_ventilation.analytics import (
    AnalyticsConfig,
    AnalyticsEngine,
    UnitAveraging,
)
from custom_components.ambientika_ventilation.analytics_manager import (
    analytics_config,
    averaging_overrides,
)
from custom_components.ambientika_ventilation.sensor import SENSORS, AmbientikaSensor
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .analytics_helpers import Clock, snap, step
from .options_helpers import open_page
from .test_entities import SERIAL, coordinator_with_status
from .test_local_wiring import GEMINI, setup_entry
from .wiring_helpers import MASTER, fake_listeners, mock_api, patch_session

ROOT = Path(__file__).parents[1] / "custom_components" / "ambientika_ventilation"


@pytest.fixture
def cloud(houses_payload, status_payload):
    api = mock_api(houses_payload, status_payload)
    with patch_session(api), fake_listeners():
        yield api


def entry_with(options: dict) -> MockConfigEntry:
    return MockConfigEntry(domain="x", options=options)


# --- engine and option parsing ---------------------------------------------------


def test_overrides_keep_only_valid_values() -> None:
    entry = entry_with(
        {
            "averaging_overrides": {
                "A": {"window_min": 10, "humidity_hysteresis": 2.5},
                "B": {"window_min": 999, "temperature_hysteresis": "x"},
                "C": "junk",
                "D": {"temperature_hysteresis": 1},
            }
        }
    )
    assert averaging_overrides(entry) == {
        "A": UnitAveraging(window_s=600.0, humidity_hysteresis=2.5),
        "D": UnitAveraging(temperature_hysteresis=1.0),
    }
    assert analytics_config(entry).averaging == averaging_overrides(entry)
    assert averaging_overrides(entry_with({"averaging_overrides": 3})) == {}
    assert averaging_overrides(entry_with({})) == {}


def test_engine_uses_the_unit_values_and_falls_back_to_the_global_ones() -> None:
    engine = AnalyticsEngine(
        AnalyticsConfig(
            settle_s=0.0,
            average_window_s=1800.0,
            averaging={"S1": UnitAveraging(window_s=120.0)},
        )
    )
    clock = Clock()
    for _ in range(20):
        step(engine, clock, snap(temperature=20, humidity=50), serial="S1")
        step(engine, clock, snap(temperature=20, humidity=50), serial="S2")
        clock.advance(60)
    for _ in range(4):
        short = step(engine, clock, snap(temperature=24, humidity=50), serial="S1")
        default = step(engine, clock, snap(temperature=24, humidity=50), serial="S2")
        clock.advance(60)
    assert short.values["temperature_avg"] > 23.0
    assert default.values["temperature_avg"] < 21.5


def test_engine_unit_hysteresis_overrides_the_global_one() -> None:
    engine = AnalyticsEngine(
        AnalyticsConfig(
            settle_s=0.0,
            temperature_avg_hysteresis=5.0,
            humidity_avg_hysteresis=10.0,
            averaging={
                "S1": UnitAveraging(humidity_hysteresis=0.0, temperature_hysteresis=0.0)
            },
        )
    )
    clock = Clock()
    for _ in range(3):
        step(engine, clock, snap(temperature=20, humidity=50), serial="S1")
        step(engine, clock, snap(temperature=20, humidity=50), serial="S2")
        clock.advance(60)
    for _ in range(3):
        free = step(engine, clock, snap(temperature=22, humidity=56), serial="S1")
        held = step(engine, clock, snap(temperature=22, humidity=56), serial="S2")
        clock.advance(60)
    assert free.values["temperature_avg"] > 20.5
    assert free.values["humidity_avg"] > 51.0
    assert held.values["temperature_avg"] == 20.0
    assert held.values["humidity_avg"] == 50.0


# --- options flow ------------------------------------------------------------------


async def test_averaging_overrides_flow_stores_by_serial(
    hass: HomeAssistant, cloud
) -> None:
    entry = await setup_entry(hass, {"room_volumes": {MASTER: 30.0}})
    result = await open_page(hass, entry.entry_id, "averaging")
    assert result["step_id"] == "averaging"
    assert result["description_placeholders"] == {"unit": "Bedroom"}
    assert {str(k) for k in result["data_schema"].schema} == {
        "window_min",
        "humidity_hysteresis",
        "temperature_hysteresis",
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["step_id"] == "averaging"
    assert result["description_placeholders"] == {"unit": "Living room"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"window_min": 10, "humidity_hysteresis": 2}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    assert entry.options["averaging_overrides"] == {
        MASTER: {"window_min": 10.0, "humidity_hysteresis": 2.0}
    }
    assert entry.options["room_volumes"] == {MASTER: 30.0}
    config = entry.runtime_data.analytics.config
    assert config.averaging[MASTER].window_s == 600.0
    assert GEMINI not in config.averaging


async def test_averaging_overrides_are_suggested_and_clearable(
    hass: HomeAssistant, cloud
) -> None:
    entry = await setup_entry(
        hass, {"averaging_overrides": {MASTER: {"window_min": 10.0}}}
    )
    result = await open_page(hass, entry.entry_id, "averaging")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    suggested = {
        str(k): k.description["suggested_value"] for k in result["data_schema"].schema
    }
    assert suggested["window_min"] == 10.0
    assert suggested["humidity_hysteresis"] is None
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "averaging_overrides" not in entry.options


async def test_general_page_keeps_the_overrides(hass: HomeAssistant, cloud) -> None:
    overrides = {MASTER: {"window_min": 10.0}}
    entry = await setup_entry(hass, {"averaging_overrides": overrides})
    result = await open_page(hass, entry.entry_id, "general")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "scan_interval": 60,
            "local_udp": "on",
            "raw_variants": False,
            "filter_basis": "operating",
            "average_window_min": 30,
            "humidity_avg_hysteresis": 0,
            "temperature_avg_hysteresis": 0,
        },
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"Living room": 30}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["averaging_overrides"] == overrides


async def test_averaging_page_without_units_aborts(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain="ambientika_ventilation", data={}, options={})
    entry.add_to_hass(hass)
    result = await open_page(hass, entry.entry_id, "averaging")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_units"


# --- reported-value sensors ---------------------------------------------------------


def test_reported_sensors_are_disabled_but_not_diagnostic() -> None:
    by_key = {d.key: d for d in SENSORS}
    for key in (
        "operating_mode_reported",
        "humidity_level_reported",
        "light_sensor_level_reported",
    ):
        assert by_key[key].entity_registry_enabled_default is False
        assert by_key[key].entity_category is None


def test_reported_sensors_show_the_cloud_values() -> None:
    coordinator = coordinator_with_status()
    by_key = {d.key: d for d in SENSORS}
    sensors = {
        key: AmbientikaSensor(coordinator, SERIAL, by_key[key])
        for key in (
            "operating_mode_reported",
            "humidity_level_reported",
            "light_sensor_level_reported",
        )
    }
    data = coordinator.data.devices[SERIAL]
    coordinator.data.devices[SERIAL] = replace(
        data,
        status=replace(
            data.status,
            operating_mode="Turbo",
            humidity_level="Dry",
            light_sensor_level="NotAvailable",
        ),
    )
    assert sensors["operating_mode_reported"].native_value == "turbo"
    assert sensors["humidity_level_reported"].native_value == "dry"
    assert sensors["light_sensor_level_reported"].native_value == "not_available"
    assert "not_available" in sensors["light_sensor_level_reported"].options


def test_texts_exist_in_english_and_german() -> None:
    for name in ("strings.json", "translations/en.json", "translations/de.json"):
        data = json.loads((ROOT / name).read_text("utf-8"))
        sensor = data["entity"]["sensor"]
        assert sensor["humidity_level_reported"]["state"]["dry"].startswith(
            ("Low (40", "Niedrig (40")
        )
        for key in (
            "operating_mode_reported",
            "humidity_level_reported",
            "light_sensor_level_reported",
        ):
            assert sensor[key]["name"]
        assert sensor["light_sensor_level_reported"]["state"]["not_available"]
        assert data["options"]["step"]["averaging"]["title"]
        assert data["options"]["step"]["init"]["menu_options"]["averaging"]
        assert data["options"]["abort"]["no_units"]
