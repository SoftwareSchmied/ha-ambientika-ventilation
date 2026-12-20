"""Controls of fan and climate: locks, speed requests and translated errors."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import MagicMock

import pytest
from custom_components.ambientika_ventilation.climate import AmbientikaClimate
from custom_components.ambientika_ventilation.fan import AmbientikaFan
from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.components.fan import FanEntityFeature
from homeassistant.exceptions import ServiceValidationError

from .test_offline_readback import MASTER, OFF_STATUS
from .test_resilience import sent, write_coordinator

ON_STATUS = replace(OFF_STATUS, operating_mode="Auto", fan_speed="Low")


def climate_of(coordinator) -> AmbientikaClimate:
    analytics = MagicMock()
    analytics.values.return_value = {}
    return AmbientikaClimate(coordinator, analytics, MASTER)


# --- O1: a lock keeps the features and names itself ---------------------------


@pytest.mark.parametrize(
    ("changes", "lock"),
    [
        ({"filter_status": "Bad"}, "filter"),
        ({"schedule_state": "On"}, "schedule"),
    ],
)
async def test_locked_controls_keep_their_features_and_raise_the_lock_error(
    hass, changes: dict[str, str], lock: str
) -> None:
    """The entity services reach our translated error, not the generic one."""
    status = replace(ON_STATUS, operating_mode="ManualHeatRecovery", **changes)
    coordinator, _api = write_coordinator(hass, status)
    fan = AmbientikaFan(coordinator, MASTER)
    climate = climate_of(coordinator)

    assert fan.supported_features & FanEntityFeature.TURN_OFF
    assert fan.supported_features & FanEntityFeature.TURN_ON
    assert fan.supported_features & FanEntityFeature.SET_SPEED
    assert climate.supported_features & ClimateEntityFeature.TURN_OFF
    assert climate.supported_features & ClimateEntityFeature.PRESET_MODE
    assert fan.extra_state_attributes == {"controls_locked_by": lock}
    assert climate.extra_state_attributes == {"controls_locked_by": lock}

    for call in (
        fan.async_turn_off(),
        fan.async_turn_on(),
        fan.async_set_percentage(100),
        fan.async_set_preset_mode("night"),
        climate.async_turn_off(),
        climate.async_set_preset_mode("auto"),
    ):
        with pytest.raises(ServiceValidationError) as error:
            await call
        assert error.value.translation_key == f"controls_locked_{lock}"


async def test_unlocked_units_name_no_lock(hass) -> None:
    coordinator, _api = write_coordinator(hass, ON_STATUS)

    assert AmbientikaFan(coordinator, MASTER).extra_state_attributes is None
    assert climate_of(coordinator).extra_state_attributes is None


# --- O2 and F07: a speed request switches to a mode that takes a speed --------


@pytest.mark.parametrize(
    ("mode", "last", "written_mode"),
    [
        ("Auto", None, "ManualHeatRecovery"),
        ("Night", "Intake", "ManualHeatRecovery"),
        ("Off", "Intake", "Intake"),
        ("Off", "Auto", "ManualHeatRecovery"),
        ("Off", None, "ManualHeatRecovery"),
    ],
)
async def test_set_percentage_switches_mode_like_turn_on(
    hass, mode: str, last: str | None, written_mode: str
) -> None:
    """set_percentage and turn_on(percentage) write the same mode and speed."""
    coordinator, api = write_coordinator(
        hass, replace(OFF_STATUS, operating_mode=mode, last_operating_mode=last)
    )
    fan = AmbientikaFan(coordinator, MASTER)
    await fan.async_set_percentage(100)
    by_percentage = sent(api)

    api.async_change_mode.reset_mock()
    coordinator.data.devices[MASTER] = replace(
        coordinator.data.devices[MASTER],
        status=replace(OFF_STATUS, operating_mode=mode, last_operating_mode=last),
    )
    await fan.async_turn_on(percentage=100)

    assert by_percentage == sent(api)
    assert by_percentage["operating_mode"] == written_mode
    assert by_percentage["fan_speed"] == "High"


async def test_set_percentage_keeps_the_mode_when_it_takes_a_speed(hass) -> None:
    coordinator, api = write_coordinator(
        hass, replace(ON_STATUS, operating_mode="Intake", fan_speed="Low")
    )
    await AmbientikaFan(coordinator, MASTER).async_set_percentage(100)

    assert sent(api)["operating_mode"] == "Intake"
    assert sent(api)["fan_speed"] == "High"
