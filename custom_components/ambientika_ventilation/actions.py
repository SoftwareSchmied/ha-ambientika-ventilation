"""Integration actions: rename the device, zone or house in the Ambientika cloud.

These come from the official app (``/house/rename-*``); validate them on your
installation. The target is any entity, device or area of a unit; the zone and
house are the ones that unit belongs to. An area, floor or label counts for the
units in it and must lead to exactly one device, zone or house.
"""

from __future__ import annotations

from typing import Final

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.target import (
    TargetSelection,
    async_extract_referenced_entity_ids,
)

from .const import DOMAIN
from .coordinator import AmbientikaCoordinator
from .errors import validation_error
from .stale import device_serials

RENAME_ACTIONS: Final = {
    "rename_device": "device",
    "rename_zone": "zone",
    "rename_house": "house",
}
RENAME_SCHEMA: Final = vol.Schema(
    {
        **cv.TARGET_SERVICE_FIELDS,
        vol.Required("name"): cv.string,
    }
)


def _targets(
    hass: HomeAssistant, call: ServiceCall
) -> dict[tuple[str, int], tuple[AmbientikaCoordinator, str]]:
    """Return the distinct renamed objects of a call, each with one unit serial."""
    entities = er.async_get(hass)
    devices = dr.async_get(hass)
    selected = async_extract_referenced_entity_ids(
        hass, TargetSelection(call.data), primary_entities_only=False
    )
    device_ids = set(selected.referenced_devices)
    for entity_id in selected.referenced | selected.indirectly_referenced:
        item = entities.async_get(entity_id)
        if item is not None and item.device_id is not None:
            device_ids.add(item.device_id)
    kind = RENAME_ACTIONS[call.service]
    found: dict[tuple[str, int], tuple[AmbientikaCoordinator, str]] = {}
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    for device_id in sorted(device_ids):
        device_entry = devices.async_get(device_id)
        if device_entry is None:
            continue
        for serial in sorted(device_serials(device_entry)):
            for entry in entries:
                coordinator = entry.runtime_data.coordinator
                unit = (
                    coordinator.data.devices.get(serial) if coordinator.data else None
                )
                if unit is None:
                    continue
                cloud_id = {
                    "device": unit.device.device_id,
                    "zone": unit.device.zone_id,
                    "house": unit.device.house_id,
                }[kind]
                key = (entry.entry_id, cloud_id if cloud_id is not None else -1)
                found.setdefault(key, (coordinator, serial))
    return found


async def _async_rename(hass: HomeAssistant, call: ServiceCall) -> None:
    """Handle ``rename_device``, ``rename_zone`` and ``rename_house``."""
    targets = _targets(hass, call)
    if not targets:
        raise validation_error("rename_no_target")
    if len(targets) > 1:
        raise validation_error("rename_one_target")
    coordinator, serial = next(iter(targets.values()))
    await coordinator.async_rename(
        serial, RENAME_ACTIONS[call.service], call.data["name"]
    )


@callback
def async_register_actions(hass: HomeAssistant) -> None:
    """Register the integration-level actions."""

    async def handler(call: ServiceCall) -> None:
        await _async_rename(hass, call)

    for name in RENAME_ACTIONS:
        hass.services.async_register(DOMAIN, name, handler, schema=RENAME_SCHEMA)
