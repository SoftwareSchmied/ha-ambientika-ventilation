"""NeuraCell-X wiring: sources, writes, storage, entities and the options menu."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from custom_components.ambientika_ventilation import neuracell_ha
from custom_components.ambientika_ventilation.api import AmbientikaApiError
from custom_components.ambientika_ventilation.const import DOMAIN
from custom_components.ambientika_ventilation.neuracell_ha import (
    config_from_options,
    read_bool,
    read_humidity,
    read_radon,
    read_temperature,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from .options_helpers import open_page
from .test_local_wiring import DATA, GEMINI, state_of
from .wiring_helpers import MASTER, fake_listeners, mock_api, patch_session

RADON = "sensor.radon"
STORE_PREFIX = "ambientika_ventilation.neuracell."


class Clock:
    """A controllable replacement of the monotonic and the wall clock."""

    def __init__(self) -> None:
        self.mono = 5000.0
        self.wall = 1_800_000_000.0

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.wall += seconds


class Cloud:
    """A cloud double that applies accepted commands to the unit states."""

    def __init__(self, api: AsyncMock, status: dict[str, Any]) -> None:
        self.api = api
        self.state = {
            serial: {**status, "deviceSerialNumber": serial}
            for serial in (MASTER, GEMINI)
        }
        api.async_house_devices_status.return_value = {
            "zoneDevicesInfo": [],
            "geminiDevicesInfo": [],
        }
        api.async_device_status.side_effect = lambda serial: dict(self.state[serial])
        api.async_change_mode.side_effect = self.change

    async def change(
        self,
        serial: str,
        *,
        operating_mode: str,
        fan_speed: str,
        humidity_level: str,
        light_sensor_level: str,
        schedule_mode: bool = False,
    ) -> None:
        self.state[serial].update(
            operatingMode=operating_mode,
            fanSpeed=fan_speed,
            humidityLevel=humidity_level,
            lightSensorLevel=light_sensor_level,
        )

    def modes(self) -> dict[str, tuple[str, str, str]]:
        return {
            serial: (s["operatingMode"], s["fanSpeed"], s["humidityLevel"])
            for serial, s in self.state.items()
        }

    def writes(self) -> list[str]:
        return [call.args[0] for call in self.api.async_change_mode.call_args_list]


@pytest.fixture
def clock():
    clock = Clock()
    with (
        patch.object(neuracell_ha, "monotonic", lambda: clock.mono),
        patch.object(neuracell_ha, "wall_clock", lambda: clock.wall),
    ):
        yield clock


@pytest.fixture
def cloud(houses_payload, status_payload, clock):
    api = mock_api(houses_payload, status_payload)
    with patch_session(api), fake_listeners():
        yield Cloud(api, status_payload)


async def settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


async def start(
    hass: HomeAssistant, clock: Clock, options: dict[str, Any] | None = None
) -> MockConfigEntry:
    """Set up the entry and leave the startup grace period."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{DOMAIN}_42",
        data=DATA,
        options={"local_udp": "off", **(options or {})},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    clock.advance(120)
    return entry


async def tick(hass: HomeAssistant, clock: Clock, seconds: float = 30) -> None:
    clock.advance(seconds)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await settle(hass)


def set_radon(hass: HomeAssistant, value: str, unit: str = "Bq/m³") -> None:
    hass.states.async_set(RADON, value, {"unit_of_measurement": unit})


RADON_OPTIONS = {"radon_entities": [RADON], "radon_protection_fan": "medium"}
BLOCK = "binary_sensor.dew_block"
BLOCK_OPTIONS = {"dewpoint_block_entity": BLOCK}
COMPUTED_OPTIONS = {
    "dewpoint_indoor_temp_entity": "sensor.in_t",
    "dewpoint_indoor_humidity_entity": "sensor.in_h",
    "dewpoint_outdoor_temp_entity": "sensor.out_t",
    "dewpoint_outdoor_humidity_entity": "sensor.out_h",
}
ORIGINAL = {
    MASTER: ("ManualHeatRecovery", "Medium", "Normal"),
    GEMINI: ("ManualHeatRecovery", "Medium", "Normal"),
}


