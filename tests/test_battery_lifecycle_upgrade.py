"""Upgrades from 0.9.3, 1.0.0-beta.1 and 1.0.0-beta.2 to the current release.

The registries are seeded from what those releases really registered (recorded
from their code, see ``battery_lifecycle_helpers``), then the current release
starts. Expected behaviour comes from docs/INSTALL.md (Updating): every unique
id, entity id, device, name and area is kept, entities that no version provides
any more are deleted, new entities are added, the title follows the brand, and
the config entry needs no migration.
"""

from __future__ import annotations

import inspect
import random
from datetime import timedelta
from typing import Any

import pytest
from custom_components.ambientika_ventilation.const import (
    CLOUD_DEVICE_PREFIX,
    CONF_VARIANTS_ENABLED,
    DOMAIN,
    HOUSE_DEVICE_PREFIX,
    INTEGRATION_TITLE,
    RETIRED_UNIQUE_ID_SUFFIXES,
)
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .battery_lifecycle_helpers import (
    DATA,
    GEMINI,
    MASTER,
    SLAVE,
    VERSIONS,
    cloud_fixture,  # noqa: F401
    enable_everything,  # noqa: F401
    is_retired,
    make_entry,
    old_unique_ids,
    registry_snapshot,
    reload,
    seed_old_registry,
    start,
)
from .ha_testing import async_fire_time_changed

UNITS = (MASTER, SLAVE, GEMINI)
# Newer Home Assistant releases deprecate removing a device by config entry id.
DEPRECATES_DEVICE_MOVE = "async_remove_device" in inspect.getsource(
    dr.DeviceRegistry.async_update_device
)
# Fields the registry takes from the entity at every start.
CURRENT_FIELDS = (
    "platform",
    "entity_category",
    "original_device_class",
    "unit_of_measurement",
    "translation_key",
    "has_entity_name",
)


def normal(unique_id: str, entry_id: str) -> str:
    """Return the unique id with the entry id replaced (it differs per entry)."""
    return unique_id.replace(entry_id, "{entry}")


