"""Tests of the core robustness fixes (unexpected errors, timers, pruning, tokens)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from unittest.mock import MagicMock

from custom_components.ambientika_ventilation import make_evaluate_hub

from homeassistant.helpers.update_coordinator import UpdateFailed

from .hub_helpers import HOUSE, MASTER, SLAVE, cloud, device, local, make_hub
from .test_coordinator_fixes import make
from .test_coordinator_robustness import batch


def unexpected_errors(caplog) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.getMessage().startswith("Ambientika poll failed unexpectedly")
        and record.levelno >= logging.ERROR
    ]


async def test_an_unexpected_poll_exception_is_a_counted_failure(
    hass, houses_payload, status_payload, caplog
) -> None:
    """A bug-like exception becomes UpdateFailed, is counted and logged once."""
    coordinator, api = make(hass, houses_payload, availability_failure_threshold=1)
    api.async_house_devices_status.return_value = batch(status_payload)
    broken = MagicMock(side_effect=KeyError("boom"))
    coordinator._filter_readings = broken

    with caplog.at_level(logging.DEBUG):
        for expected in (1, 2, 3):
            await coordinator.async_refresh()
            assert isinstance(coordinator.last_exception, UpdateFailed)
            assert coordinator.consecutive_failures == expected

    errors = unexpected_errors(caplog)
    assert len(errors) == 1
    assert errors[0].exc_info is not None
    assert api.metrics.error_kinds["unexpected"] == 3
    assert coordinator.last_failure_causes == ("unexpected: KeyError",)

    del coordinator._filter_readings
    await coordinator.async_refresh()
    assert coordinator.last_update_success is True
    assert coordinator.consecutive_failures == 0

    coordinator._filter_readings = broken
    caplog.clear()
    await coordinator.async_refresh()
    assert len(unexpected_errors(caplog)) == 1


def test_the_hub_timer_contains_exceptions(caplog) -> None:
    """A failing hub evaluation is logged once, and the local check still runs."""
    hub = MagicMock()
    local = MagicMock()
    hub.evaluate.side_effect = RuntimeError("boom")
    tick = make_evaluate_hub(hub, local)

    with caplog.at_level(logging.DEBUG):
        for _ in range(3):
            tick(datetime.now(UTC))

    assert local.check.call_count == 3
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert errors[0].exc_info is not None

    hub.evaluate.side_effect = None
    local.check.side_effect = ValueError("bad")
    caplog.clear()
    tick(datetime.now(UTC))
    tick(datetime.now(UTC))
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1


def test_the_hub_forgets_the_local_state_of_zones_that_left() -> None:
    hub, clock = make_hub()
    hub.update_cloud(cloud(device(MASTER, zone=1), device(SLAVE, zone=2)))
    hub.update_local(local(clock, zone=1))
    hub.update_local(local(clock, zone=2))
    assert hub.local_state(HOUSE, 2) is not None

    hub.update_cloud(cloud(device(MASTER, zone=1)))

    assert hub.local_state(HOUSE, 2) is None
    assert (HOUSE, 2) not in hub._streak
    assert hub.local_state(HOUSE, 1) is not None
    assert (HOUSE, 1) in hub._streak


async def test_forgetting_units_prunes_the_remaining_per_unit_entries(
    hass, houses_payload
) -> None:
    coordinator, _api = make(hass, houses_payload)
    serials = set(coordinator._known_devices)
    gone = sorted(serials)[0]
    kept = {s: coordinator._known_devices[s] for s in serials if s != gone}
    old = coordinator._known_devices[gone]
    coordinator._mode_before_off[gone] = "Auto"
    coordinator._rename_locks[("device", old.device_id)] = asyncio.Lock()
    coordinator._rename_locks[("zone", old.zone_id)] = asyncio.Lock()
    busy = asyncio.Lock()
    await busy.acquire()
    coordinator._rename_locks[("device", 999_999)] = busy
    still_used = next(iter(kept.values()))
    coordinator._rename_locks[("house", still_used.house_id)] = asyncio.Lock()

    coordinator._known_devices = kept
    coordinator._forget_units({gone})

    assert gone not in coordinator._mode_before_off
    assert ("device", old.device_id) not in coordinator._rename_locks
    assert ("zone", old.zone_id) not in coordinator._rename_locks or any(
        d.zone_id == old.zone_id for d in kept.values()
    )
    assert ("device", 999_999) in coordinator._rename_locks  # still in use
    assert ("house", still_used.house_id) in coordinator._rename_locks