def neuracell_unique_ids(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    return {
        item.unique_id
        for item in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
        if "_neuracell_" in item.unique_id
    }


def neuracell_device(hass: HomeAssistant, entry: MockConfigEntry):
    identifier = (DOMAIN, f"neuracell_x_{entry.entry_id}")
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        if identifier in device.identifiers:
            return device
    return None


# --- nothing without sources -----------------------------------------------


async def test_without_sources_nothing_is_created_or_hooked(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    entry = await start(hass, clock)
    assert entry.runtime_data.neuracell is None
    assert entry.runtime_data.coordinator.protection is None
    assert neuracell_unique_ids(hass, entry) == set()
    assert neuracell_device(hass, entry) is None

    await entry.runtime_data.coordinator.async_write_state(
        MASTER, operating_mode="Night"
    )
    assert cloud.modes()[MASTER][0] == "Night"


async def test_entities_exist_only_for_the_configured_sources(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    set_radon(hass, "50")
    entry = await start(hass, clock, RADON_OPTIONS)
    prefix = f"{entry.entry_id}_neuracell_"
    assert neuracell_unique_ids(hass, entry) == {
        prefix + key
        for key in ("radon_protection", "radon_level", "radon_meter_connected")
    }
    device = neuracell_device(hass, entry)
    assert device is not None and device.name == "NeuraCell-X"
    assert state_of(hass, "binary_sensor", prefix + "radon_protection").state == "off"
    assert state_of(hass, "sensor", prefix + "radon_level").state == "50.0"
    assert (
        state_of(hass, "binary_sensor", prefix + "radon_meter_connected").state == "on"
    )
    protection = state_of(hass, "binary_sensor", prefix + "radon_protection")
    assert protection.attributes["radon_threshold"] == 300.0
    assert protection.name == "NeuraCell-X Radon Protection Active"


async def test_alarm_entity_alone_creates_no_radon_level(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    hass.states.async_set("binary_sensor.alarm", "off")
    entry = await start(hass, clock, {"radon_alarm_entity": "binary_sensor.alarm"})
    prefix = f"{entry.entry_id}_neuracell_"
    assert neuracell_unique_ids(hass, entry) == {
        prefix + "radon_protection",
        prefix + "radon_meter_connected",
    }


async def test_dew_point_entities_follow_the_source_kind(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    hass.states.async_set(BLOCK, "off")
    entry = await start(hass, clock, BLOCK_OPTIONS)
    prefix = f"{entry.entry_id}_neuracell_"
    assert neuracell_unique_ids(hass, entry) == {
        prefix + key
        for key in (
            "dewpoint_block",
            "dewpoint_controller_connected",
            "dewpoint_fallback",
        )
    }
    assert await hass.config_entries.async_unload(entry.entry_id)

    for entity, value in (
        ("sensor.in_t", "21"),
        ("sensor.in_h", "50"),
        ("sensor.out_t", "5"),
        ("sensor.out_h", "40"),
    ):
        hass.states.async_set(entity, value)
    hass.config_entries.async_update_entry(entry, options=COMPUTED_OPTIONS)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    assert neuracell_unique_ids(hass, entry) == {
        prefix + key
        for key in (
            "dewpoint_block",
            "dewpoint_controller_connected",
            "dewpoint_fallback",
            "dewpoint_indoor",
            "dewpoint_outdoor",
        )
    }
    assert float(state_of(hass, "sensor", prefix + "dewpoint_indoor").state) == (
        pytest.approx(10.2, abs=0.1)
    )
    assert state_of(hass, "binary_sensor", prefix + "dewpoint_block").state == "off"


async def test_removing_the_sources_removes_the_entities_and_the_device(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    set_radon(hass, "50")
    entry = await start(hass, clock, RADON_OPTIONS)
    assert neuracell_unique_ids(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.config_entries.async_update_entry(entry, options={"local_udp": "off"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    assert neuracell_unique_ids(hass, entry) == set()
    assert neuracell_device(hass, entry) is None

    # Dropping only the level sensor source keeps the protection entities.
    hass.states.async_set("binary_sensor.alarm", "off")
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.config_entries.async_update_entry(
        entry, options={"radon_alarm_entity": "binary_sensor.alarm"}
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    assert len(neuracell_unique_ids(hass, entry)) == 2


# --- radon protection ------------------------------------------------------


async def test_radon_protection_runs_intake_and_restores_the_baseline(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    set_radon(hass, "100")
    entry = await start(hass, clock, RADON_OPTIONS)
    assert cloud.modes() == ORIGINAL
    prefix = f"{entry.entry_id}_neuracell_"

    set_radon(hass, "420")
    await settle(hass)
    assert cloud.modes() == {
        MASTER: ("Intake", "Medium", "Normal"),
        GEMINI: ("Intake", "Medium", "Normal"),
    }
    assert state_of(hass, "binary_sensor", prefix + "radon_protection").state == "on"
    assert state_of(hass, "sensor", prefix + "radon_level").state == "420.0"
    writes = len(cloud.writes())

    # Confirmed: nothing more is sent, also not on later ticks.
    await tick(hass, clock)
    assert len(cloud.writes()) == writes

    cloud.state[MASTER]["fanSpeed"] = "High"
    cloud.state[MASTER]["humidityLevel"] = "Dry"
    set_radon(hass, "120")
    await settle(hass)
    assert state_of(hass, "binary_sensor", prefix + "radon_protection").state == "off"
    assert cloud.modes()[MASTER] == ORIGINAL[MASTER]
    assert cloud.modes()[GEMINI] == ORIGINAL[GEMINI]
    runtime = entry.runtime_data
    assert runtime.neuracell.controller.holds == {}


async def test_radon_in_picocurie_per_liter_is_converted(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    set_radon(hass, "5", "pCi/L")  # 185 Bq/m3
    await start(hass, clock, RADON_OPTIONS)
    set_radon(hass, "9", "pCi/L")  # 333 Bq/m3
    await settle(hass)
    assert cloud.modes()[MASTER][0] == "Intake"


async def test_radon_alarm_entity_starts_the_protection(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    hass.states.async_set("binary_sensor.alarm", "off")
    await start(hass, clock, {"radon_alarm_entity": "binary_sensor.alarm"})
    hass.states.async_set("binary_sensor.alarm", "on")
    await settle(hass)
    assert cloud.modes()[MASTER][0] == "Intake"
    hass.states.async_set("binary_sensor.alarm", "off")
    await settle(hass)
    assert cloud.modes() == ORIGINAL


async def test_protective_writes_ignore_the_filter_and_schedule_locks(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    cloud.state[MASTER]["filtersStatus"] = "Bad"
    cloud.state[GEMINI]["isScheduled"] = "On"
    set_radon(hass, "10")
    entry = await start(hass, clock, RADON_OPTIONS)
    coordinator = entry.runtime_data.coordinator
    with pytest.raises(ServiceValidationError):
        await coordinator.async_write_state(MASTER, fan_speed="High")
    with pytest.raises(ServiceValidationError):
        await coordinator.async_write_state(GEMINI, operating_mode="Night")

    set_radon(hass, "500")
    await settle(hass)
    assert cloud.modes()[MASTER][0] == "Intake"
    assert cloud.modes()[GEMINI][0] == "Intake"


async def test_a_user_change_is_kept_while_protection_holds_the_unit(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    set_radon(hass, "10")
    entry = await start(hass, clock, RADON_OPTIONS)
    coordinator = entry.runtime_data.coordinator
    set_radon(hass, "500")
    await settle(hass)
    writes = len(cloud.writes())

    await coordinator.async_write_state(MASTER, operating_mode="Night")
    assert len(cloud.writes()) == writes
    assert cloud.modes()[MASTER][0] == "Intake"
    # A setting that protection does not own is not held back.
    await coordinator.async_write_state(MASTER, schedule_mode=True)
    assert len(cloud.writes()) == writes + 1

    set_radon(hass, "10")
    await settle(hass)
    assert cloud.modes()[MASTER][0] == "Night"
    assert cloud.modes()[GEMINI] == ORIGINAL[GEMINI]
    # Released: changes go through again.
    await coordinator.async_write_state(MASTER, operating_mode="Auto")
    assert cloud.modes()[MASTER][0] == "Auto"


async def test_a_failed_protective_write_is_retried_after_20_seconds(
    hass: HomeAssistant, cloud: Cloud, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    set_radon(hass, "10")
    await start(hass, clock, RADON_OPTIONS)
    cloud.api.async_change_mode.side_effect = AmbientikaApiError("boom")
    set_radon(hass, "500")
    await settle(hass)
    assert "NeuraCell-X: protect for" in caplog.text
    failed = len(cloud.api.async_change_mode.call_args_list)
    await tick(hass, clock, 5)
    assert len(cloud.api.async_change_mode.call_args_list) == failed
    cloud.api.async_change_mode.side_effect = cloud.change
    await tick(hass, clock, 30)
    assert cloud.modes()[MASTER][0] == "Intake"


async def test_restore_that_is_never_confirmed_is_given_up(
    hass: HomeAssistant, cloud: Cloud, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    set_radon(hass, "10")
    entry = await start(hass, clock, RADON_OPTIONS)
    set_radon(hass, "500")
    await settle(hass)
    # From now on the cloud accepts commands but the unit never changes.
    cloud.api.async_change_mode.side_effect = AsyncMock()
    set_radon(hass, "10")
    await settle(hass)
    for _ in range(6):
        await tick(hass, clock, 25)
        await entry.runtime_data.coordinator.async_refresh()
        await settle(hass)
    assert "did not confirm its restored state" in caplog.text


async def test_slaves_and_offline_units_are_not_written(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    cloud.state[GEMINI]["deviceRole"] = "SlaveEqualMaster"
    set_radon(hass, "10")
    await start(hass, clock, RADON_OPTIONS)
    set_radon(hass, "500")
    await settle(hass)
    assert cloud.writes() and set(cloud.writes()) == {MASTER}


# --- unavailable sources ---------------------------------------------------


async def test_unavailable_radon_meter_counts_as_disconnected_after_the_timeout(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    set_radon(hass, "100")
    entry = await start(hass, clock, {**RADON_OPTIONS, "radon_meter_timeout": 10})
    key = f"{entry.entry_id}_neuracell_radon_meter_connected"
    assert state_of(hass, "binary_sensor", key).state == "on"
    hass.states.async_set(RADON, "unavailable")
    await settle(hass)
    assert state_of(hass, "binary_sensor", key).state == "on"
    await tick(hass, clock, 601)
    assert state_of(hass, "binary_sensor", key).state == "off"
    set_radon(hass, "100")
    await settle(hass)
    assert state_of(hass, "binary_sensor", key).state == "on"
    assert (
        state_of(hass, "sensor", f"{entry.entry_id}_neuracell_radon_level").state
        == "100.0"
    )


async def test_removed_or_unusable_sources_are_treated_as_unavailable(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    set_radon(hass, "not a number")
    entry = await start(hass, clock, {**RADON_OPTIONS, "radon_meter_timeout": 0})
    prefix = f"{entry.entry_id}_neuracell_"
    await tick(hass, clock)
    assert (
        state_of(hass, "binary_sensor", prefix + "radon_meter_connected").state == "off"
    )
    assert state_of(hass, "sensor", prefix + "radon_level").state == "unknown"
    set_radon(hass, "-4")
    await settle(hass)
    assert state_of(hass, "sensor", prefix + "radon_level").state == "unknown"
    hass.states.async_remove(RADON)
    await settle(hass)
    assert state_of(hass, "binary_sensor", prefix + "radon_protection").state == "off"


# --- dew point -------------------------------------------------------------


async def test_block_entity_switches_units_off_and_back(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    hass.states.async_set(BLOCK, "off")
    entry = await start(hass, clock, BLOCK_OPTIONS)
    hass.states.async_set(BLOCK, "on")
    await settle(hass)
    assert {m[0] for m in cloud.modes().values()} == {"Off"}
    key = f"{entry.entry_id}_neuracell_dewpoint_block"
    assert state_of(hass, "binary_sensor", key).state == "on"
    hass.states.async_set(BLOCK, "off")
    await settle(hass)
    assert cloud.modes() == ORIGINAL
    assert state_of(hass, "binary_sensor", key).state == "off"


async def test_block_applies_to_the_selected_unit_only(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    hass.states.async_set(BLOCK, "off")
    await start(hass, clock, {**BLOCK_OPTIONS, "dewpoint_block_devices": [GEMINI]})
    hass.states.async_set(BLOCK, "on")
    await settle(hass)
    assert cloud.modes()[GEMINI][0] == "Off"
    assert cloud.modes()[MASTER] == ORIGINAL[MASTER]


async def test_controller_entity_and_computed_sources(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    hass.states.async_set("switch.ctrl", "on")
    entry = await start(hass, clock, {"dewpoint_controller_entity": "switch.ctrl"})
    hass.states.async_set("switch.ctrl", "off")
    await settle(hass)
    assert cloud.modes()[MASTER][0] == "Off"
    hass.states.async_set("switch.ctrl", "on")
    await settle(hass)
    assert cloud.modes() == ORIGINAL
    assert await hass.config_entries.async_unload(entry.entry_id)

    for entity, value, unit in (
        ("sensor.in_t", "70", "°F"),
        ("sensor.in_h", "50", "%"),
        ("sensor.out_t", "290", "K"),
        ("sensor.out_h", "95", "%"),
    ):
        hass.states.async_set(entity, value, {"unit_of_measurement": unit})
    hass.config_entries.async_update_entry(entry, options=COMPUTED_OPTIONS)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    await tick(hass, clock)
    assert cloud.modes()[MASTER][0] == "Off"  # 16.9 C and 95 % outdoors
    hass.states.async_set("sensor.out_h", "20", {"unit_of_measurement": "%"})
    await settle(hass)
    assert cloud.modes() == ORIGINAL


async def test_fallback_ventilation_when_both_sources_stay_lost(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    hass.states.async_set(BLOCK, "off")
    entry = await start(hass, clock, {**BLOCK_OPTIONS, "dewpoint_source_timeout": 1})
    hass.states.async_set(BLOCK, "on")
    await settle(hass)
    assert cloud.modes()[MASTER][0] == "Off"
    hass.states.async_set(BLOCK, "unavailable")
    await settle(hass)
    prefix = f"{entry.entry_id}_neuracell_"
    await tick(hass, clock, 120)  # disconnected, the fallback timer starts
    assert (
        state_of(hass, "binary_sensor", prefix + "dewpoint_controller_connected").state
        == "off"
    )
    assert cloud.modes()[MASTER][0] == "Off"
    await tick(hass, clock, 31 * 60)
    assert state_of(hass, "binary_sensor", prefix + "dewpoint_fallback").state == "on"
    assert cloud.modes()[MASTER][:2] == ("ManualHeatRecovery", "Low")
    hass.states.async_set(BLOCK, "on")
    await settle(hass)
    assert state_of(hass, "binary_sensor", prefix + "dewpoint_fallback").state == "off"
    assert cloud.modes()[MASTER][0] == "Off"


# --- persistence -----------------------------------------------------------


async def test_baselines_survive_a_restart_and_wait_for_the_grace_period(
    hass: HomeAssistant,
    cloud: Cloud,
    clock: Clock,
    hass_storage: dict[str, Any],
) -> None:
    set_radon(hass, "10")
    entry = await start(hass, clock, RADON_OPTIONS)
    set_radon(hass, "500")
    await settle(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    stored = hass_storage[f"{STORE_PREFIX}{entry.entry_id}"]["data"]["holds"]
    assert stored[MASTER]["mode"] == "ManualHeatRecovery"
    assert stored[MASTER]["applied"][0] == "Intake"

    # Radon has dropped while Home Assistant was down.
    set_radon(hass, "20")
    writes = len(cloud.writes())
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    assert len(cloud.writes()) == writes  # grace period: nothing restored yet
    assert cloud.modes()[MASTER][0] == "Intake"
    await tick(hass, clock, 100)
    assert cloud.modes() == ORIGINAL
    await settle(hass)
    await hass.async_block_till_done()
    manager = entry.runtime_data.neuracell
    assert manager.controller.holds == {}


async def test_changing_the_unit_while_down_drops_the_stored_baseline(
    hass: HomeAssistant, cloud: Cloud, clock: Clock, hass_storage: dict[str, Any]
) -> None:
    set_radon(hass, "10")
    entry = await start(hass, clock, RADON_OPTIONS)
    set_radon(hass, "500")
    await settle(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    cloud.state[MASTER]["operatingMode"] = "Night"
    set_radon(hass, "20")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    await tick(hass, clock, 100)
    assert cloud.modes()[MASTER][0] == "Night"
    assert cloud.modes()[GEMINI] == ORIGINAL[GEMINI]


async def test_switching_the_features_off_still_releases_held_units(
    hass: HomeAssistant, cloud: Cloud, clock: Clock, hass_storage: dict[str, Any]
) -> None:
    set_radon(hass, "10")
    entry = await start(hass, clock, RADON_OPTIONS)
    set_radon(hass, "500")
    await settle(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    key = f"{STORE_PREFIX}{entry.entry_id}"
    assert key in hass_storage

    hass.config_entries.async_update_entry(entry, options={"local_udp": "off"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    assert entry.runtime_data.neuracell is not None
    await tick(hass, clock, 100)
    assert cloud.modes() == ORIGINAL
    assert neuracell_unique_ids(hass, entry) == set()
    await tick(hass, clock)
    assert key not in hass_storage


async def test_the_store_is_removed_with_the_entry(
    hass: HomeAssistant, cloud: Cloud, clock: Clock, hass_storage: dict[str, Any]
) -> None:
    set_radon(hass, "10")
    entry = await start(hass, clock, RADON_OPTIONS)
    set_radon(hass, "500")
    await settle(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    key = f"{STORE_PREFIX}{entry.entry_id}"
    assert key in hass_storage
    await hass.config_entries.async_remove(entry.entry_id)
    assert key not in hass_storage


async def test_old_baselines_are_refreshed_every_twelve_hours(
    hass: HomeAssistant, cloud: Cloud, clock: Clock, hass_storage: dict[str, Any]
) -> None:
    set_radon(hass, "10")
    entry = await start(hass, clock, RADON_OPTIONS)
    set_radon(hass, "500")
    await settle(hass)
    await tick(hass, clock, 5)
    key = f"{STORE_PREFIX}{entry.entry_id}"
    first = hass_storage[key]["data"]["holds"][MASTER]["saved_at"]
    await tick(hass, clock, 13 * 3600)
    await tick(hass, clock, 5)
    assert hass_storage[key]["data"]["holds"][MASTER]["saved_at"] > first


# --- the forced write path -------------------------------------------------


async def test_forced_write_goes_through_the_unit_write_lock(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    entry = await start(hass, clock)
    coordinator = entry.runtime_data.coordinator
    lock = coordinator._write_lock(MASTER)
    await lock.acquire()
    task = hass.async_create_task(
        coordinator.async_write_state(
            MASTER, operating_mode="Intake", fan_speed="Low", force=True
        )
    )
    await asyncio.sleep(0.05)
    assert not cloud.writes()
    lock.release()
    await task
    assert cloud.modes()[MASTER][:2] == ("Intake", "Low")


async def test_forced_write_bypasses_the_locks_but_not_the_slave_rule(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    cloud.state[MASTER]["filtersStatus"] = "Bad"
    cloud.state[MASTER]["isScheduled"] = "On"
    entry = await start(hass, clock)
    coordinator = entry.runtime_data.coordinator
    for kwargs in ({"operating_mode": "Off"}, {"fan_speed": "Low"}):
        with pytest.raises(ServiceValidationError):
            await coordinator.async_write_state(MASTER, **kwargs)

    # Off does not allow a fan speed, a forced write may still set it.
    await coordinator.async_write_state(
        MASTER, operating_mode="Off", fan_speed="High", humidity_level="Dry", force=True
    )
    assert cloud.modes()[MASTER] == ("Off", "High", "Dry")
    assert cloud.api.async_change_mode.call_args.kwargs["schedule_mode"] is True

    cloud.state[GEMINI]["deviceRole"] = "SlaveOppositeMaster"
    await coordinator._async_update_data()
    coordinator.data = await coordinator._async_update_data()
    with pytest.raises(ServiceValidationError):
        await coordinator.async_write_state(GEMINI, operating_mode="Off", force=True)


# --- options menu ----------------------------------------------------------


async def test_options_menu_offers_three_pages_and_general_keeps_the_keys(
    hass: HomeAssistant,
) -> None:
    stored = {"radon_entities": [RADON], "radon_threshold": 250, "scan_interval": 90}
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, options=stored)
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["general", "averaging", "radon", "dewpoint"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "general"}
    )
    assert result["step_id"] == "general"
    with patch.object(hass.config_entries, "async_schedule_reload"):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "scan_interval": 45,
                "local_udp": "auto",
                "raw_variants": False,
                "filter_basis": "operating",
            },
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["scan_interval"] == 45
    assert entry.options["radon_entities"] == [RADON]
    assert entry.options["radon_threshold"] == 250


async def test_radon_page_saves_its_keys_and_keeps_the_others(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=DATA,
        options={"scan_interval": 90, "dewpoint_block_entity": BLOCK},
    )
    entry.add_to_hass(hass)
    result = await open_page(hass, entry.entry_id, "radon")
    assert result["step_id"] == "radon"
    defaults = {
        str(key): key.default()
        for key in result["data_schema"].schema
        if callable(key.default)
    }
    assert defaults == {
        "radon_threshold": 300,
        "radon_hysteresis": 50,
        "radon_protection_fan": "low",
        "radon_meter_timeout": 30,
    }
    with patch.object(hass.config_entries, "async_schedule_reload"):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "radon_entities": [RADON],
                "radon_threshold": 250,
                "radon_hysteresis": 40,
                "radon_protection_fan": "high",
                "radon_meter_timeout": 15,
            },
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["radon_entities"] == [RADON]
    assert entry.options["radon_protection_fan"] == "high"
    assert entry.options["scan_interval"] == 90
    assert entry.options["dewpoint_block_entity"] == BLOCK
    assert "radon_alarm_entity" not in entry.options

    # Clearing the sources removes them; the defaults of the numbers stay stored.
    result = await open_page(hass, entry.entry_id, "radon")
    suggested = {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description
    }
    assert suggested["radon_entities"] == [RADON]
    with patch.object(hass.config_entries, "async_schedule_reload"):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {"radon_entities": []}
        )
    assert "radon_entities" not in entry.options


async def test_dewpoint_page_validates_the_source_choice(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, options={"scan_interval": 90})
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace()
    monkeypatch.setattr(
        "custom_components.ambientika_ventilation.config_flow."
        "AmbientikaOptionsFlow._unit_labels",
        lambda self: {},
    )
    result = await open_page(hass, entry.entry_id, "dewpoint")
    assert result["step_id"] == "dewpoint"
    assert "dewpoint_block_devices" not in {
        str(k) for k in result["data_schema"].schema
    }

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"dewpoint_block_entity": BLOCK, "dewpoint_controller_entity": "switch.c"},
    )
    assert result["errors"] == {"base": "dewpoint_one_source"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"dewpoint_indoor_temp_entity": "sensor.in_t"}
    )
    assert result["errors"] == {"base": "dewpoint_four_sensors"}
    suggested = {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description
    }
    assert suggested["dewpoint_indoor_temp_entity"] == "sensor.in_t"

    with patch.object(hass.config_entries, "async_schedule_reload"):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                **COMPUTED_OPTIONS,
                "dewpoint_margin": 2.0,
                "dewpoint_lost_action": "release",
                "dewpoint_fallback_fan": "medium",
            },
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["dewpoint_margin"] == 2.0
    assert entry.options["dewpoint_lost_action"] == "release"
    assert entry.options["scan_interval"] == 90
    config = config_from_options(entry.options)
    assert config.dew_source == "computed"
    assert config.dew_fallback_fan == "Medium"


async def test_dewpoint_page_lists_the_units_to_pick_from(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    entry = await start(hass, clock)
    result = await open_page(hass, entry.entry_id, "dewpoint")
    schema = result["data_schema"].schema
    key = next(k for k in schema if str(k) == "dewpoint_block_devices")
    options = schema[key].config["options"]
    assert {option["value"] for option in options} == {MASTER, GEMINI}
    with patch.object(hass.config_entries, "async_schedule_reload"):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"dewpoint_block_entity": BLOCK, "dewpoint_block_devices": [GEMINI]},
        )
    assert entry.options["dewpoint_block_devices"] == [GEMINI]


# --- helpers ---------------------------------------------------------------


def test_config_from_options_defaults_and_priority() -> None:
    config = config_from_options({})
    assert not config.configured
    assert (config.radon_threshold, config.radon_hysteresis) == (300, 50)
    assert config.radon_fan == "Low" and config.dew_lost_action == "keep"
    both = config_from_options(
        {
            "dewpoint_block_entity": "a",
            "dewpoint_controller_entity": "b",
            **COMPUTED_OPTIONS,
            "radon_entities": "sensor.one",
            "radon_alarm_entity": "binary_sensor.x",
            "radon_protection_fan": "bogus",
            "dewpoint_lost_action": "bogus",
            "radon_threshold": "400",
            "radon_hysteresis": "x",
        }
    )
    assert both.dew_source == "block"
    assert both.radon_sources == ("sensor.one",)
    assert both.radon_fan == "Low" and both.dew_lost_action == "keep"
    assert both.radon_threshold == 400 and both.radon_hysteresis == 50
    assert config_from_options({"dewpoint_controller_entity": "b"}).dew_source == (
        "controller"
    )
    assert config_from_options({"radon_entities": 5}).radon_sources == ()


async def test_a_stopped_manager_does_nothing_and_unknown_keys_have_no_value(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    set_radon(hass, "10")
    entry = await start(hass, clock, RADON_OPTIONS)
    manager = entry.runtime_data.neuracell
    assert manager.value("bogus") is None
    assert manager.attributes("radon_level") is None
    assert await hass.config_entries.async_unload(entry.entry_id)
    manager._schedule()
    assert not manager._running


def test_state_readers() -> None:
    assert read_bool(State("a.b", "on")) is True
    assert read_bool(State("a.b", "off")) is False
    assert read_bool(State("a.b", "unavailable")) is None
    assert read_bool(State("a.b", "maybe")) is None
    assert read_bool(None) is None
    assert read_radon(State("a.b", "12,5")) == 12.5
    assert read_radon(State("a.b", "1", {"unit_of_measurement": "pCi/L"})) == 37
    assert read_radon(State("a.b", "unknown")) is None
    assert read_radon(None) is None
    assert read_temperature(State("a.b", "50", {"unit_of_measurement": "°F"})) == 10
    assert read_temperature(State("a.b", "x")) is None
    assert read_temperature(None) is None
    assert read_humidity(State("a.b", "55")) == 55
    assert read_humidity(State("a.b", "unavailable")) is None


def test_documentation_covers_every_entity_and_warns_about_hardware() -> None:
    from pathlib import Path

    root = Path(__file__).parents[1]
    entities = (root / "docs" / "ENTITIES.md").read_text("utf-8")
    readme = (root / "README.md").read_text("utf-8")
    guide = (root / "docs" / "NEURACELL_X.md").read_text("utf-8")
    for description in (
        *neuracell_ha.BINARY_DESCRIPTIONS,
        *neuracell_ha.SENSOR_DESCRIPTIONS,
    ):
        assert f"`<entry id>_neuracell_{description.key}`" in entities
    assert "NeuraCell-X" in readme
    assert "not yet tested on hardware" in readme.lower()
    assert "untested on real hardware" in guide.lower()


async def test_an_unexpected_error_in_a_protective_write_is_a_failed_write(
    hass: HomeAssistant, cloud: Cloud, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """Any error ends one write as failed: the controller backs off and retries."""
    set_radon(hass, "10")
    entry = await start(hass, clock, RADON_OPTIONS)
    cloud.api.async_change_mode.side_effect = RuntimeError("boom")
    set_radon(hass, "500")
    await settle(hass)
    failed = len(cloud.api.async_change_mode.call_args_list)
    assert failed >= 1
    assert not entry.runtime_data.neuracell._running
    await tick(hass, clock, 5)
    assert len(cloud.api.async_change_mode.call_args_list) == failed
    cloud.api.async_change_mode.side_effect = cloud.change
    await tick(hass, clock, 30)
    assert cloud.modes()[MASTER][0] == "Intake"
