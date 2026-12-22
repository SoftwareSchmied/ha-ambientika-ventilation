"""Diagnostics of a running entry never reveal secrets or identifying data.

The fake account below carries recognisable canary strings in every place that
could leak: names, address, coordinates, house id, serial numbers, e-mail,
password and token. Diagnostics are collected in healthy and in broken states
(cloud down, token rejected, garbage status, units offline, local reception,
protection active) and searched for every canary.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
from custom_components.ambientika_ventilation.api import (
    AmbientikaAuthError,
    AmbientikaConnectionError,
    AmbientikaResponseError,
)
from custom_components.ambientika_ventilation.const import (
    CLOUD_DEVICE_PREFIX,
    DOMAIN,
    HOUSE_DEVICE_PREFIX,
)
from custom_components.ambientika_ventilation.diagnostics import (
    async_get_config_entry_diagnostics,
    async_get_device_diagnostics,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .battery_lifecycle_helpers import (
    DATA,
    GEMINI,
    MASTER,
    SLAVE,
    cloud_fixture,  # noqa: F401
    make_entry,
    start,
)

HOUSE_ID = 471142
CANARIES = {
    "password": "pw-Canary-93!",
    "token": "jwt-Canary.abc.def",
    "email": "canary.person@example.org",
    "house name": "Canary Villa",
    "room name": "Canary Room",
    "zone name": "Canary Zone",
    "unit name": "Canary Unit",
    "address": "7 Canary Lane",
    "latitude": "48.13717",
    "longitude": "11.57603",
    "house id": str(HOUSE_ID),
    "radon entity": "sensor.canary_radon_meter",
    "outdoor entity": "sensor.canary_outdoor_t",
    "controller entity": "switch.canary_dew_block",
}
SECRET_DATA = {
    **DATA,
    "username": CANARIES["email"],
    "password": CANARIES["password"],
    "token": CANARIES["token"],
}


def canary_payloads(cloud) -> None:
    """Fill the cloud double with the canary account."""
    houses = cloud.async_houses_info.return_value
    houses[0]["houseId"] = HOUSE_ID
    houses[0]["houseName"] = CANARIES["house name"]
    zone = houses[0]["nonGeminiZones"][0]
    zone["name"] = CANARIES["zone name"]
    room = zone["rooms"][0]
    room["name"] = CANARIES["room name"]
    for device in room["devices"] + houses[0]["geminiDevices"]:
        device["name"] = CANARIES["unit name"]
    cloud.async_houses.return_value = [
        {
            "id": HOUSE_ID,
            "address": CANARIES["address"],
            "latitude": float(CANARIES["latitude"]),
            "longitude": float(CANARIES["longitude"]),
            "timezone": 1,
            "ianaTimezone": "Europe/Berlin",
            "currentHouseTime": "2026-12-21T10:00:00",
        }
    ]


def forbidden(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return every string that must not appear, with a label."""
    bad = {**CANARIES, **(extra or {})}
    for serial in (MASTER, SLAVE, GEMINI):
        bad[f"serial {serial}"] = serial
        bad[f"serial {serial} (lower)"] = serial.lower()
        # Even a long part of a serial identifies the unit.
        bad[f"serial {serial} (8)"] = serial[:8]
    return bad


def assert_no_leak(value: Any, extra: dict[str, str] | None = None) -> str:
    """Serialise ``value`` like Home Assistant does and look for every canary."""
    text = json.dumps(value, default=str, ensure_ascii=False)
    for label, needle in forbidden(extra).items():
        assert needle.casefold() not in text.casefold(), f"leak: {label}"
    assert "AmbientikaDevice(" not in text and "AmbientikaStatus(" not in text
    return text


async def all_diagnostics(hass: HomeAssistant, entry) -> dict[str, Any]:
    """Collect the entry diagnostics and those of every device of the entry."""
    out = {"entry": await async_get_config_entry_diagnostics(hass, entry)}
    registry = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(registry, entry.entry_id)
    assert len(devices) >= 5
    for index, device in enumerate(devices):
        out[f"device_{index}"] = await async_get_device_diagnostics(hass, entry, device)
    return out