async def fresh_registry(
    hass: HomeAssistant, options: dict[str, Any] | None = None
) -> dict[str, er.RegistryEntry]:
    """Set up a new account, read its registry and remove the entry again."""
    entry = make_entry(hass, options=options, title=INTEGRATION_TITLE)
    assert await start(hass, entry)
    registry = er.async_get(hass)
    found = {
        normal(item.unique_id, entry.entry_id): item
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    assert await hass.config_entries.async_remove(entry.entry_id) == {
        "require_restart": False
    }
    await hass.async_block_till_done()
    assert not er.async_entries_for_config_entry(registry, entry.entry_id)
    return found


@pytest.mark.parametrize("version", VERSIONS)
async def test_upgrade_ends_in_the_state_of_a_fresh_install(
    hass: HomeAssistant, cloud, version: str
) -> None:
    """After the update the registry holds what a new installation has.

    Old entities stay (except the retired ones), new ones are added, and the
    metadata of every entity follows the current release.
    """
    fresh = await fresh_registry(hass)

    entry = make_entry(hass)
    seed_old_registry(hass, entry, version)
    assert await start(hass, entry)
    registry = er.async_get(hass)
    upgraded = {
        normal(item.unique_id, entry.entry_id): item
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
    }

    assert set(upgraded) == set(fresh), (
        sorted(set(upgraded) - set(fresh)),
        sorted(set(fresh) - set(upgraded)),
    )
    for unique_id, item in upgraded.items():
        for field in CURRENT_FIELDS:
            assert getattr(item, field) == getattr(fresh[unique_id], field), (
                version,
                unique_id,
                field,
            )


@pytest.mark.parametrize("version", VERSIONS)
async def test_upgrade_keeps_ids_devices_and_disabled_states(
    hass: HomeAssistant, cloud, version: str
) -> None:
    """Every old unique id keeps its entity id, device and enabled state."""
    entry = make_entry(hass)
    seeded = seed_old_registry(hass, entry, version)
    registry = er.async_get(hass)
    before = {
        item.unique_id: item
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    assert len(before) == len(seeded)

    assert await start(hass, entry)

    for unique_id, entity_id in seeded.items():
        item = registry.async_get_entity_id(entity_id.split(".")[0], DOMAIN, unique_id)
        if is_retired(unique_id):
            assert item is None, unique_id
            continue
        assert item == entity_id, unique_id
        current = registry.async_get(entity_id)
        assert current is not None
        assert current.config_entry_id == entry.entry_id
        assert current.device_id == before[unique_id].device_id
        assert current.disabled_by == before[unique_id].disabled_by, unique_id
    for unique_id in seeded:
        if not is_retired(unique_id):
            state = hass.states.get(seeded[unique_id])
            disabled = before[unique_id].disabled_by is not None
            assert (state is None) == disabled, unique_id


@pytest.mark.parametrize("version", VERSIONS[2:])
async def test_choices_of_the_user_survive_the_upgrade(
    hass: HomeAssistant, cloud, version: str
) -> None:
    """Renamed ids, names, user-disabled or enabled entities, areas and device names."""
    rng = random.Random(f"upgrade-{version}")
    entry = make_entry(hass)
    seeded = seed_old_registry(hass, entry, version)
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    areas = ar.async_get(hass)
    kitchen = areas.async_create("Kitchen")

    keep = [uid for uid in sorted(seeded) if not is_retired(uid)]
    chosen = rng.sample(keep, 20)
    expected: dict[str, tuple[str, Any, str | None]] = {}
    for index, unique_id in enumerate(chosen):
        item = registry.async_get(seeded[unique_id])
        kind = index % 4
        new_id = item.entity_id
        disabled = item.disabled_by
        name = item.name
        if kind == 0:
            new_id = f"{item.domain}.my_choice_{index}"
            name = f"Choice {index}"
            registry.async_update_entity(
                item.entity_id, new_entity_id=new_id, name=name
            )
        elif kind == 1:
            disabled = er.RegistryEntryDisabler.USER
            registry.async_update_entity(item.entity_id, disabled_by=disabled)
        elif kind == 2 and item.disabled_by is er.RegistryEntryDisabler.INTEGRATION:
            disabled = None
            registry.async_update_entity(item.entity_id, disabled_by=None)
        else:
            name = f"Named {index}"
            registry.async_update_entity(item.entity_id, name=name)
        expected[unique_id] = (new_id, disabled, name)
    master_device = devices.async_get_device_by_identifier(
        (DOMAIN, MASTER), entry.entry_id
    )
    devices.async_update_device(
        master_device.id, name_by_user="Wohnzimmer", area_id=kitchen.id
    )

    assert await start(hass, entry)

    for unique_id, (entity_id, disabled, name) in expected.items():
        item = next(
            e
            for e in er.async_entries_for_config_entry(registry, entry.entry_id)
            if e.unique_id == unique_id
        )
        assert item.entity_id == entity_id, unique_id
        assert item.disabled_by == disabled, unique_id
        assert item.name == name, unique_id
    device = devices.async_get(master_device.id)
    assert device.name_by_user == "Wohnzimmer"
    assert device.area_id == kitchen.id
    assert device.name == "Living room"


@pytest.mark.parametrize("version", VERSIONS)
async def test_only_the_retired_entities_are_removed(
    hass: HomeAssistant, cloud, version: str
) -> None:
    """The retired ones go; look-alikes of other entries and domains stay."""
    entry = make_entry(hass)
    seeded = seed_old_registry(hass, entry, version)
    registry = er.async_get(hass)
    other = make_entry(
        hass,
        data={**DATA, "user_id": 43, "username": "other@example.com"},
        unique_id=f"{DOMAIN}_43",
        disabled_by=ConfigEntryDisabler.USER,
    )
    decoys = {
        "same domain, other entry": registry.async_get_or_create(
            "sensor",
            DOMAIN,
            "FFFFFFFFFFFF_last_seen",
            config_entry=other,
            suggested_object_id="other_last_seen",
        ),
        "other domain": registry.async_get_or_create(
            "sensor",
            "other_domain",
            f"{MASTER}_last_seen",
            suggested_object_id="foreign_last_seen",
        ),
    }
    # A real entity whose key only contains a retired word keeps its place.
    lookalike = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{MASTER}_last_seen_extra",
        config_entry=entry,
        suggested_object_id="not_retired",
    )

    assert await start(hass, entry)

    removed = [uid for uid in seeded if is_retired(uid)]
    if version != "0.9.3":
        assert len(removed) >= 10  # last seen x3, heartbeat, valid, success, per unit
    for unique_id in removed:
        assert not registry.async_get_entity_id(
            seeded[unique_id].split(".")[0], DOMAIN, unique_id
        ), unique_id
    for label, item in decoys.items():
        assert registry.async_get(item.entity_id) is not None, label
    assert registry.async_get(lookalike.entity_id) is not None
    # No entity of the current release carries a retired suffix.
    live = [
        item.unique_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        if item.unique_id != lookalike.unique_id
    ]
    assert not [uid for uid in live if uid.endswith(RETIRED_UNIQUE_ID_SUFFIXES)]


@pytest.mark.usefixtures("everything_enabled")
async def test_no_entity_of_the_release_collides_with_a_retired_suffix(
    hass: HomeAssistant, cloud
) -> None:
    """With every entity and variant created, none is deleted at the next start."""
    entry = make_entry(
        hass,
        options={
            "local_udp": "on",
            "raw_variants": True,
            "outdoor_temperature": "sensor.out_t",
            "radon_entities": ["sensor.radon"],
            "dewpoint_block_entity": "switch.block_it",
        },
        title=INTEGRATION_TITLE,
    )
    hass.states.async_set("sensor.radon", "20")
    hass.states.async_set("switch.block_it", "off")
    assert await start(hass, entry)
    first = registry_snapshot(hass, entry)
    assert len(first["entities"]) > 300
    assert not [uid for uid in first["entities"] if is_retired(uid)]
    await reload(hass, entry)
    assert registry_snapshot(hass, entry) == first


@pytest.mark.parametrize("version", VERSIONS[:1])
async def test_entry_record_needs_no_migration(
    hass: HomeAssistant, cloud, version: str
) -> None:
    """Entry version, unique id, data and options stay as the old release wrote them."""
    options = {} if version == "0.9.3" else {"scan_interval": 75, "local_udp": "off"}
    entry = make_entry(
        hass,
        options=options,
        title="Ambientika Ventilation"
        if version != "1.0.0-beta.2"
        else "Ambientika Integration",
    )
    seed_old_registry(hass, entry, version)
    data_before = dict(entry.data)
    assert await start(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert (entry.version, entry.minor_version) == (1, 1)
    assert entry.unique_id == f"{DOMAIN}_42"
    assert entry.title == INTEGRATION_TITLE
    assert dict(entry.options) == options
    assert {k: v for k, v in entry.data.items() if k != CONF_VARIANTS_ENABLED} == (
        data_before
    )


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Ambientika Ventilation", INTEGRATION_TITLE),
        ("Ambientika Integration", INTEGRATION_TITLE),
        ("ambientika ventilation", "ambientika ventilation"),
        ("Ambientika Ventilation ", "Ambientika Ventilation "),
        ("Mein Haus", "Mein Haus"),
        ("", ""),
        ("Ambientika", "Ambientika"),
    ],
)
async def test_title_is_renamed_only_when_it_is_the_former_default(
    hass: HomeAssistant, cloud, title: str, expected: str
) -> None:
    """The documented rename touches exactly the former default title."""
    entry = make_entry(hass, title=title)
    assert await start(hass, entry)
    assert entry.title == expected


