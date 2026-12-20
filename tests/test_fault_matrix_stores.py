"""Fault matrix for the persistent stores: startup never fails on bad data."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from custom_components.ambientika_ventilation.const import DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store, UnsupportedStorageVersionError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .test_local_wiring import DATA
from .wiring_helpers import fake_listeners, mock_api, patch_session

ENTRY_ID = "faultentry"
KEYS = {
    "topology": f"{DOMAIN}.{ENTRY_ID}",
    "analytics": f"{DOMAIN}.analytics.{ENTRY_ID}",
    "neuracell": f"{DOMAIN}.neuracell.{ENTRY_ID}",
    "filter_ack": f"{DOMAIN}.filter_ack.{ENTRY_ID}",
    "flags": f"{DOMAIN}.feature_flags.{ENTRY_ID}",
}
JUNK = [None, [], "text", 7, 1.5, True, {}, {"x": [1]}, [[]], {"a": {"b": {"c": 1}}}]
SECTIONS = (
    "topology",
    "probe",
    "records",
    "version",
    "devices",
    "holds",
    "turboMode",
    "zones",
    "houses",
)


@pytest.fixture
def cloud(houses_payload, status_payload):
    """Patch the cloud client; the UDP listeners are doubles."""
    api = mock_api(houses_payload, status_payload)
    with patch_session(api), fake_listeners():
        yield api


async def set_up(hass) -> MockConfigEntry:
    """Set up an entry with a known id and return it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id=ENTRY_ID,
        unique_id=f"{DOMAIN}_42",
        data=DATA,
        options={"local_udp": "on"},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(ENTRY_ID)
    await hass.async_block_till_done()
    return entry


async def unload(hass, entry: MockConfigEntry) -> None:
    """Unload the entry; stopping must also cope with what was loaded."""
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


@pytest.mark.parametrize("junk", JUNK, ids=repr)
@pytest.mark.parametrize("version", [1, 0, 2, 99])
async def test_foreign_or_old_store_content_never_blocks_startup(
    hass, hass_storage, cloud, version, junk
) -> None:
    """Every store may hold another version or foreign data."""
    for key in KEYS.values():
        hass_storage[key] = {
            "version": version,
            "minor_version": 1,
            "key": key,
            "data": junk,
        }
    entry = await set_up(hass)
    assert entry.state is ConfigEntryState.LOADED
    await unload(hass, entry)


@pytest.mark.parametrize("junk", JUNK, ids=repr)
async def test_wrong_typed_sections_are_ignored(
    hass, hass_storage, cloud, junk
) -> None:
    """Right version, right outer shape, wrong inner types."""
    for key in KEYS.values():
        hass_storage[key] = {
            "version": 1,
            "minor_version": 1,
            "key": key,
            "data": dict.fromkeys(SECTIONS, junk),
        }
    entry = await set_up(hass)
    assert entry.state is ConfigEntryState.LOADED
    await unload(hass, entry)


@pytest.mark.parametrize("store", KEYS)
@pytest.mark.parametrize(
    "error",
    [
        KeyError("version"),
        TypeError("list indices"),
        OSError("disk gone"),
        ValueError("bad"),
        HomeAssistantError("Error while loading"),
        UnsupportedStorageVersionError(KEYS["topology"], 9, 1),
        NotImplementedError(),
    ],
    ids=lambda e: type(e).__name__,
)
async def test_a_failing_store_read_never_blocks_startup(
    hass, hass_storage, cloud, store, error, caplog
) -> None:
    """Whatever the storage layer raises for one store, setup continues."""
    real_load = Store.async_load

    async def load(self: Store) -> Any:
        if self.key == KEYS[store]:
            raise error
        return await real_load(self)

    with patch.object(Store, "async_load", load):
        entry = await set_up(hass)
    assert entry.state is ConfigEntryState.LOADED
    # Logged once, not on every poll.
    assert sum(KEYS[store] in r.getMessage() for r in caplog.records) <= 1
    await unload(hass, entry)


async def test_stores_recover_after_the_fault(hass, hass_storage, cloud) -> None:
    """A bad store is replaced by a good one at the next save."""
    for key in KEYS.values():
        hass_storage[key] = {"version": 99, "minor_version": 1, "key": key, "data": []}
    entry = await set_up(hass)
    await unload(hass, entry)
    for name in ("topology", "analytics"):
        saved = hass_storage[KEYS[name]]
        assert saved["version"] == 1
        assert isinstance(saved["data"], dict)
