"""Controls of fan and climate: locks, speed requests and translated errors."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from custom_components.ambientika_ventilation.climate import AmbientikaClimate
from custom_components.ambientika_ventilation.const import DOMAIN
from custom_components.ambientika_ventilation.fan import AmbientikaFan
from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.components.fan import FanEntityFeature
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.translation import async_get_translations

from .test_local_wiring import cloud  # noqa: F401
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


# --- O3: setting and mode names in the error texts are translated -------------

LANGUAGE_FILES = sorted(
    (Path(__file__).parents[1] / "custom_components/ambientika_ventilation").glob(
        "translations/*.json"
    )
)
SETTING_KEYS = (
    "setting_unavailable_fan_speed",
    "setting_unavailable_humidity_level",
    "setting_unavailable_light_sensor_level",
)


def test_every_language_translates_the_setting_errors() -> None:
    """Each setting has its own message, with the mode placeholder, in 25 languages."""
    assert len(LANGUAGE_FILES) == 25
    english = json.loads(
        LANGUAGE_FILES[0].parent.parent.joinpath("strings.json").read_text("utf-8")
    )
    for path in LANGUAGE_FILES:
        exceptions = json.loads(path.read_text("utf-8"))["exceptions"]
        assert "setting_unavailable" not in exceptions, path.name
        for key in SETTING_KEYS:
            message = exceptions[key]["message"]
            assert "{mode}" in message and "{setting}" not in message, (path.name, key)
            if path.stem != "en":
                assert message != english["exceptions"][key]["message"], (
                    path.name,
                    key,
                )
        assert len({exceptions[key]["message"] for key in SETTING_KEYS}) == 3


@pytest.mark.parametrize(
    ("field", "key"),
    [
        ("fan_speed", "setting_unavailable_fan_speed"),
        ("humidity_level", "setting_unavailable_humidity_level"),
        ("light_sensor_level", "setting_unavailable_light_sensor_level"),
    ],
)
async def test_setting_error_has_a_key_per_setting(hass, field: str, key: str) -> None:
    coordinator, _api = write_coordinator(
        hass, replace(OFF_STATUS, operating_mode="Night")
    )
    value = {
        "fan_speed": "High",
        "humidity_level": "Moist",
        "light_sensor_level": "High",
    }
    with pytest.raises(ServiceValidationError) as error:
        await coordinator.async_write_state(MASTER, **{field: value[field]})

    assert error.value.translation_key == key
    assert error.value.translation_placeholders == {"mode": "night"}


async def test_mode_name_in_the_error_follows_the_language(hass) -> None:
    """The mode is named as the select option is in the system language."""
    await async_get_translations(hass, "de", "entity", {DOMAIN})
    hass.config.language = "de"
    coordinator, _api = write_coordinator(
        hass, replace(OFF_STATUS, operating_mode="ManualHeatRecovery")
    )
    with pytest.raises(ServiceValidationError) as error:
        await coordinator.async_write_state(MASTER, humidity_level="Moist")

    assert error.value.translation_placeholders == {"mode": "Wärmerückgewinnung"}


# --- O5: a local frame feeds the "mode before off" tracking -------------------


async def test_local_frame_remembers_the_running_mode_for_the_next_off(
    hass,
    cloud,  # noqa: F811
) -> None:
    """A running unit seen by UDP keeps its mode as the one to restore."""
    from .test_local_wiring import MASTER as UNIT
    from .test_local_wiring import frames, setup_entry

    entry = await setup_entry(hass)
    runtime = entry.runtime_data
    coordinator = runtime.coordinator
    running = coordinator.data.devices[UNIT].status
    assert running.operating_mode == "ManualHeatRecovery"

    frames(runtime)
    await hass.async_block_till_done()

    # The cloud later shows the unit off, with a stale last mode and without
    # having seen the running status as the previous one.
    off = replace(running, operating_mode="Off", last_operating_mode="Auto")
    shown = coordinator._track_mode_before_off(UNIT, off, off)
    assert shown.last_operating_mode == "ManualHeatRecovery"


async def test_idle_local_frame_remembers_nothing(hass, cloud) -> None:  # noqa: F811
    """Only moving air proves the mode; an idle frame says nothing."""
    from custom_components.ambientika_ventilation.local.models import (
        Coupling,
        Direction,
        LocalSpeed,
    )

    from .test_local_wiring import MASTER as UNIT
    from .test_local_wiring import frames, setup_entry

    entry = await setup_entry(hass)
    runtime = entry.runtime_data
    running = runtime.coordinator.data.devices[UNIT].status

    frames(
        runtime,
        coupling=Coupling.IDLE,
        direction=Direction.STOPPED,
        speed=LocalSpeed.HIGH,
    )
    await hass.async_block_till_done()

    off = replace(running, operating_mode="Off", last_operating_mode="Auto")
    assert runtime.coordinator._track_mode_before_off(UNIT, off, off) is off