@pytest.mark.parametrize("version", VERSIONS[1:2])
async def test_reloads_after_the_upgrade_change_nothing(
    hass: HomeAssistant, cloud, version: str
) -> None:
    """The cleanup is done once: further reloads leave the registries as they are."""
    entry = make_entry(hass)
    seed_old_registry(hass, entry, version)
    assert await start(hass, entry)
    first = registry_snapshot(hass, entry)
    for _ in range(3):
        await reload(hass, entry)
        assert registry_snapshot(hass, entry) == first
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert registry_snapshot(hass, entry) == first


async def test_service_devices_are_created_for_beta_entries_and_not_duplicated(
    hass: HomeAssistant, cloud
) -> None:
    """House and cloud devices of a beta are reused; 0.9.3 gets them new, once."""
    for version in ("0.9.3", "1.0.0-beta.2"):
        entry = make_entry(hass)
        seeded = seed_old_registry(hass, entry, version)
        devices = dr.async_get(hass)
        before = {
            tuple(sorted(d.identifiers)): d.id
            for d in dr.async_entries_for_config_entry(devices, entry.entry_id)
        }
        assert await start(hass, entry)
        after = {
            tuple(sorted(d.identifiers)): d.id
            for d in dr.async_entries_for_config_entry(devices, entry.entry_id)
        }
        for identifiers, device_id in before.items():
            assert after[identifiers] == device_id
        wanted = {
            ((DOMAIN, f"{HOUSE_DEVICE_PREFIX}10"),),
            ((DOMAIN, f"{CLOUD_DEVICE_PREFIX}{entry.entry_id}"),),
        }
        assert wanted <= set(after)
        assert len(after) == len(before) + (2 if version == "0.9.3" else 0)
        assert seeded
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()


