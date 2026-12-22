"""Upgrade, downgrade and coexistence of existing installations.

The registry fixtures below reproduce what 0.9.3 left behind: the unique ids,
entity ids and disabled states it created for one master unit.
"""

from __future__ import annotations

from typing import Any

import pytest
from custom_components.ambientika_ventilation import async_remove_entry
from custom_components.ambientika_ventilation.const import (
    CLOUD_DEVICE_PREFIX,
    DOMAIN,
    HOUSE_DEVICE_PREFIX,
    INTEGRATION_TITLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .ha_testing import MockConfigEntry
from .options_helpers import open_general, open_page
from .wiring_helpers import fake_listeners, mock_api, patch_session

MASTER = "AABBCCDDEEFF"
GEMINI = "112233445566"
DATA = {
    "username": "user@example.com",
    "password": "password",
    "user_id": 42,
    "token": "token",
    "expires_at": "2099-01-01T00:00:00+00:00",
}

# (entity id, key, disabled by the integration) of one master unit, as 0.9.3
# registered them (taken from a real setup of that version).
V093_ENTITIES = (
    ("binary_sensor.livingroom_living_room_filter_attention", "filter_problem", False),
    ("binary_sensor.livingroom_living_room_humidity_alarm", "humidity_alarm", False),
    ("binary_sensor.livingroom_living_room_night_detected", "night", False),
    ("binary_sensor.livingroom_living_room_schedule", "schedule", False),
    ("button.livingroom_living_room_reset_filter_status", "reset_filter", False),
    ("fan.livingroom_living_room_ventilation", "ventilation", False),
    ("select.livingroom_living_room_humidity_target", "humidity_level", False),
    (
        "select.livingroom_living_room_light_sensor_sensitivity",
        "light_sensor_level",
        False,
    ),
    ("select.livingroom_living_room_operating_mode", "operating_mode", False),
    ("sensor.livingroom_living_room_air_quality", "air_quality", False),
    ("sensor.livingroom_living_room_cloud_device_id", "device_id", True),
    ("sensor.livingroom_living_room_cloud_house_id", "house_id", True),
    ("sensor.livingroom_living_room_cloud_room_id", "room_id", True),
    ("sensor.livingroom_living_room_cloud_zone_id", "zone_id", True),
    ("sensor.livingroom_living_room_controller_firmware", "micro_firmware", True),
    ("sensor.livingroom_living_room_device_role", "device_role", True),
    ("sensor.livingroom_living_room_device_subtype", "device_subtype", True),
    ("sensor.livingroom_living_room_device_type", "device_type", True),
    ("sensor.livingroom_living_room_filter_status", "filter_status", False),
    ("sensor.livingroom_living_room_house", "house", True),
    ("sensor.livingroom_living_room_humidity", "humidity", False),
    ("sensor.livingroom_living_room_installation", "installation", True),
    ("sensor.livingroom_living_room_last_operating_mode", "last_operating_mode", True),
    ("sensor.livingroom_living_room_packet_type", "packet_type", True),
    ("sensor.livingroom_living_room_radio_at_firmware", "radio_at_firmware", True),
    ("sensor.livingroom_living_room_radio_firmware", "radio_firmware", True),
    ("sensor.livingroom_living_room_room", "room", True),
    ("sensor.livingroom_living_room_schedule_entries", "schedule_entries", True),
    ("sensor.livingroom_living_room_signal_strength", "signal_strength", True),
    ("sensor.livingroom_living_room_temperature", "temperature", False),
    ("sensor.livingroom_living_room_zone", "zone", True),
    ("sensor.livingroom_living_room_zone_index", "zone_index", True),
    ("switch.livingroom_living_room_schedule_control", "schedule_control", False),
)
V093_DATA_KEYS = {"username", "password", "user_id", "token", "expires_at"}


@pytest.fixture
def cloud(houses_payload, status_payload):
    """Patch the cloud client, the session and the UDP listeners."""
    api = mock_api(houses_payload, status_payload)
    with patch_session(api), fake_listeners():
        yield api


def platform_of(entity_id: str) -> str:
    return entity_id.split(".", 1)[0]


def old_entry(hass: HomeAssistant, **overrides: Any) -> MockConfigEntry:
    """Return a config entry as 0.9.3 stored it (no options, former title)."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Ambientika Ventilation",
        unique_id=f"{DOMAIN}_42",
        data=dict(DATA),
        **overrides,
    )
    entry.add_to_hass(hass)
    return entry


def seed_v093_registry(hass: HomeAssistant, entry: MockConfigEntry) -> dr.DeviceEntry:
    """Create the device and the entities that 0.9.3 registered."""
    devices = dr.async_get(hass)
    device = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, MASTER)},
        manufacturer="S\u00fcdwind",
        name="Living room",
        model="Diamond Version160",
        serial_number=MASTER,
    )
    registry = er.async_get(hass)
    for entity_id, key, disabled in V093_ENTITIES:
        registry.async_get_or_create(
            platform_of(entity_id),
            DOMAIN,
            f"{MASTER}_{key}",
            config_entry=entry,
            device_id=device.id,
            suggested_object_id=entity_id.split(".", 1)[1],
            disabled_by=er.RegistryEntryDisabler.INTEGRATION if disabled else None,
        )
    return device


async def start(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


# --- 0.9.3 -> 1.0.0-beta.2 -------------------------------------------------


async def test_v093_entities_keep_platform_entity_id_and_state(hass, cloud) -> None:
    """Every unique id of 0.9.3 survives with the same platform and entity id."""
    entry = old_entry(hass)
    device = seed_v093_registry(hass, entry)
    registry = er.async_get(hass)
    # Choices of the user: another entity id and name, a default-disabled entity
    # enabled, an enabled one disabled.
    renamed = registry.async_update_entity(
        "fan.livingroom_living_room_ventilation",
        new_entity_id="fan.wohnzimmer_lueftung",
        name="Wohnzimmer",
    )
    registry.async_update_entity(
        "sensor.livingroom_living_room_signal_strength", disabled_by=None
    )
    registry.async_update_entity(
        "sensor.livingroom_living_room_humidity",
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    before = {
        item.unique_id: (item.entity_id, item.disabled_by, item.name)
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    assert len(before) == len(V093_ENTITIES)

    await start(hass, entry)

    for entity_id, key, _ in V093_ENTITIES:
        unique_id = f"{MASTER}_{key}"
        found = registry.async_get_entity_id(platform_of(entity_id), DOMAIN, unique_id)
        expected = before[unique_id][0]
        assert found == expected, unique_id
        item = registry.async_get(found)
        assert item is not None
        assert item.config_entry_id == entry.entry_id
        assert item.device_id == device.id
        assert (item.entity_id, item.disabled_by, item.name) == before[unique_id]
    assert renamed.entity_id == "fan.wohnzimmer_lueftung"
    assert hass.states.get("fan.wohnzimmer_lueftung") is not None
    assert hass.states.get("sensor.livingroom_living_room_temperature").state == "21"
    assert hass.states.get("sensor.livingroom_living_room_signal_strength")
    assert hass.states.get("sensor.livingroom_living_room_humidity") is None
    # An entity the integration disabled stays disabled.
    assert hass.states.get("sensor.livingroom_living_room_zone") is None


async def test_v093_entry_is_renamed_and_keeps_its_data(hass, cloud) -> None:
    """The title follows the brand; data, unique id and version stay."""
    entry = old_entry(hass)
    seed_v093_registry(hass, entry)
    await start(hass, entry)

    assert entry.title == INTEGRATION_TITLE == "Ambientika Integration"
    assert entry.unique_id == f"{DOMAIN}_42"
    assert (entry.version, entry.minor_version) == (1, 1)
    assert entry.data["token"] == "token" and entry.data["user_id"] == 42
    # A downgrade finds nothing it cannot read: only the 0.9.3 keys and the
    # optional remembered variants.
    assert set(entry.data) <= V093_DATA_KEYS | {"variants_enabled_by_integration"}
    assert not entry.options


async def test_user_chosen_title_is_not_overwritten(hass, cloud) -> None:
    """Only the former default title is replaced."""
    entry = old_entry(hass)
    hass.config_entries.async_update_entry(entry, title="Mein Haus")
    await start(hass, entry)
    assert entry.title == "Mein Haus"


async def test_v093_device_is_reused_and_service_devices_do_not_collide(
    hass, cloud
) -> None:
    """The unit device keeps its identifier; house and cloud devices are new."""
    entry = old_entry(hass)
    device = seed_v093_registry(hass, entry)
    devices = dr.async_get(hass)
    devices.async_update_device(device.id, name_by_user="Wohnzimmer")
    await start(hass, entry)

    found = [
        item
        for item in dr.async_entries_for_config_entry(devices, entry.entry_id)
        if (DOMAIN, MASTER) in item.identifiers
    ]
    assert [item.id for item in found] == [device.id]
    assert found[0].name_by_user == "Wohnzimmer"
    identifiers = sorted(
        identifier
        for item in dr.async_entries_for_config_entry(devices, entry.entry_id)
        for _, identifier in item.identifiers
    )
    assert identifiers == sorted(
        [
            MASTER,
            GEMINI,
            f"{HOUSE_DEVICE_PREFIX}10",
            f"{CLOUD_DEVICE_PREFIX}{entry.entry_id}",
        ]
    )
    # No serial can be mistaken for a service device and the other way round.
    assert not MASTER.startswith((HOUSE_DEVICE_PREFIX, CLOUD_DEVICE_PREFIX))


async def test_new_entities_of_the_upgrade_start_disabled_where_expected(
    hass, cloud
) -> None:
    """Raw variants and cloud statistics are new and disabled; effective ones run."""
    entry = old_entry(hass)
    seed_v093_registry(hass, entry)
    await start(hass, entry)
    registry = er.async_get(hass)
    known = {f"{MASTER}_{key}" for _, key, _ in V093_ENTITIES}
    added = [
        item
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        if item.unique_id.startswith(MASTER) and item.unique_id not in known
    ]
    assert added
    for key in ("power_cloud", "power_local", "running_cloud", "running_local"):
        item = registry.async_get(
            registry.async_get_entity_id("binary_sensor", DOMAIN, f"{MASTER}_{key}")
        )
        assert item.disabled_by is er.RegistryEntryDisabler.INTEGRATION, key
    assert (
        registry.async_get_entity_id("sensor", DOMAIN, f"{MASTER}_heartbeat_age")
        is None
    )
    assert registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{MASTER}_local_connection"
    )
    assert registry.async_get_entity_id("climate", DOMAIN, f"{MASTER}_climate")


@pytest.mark.parametrize("page", ["general", "averaging", "radon", "dewpoint"])
async def test_options_flow_opens_for_an_entry_without_options(
    hass, cloud, page
) -> None:
    """Every page of the options menu opens for a 0.9.3 entry (no options)."""
    entry = old_entry(hass)
    seed_v093_registry(hass, entry)
    await start(hass, entry)
    assert entry.options == {}

    result = await open_page(hass, entry.entry_id, page)
    assert result["type"] in (FlowResultType.FORM, FlowResultType.MENU)
    assert not result.get("errors")


async def test_options_flow_saves_defaults_for_an_entry_without_options(
    hass, cloud
) -> None:
    """Submitting the general page unchanged stores a complete, valid option set."""
    entry = old_entry(hass)
    seed_v093_registry(hass, entry)
    await start(hass, entry)

    result = await open_general(hass, entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    defaults = {
        str(key): key.default()
        for key in result["data_schema"].schema
        if key.default is not None
        and callable(key.default)
        and str(key) in result["data_schema"].schema
    }
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], defaults
    )
    if result["type"] is FlowResultType.FORM:  # room volumes page
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["local_udp"] == "auto"
    assert entry.options["raw_variants"] is False
    assert entry.options["availability_failure_threshold"] == 3
    assert entry.options["command_coalesce_ms"] == 400


# --- 1.0.0-beta.1 -> 1.0.0-beta.2 ---------------------------------------------

BETA1_OPTIONS = {
    "scan_interval": 90,
    "local_udp": "on",
    "raw_variants": True,
    "filter_basis": "on_time",
    "outdoor_temperature": "sensor.outdoor_t",
    "room_volumes": {MASTER: 55.0},
}


async def test_beta1_options_and_variants_survive(hass, cloud) -> None:
    """Options saved by beta.1 apply; the new keys fall back to their defaults."""
    entry = old_entry(hass, options=dict(BETA1_OPTIONS))
    seed_v093_registry(hass, entry)
    registry = er.async_get(hass)
    # beta.1 left the raw variants enabled by the option, not remembered.
    variant = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{MASTER}_power_cloud",
        config_entry=entry,
        suggested_object_id="living_room_power_cloud",
    )
    await start(hass, entry)

    assert entry.runtime_data.raw_variants is True
    assert entry.runtime_data.coordinator.base_interval.total_seconds() == 90
    assert registry.async_get(variant.entity_id).disabled_by is None
    result = await open_general(hass, entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    schema = {str(key): key for key in result["data_schema"].schema}
    assert schema["scan_interval"].default() == 90
    assert schema["local_udp"].default() == "on"
    assert schema["filter_basis"].default() == "on_time"
    assert schema["availability_failure_threshold"].default() == 3
    assert schema["command_coalesce_ms"].default() == 400
    assert schema["average_window_min"].default() == 30
    assert schema["slave_filter_soft_reset"].default() is False


async def test_beta1_stores_load_and_corrupt_ones_are_ignored(
    hass, cloud, hass_storage
) -> None:
    """Stores of beta.1 load; unreadable content of any store never blocks setup."""
    entry = old_entry(hass, options={"local_udp": "on"})
    for key, data in (
        (f"{DOMAIN}.{entry.entry_id}", {"version": 1, "topology": "junk", "probe": 7}),
        (f"{DOMAIN}.analytics.{entry.entry_id}", {"version": 1, "devices": []}),
        (f"{DOMAIN}.neuracell.{entry.entry_id}", {"holds": [1, 2]}),
        (f"{DOMAIN}.feature_flags.{entry.entry_id}", ["x"]),
        (f"{DOMAIN}.filter_ack.{entry.entry_id}", {"records": 5}),
    ):
        hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": data}
    await start(hass, entry)
    assert entry.state.value == "loaded"


async def test_removal_deletes_every_store_of_the_entry(
    hass, cloud, hass_storage
) -> None:
    """Removing the entry leaves none of the five stores behind."""
    entry = old_entry(hass, options={"local_udp": "on"})
    await start(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    keys = [
        f"{DOMAIN}.{entry.entry_id}",
        f"{DOMAIN}.analytics.{entry.entry_id}",
        f"{DOMAIN}.neuracell.{entry.entry_id}",
        f"{DOMAIN}.feature_flags.{entry.entry_id}",
        f"{DOMAIN}.filter_ack.{entry.entry_id}",
    ]
    for key in keys:
        hass_storage[key] = {
            "version": 1,
            "minor_version": 1,
            "key": key,
            "data": {},
        }
    await async_remove_entry(hass, entry)
    assert not [key for key in keys if key in hass_storage]


# --- retired entities --------------------------------------------------------


async def test_retired_last_local_frame_entity_is_removed(hass, cloud) -> None:
    """A registry entry of the retired last-local-frame sensor does not linger."""
    entry = old_entry(hass)
    registry = er.async_get(hass)
    retired = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{MASTER}_last_local_frame",
        config_entry=entry,
        suggested_object_id="living_room_last_local_frame",
    )
    await start(hass, entry)
    assert registry.async_get(retired.entity_id) is None
    assert not registry.async_get_entity_id(
        "sensor", DOMAIN, f"{MASTER}_last_seen_local"
    )


async def test_retired_ticking_entities_are_removed(hass, cloud) -> None:
    """Last seen, heartbeat age and last cloud success leave the registry."""
    entry = old_entry(hass)
    registry = er.async_get(hass)
    retired = [
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            unique_id,
            config_entry=entry,
            suggested_object_id=f"retired_{index}",
        )
        for index, unique_id in enumerate(
            (
                f"{MASTER}_last_seen",
                f"{MASTER}_last_seen_cloud",
                f"{MASTER}_last_seen_local",
                f"{MASTER}_heartbeat_age",
                f"{entry.entry_id}_cloud_last_success",
                f"{MASTER}_operating_mode_raw_num",
            )
        )
    ]
    kept = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_cloud_last_latency",
        config_entry=entry,
        suggested_object_id="kept",
    )
    await start(hass, entry)
    for item in retired:
        assert registry.async_get(item.entity_id) is None, item.unique_id
    assert registry.async_get(kept.entity_id) is not None


async def test_retired_variant_ids_leave_the_remembered_variants(hass, cloud) -> None:
    """The ids of the removed last seen variants do not stay in the entry data."""
    entry = old_entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "variants_enabled_by_integration": [
                f"{MASTER}_last_seen_cloud",
                f"{MASTER}_last_seen_local",
            ],
        },
    )
    await start(hass, entry)
    assert "variants_enabled_by_integration" not in entry.data


# --- coexistence with the vendor integration ------------------------------------


async def test_vendor_integration_in_parallel_shares_nothing(hass, cloud) -> None:
    """Same serials and keys under the vendor domain collide with nothing."""
    entry = old_entry(hass)
    vendor = MockConfigEntry(
        domain="ambientika", unique_id=f"{DOMAIN}_42", data={"username": "x"}
    )
    vendor.add_to_hass(hass)
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    vendor_device = devices.async_get_or_create(
        config_entry_id=vendor.entry_id,
        identifiers={("ambientika", MASTER)},
        name="Vendor unit",
    )
    vendor_entities = {}
    for platform, key in (
        ("sensor", "temperature"),
        ("fan", "ventilation"),
        ("climate", "climate"),
    ):
        vendor_entities[(platform, key)] = registry.async_get_or_create(
            platform,
            "ambientika",
            f"{MASTER}_{key}",
            config_entry=vendor,
            device_id=vendor_device.id,
            suggested_object_id=f"vendor_{key}",
        )
    await start(hass, entry)

    for (platform, key), item in vendor_entities.items():
        ours = registry.async_get_entity_id(platform, DOMAIN, f"{MASTER}_{key}")
        assert ours and ours != item.entity_id
        assert registry.async_get(item.entity_id).platform == "ambientika"
        assert registry.async_get(item.entity_id).config_entry_id == vendor.entry_id
    ours_device = devices.async_get_device_by_identifier(
        (DOMAIN, MASTER), entry.entry_id
    )
    assert ours_device is not None and ours_device.id != vendor_device.id
    assert devices.async_get(vendor_device.id).config_entry_id == vendor.entry_id
    # Both entries stay independent when one is removed.
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.config_entries.async_remove(entry.entry_id)
    assert registry.async_get(vendor_entities[("sensor", "temperature")].entity_id)
    assert devices.async_get(vendor_device.id)


async def test_registry_lookups_do_not_use_the_deprecated_api(
    hass, cloud, caplog
) -> None:
    """Following a rename uses the entry-scoped lookup of the device registry."""
    entry = old_entry(hass)
    device = seed_v093_registry(hass, entry)
    await start(hass, entry)
    caplog.clear()

    entry.runtime_data.coordinator._rename_registry_device(
        "device", MASTER, None, "Renamed"
    )

    assert dr.async_get(hass).async_get(device.id).name == "Renamed"
    assert "async_get_device" not in caplog.text
