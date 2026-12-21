"""Entity and action improvements for the stable release."""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from custom_components.ambientika_ventilation.binary_sensor import (
    HUB_BINARY_SENSORS,
    AmbientikaHubBinarySensor,
)
from custom_components.ambientika_ventilation.button import AmbientikaResetFilterButton
from custom_components.ambientika_ventilation.const import LIGHT_SENSOR_LEVEL_INDEX
from custom_components.ambientika_ventilation.fan import SET_STATE_SCHEMA
from custom_components.ambientika_ventilation.local.models import Freshness
from custom_components.ambientika_ventilation.sensor import (
    HUB_SENSORS,
    AmbientikaHubSensor,
    AmbientikaSensor,
)
from custom_components.ambientika_ventilation.unit_sensors import (
    FILTER_MAINTENANCE_SINCE,
    FILTER_MAINTENANCE_UNTIL,
    AmbientikaFilterMaintenanceSensor,
    new_unit_health_sensors,
)
from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.exceptions import ServiceValidationError

from .hub_helpers import cloud, device, local, make_hub
from .test_app_parity import rename_coordinator
from .test_entities import SERIAL, coordinator_with_status
from .test_parity_entities import make_climate, sensor_by_key, set_status

BY_KEY = {item.key: item for item in HUB_SENSORS}


# --- the house name follows rename_house -----------------------------------------


async def test_a_rename_shows_at_once_and_survives_a_slow_cloud(hass) -> None:
    coordinator, _api = rename_coordinator(hass)
    coordinator._known_devices = {
        serial: item.device for serial, item in coordinator.data.devices.items()
    }
    seen: list[str | None] = []
    unsubscribe = coordinator.async_add_listener(
        lambda: seen.append(coordinator.data.devices[SERIAL].device.house_name)
    )
    await coordinator.async_rename(SERIAL, "house", "New house")
    assert coordinator.data.devices[SERIAL].device.house_name == "New house"
    unsubscribe()
    assert seen == ["New house"]
    # A discovery that still reports the old name does not bring it back ...
    old = {
        serial: replace(d, house_name="Old")
        for serial, d in coordinator._known_devices.items()
    }
    kept = coordinator._with_pending_names(old)
    assert kept[SERIAL].house_name == "New house"
    # ... but the cloud's own name ends the override, and so does time.
    assert (
        coordinator._with_pending_names(
            {s: replace(d, house_name="New house") for s, d in old.items()}
        )[SERIAL].house_name
        == "New house"
    )
    assert coordinator._pending_names == {}
    await coordinator.async_rename(SERIAL, "zone", "Zone 2")
    await coordinator.async_rename(SERIAL, "device", "Unit 2")
    shown = coordinator.data.devices[SERIAL].device
    assert (shown.zone_name, shown.name) == ("Zone 2", "Unit 2")
    for key in coordinator._pending_names:
        name, _expires = coordinator._pending_names[key]
        coordinator._pending_names[key] = (name, time.monotonic() - 1)
    assert coordinator._with_pending_names(old)[SERIAL].house_name == "Old"
    assert coordinator._pending_names == {}


async def test_a_rename_without_data_only_remembers_the_name(hass) -> None:
    coordinator, _api = rename_coordinator(hass)
    coordinator.data = None
    coordinator._apply_local_name("house", 9, "Home")
    assert coordinator._pending_names[("house", 9)][0] == "Home"
    assert coordinator._with_pending_names({}) == {}


# --- clear texts for wrong options -----------------------------------------------


def test_set_state_names_a_wrong_option_in_a_translated_error() -> None:
    assert SET_STATE_SCHEMA({"operating_mode": "heat_recovery"}) == {
        "operating_mode": "heat_recovery"
    }
    for field, option in (
        ("operating_mode", "disco"),
        ("fan_speed", "extreme"),
        ("humidity_level", "wet"),
        ("light_sensor_level", "bright"),
    ):
        with pytest.raises(ServiceValidationError) as error:
            SET_STATE_SCHEMA({field: option})
        assert error.value.translation_key == "unsupported_select_option"
        assert error.value.translation_placeholders == {"option": option}


# --- short conflict: local entities stay unknown -----------------------------------