# --- stores of the betas -------------------------------------------------------


def unit_counters(factor: float) -> dict[str, Any]:
    """Return the counters of one unit as the betas stored them."""
    return {
        "commands": {"confirmed": 4, "rejected": 1, "sent": 6, "unconfirmed": 1},
        "direction_s": {},
        "energy_kwh": 12.5 * factor,
        "filter_bad_s": None,
        "filter_medium_s": None,
        "filter_reset": None,
        "filter_s": 3600.0 * 40 * factor,
        "filter_status": "Medium",
        "held": {"at": None, "humidity": None, "temperature": None},
        "humidity_alarm_s": 600.0,
        "humidity_today_s": 0.0,
        "loss_kwh": 1.0,
        "mode_s": {},
        "night_alarm_s": 1200.0,
        "night_today_s": 0.0,
        "on_s": 3600.0 * 60 * factor,
        "operating_s": 3600.0 * 50 * factor,
        "recovered_kwh": 7.25 * factor,
        "reversals": 3,
        "stage_s": {},
        "timed_started": None,
        "today": "2026-12-01",
        "today_op_s": 0.0,
        "tracking_since": "2026-11-01T10:00:00+00:00",
        "usage": {},
        "volume_m3": 1000.0 * factor,
    }


def beta_stores(version: str, entry_id: str) -> dict[str, dict[str, Any]]:
    """Return the stores a beta wrote, with counters that are not zero."""
    units = {
        MASTER: unit_counters(1.0),
        SLAVE: unit_counters(0.5),
        GEMINI: unit_counters(2.0),
    }
    analytics: dict[str, Any] = {"devices": units, "version": 1}
    if version == "1.0.0-beta.2":
        analytics["version"] = 2
        analytics["scopes"] = {
            "house:10": {
                "members": {
                    s: {"away": False, "base": {}, "gone": False, "seen": None}
                    for s in UNITS
                },
                "seen": "2026-12-01T10:00:00+00:00",
                "totals": {
                    "energy_kwh": 12.5 * 3.5,
                    "recovered_kwh": 7.25 * 3.5,
                    "volume_m3": 3500.0,
                },
            }
        }
    topology = {
        "topology": {
            "devices": {
                MASTER: {
                    "device_type": "Diamond",
                    "house_id": 10,
                    "role": "Master",
                    "zone_index": 1,
                },
                SLAVE: {
                    "device_type": "Diamond",
                    "house_id": 10,
                    "role": "SlaveEqualMaster",
                    "zone_index": 1,
                },
                GEMINI: {
                    "device_type": "Gemini",
                    "house_id": 10,
                    "role": "Master",
                    "zone_index": 2,
                },
            },
            "version": 1,
        },
        "probe": {"at": "2026-12-01T10:00:00+00:00", "detected": False, "report": {}},
    }
    stores = {
        f"{DOMAIN}.analytics.{entry_id}": analytics,
        f"{DOMAIN}.{entry_id}": topology,
    }
    return {
        key: {"version": 1, "minor_version": 1, "key": key, "data": data}
        for key, data in stores.items()
    }


