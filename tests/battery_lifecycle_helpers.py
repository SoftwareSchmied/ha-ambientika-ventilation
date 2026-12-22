"""Helpers for the lifecycle test battery (setup, upgrade, flows, diagnostics).

``REGISTRY_LINES`` lists the entities that earlier releases (0.9.3, 1.0.0-beta.1
and 1.0.0-beta.2) registered for one master, one slave and one Gemini unit of a
fake account; it was recorded from the code of those releases. The tests seed a
registry with it and check what the current release does with it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from custom_components.ambientika_ventilation.const import (
    CLOUD_DEVICE_PREFIX,
    DOMAIN,
    HOUSE_DEVICE_PREFIX,
    RETIRED_UNIQUE_ID_SUFFIXES,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity

from .ha_testing import MockConfigEntry
from .wiring_helpers import fake_listeners, mock_api, patch_session

MASTER = "AABBCCDDEEFF"
SLAVE = "AABBCCDDEE02"
GEMINI = "112233445566"
UNIT_GROUPS = {"M": MASTER, "S": SLAVE, "G": GEMINI}
UNIT_NAMES = {MASTER: "Living room", SLAVE: "Living slave", GEMINI: "Bedroom"}
UNIT_MODELS = {
    MASTER: "Diamond Version160",
    SLAVE: "Diamond Version160",
    GEMINI: "Gemini",
}
ZONE_MASTER = {"1": MASTER, "2": GEMINI}
VERSIONS = ("0.9.3", "1.0.0-beta.1", "1.0.0-beta.2")

DATA: dict[str, Any] = {
    "username": "user@example.com",
    "password": "password",
    "user_id": 42,
    "token": "token",
    "expires_at": "2099-01-01T00:00:00+00:00",
}


def slave_payloads(
    houses_payload: list[dict[str, Any]], status_payload: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return the shared account with a slave next to the master added.

    The house status carries a packet for every unit, as the cloud does.
    """
    import copy

    houses = copy.deepcopy(houses_payload)
    room = houses[0]["nonGeminiZones"][0]["rooms"][0]
    slave = copy.deepcopy(room["devices"][0])
    slave.update(
        {
            "id": 103,
            "serialNumber": SLAVE,
            "name": UNIT_NAMES[SLAVE],
            "role": "SlaveEqualMaster",
        }
    )
    room["devices"].append(slave)
    houses[0]["geminiDevices"][0].update(
        {
            "zoneIndex": 2,
            "installation": "2025-01-02T03:04:05+00:00",
            "microFwVersion": "1.2.3",
            "radioFwVersion": "2.3.4",
            "radioAtCommandsFwVersion": "3.4.5",
        }
    )
    room["roomDevicesCount"] = 2
    houses[0]["houseDevicesCount"] = 3
    return houses, status_payload


def full_account_api(
    houses_payload: list[dict[str, Any]], status_payload: dict[str, Any]
) -> AsyncMock:
    """Return a cloud double with master, slave and Gemini unit, all reporting."""
    houses, status = slave_payloads(houses_payload, status_payload)
    api = mock_api(houses, status)
    api.async_house_devices_status.return_value = {
        "zoneDevicesInfo": [
            {"statusPacket": {**status, "deviceSerialNumber": MASTER}},
            {
                "statusPacket": {
                    **status,
                    "deviceSerialNumber": SLAVE,
                    "deviceRole": "SlaveEqualMaster",
                }
            },
        ],
        "geminiDevicesInfo": [
            {"statusPacket": {**status, "deviceSerialNumber": GEMINI}}
        ],
    }
    return api


@pytest.fixture(name="cloud")
def cloud_fixture(houses_payload, status_payload) -> Iterator[AsyncMock]:
    """Patch the cloud client, the session and the UDP listeners."""
    api = full_account_api(houses_payload, status_payload)
    with patch_session(api), fake_listeners():
        yield api


@pytest.fixture(name="everything_enabled")
def enable_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    """Create every entity enabled, as if the user had enabled all of them."""
    monkeypatch.setattr(
        Entity, "entity_registry_enabled_default", property(lambda self: True)
    )


def make_entry(
    hass: HomeAssistant,
    *,
    options: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    title: str = "Ambientika Ventilation",
    unique_id: str | None = f"{DOMAIN}_42",
    version: int = 1,
    **extra: Any,
) -> MockConfigEntry:
    """Return an entry as 0.9.3 and the betas stored it, added to ``hass``."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title,
        unique_id=unique_id,
        data=dict(DATA if data is None else data),
        options=dict(options or {}),
        version=version,
        **extra,
    )
    entry.add_to_hass(hass)
    return entry


async def start(hass: HomeAssistant, entry: MockConfigEntry) -> bool:
    """Set the entry up and let everything settle; return the setup result."""
    result = await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return result


async def reload(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Reload the entry and let everything settle."""
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


def parse_lines(version: str, group: str) -> list[tuple[str, ...]]:
    """Return ``(platform, key, disabled, category, device_class, unit)`` lines."""
    text = REGISTRY_LINES[version][group]
    return [tuple(line.split("|")) for line in text.split("\n") if line]


def is_retired(unique_id: str) -> bool:
    """Return whether the current release deletes an entity with this unique id."""
    return unique_id.endswith(RETIRED_UNIQUE_ID_SUFFIXES)


def old_unique_ids(
    version: str, entry_id: str, units: tuple[str, ...] = (MASTER, SLAVE, GEMINI)
) -> list[tuple[str, str, tuple[str, ...]]]:
    """Return ``(unique_id, group, line)`` of every entity of ``version``."""
    found: list[tuple[str, str, tuple[str, ...]]] = []
    for group, serial in UNIT_GROUPS.items():
        if serial not in units:
            continue
        for line in parse_lines(version, group):
            found.append((f"{serial}_{line[1]}", group, line))
    for line in parse_lines(version, "C"):
        found.append((f"{entry_id}_{line[1]}", "C", line))
    for line in parse_lines(version, "H"):
        found.append((line[1], "H", line))
    return found


def seed_old_registry(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    version: str,
    units: tuple[str, ...] = (MASTER, SLAVE, GEMINI),
) -> dict[str, str]:
    """Register the devices and entities that ``version`` created.

    Returns the entity id by unique id. The entity ids are the ones an older
    release would have assigned (made up here, but stable for the test).
    """
    devices = dr.async_get(hass)
    registry = er.async_get(hass)
    device_ids: dict[str, str] = {}
    for serial in units:
        device_ids[serial] = devices.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, serial)},
            manufacturer="S\u00fcdwind",
            name=UNIT_NAMES[serial],
            model=UNIT_MODELS[serial],
            serial_number=serial,
        ).id
    if version != "0.9.3":
        device_ids["house"] = devices.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"{HOUSE_DEVICE_PREFIX}10")},
            name="Test House",
            model="House",
        ).id
        device_ids["cloud"] = devices.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"{CLOUD_DEVICE_PREFIX}{entry.entry_id}")},
            name="Ambientika cloud",
        ).id
    entity_ids: dict[str, str] = {}
    for unique_id, group, line in old_unique_ids(version, entry.entry_id, units):
        platform, key, disabled, category, device_class, unit = line
        if group in UNIT_GROUPS:
            device = device_ids[UNIT_GROUPS[group]]
        elif group == "C":
            device = device_ids["cloud"]
        elif key.endswith("_house") or "_house_" in key:
            device = device_ids["house"]
        else:
            device = device_ids[ZONE_MASTER.get(key.split("_")[1], MASTER)]
        item = registry.async_get_or_create(
            platform,
            DOMAIN,
            unique_id,
            config_entry=entry,
            device_id=device,
            suggested_object_id=f"old_{unique_id.lower()}",
            disabled_by=er.RegistryEntryDisabler.INTEGRATION
            if disabled == "i"
            else None,
            entity_category=(None if category == "-" else er.EntityCategory(category)),
            original_device_class=None if device_class == "-" else device_class,
            unit_of_measurement=None if unit == "-" else unit,
        )
        entity_ids[unique_id] = item.entity_id
    return entity_ids