def _stale_conflict():
    hub, clock = make_hub()
    hub.update_cloud(cloud(device(SERIAL)))
    hub.update_local(local(clock, n=1))
    clock.advance(27)
    hub.update_local(local(clock, n=2))
    clock.advance(60)
    hub.update_cloud(cloud(device(SERIAL)))
    clock.advance(22)  # 82 s since the last frame: stale, the cloud is fresh
    hub.evaluate()
    return hub, clock


def _binary(key: str):
    return next(item for item in HUB_BINARY_SENSORS if item.key == key)


def test_local_entities_stay_unknown_in_a_short_conflict() -> None:
    hub, clock = _stale_conflict()
    assert hub.data_source(SERIAL) == "degraded"
    assert hub.resolve(SERIAL, "direction").holding
    coordinator = coordinator_with_status()
    entities = [
        AmbientikaHubSensor(coordinator, hub, SERIAL, BY_KEY[key], True)
        for key in ("direction", "physical_stage", "coupling")
    ]
    local_power = AmbientikaHubBinarySensor(
        coordinator, hub, SERIAL, _binary("power_local"), True
    )
    for entity in (*entities, local_power):
        assert entity.hub_value is None and entity.available
    # After five silent minutes the link counts as lost: unavailable again.
    clock.advance(300)
    hub.update_cloud(cloud(device(SERIAL)))
    hub.evaluate()
    assert not hub.resolve(SERIAL, "direction").holding
    assert not AmbientikaHubSensor(
        coordinator, hub, SERIAL, BY_KEY["direction"], True
    ).available


def test_a_change_of_the_holding_state_notifies_the_entity() -> None:
    hub, clock = _stale_conflict()
    seen: list[bool] = []
    hub.subscribe(SERIAL, "direction", lambda resolved: seen.append(resolved.holding))
    clock.advance(300)
    hub.update_cloud(cloud(device(SERIAL)))
    hub.evaluate()
    assert seen[-1] is False


def test_no_usable_source_is_unavailable_and_cloud_entities_are_not_held() -> None:
    hub, clock = make_hub()
    hub.update_cloud(cloud(device(SERIAL, no_status=True)))
    hub.update_local(local(clock, n=1, freshness=Freshness.STALE))
    coordinator = coordinator_with_status()
    entity = AmbientikaHubSensor(coordinator, hub, SERIAL, BY_KEY["direction"], True)
    assert hub.data_source(SERIAL) == "offline"
    assert not entity.available
    # data_source is a derived value: it never takes part.
    state = AmbientikaHubSensor(coordinator, hub, SERIAL, BY_KEY["data_source"], True)
    assert state.available


# --- E04: Night and Turbo in the climate card ---------------------------------------


def test_climate_offers_fan_mode_for_an_automatic_night_or_turbo() -> None:
    coordinator = coordinator_with_status()
    climate = make_climate(coordinator)
    set_status(coordinator, operating_mode="AutoHumidity", fan_speed="Medium")
    assert not climate.supported_features & ClimateEntityFeature.FAN_MODE
    for speed in ("Night", "Turbo"):
        set_status(coordinator, operating_mode="AutoHumidity", fan_speed=speed)
        assert climate.supported_features & ClimateEntityFeature.FAN_MODE
        assert climate.fan_mode == speed.lower()
        assert speed.lower() in climate.fan_modes


async def test_climate_still_refuses_to_write_night() -> None:
    coordinator = coordinator_with_status()
    climate = make_climate(coordinator)
    set_status(coordinator, operating_mode="AutoHumidity", fan_speed="Night")
    with pytest.raises(ServiceValidationError):
        await climate.async_set_fan_mode("night")
    coordinator.async_write_state.assert_not_awaited()


# --- E30: numeric twins ------------------------------------------------------------


def test_the_remaining_numeric_twins() -> None:
    coordinator = coordinator_with_status()
    set_status(coordinator, last_operating_mode="Off")
    values = {
        "operating_mode_raw_num": 2,
        "last_operating_mode_num": 11,
        "light_sensor_level_num": LIGHT_SENSOR_LEVEL_INDEX["Low"],
    }
    for key, value in values.items():
        description = sensor_by_key(key)
        assert description.entity_registry_enabled_default is False
        assert AmbientikaSensor(coordinator, SERIAL, description).native_value == value
    assert LIGHT_SENSOR_LEVEL_INDEX == {
        "NotAvailable": 0,
        "Off": 1,
        "Low": 2,
        "Medium": 3,
    }