@pytest.mark.usefixtures("everything_enabled")
@pytest.mark.parametrize("version", ["1.0.0-beta.2"])
async def test_counters_of_the_betas_continue_and_never_fall(
    hass: HomeAssistant, cloud, hass_storage, version: str
) -> None:
    """Long-term counters carry over; no total-increasing sensor starts lower."""
    entry = make_entry(hass)
    seeded = seed_old_registry(hass, entry, version)
    for key, content in beta_stores(version, entry.entry_id).items():
        hass_storage[key] = content
    assert await start(hass, entry)

    expected = {
        f"{MASTER}_operating_hours": 50.0,
        f"{SLAVE}_operating_hours": 25.0,
        f"{GEMINI}_operating_hours": 100.0,
        f"{MASTER}_energy_estimate": 12.5,
        f"{GEMINI}_energy_estimate": 25.0,
        f"{MASTER}_air_volume": 1000.0,
    }
    registry = er.async_get(hass)
    for unique_id, minimum in expected.items():
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
        assert entity_id == seeded[unique_id]
        state = hass.states.get(entity_id)
        assert state is not None and state.state not in ("unknown", "unavailable")
        assert float(state.state) >= minimum - 0.01, unique_id
        assert float(state.state) <= minimum + 0.5, unique_id
    # Zone and house totals: beta.1 had none (they start from the unit counters),
    # beta.2 stored them. Either way they are not below the sum of the units.
    house = registry.async_get_entity_id("sensor", DOMAIN, "10_house_energy")
    assert house == seeded["10_house_energy"]
    house_state = hass.states.get(house)
    assert house_state is not None
    assert float(house_state.state) >= 12.5 * 3.5 - 0.01


@pytest.mark.parametrize("version", ["1.0.0-beta.1"])
async def test_a_second_release_does_not_reset_counters_on_unload(
    hass: HomeAssistant, cloud, hass_storage, version: str
) -> None:
    """Unloading writes the counters back in the readable form."""
    entry = make_entry(hass)
    seed_old_registry(hass, entry, version)
    for key, content in beta_stores(version, entry.entry_id).items():
        hass_storage[key] = content
    assert await start(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    saved = hass_storage[f"{DOMAIN}.analytics.{entry.entry_id}"]["data"]
    assert saved["version"] == 2
    assert saved["devices"][MASTER]["operating_s"] >= 3600.0 * 50
    assert saved["devices"][MASTER]["energy_kwh"] >= 12.5
    assert saved["devices"][MASTER]["commands"]["sent"] >= 6
    assert f"{DOMAIN}.{entry.entry_id}" in hass_storage


async def test_downgrade_leaves_what_an_older_release_reads(
    hass: HomeAssistant, cloud
) -> None:
    """Entry data keeps the keys of 0.9.3 (docs/INSTALL.md, Downgrading)."""
    entry = make_entry(hass, options={"raw_variants": True, "local_udp": "on"})
    assert await start(hass, entry)
    old_keys = {"username", "password", "user_id", "token", "expires_at"}
    assert old_keys <= set(entry.data)
    extra = set(entry.data) - old_keys
    assert extra <= {"base_url", "token_only", CONF_VARIANTS_ENABLED}
    assert (entry.version, entry.minor_version) == (1, 1)
    assert isinstance(entry.data["user_id"], int)


async def test_beta2_remembered_variants_are_disabled_again_with_the_option(
    hass: HomeAssistant, cloud
) -> None:
    """From beta.2 on, the option disables again what the integration enabled."""
    entry = make_entry(hass, options={"raw_variants": True})
    seeded = seed_old_registry(hass, entry, "1.0.0-beta.2")
    registry = er.async_get(hass)
    mine = f"{MASTER}_power_cloud"
    theirs = f"{SLAVE}_power_cloud"
    registry.async_update_entity(seeded[mine], disabled_by=None)
    registry.async_update_entity(seeded[theirs], disabled_by=None)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_VARIANTS_ENABLED: [mine]}
    )
    assert await start(hass, entry)
    assert registry.async_get(seeded[mine]).disabled_by is None

    hass.config_entries.async_update_entry(entry, options={"raw_variants": False})
    await reload(hass, entry)
    assert (
        registry.async_get(seeded[mine]).disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
    )
    # The one the user had enabled on their own stays enabled.
    assert registry.async_get(seeded[theirs]).disabled_by is None
    assert CONF_VARIANTS_ENABLED not in entry.data


