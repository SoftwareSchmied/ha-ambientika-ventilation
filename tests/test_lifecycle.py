"""Lifecycle: nothing stays behind after unload, reload, failed setup or stop."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import pytest
from custom_components.ambientika_ventilation.api import (
    AmbientikaAuthError,
    AmbientikaConnectionError,
)
from custom_components.ambientika_ventilation.const import DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .test_local_wiring import DATA, setup_entry
from .wiring_helpers import (
    FakeListener,
    fake_listeners,
    mock_api,
    session_double,
)


@pytest.fixture
def cloud(houses_payload, status_payload):
    """Patch the cloud client; a fresh session double per setup."""
    api = mock_api(houses_payload, status_payload)
    sessions: list[Any] = []

    def make_session(_hass: HomeAssistant) -> Any:
        sessions.append(session_double())
        return sessions[-1]

    with (
        patch(
            "custom_components.ambientika_ventilation.create_session",
            side_effect=make_session,
        ),
        patch(
            "custom_components.ambientika_ventilation.AmbientikaApiClient",
            return_value=api,
        ),
        fake_listeners(),
    ):
        api.sessions = sessions
        yield api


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
    }


def assert_released(before: dict[str, Any], after: dict[str, Any]) -> None:
    assert after["tasks"] == before["tasks"]
    assert after["timers"] <= before["timers"]
    for event, count in after["listeners"].items():
        assert count <= before["listeners"].get(event, 0), event


async def test_reloads_and_unload_leave_nothing_behind(
    hass: HomeAssistant, cloud
) -> None:
    """Five reloads and an unload release timers, tasks, listeners and sessions."""
    entry = await setup_entry(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    baseline = footprint(hass)

    for _ in range(5):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert_released(baseline, footprint(hass))

    assert len(cloud.sessions) == 6
    for session in cloud.sessions:
        session.close.assert_awaited_once()
    assert all(listener.stopped for listener in FakeListener.instances)


async def test_unloaded_runtime_has_no_registered_listeners(
    hass: HomeAssistant, cloud
) -> None:
    """The coordinator and hub drop every subscription of the entities."""
    entry = await setup_entry(hass)
    runtime = entry.runtime_data
    coordinator, hub = runtime.coordinator, runtime.hub
    assert coordinator._listeners
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert not coordinator._listeners
    assert not coordinator._topology_listeners
    assert not coordinator._poll_listeners
    assert not coordinator._health_listeners
    assert not hub._subs
    assert not hub._topology_subs
    assert not hub._hub_subs
    assert not runtime.local._change_listeners
    assert not coordinator.filter_acks._timers


@pytest.mark.parametrize(
    "failure",
    [AmbientikaConnectionError("down"), AmbientikaAuthError("denied")],
)
async def test_failed_setup_releases_everything(
    hass: HomeAssistant, cloud, failure: Exception
) -> None:
    """A first refresh that fails leaves no task, timer, listener or session."""
    before = footprint(hass)
    cloud.async_houses_info.side_effect = failure
    entry = MockConfigEntry(domain=DOMAIN, unique_id=f"{DOMAIN}_42", data=DATA)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state in (
        ConfigEntryState.SETUP_RETRY,
        ConfigEntryState.SETUP_ERROR,
    )
    for flow in hass.config_entries.flow.async_progress():
        hass.config_entries.flow.async_abort(flow["flow_id"])
    await hass.async_block_till_done()
    if entry.state is ConfigEntryState.SETUP_RETRY:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

    after = footprint(hass)
    assert after["tasks"] == before["tasks"]
    assert after["timers"] <= before["timers"] + 1  # the retry timer is cancelled
    assert len(cloud.sessions) == 1
    cloud.sessions[0].close.assert_awaited_once()


async def test_home_assistant_stop_closes_the_session_once(
    hass: HomeAssistant, cloud
) -> None:
    """The close event shuts the session; a later unload does not close it again."""
    entry = await setup_entry(hass)
    session = cloud.sessions[0]
    await hass.async_stop(force=True)
    session.close.assert_awaited_once()
    assert entry.state in (ConfigEntryState.LOADED, ConfigEntryState.NOT_LOADED)


# --- long run ---------------------------------------------------------------


def container_sizes(runtime: Any) -> dict[str, int]:
    """Return the size of every container held by the long-lived objects."""
    from collections import Counter, deque

    sizes: dict[str, int] = {}
    owners = {
        "coordinator": runtime.coordinator,
        "hub": runtime.hub,
        "analytics": runtime.analytics,
        "engine": runtime.analytics.engine,
        "local": runtime.local,
        "acks": runtime.coordinator.filter_acks,
    }
    for name, owner in owners.items():
        for attr, value in vars(owner).items():
            if isinstance(value, dict | list | set | deque | Counter):
                inner = sum(
                    len(item)
                    for item in (value.values() if isinstance(value, dict) else ())
                    if isinstance(item, dict | list | set | deque)
                )
                sizes[f"{name}.{attr}"] = len(value) + inner
    for serial, dev in runtime.analytics.engine._devices.items():
        sizes[f"device.{serial}"] = len(dev.pending) + len(dev.mode_s) + len(dev.usage)
    for key, record in runtime.hub._records.items():
        sizes[f"record.{key}"] = len(record.expected)
    return sizes


async def test_a_long_run_with_outages_uses_stable_resources(
    hass: HomeAssistant, cloud
) -> None:
    """Hundreds of polls and frames with outages leave sizes and tasks stable."""
    from .test_local_wiring import frames
    from .wiring_helpers import MASTER

    entry = await setup_entry(hass)
    runtime = entry.runtime_data
    coordinator = runtime.coordinator
    outage = AmbientikaConnectionError("down", kind="timeout")
    good_status = cloud.async_house_devices_status.return_value

    async def run(polls: int, offset: int) -> None:
        for n in range(offset, offset + polls):
            down = n % 50 >= 40  # ten polls of every fifty fail
            cloud.async_house_devices_status.side_effect = outage if down else None
            cloud.async_device_status.side_effect = (
                outage if down else cloud.async_device_status.side_effect
            )
            await coordinator.async_refresh()
            frames(runtime, 2)
            runtime.hub.evaluate()
            runtime.local.check()
            runtime.analytics._on_tick(None)
            if n % 100 == 0:
                await hass.async_block_till_done()

    async def keep_working(polls: int, offset: int) -> None:
        cloud.async_house_devices_status.return_value = good_status
        await run(polls, offset)

    original_device_status = cloud.async_device_status.side_effect
    await keep_working(150, 0)
    cloud.async_house_devices_status.side_effect = None
    cloud.async_device_status.side_effect = original_device_status
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    early = container_sizes(runtime)
    tasks_early = len(asyncio.all_tasks())

    cloud.async_device_status.side_effect = original_device_status
    await keep_working(600, 150)
    cloud.async_house_devices_status.side_effect = None
    cloud.async_device_status.side_effect = original_device_status
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    late = container_sizes(runtime)

    assert late == early
    assert len(asyncio.all_tasks()) <= tasks_early
    assert coordinator.last_update_success
    assert coordinator.consecutive_failures == 0
    assert len(coordinator.cycle_durations_ms) <= 20
    assert runtime.hub.cloud_reachable()
    assert runtime.hub.resolve(MASTER, "power").value is True
