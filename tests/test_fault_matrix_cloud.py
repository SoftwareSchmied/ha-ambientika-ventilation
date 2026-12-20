"""Fault matrix for the polling cycle: every endpoint against every fault.

Each case checks the three properties of the plan: nothing escapes the update,
the availability follows the fault, the log stays bounded, and the system
recovers fully when the fault ends.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from custom_components.ambientika_ventilation.api import (
    AmbientikaAuthError,
    AmbientikaConnectionError,
    AmbientikaForbiddenError,
    AmbientikaNotFoundError,
    AmbientikaRateLimitError,
    AmbientikaResponseError,
    AmbientikaServerError,
)
from custom_components.ambientika_ventilation.const import DISCOVERY_INTERVAL
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant

from .test_local_wiring import MASTER, entity_id, setup_entry
from .wiring_helpers import fake_listeners, mock_api, patch_session

FAULTS: dict[str, Exception] = {
    "timeout": AmbientikaConnectionError(kind="timeout"),
    "connection": AmbientikaConnectionError(kind="connection"),
    "http_401": AmbientikaAuthError(status=401),
    "http_403": AmbientikaForbiddenError(status=403),
    "http_404": AmbientikaNotFoundError(status=404),
    "http_406": AmbientikaResponseError(kind="http_4xx", status=406),
    "http_429": AmbientikaRateLimitError(status=429),
    "http_500": AmbientikaServerError(status=500),
    "http_503": AmbientikaServerError(status=503),
    "bad_payload": AmbientikaResponseError("not a list"),
}
ENDPOINTS = (
    "async_houses_info",
    "async_houses",
    "async_house_devices_status",
    "async_device_status",
    "async_schedule",
    "async_feature_flags",
)
ROUNDS = 6


@pytest.fixture
def cloud(houses_payload, status_payload):
    """Patch the cloud client; units report a schedule so it is requested."""
    status_payload["isScheduled"] = "Off"
    api = mock_api(houses_payload, status_payload)
    api.async_houses.return_value = []
    api.async_schedule.return_value = {"id": 1, "timeSlots": []}
    with patch_session(api), fake_listeners():
        yield api


def noisy(caplog) -> list[logging.LogRecord]:
    """Return the log records that a user would see (warning and above)."""
    return [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING and r.name.startswith("custom_components")
    ]


async def poll(hass: HomeAssistant, coordinator, rounds: int = 1) -> None:
    """Run polling cycles, each with discovery and schedules due."""
    for _ in range(rounds):
        coordinator._last_discovery -= DISCOVERY_INTERVAL
        coordinator.next_discovery_attempt = None
        coordinator._schedule_due.update(coordinator._known_devices)
        await coordinator.async_refresh()
        await hass.async_block_till_done()


def fan_state(hass: HomeAssistant) -> str:
    return hass.states.get(entity_id(hass, "fan", f"{MASTER}_ventilation")).state


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("fault", FAULTS)
async def test_every_endpoint_against_every_fault(
    hass, cloud, endpoint, fault, caplog
) -> None:
    """A fault never crashes the cycle, is logged boundedly and ends cleanly."""
    entry = await setup_entry(hass, {"local_udp": "off"})
    coordinator = entry.runtime_data.coordinator
    assert fan_state(hass) != STATE_UNAVAILABLE
    caplog.clear()
    caplog.set_level(logging.DEBUG)

    getattr(cloud, endpoint).side_effect = FAULTS[fault]
    await poll(hass, coordinator, ROUNDS)

    # Logs stay bounded: a persistent fault is not repeated every cycle.
    assert len(noisy(caplog)) <= 3, [r.getMessage() for r in noisy(caplog)]
    assert not [r for r in caplog.records if r.exc_info and r.levelno >= logging.ERROR]
    if fault == "http_401":
        # One reauthentication flow and one log line, however often it polls.
        flows = hass.config_entries.flow.async_progress_by_handler(
            "ambientika_ventilation"
        )
        assert len(flows) == 1
        assert len(noisy(caplog)) <= 1

    # The fault ends: the system recovers by itself.
    getattr(cloud, endpoint).side_effect = None
    if endpoint == "async_device_status":
        cloud.async_device_status.side_effect = lambda serial: {
            **cloud.async_house_devices_status.return_value["zoneDevicesInfo"][0][
                "statusPacket"
            ],
            "deviceSerialNumber": serial,
        }
    caplog.clear()
    await poll(hass, coordinator, 2)
    assert coordinator.last_update_success
    assert coordinator.consecutive_failures == 0
    assert fan_state(hass) != STATE_UNAVAILABLE
    assert not [r for r in noisy(caplog) if r.levelno >= logging.ERROR]
    assert coordinator.discovery_failures == 0


@pytest.mark.parametrize("fault", FAULTS)
async def test_batch_and_fallback_down_together(hass, cloud, fault, caplog) -> None:
    """With no status source at all the units go unavailable, once, then recover."""
    entry = await setup_entry(hass, {"local_udp": "off"})
    coordinator = entry.runtime_data.coordinator
    caplog.clear()
    cloud.async_house_devices_status.side_effect = FAULTS[fault]
    cloud.async_device_status.side_effect = FAULTS[fault]

    await poll(hass, coordinator, ROUNDS)

    if fault in ("http_401",):
        assert hass.config_entries.flow.async_progress_by_handler(
            "ambientika_ventilation"
        )
    elif fault not in ("http_404", "http_403"):
        assert fan_state(hass) == STATE_UNAVAILABLE
    assert len(noisy(caplog)) <= 3, [r.getMessage() for r in noisy(caplog)]

    cloud.async_house_devices_status.side_effect = None
    cloud.async_device_status.side_effect = None
    await poll(hass, coordinator, 2)
    assert coordinator.last_update_success
    assert fan_state(hass) != STATE_UNAVAILABLE


# --- malformed payloads -------------------------------------------------------

JUNK = [
    None,
    0,
    -1,
    1.5,
    float("nan"),
    float("inf"),
    True,
    "",
    "x" * 10000,
    "NaN",
    [],
    {},
    [None],
    {"a": [1, {"b": None}]},
]
STATUS_FIELDS = (
    "operatingMode",
    "fanSpeed",
    "humidityLevel",
    "lightSensorLevel",
    "temperature",
    "humidity",
    "airQuality",
    "humidityAlarm",
    "filtersStatus",
    "nightAlarm",
    "deviceRole",
    "lastOperatingMode",
    "signalStrenght",
    "isScheduled",
    "isTurboAvailable",
    "deviceSerialNumber",
)


@pytest.mark.parametrize("field", STATUS_FIELDS)
async def test_wrong_typed_status_fields_keep_the_system_running(
    hass, cloud, status_payload, field, caplog
) -> None:
    """One bad field in a status packet never breaks the poll or the entities."""
    entry = await setup_entry(hass, {"local_udp": "off"})
    coordinator = entry.runtime_data.coordinator
    caplog.clear()
    for junk in JUNK:
        packet = {**status_payload, field: junk}
        cloud.async_house_devices_status.return_value = {
            "zoneDevicesInfo": [{"statusPacket": packet}],
            "geminiDevicesInfo": [],
        }
        await poll(hass, coordinator, 2)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(noisy(caplog)) <= 3, [r.getMessage() for r in noisy(caplog)]
    cloud.async_house_devices_status.return_value = {
        "zoneDevicesInfo": [{"statusPacket": status_payload}],
        "geminiDevicesInfo": [],
    }
    await poll(hass, coordinator, 2)
    assert coordinator.last_update_success
    assert fan_state(hass) != STATE_UNAVAILABLE


def _house(houses_payload: list[dict[str, Any]]) -> dict[str, Any]:
    return houses_payload[0]


@pytest.mark.parametrize(
    "mutate",
    [
        "no_devices",
        "no_master",
        "duplicate_serial_in_two_houses",
        "device_moves_house",
        "role_master_to_slave",
        "role_unknown_string",
        "role_numeric",
        "serial_number_numeric",
        "devices_not_list",
        "huge_list",
        "house_not_object",
    ],
)
async def test_odd_discovery_payloads_keep_the_system_running(
    hass, cloud, houses_payload, mutate, caplog
) -> None:
    """Strange account shapes never crash discovery or the entities."""
    import copy

    entry = await setup_entry(hass, {"local_udp": "off"})
    coordinator = entry.runtime_data.coordinator
    caplog.clear()
    odd = copy.deepcopy(houses_payload)
    house = odd[0]
    zone_device = house["nonGeminiZones"][0]["rooms"][0]["devices"][0]
    if mutate == "no_devices":
        odd = []
    elif mutate == "no_master":
        zone_device["role"] = "SlaveEqualMaster"
        house["geminiDevices"][0]["role"] = "SlaveOppositeMaster"
    elif mutate == "duplicate_serial_in_two_houses":
        second = copy.deepcopy(house)
        second["houseId"] = 11
        odd.append(second)
    elif mutate == "device_moves_house":
        house["houseId"] = 99
    elif mutate == "role_master_to_slave":
        zone_device["role"] = "SlaveEqualMaster"
    elif mutate == "role_unknown_string":
        zone_device["role"] = "Overlord"
    elif mutate == "role_numeric":
        zone_device["role"] = 7
    elif mutate == "serial_number_numeric":
        zone_device["serialNumber"] = 12345
    elif mutate == "devices_not_list":
        house["geminiDevices"] = {"a": 1}
        house["nonGeminiZones"] = "zones"
    elif mutate == "huge_list":
        extra = [
            {**zone_device, "serialNumber": f"{n:012X}", "id": 1000 + n}
            for n in range(100)
        ]
        house["geminiDevices"] = extra
    elif mutate == "house_not_object":
        odd = [1, "x", None, odd[0]]
    cloud.async_houses_info.return_value = odd

    await poll(hass, coordinator, 3)

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(noisy(caplog)) <= 3, [r.getMessage() for r in noisy(caplog)]
    if mutate == "no_devices":
        # An empty answer for a known account is treated as a cloud fault.
        assert coordinator.discovery_failures >= 1
        assert fan_state(hass) != STATE_UNAVAILABLE

    cloud.async_houses_info.return_value = houses_payload
    await poll(hass, coordinator, 2)
    assert coordinator.last_update_success
    assert coordinator.discovery_failures == 0
    assert fan_state(hass) != STATE_UNAVAILABLE


async def test_account_without_devices_sets_up_and_later_gains_devices(
    hass, cloud, houses_payload
) -> None:
    """A new account with no devices loads cleanly and picks devices up later."""
    cloud.async_houses_info.return_value = []
    entry = await setup_entry(hass, {"local_udp": "off"})
    coordinator = entry.runtime_data.coordinator
    assert entry.state is ConfigEntryState.LOADED
    assert coordinator.data.devices == {}
    await poll(hass, coordinator, 3)
    assert coordinator.last_update_success

    cloud.async_houses_info.return_value = houses_payload
    await poll(hass, coordinator, 1)
    assert set(coordinator.data.devices) == {MASTER, "112233445566"}


async def test_schedule_with_junk_slots_does_not_break_the_poll(
    hass, cloud, caplog
) -> None:
    """Slots with wrong types are parsed into placeholders, not exceptions."""
    entry = await setup_entry(hass, {"local_udp": "off"})
    coordinator = entry.runtime_data.coordinator
    cloud.async_schedule.return_value = {
        "id": "x",
        "timeSlots": [None, 5, {"dayOfWeek": 99, "startTime": 4}, {"id": True}],
    }
    await poll(hass, coordinator, 2)
    assert coordinator.last_update_success
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
