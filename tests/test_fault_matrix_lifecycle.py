"""Fault matrix for the Home Assistant lifecycle: startup, reload, stop."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from custom_components.ambientika_ventilation.api import (
    AmbientikaAuthError,
    AmbientikaConnectionError,
)
from custom_components.ambientika_ventilation.const import DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .ha_testing import (
    MockConfigEntry,
    async_fire_time_changed,
)
from .test_app_parity import MON_A, MON_B, TUE_OLD
from .test_fault_matrix_cloud import fan_state, noisy, poll
from .test_local_wiring import DATA, MASTER, setup_entry
from .test_schedule_coordinator import SERIAL
from .test_write_safety import cloud_build, day_values
from .wiring_helpers import FakeListener, fake_listeners, mock_api, patch_session


@pytest.fixture
def cloud(houses_payload, status_payload):
    """Patch the cloud client of the setup."""
    api = mock_api(houses_payload, status_payload)
    with patch_session(api), fake_listeners():
        yield api


async def retry_setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Fire the timer of the setup retry."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=30))
    await hass.async_block_till_done()
    for _ in range(100):
        if entry.state is not ConfigEntryState.SETUP_IN_PROGRESS:
            break
        await asyncio.sleep(0.05)
    await hass.async_block_till_done()


@pytest.mark.parametrize("cancel_on", ["create", "delete"])
async def test_copy_day_cancelled_halfway_puts_the_day_back(hass, cancel_on) -> None:
    """Home Assistant stopping in the middle of a copy must not empty the day."""
    coordinator, _api, cloud = cloud_build(hass, MON_A, MON_B, TUE_OLD)
    calls = 0
    real: Any = cloud.create if cancel_on == "create" else cloud.delete

    async def cancelling(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            if cancel_on == "create":
                # Cancelled while the first copy is being created.
                raise asyncio.CancelledError
            await real(*args, **kwargs)
            raise asyncio.CancelledError
        await real(*args, **kwargs)

    target = (
        _api.async_create_time_slot
        if cancel_on == "create"
        else _api.async_delete_time_slot
    )
    target.side_effect = cancelling

    task = asyncio.ensure_future(
        coordinator.async_copy_schedule_day(SERIAL, "monday", ["tuesday"])
    )
    with pytest.raises(asyncio.CancelledError):
        await task
    await hass.async_block_till_done()

    assert day_values(cloud, 2) == [(2, "10:00:00", "11:00:00", "ManualHeatRecovery")]
    assert len(day_values(cloud, 1)) == 2


# --- startup ------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        AmbientikaConnectionError(kind="timeout"),
        AmbientikaConnectionError(kind="connection"),
    ],
)
async def test_cloud_down_at_startup_retries_and_recovers(
    hass, cloud, error, caplog
) -> None:
    """The entry waits for the cloud, retries and then loads completely."""
    cloud.async_houses_info.side_effect = error
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=f"{DOMAIN}_42", data=DATA, options={"local_udp": "off"}
    )
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY

    # Several retries during the outage stay quiet and leave nothing behind.
    for _ in range(3):
        await retry_setup(hass, entry)
        assert entry.state is ConfigEntryState.SETUP_RETRY
    assert len([r for r in noisy(caplog) if r.levelno >= logging.ERROR]) == 0
    assert len(noisy(caplog)) <= 4, [r.getMessage() for r in noisy(caplog)]

    cloud.async_houses_info.side_effect = None
    await retry_setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert fan_state(hass) != STATE_UNAVAILABLE


async def test_rejected_credentials_at_startup_ask_for_reauthentication(
    hass, cloud
) -> None:
    """A password change before startup leads to a reauthentication, not a loop."""
    cloud.async_houses_info.side_effect = AmbientikaAuthError(status=401)
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=f"{DOMAIN}_42", data=DATA, options={"local_udp": "off"}
    )
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == ["reauth"]
    # Retrying does not add a second flow.
    assert cloud.async_houses_info.await_count == 1


async def test_failed_startup_releases_everything_it_acquired(hass, cloud) -> None:
    """A failed attempt closes its session and unregisters its listeners."""
    cloud.async_houses_info.side_effect = AmbientikaConnectionError(kind="timeout")
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=f"{DOMAIN}_42", data=DATA, options={"local_udp": "on"}
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.ambientika_ventilation.create_session"
    ) as create_session:
        create_session.return_value.close = AsyncMock()
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_RETRY
        create_session.return_value.close.assert_awaited_once()
    assert not [item for item in FakeListener.instances if item.running]


# --- options and reload -------------------------------------------------------


async def test_options_changed_during_an_outage_reload_and_recover(hass, cloud) -> None:
    """Changing options while the cloud is down ends in a retry, then loads."""
    entry = await setup_entry(hass, {"local_udp": "off"})
    cloud.async_house_devices_status.side_effect = AmbientikaConnectionError(
        kind="timeout"
    )
    cloud.async_device_status.side_effect = AmbientikaConnectionError(kind="timeout")
    cloud.async_houses_info.side_effect = AmbientikaConnectionError(kind="timeout")
    await poll(hass, entry.runtime_data.coordinator, 2)
    assert fan_state(hass) == STATE_UNAVAILABLE

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "scan_interval": 120}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY

    cloud.async_house_devices_status.side_effect = None
    cloud.async_houses_info.side_effect = None
    await retry_setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert fan_state(hass) != STATE_UNAVAILABLE


async def test_reload_during_a_running_write_ends_cleanly(hass, cloud) -> None:
    """A write that is on the wire while the entry reloads does not hang or leak."""
    entry = await setup_entry(hass, {"local_udp": "off"})
    coordinator = entry.runtime_data.coordinator
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_change_mode(*_args: Any, **_kwargs: Any) -> None:
        started.set()
        await release.wait()

    cloud.async_change_mode.side_effect = slow_change_mode
    write = asyncio.ensure_future(
        coordinator.async_write_state(MASTER, fan_speed="High")
    )
    await asyncio.wait_for(started.wait(), 5)

    reload_task = asyncio.ensure_future(
        hass.config_entries.async_reload(entry.entry_id)
    )
    await asyncio.wait_for(reload_task, 10)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    # The old caller is released with a translated error (never a raw
    # cancellation), and it does not hang.
    done, pending = await asyncio.wait({write}, timeout=5)
    assert done and not pending
    error = write.exception()
    assert isinstance(error, HomeAssistantError)
    assert error.translation_key == "write_cancelled"
    release.set()
    assert entry.runtime_data.coordinator is not coordinator
    assert fan_state(hass) != STATE_UNAVAILABLE


async def test_home_assistant_stopping_unloads_cleanly(hass, cloud) -> None:
    """Stopping Home Assistant during a fault does not raise from the unload."""
    entry = await setup_entry(hass, {"local_udp": "on"})
    cloud.async_house_devices_status.side_effect = AmbientikaConnectionError(
        kind="timeout"
    )
    await poll(hass, entry.runtime_data.coordinator, 2)
    hass.set_state(CoreState.stopping)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