def registry_snapshot(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    """Return everything the registries hold for the entry, comparable."""
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    entities = {
        item.unique_id: (
            item.entity_id,
            item.platform,
            item.disabled_by,
            item.name,
            item.device_id,
            item.entity_category,
            item.original_device_class,
            item.unit_of_measurement,
        )
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    unit_devices = {
        tuple(sorted(item.identifiers)): (item.id, item.name, item.name_by_user)
        for item in dr.async_entries_for_config_entry(devices, entry.entry_id)
    }
    return {"entities": entities, "devices": unit_devices}


def footprint(hass: HomeAssistant) -> dict[str, Any]:
    """Return what a loaded entry leaves in the loop and on the bus."""
    current = asyncio.current_task()
    return {
        "tasks": sorted(
            repr(task.get_coro())
            for task in asyncio.all_tasks()
            if task is not current and not task.done()
        ),
        "timers": sum(1 for handle in hass.loop._scheduled if not handle.cancelled()),
        "listeners": dict(hass.bus.async_listeners()),
        "services": {
            domain: sorted(services)
            for domain, services in hass.services.async_services().items()
        },
    }


@contextmanager
def flow_validation(*, token: Any = None, houses: Any = None) -> Iterator[MagicMock]:
    """Patch the client of the config flow; the double authenticates as user 42."""
    from custom_components.ambientika_ventilation.api import AmbientikaToken

    client = AsyncMock()
    client.async_authenticate.return_value = token or AmbientikaToken(
        user_id=42, token="flow-token", expires_at="2099-02-03T04:05:06+00:00"
    )
    client.async_houses_info.return_value = (
        houses
        if houses is not None
        else [{"devices": [{"serialNumber": MASTER, "name": "Unit"}]}]
    )
    with patch(
        "custom_components.ambientika_ventilation.config_flow.AmbientikaApiClient",
        return_value=client,
    ):
        yield client


def is_loaded(entry: MockConfigEntry) -> bool:
    return entry.state is ConfigEntryState.LOADED


REGISTRY_LINES: dict[str, dict[str, str]] = {
    "0.9.3": {
        "M": (
            "sensor|air_quality|-|-|enum|-\n"
            "sensor|device_id|i|diagnostic|-|-\n"
            "sensor|device_role|i|diagnostic|enum|-\n"
            "sensor|device_subtype|i|diagnostic|-|-\n"
            "sensor|device_type|i|diagnostic|-|-\n"
            "binary_sensor|filter_problem|-|-|problem|-\n"
            "sensor|filter_status|-|-|enum|-\n"
            "sensor|house|i|diagnostic|-|-\n"
            "sensor|house_id|i|diagnostic|-|-\n"
            "sensor|humidity|-|-|humidity|%\n"
            "binary_sensor|humidity_alarm|-|-|problem|-\n"
            "select|humidity_level|-|-|-|-\n"
            "sensor|installation|i|diagnostic|timestamp|-\n"
            "sensor|last_operating_mode|i|diagnostic|enum|-\n"
            "select|light_sensor_level|-|-|-|-\n"
            "sensor|micro_firmware|i|diagnostic|-|-\n"
            "binary_sensor|night|-|-|-|-\n"
            "select|operating_mode|-|-|-|-\n"
            "sensor|packet_type|i|diagnostic|-|-\n"
            "sensor|radio_at_firmware|i|diagnostic|-|-\n"
            "sensor|radio_firmware|i|diagnostic|-|-\n"
            "button|reset_filter|-|-|-|-\n"
            "sensor|room|i|diagnostic|-|-\n"
            "sensor|room_id|i|diagnostic|-|-\n"
            "binary_sensor|schedule|-|-|-|-\n"
            "switch|schedule_control|-|-|-|-\n"
            "sensor|schedule_entries|i|diagnostic|-|-\n"
            "sensor|signal_strength|i|diagnostic|-|-\n"
            "sensor|temperature|-|-|temperature|°C\n"
            "fan|ventilation|-|-|-|-\n"
            "sensor|zone|i|diagnostic|-|-\n"
            "sensor|zone_id|i|diagnostic|-|-\n"
            "sensor|zone_index|i|diagnostic|-|-"
        ),
        "S": (
            "sensor|air_quality|-|-|enum|-\n"
            "sensor|device_id|i|diagnostic|-|-\n"
            "sensor|device_role|i|diagnostic|enum|-\n"
            "sensor|device_subtype|i|diagnostic|-|-\n"
            "sensor|device_type|i|diagnostic|-|-\n"
            "binary_sensor|filter_problem|-|-|problem|-\n"
            "sensor|filter_status|-|-|enum|-\n"
            "sensor|house|i|diagnostic|-|-\n"
            "sensor|house_id|i|diagnostic|-|-\n"
            "sensor|humidity|-|-|humidity|%\n"
            "binary_sensor|humidity_alarm|-|-|problem|-\n"
            "sensor|installation|i|diagnostic|timestamp|-\n"
            "sensor|last_operating_mode|i|diagnostic|enum|-\n"
            "sensor|micro_firmware|i|diagnostic|-|-\n"
            "binary_sensor|night|-|-|-|-\n"
            "sensor|packet_type|i|diagnostic|-|-\n"
            "sensor|radio_at_firmware|i|diagnostic|-|-\n"
            "sensor|radio_firmware|i|diagnostic|-|-\n"
            "sensor|room|i|diagnostic|-|-\n"
            "sensor|room_id|i|diagnostic|-|-\n"
            "binary_sensor|schedule|-|-|-|-\n"
            "sensor|signal_strength|i|diagnostic|-|-\n"
            "sensor|temperature|-|-|temperature|°C\n"
            "sensor|zone|i|diagnostic|-|-\n"
            "sensor|zone_id|i|diagnostic|-|-\n"
            "sensor|zone_index|i|diagnostic|-|-"
        ),
        "G": (
            "sensor|air_quality|-|-|enum|-\n"
            "sensor|device_id|i|diagnostic|-|-\n"
            "sensor|device_role|i|diagnostic|enum|-\n"
            "sensor|device_type|i|diagnostic|-|-\n"
            "binary_sensor|filter_problem|-|-|problem|-\n"
            "sensor|filter_status|-|-|enum|-\n"
            "sensor|house|i|diagnostic|-|-\n"
            "sensor|house_id|i|diagnostic|-|-\n"
            "sensor|humidity|-|-|humidity|%\n"
            "binary_sensor|humidity_alarm|-|-|problem|-\n"
            "select|humidity_level|-|-|-|-\n"
            "sensor|installation|i|diagnostic|timestamp|-\n"
            "sensor|last_operating_mode|i|diagnostic|enum|-\n"
            "select|light_sensor_level|-|-|-|-\n"
            "sensor|micro_firmware|i|diagnostic|-|-\n"
            "binary_sensor|night|-|-|-|-\n"
            "select|operating_mode|-|-|-|-\n"
            "sensor|packet_type|i|diagnostic|-|-\n"
            "sensor|radio_at_firmware|i|diagnostic|-|-\n"
            "sensor|radio_firmware|i|diagnostic|-|-\n"
            "button|reset_filter|-|-|-|-\n"
            "binary_sensor|schedule|-|-|-|-\n"
            "switch|schedule_control|-|-|-|-\n"
            "sensor|schedule_entries|i|diagnostic|-|-\n"
            "sensor|signal_strength|i|diagnostic|-|-\n"
            "sensor|temperature|-|-|temperature|°C\n"
            "fan|ventilation|-|-|-|-\n"
            "sensor|zone_index|i|diagnostic|-|-"
        ),
        "C": "",
        "H": "",
    },
    "1.0.0-beta.1": {
        "M": (
            "sensor|absolute_humidity|-|-|absolute_humidity|g/m³\n"
            "sensor|air_quality|-|-|enum|-\n"
            "sensor|air_quality_index|-|-|-|-\n"
            "sensor|air_volume|-|-|volume|m³\n"
            "sensor|airflow|-|-|volume_flow_rate|m³/h\n"
            "binary_sensor|cloud_connection|-|diagnostic|connectivity|-\n"
            "sensor|comfort|-|-|enum|-\n"
            "sensor|command_latency|i|diagnostic|duration|s\n"
            "sensor|command_latency_average|i|diagnostic|duration|s\n"
            "sensor|command_latency_cloud|i|diagnostic|duration|s\n"
            "sensor|command_latency_local|i|diagnostic|duration|s\n"
            "sensor|commands_confirmed|i|diagnostic|-|-\n"
            "sensor|commands_rejected|i|diagnostic|-|-\n"
            "sensor|commands_sent|i|diagnostic|-|-\n"
            "sensor|commands_unconfirmed|i|diagnostic|-|-\n"
            "sensor|damper_state|i|diagnostic|enum|-\n"
            "sensor|data_source|-|diagnostic|enum|-\n"
            "sensor|device_id|i|diagnostic|-|-\n"
            "sensor|device_role|i|diagnostic|enum|-\n"
            "sensor|device_subtype|i|diagnostic|-|-\n"
            "sensor|device_type|i|diagnostic|-|-\n"
            "sensor|dew_point|-|-|temperature|°C\n"
            "sensor|energy_estimate|-|-|energy|kWh\n"
            "sensor|filter_alarm_hours|i|diagnostic|duration|h\n"
            "sensor|filter_alarm_predicted|-|diagnostic|timestamp|-\n"
            "sensor|filter_clean_due|i|diagnostic|timestamp|-\n"
            "sensor|filter_hours|-|diagnostic|duration|h\n"
            "sensor|filter_last_reset|i|diagnostic|timestamp|-\n"
            "sensor|filter_medium_hours|i|diagnostic|duration|h\n"
            "binary_sensor|filter_problem|-|-|problem|-\n"
            "sensor|filter_remaining_hours|-|diagnostic|duration|h\n"
            "sensor|filter_replace_due|i|diagnostic|timestamp|-\n"
            "sensor|filter_status|-|-|enum|-\n"
            "sensor|fresh_air_flow|i|-|volume_flow_rate|m³/h\n"
            "sensor|house|i|diagnostic|-|-\n"
            "sensor|house_id|i|diagnostic|-|-\n"
            "sensor|humidity|-|-|humidity|%\n"
            "binary_sensor|humidity_alarm|-|-|problem|-\n"
            "sensor|humidity_alarm_current|i|diagnostic|duration|min\n"
            "sensor|humidity_alarm_duration|i|diagnostic|duration|h\n"
            "sensor|humidity_alarm_today|i|diagnostic|duration|min\n"
            "binary_sensor|humidity_exhaust_active|-|-|-|-\n"
            "select|humidity_level|-|-|-|-\n"
            "sensor|humidity_setpoint|-|-|humidity|%\n"
            "sensor|humidity_setpoint_distance|-|-|-|%\n"
            "sensor|installation|i|diagnostic|timestamp|-\n"
            "sensor|last_operating_mode|i|diagnostic|enum|-\n"
            "sensor|last_seen|-|diagnostic|timestamp|-\n"
            "sensor|last_seen_cloud|i|diagnostic|timestamp|-\n"
            "select|light_sensor_level|-|-|-|-\n"
            "sensor|measurement_context|i|diagnostic|enum|-\n"
            "sensor|measurement_last_valid|i|diagnostic|timestamp|-\n"
            "binary_sensor|measurement_valid|-|-|-|-\n"
            "sensor|micro_firmware|i|diagnostic|-|-\n"
            "binary_sensor|night|-|-|-|-\n"
            "sensor|night_alarm_current|i|diagnostic|duration|min\n"
            "sensor|night_alarm_duration|i|diagnostic|duration|h\n"
            "sensor|night_alarm_today|i|diagnostic|duration|min\n"
            "sensor|on_hours|i|diagnostic|duration|h\n"
            "sensor|operating_hours|-|diagnostic|duration|h\n"
            "sensor|operating_hours_today|i|diagnostic|duration|h\n"
            "select|operating_mode|-|-|-|-\n"
            "sensor|packet_type|i|diagnostic|-|-\n"
            "binary_sensor|power|-|-|power|-\n"
            "binary_sensor|power_cloud|i|-|power|-\n"
            "sensor|power_estimate|-|-|power|W\n"
            "sensor|radio_at_firmware|i|diagnostic|-|-\n"
            "sensor|radio_firmware|i|diagnostic|-|-\n"
            "button|reset_filter|-|-|-|-\n"
            "sensor|room|i|diagnostic|-|-\n"
            "sensor|room_humidity|-|-|humidity|%\n"
            "sensor|room_id|i|diagnostic|-|-\n"
            "sensor|room_temperature|-|-|temperature|°C\n"
            "binary_sensor|running|-|-|running|-\n"
            "binary_sensor|running_cloud|i|-|running|-\n"
            "sensor|runtime_mode_auto|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_away|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_extraction|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_heat_recovery|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_intake|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_master_slave_flow|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_night|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_off|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_slave_master_flow|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_smart|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_surveillance|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_timed_extraction|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_turbo|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_high|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_low|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_medium|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_night|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_turbo|i|diagnostic|duration|h\n"
            "binary_sensor|schedule|-|-|-|-\n"
            "calendar|schedule_calendar|-|-|-|-\n"
            "switch|schedule_control|-|-|-|-\n"
            "sensor|schedule_entries|i|diagnostic|-|-\n"
            "sensor|signal_strength|i|diagnostic|-|-\n"
            "sensor|temperature|-|-|temperature|°C\n"
            "binary_sensor|timed_exhaust_active|-|-|-|-\n"
            "sensor|timed_exhaust_ends|i|-|timestamp|-\n"
            "fan|ventilation|-|-|-|-\n"
            "sensor|zone|i|diagnostic|-|-\n"
            "sensor|zone_id|i|diagnostic|-|-\n"
            "sensor|zone_index|i|diagnostic|-|-"
        ),
        "S": (
            "sensor|absolute_humidity|-|-|absolute_humidity|g/m³\n"
            "sensor|air_quality|-|-|enum|-\n"
            "sensor|air_quality_index|-|-|-|-\n"
            "sensor|air_volume|-|-|volume|m³\n"
            "sensor|airflow|-|-|volume_flow_rate|m³/h\n"
            "binary_sensor|cloud_connection|-|diagnostic|connectivity|-\n"
            "sensor|comfort|-|-|enum|-\n"
            "sensor|command_latency|i|diagnostic|duration|s\n"
            "sensor|command_latency_average|i|diagnostic|duration|s\n"
            "sensor|command_latency_cloud|i|diagnostic|duration|s\n"
            "sensor|command_latency_local|i|diagnostic|duration|s\n"
            "sensor|commands_confirmed|i|diagnostic|-|-\n"
            "sensor|commands_rejected|i|diagnostic|-|-\n"
            "sensor|commands_sent|i|diagnostic|-|-\n"
            "sensor|commands_unconfirmed|i|diagnostic|-|-\n"
            "sensor|damper_state|i|diagnostic|enum|-\n"
            "sensor|data_source|-|diagnostic|enum|-\n"
            "sensor|device_id|i|diagnostic|-|-\n"
            "sensor|device_role|i|diagnostic|enum|-\n"
            "sensor|device_subtype|i|diagnostic|-|-\n"
            "sensor|device_type|i|diagnostic|-|-\n"
            "sensor|dew_point|-|-|temperature|°C\n"
            "sensor|energy_estimate|-|-|energy|kWh\n"
            "sensor|filter_alarm_hours|i|diagnostic|duration|h\n"
            "sensor|filter_alarm_predicted|-|diagnostic|timestamp|-\n"
            "sensor|filter_clean_due|i|diagnostic|timestamp|-\n"
            "sensor|filter_hours|-|diagnostic|duration|h\n"
            "sensor|filter_last_reset|i|diagnostic|timestamp|-\n"
            "sensor|filter_medium_hours|i|diagnostic|duration|h\n"
            "binary_sensor|filter_problem|-|-|problem|-\n"
            "sensor|filter_remaining_hours|-|diagnostic|duration|h\n"
            "sensor|filter_replace_due|i|diagnostic|timestamp|-\n"
            "sensor|filter_status|-|-|enum|-\n"
            "sensor|fresh_air_flow|i|-|volume_flow_rate|m³/h\n"
            "sensor|house|i|diagnostic|-|-\n"
            "sensor|house_id|i|diagnostic|-|-\n"
            "sensor|humidity|-|-|humidity|%\n"
            "binary_sensor|humidity_alarm|-|-|problem|-\n"
            "sensor|humidity_alarm_current|i|diagnostic|duration|min\n"
            "sensor|humidity_alarm_duration|i|diagnostic|duration|h\n"
            "sensor|humidity_alarm_today|i|diagnostic|duration|min\n"
            "binary_sensor|humidity_exhaust_active|-|-|-|-\n"
            "sensor|humidity_setpoint|-|-|humidity|%\n"
            "sensor|humidity_setpoint_distance|-|-|-|%\n"
            "sensor|installation|i|diagnostic|timestamp|-\n"
            "sensor|last_operating_mode|i|diagnostic|enum|-\n"
            "sensor|last_seen|-|diagnostic|timestamp|-\n"
            "sensor|last_seen_cloud|i|diagnostic|timestamp|-\n"
            "sensor|measurement_context|i|diagnostic|enum|-\n"
            "sensor|measurement_last_valid|i|diagnostic|timestamp|-\n"
            "binary_sensor|measurement_valid|-|-|-|-\n"
            "sensor|micro_firmware|i|diagnostic|-|-\n"
            "binary_sensor|night|-|-|-|-\n"
            "sensor|night_alarm_current|i|diagnostic|duration|min\n"
            "sensor|night_alarm_duration|i|diagnostic|duration|h\n"
            "sensor|night_alarm_today|i|diagnostic|duration|min\n"
            "sensor|on_hours|i|diagnostic|duration|h\n"
            "sensor|operating_hours|-|diagnostic|duration|h\n"
            "sensor|operating_hours_today|i|diagnostic|duration|h\n"
            "sensor|packet_type|i|diagnostic|-|-\n"
            "binary_sensor|power|-|-|power|-\n"
            "binary_sensor|power_cloud|i|-|power|-\n"
            "sensor|power_estimate|-|-|power|W\n"
            "sensor|radio_at_firmware|i|diagnostic|-|-\n"
            "sensor|radio_firmware|i|diagnostic|-|-\n"
            "sensor|room|i|diagnostic|-|-\n"
            "sensor|room_humidity|-|-|humidity|%\n"
            "sensor|room_id|i|diagnostic|-|-\n"
            "sensor|room_temperature|-|-|temperature|°C\n"
            "binary_sensor|running|-|-|running|-\n"
            "binary_sensor|running_cloud|i|-|running|-\n"
            "sensor|runtime_mode_auto|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_away|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_extraction|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_heat_recovery|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_intake|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_master_slave_flow|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_night|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_off|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_slave_master_flow|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_smart|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_surveillance|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_timed_extraction|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_turbo|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_high|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_low|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_medium|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_night|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_turbo|i|diagnostic|duration|h\n"
            "binary_sensor|schedule|-|-|-|-\n"
            "sensor|signal_strength|i|diagnostic|-|-\n"
            "sensor|temperature|-|-|temperature|°C\n"
            "binary_sensor|timed_exhaust_active|-|-|-|-\n"
            "sensor|timed_exhaust_ends|i|-|timestamp|-\n"
            "sensor|zone|i|diagnostic|-|-\n"
            "sensor|zone_id|i|diagnostic|-|-\n"
            "sensor|zone_index|i|diagnostic|-|-"
        ),
        "G": (
            "sensor|absolute_humidity|-|-|absolute_humidity|g/m³\n"
            "sensor|air_quality|-|-|enum|-\n"
            "sensor|air_quality_index|-|-|-|-\n"
            "sensor|air_volume|-|-|volume|m³\n"
            "sensor|airflow|-|-|volume_flow_rate|m³/h\n"
            "binary_sensor|cloud_connection|-|diagnostic|connectivity|-\n"
            "sensor|comfort|-|-|enum|-\n"
            "sensor|command_latency|i|diagnostic|duration|s\n"
            "sensor|command_latency_average|i|diagnostic|duration|s\n"
            "sensor|command_latency_cloud|i|diagnostic|duration|s\n"
            "sensor|command_latency_local|i|diagnostic|duration|s\n"
            "sensor|commands_confirmed|i|diagnostic|-|-\n"
            "sensor|commands_rejected|i|diagnostic|-|-\n"
            "sensor|commands_sent|i|diagnostic|-|-\n"
            "sensor|commands_unconfirmed|i|diagnostic|-|-\n"
            "sensor|damper_state|i|diagnostic|enum|-\n"
            "sensor|data_source|-|diagnostic|enum|-\n"
            "sensor|device_id|i|diagnostic|-|-\n"
            "sensor|device_role|i|diagnostic|enum|-\n"
            "sensor|device_type|i|diagnostic|-|-\n"
            "sensor|dew_point|-|-|temperature|°C\n"
            "sensor|energy_estimate|-|-|energy|kWh\n"
            "sensor|filter_alarm_hours|i|diagnostic|duration|h\n"
            "sensor|filter_alarm_predicted|-|diagnostic|timestamp|-\n"
            "sensor|filter_clean_due|i|diagnostic|timestamp|-\n"
            "sensor|filter_hours|-|diagnostic|duration|h\n"
            "sensor|filter_last_reset|i|diagnostic|timestamp|-\n"
            "sensor|filter_medium_hours|i|diagnostic|duration|h\n"
            "binary_sensor|filter_problem|-|-|problem|-\n"
            "sensor|filter_remaining_hours|-|diagnostic|duration|h\n"
            "sensor|filter_replace_due|i|diagnostic|timestamp|-\n"
            "sensor|filter_status|-|-|enum|-\n"
            "sensor|fresh_air_flow|i|-|volume_flow_rate|m³/h\n"
            "sensor|house|i|diagnostic|-|-\n"
            "sensor|house_id|i|diagnostic|-|-\n"
            "sensor|humidity|-|-|humidity|%\n"
            "binary_sensor|humidity_alarm|-|-|problem|-\n"
            "sensor|humidity_alarm_current|i|diagnostic|duration|min\n"
            "sensor|humidity_alarm_duration|i|diagnostic|duration|h\n"
            "sensor|humidity_alarm_today|i|diagnostic|duration|min\n"
            "binary_sensor|humidity_exhaust_active|-|-|-|-\n"
            "select|humidity_level|-|-|-|-\n"
            "sensor|humidity_setpoint|-|-|humidity|%\n"
            "sensor|humidity_setpoint_distance|-|-|-|%\n"
            "sensor|installation|i|diagnostic|timestamp|-\n"
            "sensor|last_operating_mode|i|diagnostic|enum|-\n"
            "sensor|last_seen|-|diagnostic|timestamp|-\n"
            "sensor|last_seen_cloud|i|diagnostic|timestamp|-\n"
            "select|light_sensor_level|-|-|-|-\n"
            "sensor|measurement_context|i|diagnostic|enum|-\n"
            "sensor|measurement_last_valid|i|diagnostic|timestamp|-\n"
            "binary_sensor|measurement_valid|-|-|-|-\n"
            "sensor|micro_firmware|i|diagnostic|-|-\n"
            "binary_sensor|night|-|-|-|-\n"
            "sensor|night_alarm_current|i|diagnostic|duration|min\n"
            "sensor|night_alarm_duration|i|diagnostic|duration|h\n"
            "sensor|night_alarm_today|i|diagnostic|duration|min\n"
            "sensor|on_hours|i|diagnostic|duration|h\n"
            "sensor|operating_hours|-|diagnostic|duration|h\n"
            "sensor|operating_hours_today|i|diagnostic|duration|h\n"
            "select|operating_mode|-|-|-|-\n"
            "sensor|packet_type|i|diagnostic|-|-\n"
            "binary_sensor|power|-|-|power|-\n"
            "binary_sensor|power_cloud|i|-|power|-\n"
            "sensor|power_estimate|-|-|power|W\n"
            "sensor|radio_at_firmware|i|diagnostic|-|-\n"
            "sensor|radio_firmware|i|diagnostic|-|-\n"
            "button|reset_filter|-|-|-|-\n"
            "sensor|room_humidity|-|-|humidity|%\n"
            "sensor|room_temperature|-|-|temperature|°C\n"
            "binary_sensor|running|-|-|running|-\n"
            "binary_sensor|running_cloud|i|-|running|-\n"
            "sensor|runtime_mode_auto|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_away|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_extraction|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_heat_recovery|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_intake|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_master_slave_flow|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_night|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_off|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_slave_master_flow|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_smart|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_surveillance|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_timed_extraction|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_turbo|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_high|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_low|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_medium|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_night|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_turbo|i|diagnostic|duration|h\n"
            "binary_sensor|schedule|-|-|-|-\n"
            "calendar|schedule_calendar|-|-|-|-\n"
            "switch|schedule_control|-|-|-|-\n"
            "sensor|schedule_entries|i|diagnostic|-|-\n"
            "sensor|signal_strength|i|diagnostic|-|-\n"
            "sensor|temperature|-|-|temperature|°C\n"
            "binary_sensor|timed_exhaust_active|-|-|-|-\n"
            "sensor|timed_exhaust_ends|i|-|timestamp|-\n"
            "fan|ventilation|-|-|-|-\n"
            "sensor|zone_index|i|diagnostic|-|-"
        ),
        "C": (
            "sensor|cloud_consecutive_failures|-|diagnostic|-|-\n"
            "sensor|cloud_last_failure_kind|i|diagnostic|-|-\n"
            "sensor|cloud_last_latency|i|diagnostic|duration|s\n"
            "sensor|cloud_last_success|i|diagnostic|timestamp|-\n"
            "binary_sensor|cloud_reachable|-|diagnostic|connectivity|-\n"
            "sensor|cloud_success_rate|i|diagnostic|-|%"
        ),
        "H": (
            "sensor|10_1_zone_air_volume|-|-|volume|m³\n"
            "sensor|10_1_zone_airflow|-|-|volume_flow_rate|m³/h\n"
            "sensor|10_1_zone_energy|-|-|energy|kWh\n"
            "sensor|10_1_zone_power|-|-|power|W\n"
            "sensor|10_1_zone_running_units|-|-|-|-\n"
            "sensor|10_1_zone_units|i|diagnostic|-|-\n"
            "sensor|10_2_zone_air_volume|-|-|volume|m³\n"
            "sensor|10_2_zone_airflow|-|-|volume_flow_rate|m³/h\n"
            "sensor|10_2_zone_energy|-|-|energy|kWh\n"
            "sensor|10_2_zone_power|-|-|power|W\n"
            "sensor|10_2_zone_running_units|-|-|-|-\n"
            "sensor|10_2_zone_units|i|diagnostic|-|-\n"
            "sensor|10_house_air_volume|-|-|volume|m³\n"
            "sensor|10_house_airflow|-|-|volume_flow_rate|m³/h\n"
            "sensor|10_house_energy|-|-|energy|kWh\n"
            "sensor|10_house_power|-|-|power|W\n"
            "sensor|10_house_running_units|-|-|-|-\n"
            "sensor|10_house_units|i|diagnostic|-|-"
        ),
    },
    "1.0.0-beta.2": {
        "M": (
            "sensor|absolute_humidity|-|-|absolute_humidity|g/m³\n"
            "sensor|air_quality|-|-|enum|-\n"
            "sensor|air_quality_index|-|-|-|-\n"
            "sensor|air_volume|-|-|volume|m³\n"
            "sensor|airflow|-|-|volume_flow_rate|m³/h\n"
            "climate|climate|-|-|-|-\n"
            "binary_sensor|cloud_connection|-|diagnostic|connectivity|-\n"
            "sensor|comfort|-|-|enum|-\n"
            "sensor|command_latency|i|diagnostic|duration|s\n"
            "sensor|command_latency_average|i|diagnostic|duration|s\n"
            "sensor|command_latency_cloud|i|diagnostic|duration|s\n"
            "sensor|command_latency_local|i|diagnostic|duration|s\n"
            "sensor|commands_confirmed|i|diagnostic|-|-\n"
            "sensor|commands_rejected|i|diagnostic|-|-\n"
            "sensor|commands_sent|i|diagnostic|-|-\n"
            "sensor|commands_unconfirmed|i|diagnostic|-|-\n"
            "sensor|damper_state|i|diagnostic|enum|-\n"
            "sensor|data_source|-|diagnostic|enum|-\n"
            "sensor|device_id|i|diagnostic|-|-\n"
            "sensor|device_role|i|diagnostic|enum|-\n"
            "sensor|device_subtype|i|diagnostic|-|-\n"
            "sensor|device_type|i|diagnostic|-|-\n"
            "sensor|dew_point|-|-|temperature|°C\n"
            "sensor|energy_estimate|-|-|energy|kWh\n"
            "sensor|failed_readings|i|diagnostic|-|-\n"
            "sensor|fan_speed|-|-|enum|-\n"
            "sensor|fan_speed_num|i|diagnostic|-|-\n"
            "sensor|filter_alarm_hours|i|diagnostic|duration|h\n"
            "sensor|filter_alarm_predicted|-|diagnostic|timestamp|-\n"
            "sensor|filter_clean_due|i|diagnostic|timestamp|-\n"
            "sensor|filter_hours|-|diagnostic|duration|h\n"
            "sensor|filter_last_reset|i|diagnostic|timestamp|-\n"
            "sensor|filter_medium_hours|i|diagnostic|duration|h\n"
            "binary_sensor|filter_problem|-|-|problem|-\n"
            "sensor|filter_remaining_hours|-|diagnostic|duration|h\n"
            "sensor|filter_replace_due|i|diagnostic|timestamp|-\n"
            "sensor|filter_reset_status|i|diagnostic|enum|-\n"
            "sensor|filter_status|-|-|enum|-\n"
            "sensor|filter_status_num|i|diagnostic|-|-\n"
            "sensor|filter_status_raw|i|diagnostic|enum|-\n"
            "sensor|fresh_air_flow|i|-|volume_flow_rate|m³/h\n"
            "sensor|house|i|diagnostic|-|-\n"
            "sensor|house_id|i|diagnostic|-|-\n"
            "sensor|humidity|-|-|humidity|%\n"
            "binary_sensor|humidity_alarm|-|-|problem|-\n"
            "sensor|humidity_alarm_current|i|diagnostic|duration|min\n"
            "sensor|humidity_alarm_duration|i|diagnostic|duration|h\n"
            "sensor|humidity_alarm_today|i|diagnostic|duration|min\n"
            "sensor|humidity_avg|-|-|humidity|%\n"
            "binary_sensor|humidity_exhaust_active|-|-|-|-\n"
            "select|humidity_level|-|-|-|-\n"
            "sensor|humidity_level_num|i|diagnostic|-|-\n"
            "sensor|humidity_level_reported|i|-|enum|-\n"
            "sensor|humidity_raw|i|diagnostic|humidity|%\n"
            "sensor|humidity_setpoint|-|-|humidity|%\n"
            "sensor|humidity_setpoint_distance|-|-|-|%\n"
            "sensor|installation|i|diagnostic|timestamp|-\n"
            "sensor|last_operating_mode|i|diagnostic|enum|-\n"
            "sensor|last_seen|-|diagnostic|timestamp|-\n"
            "sensor|last_seen_cloud|i|diagnostic|timestamp|-\n"
            "select|light_sensor_level|-|-|-|-\n"
            "sensor|light_sensor_level_reported|i|-|enum|-\n"
            "sensor|measurement_context|i|diagnostic|enum|-\n"
            "sensor|measurement_last_valid|i|diagnostic|timestamp|-\n"
            "binary_sensor|measurement_valid|-|-|-|-\n"
            "sensor|micro_firmware|i|diagnostic|-|-\n"
            "binary_sensor|night|-|-|-|-\n"
            "sensor|night_alarm_current|i|diagnostic|duration|min\n"
            "sensor|night_alarm_duration|i|diagnostic|duration|h\n"
            "sensor|night_alarm_today|i|diagnostic|duration|min\n"
            "sensor|on_hours|i|diagnostic|duration|h\n"
            "sensor|operating_hours|-|diagnostic|duration|h\n"
            "sensor|operating_hours_today|i|diagnostic|duration|h\n"
            "select|operating_mode|-|-|-|-\n"
            "sensor|operating_mode_num|i|diagnostic|-|-\n"
            "sensor|operating_mode_reported|i|-|enum|-\n"
            "sensor|packet_type|i|diagnostic|-|-\n"
            "binary_sensor|power|-|-|power|-\n"
            "binary_sensor|power_cloud|i|-|power|-\n"
            "sensor|power_estimate|-|-|power|W\n"
            "sensor|radio_at_firmware|i|diagnostic|-|-\n"
            "sensor|radio_firmware|i|diagnostic|-|-\n"
            "button|reset_filter|-|-|-|-\n"
            "sensor|room|i|diagnostic|-|-\n"
            "sensor|room_humidity|-|-|humidity|%\n"
            "sensor|room_id|i|diagnostic|-|-\n"
            "sensor|room_temperature|-|-|temperature|°C\n"
            "binary_sensor|running|-|-|running|-\n"
            "binary_sensor|running_cloud|i|-|running|-\n"
            "sensor|runtime_mode_auto|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_away|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_extraction|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_heat_recovery|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_intake|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_master_slave_flow|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_night|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_off|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_slave_master_flow|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_smart|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_surveillance|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_timed_extraction|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_turbo|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_high|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_low|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_medium|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_night|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_turbo|i|diagnostic|duration|h\n"
            "binary_sensor|schedule|-|-|-|-\n"
            "calendar|schedule_calendar|-|-|-|-\n"
            "switch|schedule_control|-|-|-|-\n"
            "sensor|schedule_entries|i|diagnostic|-|-\n"
            "sensor|signal_strength|i|diagnostic|-|-\n"
            "sensor|signal_strength_dbm|i|diagnostic|signal_strength|dBm\n"
            "sensor|temperature|-|-|temperature|°C\n"
            "sensor|temperature_avg|-|-|temperature|°C\n"
            "binary_sensor|timed_exhaust_active|-|-|-|-\n"
            "sensor|timed_exhaust_ends|i|-|timestamp|-\n"
            "fan|ventilation|-|-|-|-\n"
            "sensor|zone|i|diagnostic|-|-\n"
            "sensor|zone_id|i|diagnostic|-|-\n"
            "sensor|zone_index|i|diagnostic|-|-"
        ),
        "S": (
            "sensor|absolute_humidity|-|-|absolute_humidity|g/m³\n"
            "sensor|air_quality|-|-|enum|-\n"
            "sensor|air_quality_index|-|-|-|-\n"
            "sensor|air_volume|-|-|volume|m³\n"
            "sensor|airflow|-|-|volume_flow_rate|m³/h\n"
            "binary_sensor|cloud_connection|-|diagnostic|connectivity|-\n"
            "sensor|comfort|-|-|enum|-\n"
            "sensor|command_latency|i|diagnostic|duration|s\n"
            "sensor|command_latency_average|i|diagnostic|duration|s\n"
            "sensor|command_latency_cloud|i|diagnostic|duration|s\n"
            "sensor|command_latency_local|i|diagnostic|duration|s\n"
            "sensor|commands_confirmed|i|diagnostic|-|-\n"
            "sensor|commands_rejected|i|diagnostic|-|-\n"
            "sensor|commands_sent|i|diagnostic|-|-\n"
            "sensor|commands_unconfirmed|i|diagnostic|-|-\n"
            "sensor|damper_state|i|diagnostic|enum|-\n"
            "sensor|data_source|-|diagnostic|enum|-\n"
            "sensor|device_id|i|diagnostic|-|-\n"
            "sensor|device_role|i|diagnostic|enum|-\n"
            "sensor|device_subtype|i|diagnostic|-|-\n"
            "sensor|device_type|i|diagnostic|-|-\n"
            "sensor|dew_point|-|-|temperature|°C\n"
            "sensor|energy_estimate|-|-|energy|kWh\n"
            "sensor|failed_readings|i|diagnostic|-|-\n"
            "sensor|fan_speed|-|-|enum|-\n"
            "sensor|fan_speed_num|i|diagnostic|-|-\n"
            "sensor|filter_alarm_hours|i|diagnostic|duration|h\n"
            "sensor|filter_alarm_predicted|-|diagnostic|timestamp|-\n"
            "sensor|filter_clean_due|i|diagnostic|timestamp|-\n"
            "sensor|filter_hours|-|diagnostic|duration|h\n"
            "sensor|filter_last_reset|i|diagnostic|timestamp|-\n"
            "sensor|filter_medium_hours|i|diagnostic|duration|h\n"
            "binary_sensor|filter_problem|-|-|problem|-\n"
            "sensor|filter_remaining_hours|-|diagnostic|duration|h\n"
            "sensor|filter_replace_due|i|diagnostic|timestamp|-\n"
            "sensor|filter_reset_status|i|diagnostic|enum|-\n"
            "sensor|filter_status|-|-|enum|-\n"
            "sensor|filter_status_num|i|diagnostic|-|-\n"
            "sensor|filter_status_raw|i|diagnostic|enum|-\n"
            "sensor|fresh_air_flow|i|-|volume_flow_rate|m³/h\n"
            "sensor|house|i|diagnostic|-|-\n"
            "sensor|house_id|i|diagnostic|-|-\n"
            "sensor|humidity|-|-|humidity|%\n"
            "binary_sensor|humidity_alarm|-|-|problem|-\n"
            "sensor|humidity_alarm_current|i|diagnostic|duration|min\n"
            "sensor|humidity_alarm_duration|i|diagnostic|duration|h\n"
            "sensor|humidity_alarm_today|i|diagnostic|duration|min\n"
            "sensor|humidity_avg|-|-|humidity|%\n"
            "binary_sensor|humidity_exhaust_active|-|-|-|-\n"
            "sensor|humidity_level_num|i|diagnostic|-|-\n"
            "sensor|humidity_level_reported|i|-|enum|-\n"
            "sensor|humidity_raw|i|diagnostic|humidity|%\n"
            "sensor|humidity_setpoint|-|-|humidity|%\n"
            "sensor|humidity_setpoint_distance|-|-|-|%\n"
            "sensor|installation|i|diagnostic|timestamp|-\n"
            "sensor|last_operating_mode|i|diagnostic|enum|-\n"
            "sensor|last_seen|-|diagnostic|timestamp|-\n"
            "sensor|last_seen_cloud|i|diagnostic|timestamp|-\n"
            "sensor|light_sensor_level_reported|i|-|enum|-\n"
            "sensor|measurement_context|i|diagnostic|enum|-\n"
            "sensor|measurement_last_valid|i|diagnostic|timestamp|-\n"
            "binary_sensor|measurement_valid|-|-|-|-\n"
            "sensor|micro_firmware|i|diagnostic|-|-\n"
            "binary_sensor|night|-|-|-|-\n"
            "sensor|night_alarm_current|i|diagnostic|duration|min\n"
            "sensor|night_alarm_duration|i|diagnostic|duration|h\n"
            "sensor|night_alarm_today|i|diagnostic|duration|min\n"
            "sensor|on_hours|i|diagnostic|duration|h\n"
            "sensor|operating_hours|-|diagnostic|duration|h\n"
            "sensor|operating_hours_today|i|diagnostic|duration|h\n"
            "sensor|operating_mode_num|i|diagnostic|-|-\n"
            "sensor|operating_mode_reported|i|-|enum|-\n"
            "sensor|packet_type|i|diagnostic|-|-\n"
            "binary_sensor|power|-|-|power|-\n"
            "binary_sensor|power_cloud|i|-|power|-\n"
            "sensor|power_estimate|-|-|power|W\n"
            "sensor|radio_at_firmware|i|diagnostic|-|-\n"
            "sensor|radio_firmware|i|diagnostic|-|-\n"
            "sensor|room|i|diagnostic|-|-\n"
            "sensor|room_humidity|-|-|humidity|%\n"
            "sensor|room_id|i|diagnostic|-|-\n"
            "sensor|room_temperature|-|-|temperature|°C\n"
            "binary_sensor|running|-|-|running|-\n"
            "binary_sensor|running_cloud|i|-|running|-\n"
            "sensor|runtime_mode_auto|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_away|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_extraction|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_heat_recovery|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_intake|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_master_slave_flow|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_night|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_off|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_slave_master_flow|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_smart|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_surveillance|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_timed_extraction|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_turbo|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_high|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_low|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_medium|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_night|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_turbo|i|diagnostic|duration|h\n"
            "binary_sensor|schedule|-|-|-|-\n"
            "sensor|signal_strength|i|diagnostic|-|-\n"
            "sensor|signal_strength_dbm|i|diagnostic|signal_strength|dBm\n"
            "sensor|temperature|-|-|temperature|°C\n"
            "sensor|temperature_avg|-|-|temperature|°C\n"
            "binary_sensor|timed_exhaust_active|-|-|-|-\n"
            "sensor|timed_exhaust_ends|i|-|timestamp|-\n"
            "sensor|zone|i|diagnostic|-|-\n"
            "sensor|zone_id|i|diagnostic|-|-\n"
            "sensor|zone_index|i|diagnostic|-|-\n"
            "sensor|zone_operating_mode|-|-|enum|-"
        ),
        "G": (
            "sensor|absolute_humidity|-|-|absolute_humidity|g/m³\n"
            "sensor|air_quality|-|-|enum|-\n"
            "sensor|air_quality_index|-|-|-|-\n"
            "sensor|air_volume|-|-|volume|m³\n"
            "sensor|airflow|-|-|volume_flow_rate|m³/h\n"
            "climate|climate|-|-|-|-\n"
            "binary_sensor|cloud_connection|-|diagnostic|connectivity|-\n"
            "sensor|comfort|-|-|enum|-\n"
            "sensor|command_latency|i|diagnostic|duration|s\n"
            "sensor|command_latency_average|i|diagnostic|duration|s\n"
            "sensor|command_latency_cloud|i|diagnostic|duration|s\n"
            "sensor|command_latency_local|i|diagnostic|duration|s\n"
            "sensor|commands_confirmed|i|diagnostic|-|-\n"
            "sensor|commands_rejected|i|diagnostic|-|-\n"
            "sensor|commands_sent|i|diagnostic|-|-\n"
            "sensor|commands_unconfirmed|i|diagnostic|-|-\n"
            "sensor|damper_state|i|diagnostic|enum|-\n"
            "sensor|data_source|-|diagnostic|enum|-\n"
            "sensor|device_id|i|diagnostic|-|-\n"
            "sensor|device_role|i|diagnostic|enum|-\n"
            "sensor|device_type|i|diagnostic|-|-\n"
            "sensor|dew_point|-|-|temperature|°C\n"
            "sensor|energy_estimate|-|-|energy|kWh\n"
            "sensor|failed_readings|i|diagnostic|-|-\n"
            "sensor|fan_speed|-|-|enum|-\n"
            "sensor|fan_speed_num|i|diagnostic|-|-\n"
            "sensor|filter_alarm_hours|i|diagnostic|duration|h\n"
            "sensor|filter_alarm_predicted|-|diagnostic|timestamp|-\n"
            "sensor|filter_clean_due|i|diagnostic|timestamp|-\n"
            "sensor|filter_hours|-|diagnostic|duration|h\n"
            "sensor|filter_last_reset|i|diagnostic|timestamp|-\n"
            "sensor|filter_medium_hours|i|diagnostic|duration|h\n"
            "binary_sensor|filter_problem|-|-|problem|-\n"
            "sensor|filter_remaining_hours|-|diagnostic|duration|h\n"
            "sensor|filter_replace_due|i|diagnostic|timestamp|-\n"
            "sensor|filter_reset_status|i|diagnostic|enum|-\n"
            "sensor|filter_status|-|-|enum|-\n"
            "sensor|filter_status_num|i|diagnostic|-|-\n"
            "sensor|filter_status_raw|i|diagnostic|enum|-\n"
            "sensor|fresh_air_flow|i|-|volume_flow_rate|m³/h\n"
            "sensor|house|i|diagnostic|-|-\n"
            "sensor|house_id|i|diagnostic|-|-\n"
            "sensor|humidity|-|-|humidity|%\n"
            "binary_sensor|humidity_alarm|-|-|problem|-\n"
            "sensor|humidity_alarm_current|i|diagnostic|duration|min\n"
            "sensor|humidity_alarm_duration|i|diagnostic|duration|h\n"
            "sensor|humidity_alarm_today|i|diagnostic|duration|min\n"
            "sensor|humidity_avg|-|-|humidity|%\n"
            "binary_sensor|humidity_exhaust_active|-|-|-|-\n"
            "select|humidity_level|-|-|-|-\n"
            "sensor|humidity_level_num|i|diagnostic|-|-\n"
            "sensor|humidity_level_reported|i|-|enum|-\n"
            "sensor|humidity_raw|i|diagnostic|humidity|%\n"
            "sensor|humidity_setpoint|-|-|humidity|%\n"
            "sensor|humidity_setpoint_distance|-|-|-|%\n"
            "sensor|installation|i|diagnostic|timestamp|-\n"
            "sensor|last_operating_mode|i|diagnostic|enum|-\n"
            "sensor|last_seen|-|diagnostic|timestamp|-\n"
            "sensor|last_seen_cloud|i|diagnostic|timestamp|-\n"
            "select|light_sensor_level|-|-|-|-\n"
            "sensor|light_sensor_level_reported|i|-|enum|-\n"
            "sensor|measurement_context|i|diagnostic|enum|-\n"
            "sensor|measurement_last_valid|i|diagnostic|timestamp|-\n"
            "binary_sensor|measurement_valid|-|-|-|-\n"
            "sensor|micro_firmware|i|diagnostic|-|-\n"
            "binary_sensor|night|-|-|-|-\n"
            "sensor|night_alarm_current|i|diagnostic|duration|min\n"
            "sensor|night_alarm_duration|i|diagnostic|duration|h\n"
            "sensor|night_alarm_today|i|diagnostic|duration|min\n"
            "sensor|on_hours|i|diagnostic|duration|h\n"
            "sensor|operating_hours|-|diagnostic|duration|h\n"
            "sensor|operating_hours_today|i|diagnostic|duration|h\n"
            "select|operating_mode|-|-|-|-\n"
            "sensor|operating_mode_num|i|diagnostic|-|-\n"
            "sensor|operating_mode_reported|i|-|enum|-\n"
            "sensor|packet_type|i|diagnostic|-|-\n"
            "binary_sensor|power|-|-|power|-\n"
            "binary_sensor|power_cloud|i|-|power|-\n"
            "sensor|power_estimate|-|-|power|W\n"
            "sensor|radio_at_firmware|i|diagnostic|-|-\n"
            "sensor|radio_firmware|i|diagnostic|-|-\n"
            "button|reset_filter|-|-|-|-\n"
            "sensor|room_humidity|-|-|humidity|%\n"
            "sensor|room_temperature|-|-|temperature|°C\n"
            "binary_sensor|running|-|-|running|-\n"
            "binary_sensor|running_cloud|i|-|running|-\n"
            "sensor|runtime_mode_auto|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_away|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_extraction|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_heat_recovery|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_intake|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_master_slave_flow|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_night|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_off|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_slave_master_flow|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_smart|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_surveillance|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_timed_extraction|i|diagnostic|duration|h\n"
            "sensor|runtime_mode_turbo|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_high|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_low|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_medium|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_night|i|diagnostic|duration|h\n"
            "sensor|runtime_stage_turbo|i|diagnostic|duration|h\n"
            "binary_sensor|schedule|-|-|-|-\n"
            "calendar|schedule_calendar|-|-|-|-\n"
            "switch|schedule_control|-|-|-|-\n"
            "sensor|schedule_entries|i|diagnostic|-|-\n"
            "sensor|signal_strength|i|diagnostic|-|-\n"
            "sensor|signal_strength_dbm|i|diagnostic|signal_strength|dBm\n"
            "sensor|temperature|-|-|temperature|°C\n"
            "sensor|temperature_avg|-|-|temperature|°C\n"
            "binary_sensor|timed_exhaust_active|-|-|-|-\n"
            "sensor|timed_exhaust_ends|i|-|timestamp|-\n"
            "fan|ventilation|-|-|-|-\n"
            "sensor|zone_index|i|diagnostic|-|-"
        ),
        "C": (
            "sensor|cloud_consecutive_failures|-|diagnostic|-|-\n"
            "sensor|cloud_last_failure_kind|i|diagnostic|-|-\n"
            "sensor|cloud_last_latency|i|diagnostic|duration|s\n"
            "sensor|cloud_last_success|i|diagnostic|timestamp|-\n"
            "binary_sensor|cloud_reachable|-|diagnostic|connectivity|-\n"
            "sensor|cloud_success_rate|i|diagnostic|-|%"
        ),
        "H": (
            "sensor|10_1_zone_air_volume|-|-|volume|m³\n"
            "sensor|10_1_zone_airflow|-|-|volume_flow_rate|m³/h\n"
            "sensor|10_1_zone_energy|-|-|energy|kWh\n"
            "sensor|10_1_zone_power|-|-|power|W\n"
            "sensor|10_1_zone_running_units|-|-|-|-\n"
            "sensor|10_1_zone_units|i|diagnostic|-|-\n"
            "sensor|10_2_zone_air_volume|-|-|volume|m³\n"
            "sensor|10_2_zone_airflow|-|-|volume_flow_rate|m³/h\n"
            "sensor|10_2_zone_energy|-|-|energy|kWh\n"
            "sensor|10_2_zone_power|-|-|power|W\n"
            "sensor|10_2_zone_running_units|-|-|-|-\n"
            "sensor|10_2_zone_units|i|diagnostic|-|-\n"
            "sensor|10_house_air_volume|-|-|volume|m³\n"
            "sensor|10_house_airflow|-|-|volume_flow_rate|m³/h\n"
            "sensor|10_house_energy|-|-|energy|kWh\n"
            "sensor|10_house_power|-|-|power|W\n"
            "sensor|10_house_running_units|-|-|-|-\n"
            "sensor|10_house_units|i|diagnostic|-|-"
        ),
    },
}
