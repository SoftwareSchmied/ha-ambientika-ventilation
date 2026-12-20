"""Tests of the core robustness fixes (unexpected errors, timers, pruning, tokens)."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

from homeassistant.helpers.update_coordinator import UpdateFailed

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