OPTIONS = {
    "local_udp": "on",
    "raw_variants": True,
    "outdoor_temperature": CANARIES["outdoor entity"],
    "room_volumes": {MASTER: 41.5},
    "averaging_overrides": {MASTER: {"window_min": 20.0}},
    "radon_entities": [CANARIES["radon entity"]],
    "dewpoint_block_devices": [MASTER, GEMINI],
}


async def canary_entry(hass: HomeAssistant, cloud, **options: Any):
    canary_payloads(cloud)
    hass.states.async_set(CANARIES["radon entity"], "20")
    hass.states.async_set(CANARIES["outdoor entity"], "5")
    entry = make_entry(
        hass, data=copy.deepcopy(SECRET_DATA), options={**OPTIONS, **options}
    )
    assert await start(hass, entry)
    return entry


async def test_healthy_entry_reveals_nothing(hass: HomeAssistant, cloud) -> None:
    """The normal state: counts and masked serials only."""
    entry = await canary_entry(hass, cloud)
    diagnostics = await all_diagnostics(hass, entry)
    text = assert_no_leak(diagnostics)
    top = diagnostics["entry"]
    assert top["options"]["room_volumes"] == {"configured_items": 1}
    assert top["options"]["radon_entities"] == {"configured_items": 1}
    assert top["options"]["outdoor_temperature"] == {"configured": True}
    assert top["entry"]["device_count"] == 3
    assert {d["redacted_id"] for d in top["devices"]} == {
        "***EEFF",
        "***EE02",
        "***5566",
    }
    assert "***" in text


async def test_service_devices_report_unknown_without_details(
    hass: HomeAssistant, cloud
) -> None:
    """House and cloud devices are not units: their diagnostics are just 'unknown'."""
    entry = await canary_entry(hass, cloud)
    registry = dr.async_get(hass)
    for identifier in (
        f"{HOUSE_DEVICE_PREFIX}{HOUSE_ID}",
        f"{CLOUD_DEVICE_PREFIX}{entry.entry_id}",
    ):
        device = registry.async_get_device_by_identifier(
            (DOMAIN, identifier), entry.entry_id
        )
        assert device is not None
        assert await async_get_device_diagnostics(hass, entry, device) == {
            "known": False
        }


@pytest.mark.parametrize(
    "failure",
    [
        AmbientikaConnectionError(kind="timeout"),
        AmbientikaConnectionError(kind="connection"),
        AmbientikaAuthError("Bearer jwt-Canary.abc.def rejected", status=401),
        AmbientikaResponseError("bad payload for canary.person@example.org"),
        RuntimeError(f"unit {MASTER} house {HOUSE_ID} {CANARIES['password']}"),
    ],
    ids=["timeout", "connection", "auth", "response", "unexpected"],
)
async def test_diagnostics_after_a_failed_poll_reveal_nothing(
    hass: HomeAssistant, cloud, failure: Exception
) -> None:
    """The failure causes are kinds and codes; the error text never gets in."""
    entry = await canary_entry(hass, cloud)
    cloud.async_house_devices_status.side_effect = failure
    cloud.async_device_status.side_effect = failure
    coordinator = entry.runtime_data.coordinator
    for _ in range(4):
        await coordinator.async_refresh()
    await hass.async_block_till_done()
    diagnostics = await all_diagnostics(hass, entry)
    assert_no_leak(diagnostics)


