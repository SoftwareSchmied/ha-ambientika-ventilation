"""Behaviour of the user controls: fan percentages, turn-on and error texts."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from custom_components.ambientika_ventilation.const import (
    CONF_USER_ID,
    CONF_VARIANTS_ENABLED,
    DOMAIN,
    turn_on_mode,
)
from custom_components.ambientika_ventilation.fan import AmbientikaFan
from homeassistant import config_entries
from homeassistant.exceptions import ServiceValidationError

from .ha_testing import MockConfigEntry
from .test_calendar import make_entity, slot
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
    assert error.value.translation_key == "setting_unavailable_fan_speed"
    assert placeholders == {"mode": "timed extraction"}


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


@pytest.mark.parametrize("source", ["reauth", "reconfigure"])
async def test_new_credentials_keep_the_remembered_variant_entities(
    hass, source: str
) -> None:
    """Replacing the credentials must not forget what the integration enabled."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="ambientika_ventilation_42",
        data={
            "username": "a@example.com",
            "password": "old",
            CONF_USER_ID: 42,
            CONF_VARIANTS_ENABLED: ["AABB_temperature_cloud"],
        },
    )
    entry.add_to_hass(hass)
    new_data = {"username": "a@example.com", "password": "new", CONF_USER_ID: 42}
    with (
        patch(
            "custom_components.ambientika_ventilation.config_flow._validate_input",
            return_value=new_data,
        ),
        patch(
            "custom_components.ambientika_ventilation.async_setup_entry",
            new=AsyncMock(return_value=True),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={
                "source": getattr(config_entries, f"SOURCE_{source.upper()}"),
                "entry_id": entry.entry_id,
            },
        )
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {"username": "a@example.com", "password": "new"}
        )
        await hass.async_block_till_done()

    assert entry.data["password"] == "new"
    assert entry.data[CONF_VARIANTS_ENABLED] == ["AABB_temperature_cloud"]


async def test_editing_a_slot_title_does_not_resend_a_speed_the_cloud_never_takes() -> (
    None
):
    """The description lists every field; unchanged values are not a change."""
    from custom_components.ambientika_ventilation.schedule import event_description

    stored = slot(5, fan_speed="Night")
    entity, coordinator = make_entity((stored,))
    description = event_description(stored).replace("heat_recovery", "intake")
    await entity.async_update_event("5", {"description": description})
    kwargs = coordinator.async_update_time_slot.await_args.kwargs
    assert "fan_speed" not in kwargs
    assert kwargs["operating_mode"] == "Intake"


def test_turn_on_from_the_retired_turbo_mode_falls_back_like_off() -> None:
    """The report-only Turbo mode is no target: the last user mode comes back."""
    assert turn_on_mode("Turbo", "Intake", "Diamond") == "Intake"
    assert turn_on_mode("Turbo", None, "Diamond") == "ManualHeatRecovery"