async def test_upgrade_with_a_unit_that_left_the_account(
    hass: HomeAssistant, cloud, houses_payload, status_payload
) -> None:
    """Entities of a unit that left the account stay; its device can be removed."""
    entry = make_entry(hass)
    seeded = seed_old_registry(hass, entry, "1.0.0-beta.2")
    # The cloud now lists only the master and the Gemini unit.
    houses = cloud.async_houses_info.return_value
    room = houses[0]["nonGeminiZones"][0]["rooms"][0]
    room["devices"] = [d for d in room["devices"] if d["serialNumber"] != SLAVE]
    assert await start(hass, entry)

    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    slave_device = devices.async_get_device_by_identifier(
        (DOMAIN, SLAVE), entry.entry_id
    )
    assert slave_device is not None
    assert registry.async_get(seeded[f"{SLAVE}_humidity"]) is not None
    from custom_components.ambientika_ventilation import (
        async_remove_config_entry_device,
    )

    assert await async_remove_config_entry_device(hass, entry, slave_device)
    master_device = devices.async_get_device_by_identifier(
        (DOMAIN, MASTER), entry.entry_id
    )
    assert not await async_remove_config_entry_device(hass, entry, master_device)
    for identifier in (
        f"{HOUSE_DEVICE_PREFIX}10",
        f"{CLOUD_DEVICE_PREFIX}{entry.entry_id}",
    ):
        service_device = devices.async_get_device_by_identifier(
            (DOMAIN, identifier), entry.entry_id
        )
        assert service_device is not None
        assert not await async_remove_config_entry_device(hass, entry, service_device)


async def test_unit_removed_by_the_user_does_not_come_back_as_a_ghost(
    hass: HomeAssistant, cloud
) -> None:
    """A removed stale device takes its entities along and stays gone."""
    entry = make_entry(hass)
    seed_old_registry(hass, entry, "1.0.0-beta.2")
    houses = cloud.async_houses_info.return_value
    room = houses[0]["nonGeminiZones"][0]["rooms"][0]
    room["devices"] = [d for d in room["devices"] if d["serialNumber"] != SLAVE]
    assert await start(hass, entry)
    devices = dr.async_get(hass)
    registry = er.async_get(hass)
    device = devices.async_get_device_by_identifier((DOMAIN, SLAVE), entry.entry_id)
    devices.async_remove_device(device.id)
    await hass.async_block_till_done()
    assert (
        devices.async_get_device_by_identifier((DOMAIN, SLAVE), entry.entry_id) is None
    )
    assert not [
        item
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        if item.unique_id.startswith(SLAVE)
    ]
    await reload(hass, entry)
    assert (
        devices.async_get_device_by_identifier((DOMAIN, SLAVE), entry.entry_id) is None
    )
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=7))
    await hass.async_block_till_done()
    assert (
        devices.async_get_device_by_identifier((DOMAIN, SLAVE), entry.entry_id) is None
    )


def test_old_entries_are_real_entries() -> None:
    """The recorded registries are not empty and agree with the documentation."""
    for version in VERSIONS:
        rows = old_unique_ids(version, "ENTRY")
        assert len(rows) > 80
        assert len({row[0] for row in rows}) == len(rows)
    # 0.9.3 had no service devices; the betas did.
    assert [r for r in old_unique_ids("0.9.3", "E") if r[1] in ("C", "H")] == []
    assert [r for r in old_unique_ids("1.0.0-beta.2", "E") if r[1] == "H"]


@pytest.mark.xfail(
    condition=DEPRECATES_DEVICE_MOVE,
    strict=True,
    reason=(
        "BUG-LIFECYCLE-01: stale.py removes a device with "
        "async_update_device(remove_config_entry_id=...), which Home Assistant "
        "deprecates and stops supporting in 2027.8.0"
    ),
)
async def test_stale_device_removal_uses_no_deprecated_registry_call(
    hass: HomeAssistant, cloud, caplog: pytest.LogCaptureFixture
) -> None:
    """The automatic removal of a stale device must not log a deprecation."""
    from custom_components.ambientika_ventilation.stale import StaleDeviceTracker

    entry = make_entry(hass)
    seed_old_registry(hass, entry, "1.0.0-beta.2")
    assert await start(hass, entry)
    tracker = StaleDeviceTracker(hass, entry, required=1, min_age=timedelta(0))
    caplog.clear()
    assert tracker.async_discovered({MASTER, GEMINI}) == [SLAVE]
    assert "async_update_device" not in caplog.text