async def test_diagnostics_with_garbage_status_reveal_nothing(
    hass: HomeAssistant, cloud, status_payload
) -> None:
    """Null, wrong types and strange values in the status leave no trace.

    Unknown *strings* in enum fields are passed through on purpose (new device
    states must not be rejected); they are vendor vocabulary, not personal data.
    """
    entry = await canary_entry(hass, cloud)
    garbage = {
        "deviceSerialNumber": MASTER,
        "operatingMode": {"nested": CANARIES["email"]},
        "fanSpeed": {"nested": CANARIES["token"]},
        "humidityLevel": None,
        "lightSensorLevel": [CANARIES["address"]],
        "temperature": CANARIES["latitude"],
        "humidity": float("inf"),
        "airQuality": 5,
        "filtersStatus": [CANARIES["house name"]],
        "deviceRole": {"r": CANARIES["room name"]},
        "signalStrenght": "x",
        "isScheduled": [CANARIES["zone name"]],
    }
    cloud.async_house_devices_status.return_value = {
        "zoneDevicesInfo": [{"statusPacket": garbage}],
        "geminiDevicesInfo": [],
        "uniqueZoneStatusPacket": {"deviceSerialNumber": GEMINI, **garbage},
    }
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert_no_leak(await all_diagnostics(hass, entry))


async def test_diagnostics_with_offline_units_and_active_protection(
    hass: HomeAssistant, cloud
) -> None:
    """Offline marks, the NeuraCell-X device and local reception add no identifiers."""
    entry = await canary_entry(
        hass, cloud, dewpoint_block_entity=CANARIES["controller entity"]
    )
    hass.states.async_set(CANARIES["controller entity"], "on")
    coordinator = entry.runtime_data.coordinator
    coordinator.offline_devices = {MASTER, SLAVE}
    coordinator.offline_transitions = 3
    coordinator.last_failure_causes = ("timeout", "HTTP 503, traceId abc")
    await hass.async_block_till_done()
    diagnostics = await all_diagnostics(hass, entry)
    text = assert_no_leak(diagnostics, {"controller": CANARIES["controller entity"]})
    assert "***EEFF" in text and "***EE02" in text
    assert entry.runtime_data.neuracell is not None


async def test_diagnostics_are_the_same_shape_and_json_safe_in_every_state(
    hass: HomeAssistant, cloud
) -> None:
    """Whatever the state, the result survives JSON serialisation without defaults."""
    entry = await canary_entry(hass, cloud)
    diagnostics = await all_diagnostics(hass, entry)
    text = json.dumps(diagnostics, allow_nan=False)
    assert "NaN" not in text and "Infinity" not in text
    cloud.async_house_devices_status.side_effect = AmbientikaConnectionError(
        kind="timeout"
    )
    await entry.runtime_data.coordinator.async_refresh()
    again = await all_diagnostics(hass, entry)
    json.dumps(again, allow_nan=False)
    assert set(again) == set(diagnostics)
    assert set(again["entry"]) == set(diagnostics["entry"])


async def test_unknown_options_and_values_are_summarised_not_copied(
    hass: HomeAssistant, cloud
) -> None:
    """Options added by a later version or by hand are reported without values."""
    entry = await canary_entry(
        hass,
        cloud,
        future_text=CANARIES["house name"],
        future_list=[CANARIES["email"], CANARIES["token"]],
        future_map={"k": CANARIES["address"]},
        future_none=None,
        future_blob=b"secret-bytes".decode(),
    )
    top = await async_get_config_entry_diagnostics(hass, entry)
    assert_no_leak(top, {"bytes": "secret-bytes"})
    assert top["options"]["future_text"] == {"configured": True}
    assert top["options"]["future_list"] == {"configured_items": 2}
    assert top["options"]["future_map"] == {"configured_items": 1}
    assert top["options"]["future_none"] == {"configured": False}


async def test_diagnostics_of_a_device_that_left_the_account(
    hass: HomeAssistant, cloud
) -> None:
    """The device page of a vanished unit answers 'unknown' instead of failing."""
    entry = await canary_entry(hass, cloud)
    registry = dr.async_get(hass)
    ghost = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "ABCDEF123456")},
        name=CANARIES["unit name"],
    )
    assert await async_get_device_diagnostics(hass, entry, ghost) == {"known": False}
    other = registry.async_get_or_create(
        config_entry_id=entry.entry_id, connections={("mac", "00:11:22:33:44:55")}
    )
    assert await async_get_device_diagnostics(hass, entry, other) == {"known": False}