# --- E35: times of the slave filter maintenance --------------------------------------


def _maintenance_coordinator(*, enabled: bool, record: dict | None, slave=True):
    coordinator = coordinator_with_status()
    coordinator.data.devices[SERIAL] = replace(
        coordinator.data.devices[SERIAL],
        device=replace(
            coordinator.data.devices[SERIAL].device,
            role="SlaveEqualMaster" if slave else "Master",
        ),
    )
    coordinator.filter_acks = SimpleNamespace(
        enabled=enabled,
        ttl_seconds=86400.0 * 30,
        record=lambda serial: record,
    )
    return coordinator


def test_maintenance_sensors_exist_only_for_slaves_with_the_option() -> None:
    for enabled, slave, count in ((True, True, 2), (False, True, 0), (True, False, 0)):
        coordinator = _maintenance_coordinator(
            enabled=enabled, record=None, slave=slave
        )
        known: set[str] = set()
        found = [
            item
            for item in new_unit_health_sensors(coordinator, known)
            if isinstance(item, AmbientikaFilterMaintenanceSensor)
        ]
        assert len(found) == count
        # Nothing is created twice.
        assert not [
            item
            for item in new_unit_health_sensors(coordinator, known)
            if isinstance(item, AmbientikaFilterMaintenanceSensor)
        ]


def test_maintenance_sensors_show_the_record_times() -> None:
    acked = datetime(2026, 12, 1, 8, 30, tzinfo=UTC).timestamp()
    coordinator = _maintenance_coordinator(
        enabled=True, record={"acked_at": acked, "raw": "Bad"}
    )
    since = AmbientikaFilterMaintenanceSensor(
        coordinator, SERIAL, FILTER_MAINTENANCE_SINCE
    )
    until = AmbientikaFilterMaintenanceSensor(
        coordinator, SERIAL, FILTER_MAINTENANCE_UNTIL
    )
    assert since.native_value == datetime(2026, 12, 1, 8, 30, tzinfo=UTC)
    assert until.native_value == datetime(2026, 12, 31, 8, 30, tzinfo=UTC)
    assert since.entity_registry_enabled_default is False
    coordinator.filter_acks.record = lambda serial: None
    assert since.native_value is None and until.native_value is None


async def test_the_record_exposes_its_validity(hass) -> None:
    from custom_components.ambientika_ventilation.filter_ack import (
        FilterAcknowledgements,
        make_filter_ack_store,
    )

    acks = FilterAcknowledgements(
        hass,
        make_filter_ack_store(hass, "e"),
        enabled=True,
        ttl_days=7,
        on_change=lambda: None,
    )
    assert acks.ttl_seconds == 7 * 86400.0


# --- B38: attributes of the reset button -------------------------------------------


async def test_the_reset_button_shows_the_outcome_of_the_last_reset() -> None:
    coordinator = coordinator_with_status()
    coordinator.filter_reset_status = MagicMock(return_value="running")
    removers: list = []
    coordinator.async_add_health_listener = MagicMock(
        side_effect=lambda callback: removers.append(callback) or MagicMock()
    )
    button = AmbientikaResetFilterButton(coordinator, SERIAL)
    button.hass = MagicMock()
    button.entity_id = "button.unit_reset_filter"
    button.async_write_ha_state = MagicMock()
    assert button.extra_state_attributes == {"reset_status": "running"}
    await button.async_added_to_hass()
    removers[0]()
    button.async_write_ha_state.assert_called_once()
    coordinator.filter_reset_status.return_value = "confirmed"
    assert button.extra_state_attributes == {"reset_status": "confirmed"}


# --- B06: zone topology at debug level ---------------------------------------------


def test_the_zone_topology_is_logged_at_debug_level(caplog) -> None:
    hub, _clock = make_hub()
    with caplog.at_level(
        logging.DEBUG, logger="custom_components.ambientika_ventilation.hub"
    ):
        hub.update_cloud(cloud(device(SERIAL), device("AA0000000002", zone=None)))
        hub.update_cloud(cloud(device(SERIAL), device("AA0000000002", zone=None)))
    lines = [
        r.getMessage() for r in caplog.records if "Zone topology" in r.getMessage()
    ]
    assert lines == [
        "Zone topology: 1 zones with [1] devices, 1 devices without a zone"
    ]
    assert SERIAL not in lines[0]
