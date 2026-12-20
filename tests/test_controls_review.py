"""Behaviour of the user controls: fan percentages, turn-on and error texts."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from custom_components.ambientika_ventilation.const import turn_on_mode
from custom_components.ambientika_ventilation.fan import AmbientikaFan
from homeassistant.exceptions import ServiceValidationError

from .test_entities import SERIAL, coordinator_with_status
from .test_offline_readback import MASTER, OFF_STATUS, packet
from .test_resilience import write_coordinator


def fan_with(**changes: Any) -> AmbientikaFan:
    """Return a fan whose unit has the given status values."""
    coordinator = coordinator_with_status()
    device_data = coordinator.data.devices[SERIAL]
    coordinator.data.devices[SERIAL] = replace(
        device_data, status=replace(device_data.status, **changes)
    )
    return AmbientikaFan(coordinator, SERIAL)


@pytest.mark.parametrize("turbo", [False, True])
def test_every_reported_percentage_writes_the_same_speed_back(turbo: bool) -> None:
    """The slider sends the percentage the entity reports for a step."""
    fan = fan_with(turbo_available=turbo)
    if not turbo:
        fan.coordinator.data.feature_flags.clear()
    for speed in fan._writable_speeds:
        fan.coordinator.data.devices[SERIAL] = replace(
            fan.coordinator.data.devices[SERIAL],
            status=replace(
                fan.coordinator.data.devices[SERIAL].status, fan_speed=speed
            ),
        )
        assert fan._speed_for_percentage(fan.percentage) == speed


async def test_turn_on_with_zero_percent_turns_off() -> None:
    """Home Assistant treats a speed of 0 percent as off."""
    fan = fan_with(operating_mode="Auto")
    await fan.async_turn_on(percentage=0)
    fan.coordinator.async_write_state.assert_awaited_once_with(
        SERIAL, operating_mode="Off"
    )


def test_turn_on_with_a_speed_keeps_a_last_mode_that_takes_one() -> None:
    """A speed request from Off returns to the last mode if it has a speed."""
    assert turn_on_mode("Off", "Intake", "Diamond", with_speed=True) == "Intake"
    assert turn_on_mode("Off", "Auto", "Diamond", with_speed=True) == (
        "ManualHeatRecovery"
    )


async def test_setting_error_names_the_mode_readably(hass) -> None:
    """The message uses the names of the entity options, not API identifiers."""
    coordinator, _api = write_coordinator(hass, OFF_STATUS)
    with pytest.raises(ServiceValidationError) as error:
        await coordinator.async_write_state(
            MASTER, operating_mode="TimedExpulsion", fan_speed="High"
        )
    placeholders = error.value.translation_placeholders
    assert placeholders == {"setting": "fan speed", "mode": "timed extraction"}


async def test_turn_on_after_a_quick_off_returns_to_the_mode_before(hass) -> None:
    """The cloud updates its last mode late: the integration remembers it."""
    coordinator, api = write_coordinator(
        hass, replace(OFF_STATUS, operating_mode="Auto", last_operating_mode=None)
    )
    api.async_device_status.return_value = packet(operatingMode="Off")
    await coordinator.async_write_state(MASTER, operating_mode="Off")
    status = coordinator.data.devices[MASTER].status
    assert status.operating_mode == "Off"
    assert status.last_operating_mode == "Auto"
