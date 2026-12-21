# ruff: noqa: B023
"""Battery T2: fan, climate, select and switch entities against the written rules."""

from __future__ import annotations

import random
from typing import Any
from unittest.mock import MagicMock

import pytest
from custom_components.ambientika_ventilation.climate import (
    AmbientikaClimate,
    humidity_level_for_percent,
)
from custom_components.ambientika_ventilation.fan import (
    SET_STATE_SCHEMA,
    AmbientikaFan,
)
from custom_components.ambientika_ventilation.select import SELECTS, AmbientikaSelect
from custom_components.ambientika_ventilation.switch import AmbientikaScheduleSwitch
from homeassistant.components.climate import HVACMode
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .battery_write_helpers import (
    ALL_MODES,
    GEMINI_MODES,
    SERIAL,
    build,
    fuzz_iterations,
    fuzz_seed,
    make_status,
    payload_violations,
)

FLAGS_TURBO = {"turboMode": True}


def climate_of(coordinator) -> AmbientikaClimate:
    analytics = MagicMock()
    analytics.values.return_value = {}
    return AmbientikaClimate(coordinator, analytics, SERIAL)


def select_of(coordinator, key: str) -> AmbientikaSelect:
    return AmbientikaSelect(
        coordinator, SERIAL, next(item for item in SELECTS if item.key == key)
    )


# --- climate: humidity mapping and presets ---------------------------------------


def test_humidity_percent_maps_to_the_nearest_level_tie_to_the_drier() -> None:
    targets = {"Dry": 40, "Normal": 60, "Moist": 75}
    for tenths in range(-100, 1301):
        percent = tenths / 10
        distances = {k: abs(v - percent) for k, v in targets.items()}
        best = min(distances.values())
        candidates = [k for k, d in distances.items() if d == best]
        expected = min(candidates, key=lambda k: targets[k])
        assert humidity_level_for_percent(percent) == expected, percent


async def test_climate_humidity_request_in_every_mode(hass) -> None:
    for mode in ALL_MODES:
        coordinator, cloud = build(
            hass, make_status(operating_mode=mode, humidity_level="Normal")
        )
        climate = climate_of(coordinator)
        try:
            await climate.async_set_humidity(41)
        except ServiceValidationError as err:
            assert mode not in ("Auto", "Surveillance"), (mode, err.translation_key)
            assert err.translation_key == "setting_unavailable_humidity_level"
            assert not cloud.sent
        else:
            assert mode in ("Auto", "Surveillance"), mode
            assert cloud.sent[0]["humidity_level"] == "Dry"
        await coordinator.async_shutdown()


async def test_climate_presets_follow_the_device_family(hass) -> None:
    for device_type, modes in (("Diamond", ALL_MODES), ("Gemini", GEMINI_MODES)):
        coordinator, _cloud = build(hass, make_status(), device_type=device_type)
        climate = climate_of(coordinator)
        assert "off" not in climate.preset_modes
        assert len(climate.preset_modes) == len(modes) - 1
        if device_type == "Gemini":
            for refused in ("away", "master_slave_flow", "slave_master_flow", "off"):
                with pytest.raises(ServiceValidationError) as err:
                    await climate.async_set_preset_mode(refused)
                assert err.value.translation_key == "unsupported_select_option"
        await coordinator.async_shutdown()


async def test_climate_fan_mode_refuses_night_and_unpermitted_turbo(hass) -> None:
    coordinator, cloud = build(hass, make_status(turbo_available=True))
    climate = climate_of(coordinator)
    for refused in ("night", "turbo", "bogus", "", "LOW"):
        with pytest.raises(ServiceValidationError) as err:
            await climate.async_set_fan_mode(refused)
        assert err.value.translation_key == "unsupported_select_option"
    assert not cloud.sent
    await coordinator.async_shutdown()


async def test_climate_turbo_needs_the_unit_and_the_server_flag(hass) -> None:
    for available, flag, allowed in (
        (True, True, True),
        (True, False, False),
        (False, True, False),
        (False, False, False),
    ):
        coordinator, cloud = build(
            hass,
            make_status(turbo_available=available),
            flags={"turboMode": flag},
        )
        climate = climate_of(coordinator)
        fan = AmbientikaFan(coordinator, SERIAL)
        assert ("turbo" in climate.fan_modes) is allowed
        assert (fan.speed_count == 4) is allowed
        try:
            await climate.async_set_fan_mode("turbo")
            await fan.async_set_state(fan_speed="turbo")
        except ServiceValidationError:
            assert not allowed
        else:
            assert allowed and cloud.sent[-1]["fan_speed"] == "Turbo"
        await coordinator.async_shutdown()


async def test_climate_turn_on_and_hvac_modes(hass) -> None:
    coordinator, cloud = build(
        hass,
        make_status(operating_mode="Off", last_operating_mode="Intake"),
    )
    climate = climate_of(coordinator)
    await climate.async_set_hvac_mode(HVACMode.FAN_ONLY)
    assert cloud.sent[-1]["operating_mode"] == "Intake"
    await climate.async_set_hvac_mode(HVACMode.OFF)
    assert cloud.sent[-1]["operating_mode"] == "Off"
    # on again restores the mode it had before it went off, not heat recovery
    await climate.async_set_hvac_mode(HVACMode.FAN_ONLY)
    assert cloud.sent[-1]["operating_mode"] == "Intake"
    await coordinator.async_shutdown()


async def test_turn_on_after_off_restores_gemini_incompatible_last_mode(hass) -> None:
    """A last mode the family does not offer falls back to heat recovery."""
    for last in ("AwayHome", "MasterSlaveFlow", "SlaveMasterFlow"):
        coordinator, cloud = build(
            hass,
            make_status(operating_mode="Off", last_operating_mode=last),
            device_type="Gemini",
        )
        await AmbientikaFan(coordinator, SERIAL).async_turn_on()
        assert cloud.sent[-1]["operating_mode"] == "ManualHeatRecovery", last
        await coordinator.async_shutdown()


# --- fan: percentages -------------------------------------------------------------


@pytest.mark.parametrize("turbo", [False, True])
async def test_every_percentage_picks_a_speed_monotonically(hass, turbo: bool) -> None:
    coordinator, cloud = build(
        hass,
        make_status(operating_mode="ManualHeatRecovery", turbo_available=turbo),
        flags={"turboMode": turbo},
    )
    fan = AmbientikaFan(coordinator, SERIAL)
    order = ["Low", "Medium", "High", "Turbo"][: 4 if turbo else 3]
    last = -1
    for percentage in range(1, 101):
        speed = fan._speed_for_percentage(percentage)
        index = order.index(speed)
        assert index >= last, percentage
        last = index
    assert fan._speed_for_percentage(1) == "Low"
    assert fan._speed_for_percentage(100) == order[-1]
    for bad in (-1, 101, 1000, -100):
        with pytest.raises(ServiceValidationError) as err:
            await fan.async_set_percentage(bad)
        assert err.value.translation_key == "invalid_fan_percentage"
    assert not cloud.sent
    await coordinator.async_shutdown()


async def test_fan_zero_percentage_turns_off_everywhere(hass) -> None:
    for mode in ALL_MODES:
        coordinator, cloud = build(hass, make_status(operating_mode=mode))
        fan = AmbientikaFan(coordinator, SERIAL)
        await fan.async_set_percentage(0)
        await fan.async_turn_on(percentage=0)
        assert [item["operating_mode"] for item in cloud.sent] == ["Off", "Off"]
        await coordinator.async_shutdown()


async def test_fan_preset_only_night(hass) -> None:
    coordinator, cloud = build(hass, make_status(operating_mode="Off"))
    fan = AmbientikaFan(coordinator, SERIAL)
    for bad in ("Night", "away", "", "off"):
        with pytest.raises(ServiceValidationError) as err:
            await fan.async_set_preset_mode(bad)
        assert err.value.translation_key == "unsupported_preset_mode"
    await fan.async_set_preset_mode("night")
    assert cloud.sent == [{**cloud.sent[0], "operating_mode": "Night"}]
    assert cloud.sent[0]["fan_speed"] in ("Low", "Medium", "High")
    await coordinator.async_shutdown()


# --- set_state: schema and refusal text ------------------------------------------


async def test_set_state_schema_translates_bad_options(hass) -> None:
    for field, bad in (
        ("operating_mode", "Smart"),
        ("operating_mode", "turbo"),
        ("fan_speed", "night"),
        ("humidity_level", "wet"),
        ("light_sensor_level", "not_available"),
        ("light_sensor_level", "NotAvailable"),
    ):
        with pytest.raises(ServiceValidationError) as err:
            SET_STATE_SCHEMA({field: bad})
        assert err.value.translation_key == "unsupported_select_option"
        assert err.value.translation_placeholders == {"option": bad}
    for junk in (None, 5, ["low"], {"a": 1}, True):
        try:
            SET_STATE_SCHEMA({"fan_speed": junk})
        except ServiceValidationError as err:
            assert err.translation_key == "unsupported_select_option"
        except Exception as err:  # vol.Invalid is acceptable for non-strings
            assert type(err).__name__ in ("Invalid", "MultipleInvalid"), repr(err)
        else:
            raise AssertionError(f"accepted {junk!r}")


async def test_set_state_empty_and_all_fields(hass) -> None:
    coordinator, cloud = build(hass, make_status(operating_mode="Auto"))
    fan = AmbientikaFan(coordinator, SERIAL)
    with pytest.raises(ServiceValidationError) as err:
        await fan.async_set_state()
    assert err.value.translation_key == "set_state_empty"
    # every field together is only valid where the mode takes all of them
    with pytest.raises(ServiceValidationError):
        await fan.async_set_state(
            operating_mode="heat_recovery",
            fan_speed="high",
            humidity_level="dry",
            light_sensor_level="off",
        )
    await fan.async_set_state(
        operating_mode="auto", humidity_level="dry", light_sensor_level="off"
    )
    assert (cloud.sent[-1]["humidity_level"], cloud.sent[-1]["light_sensor_level"]) == (
        "Dry",
        "Off",
    )
    await coordinator.async_shutdown()


# --- selects ----------------------------------------------------------------------


async def test_select_options_and_unknown_current_values(hass) -> None:
    for device_type, modes in (("Diamond", ALL_MODES), ("Gemini", GEMINI_MODES)):
        coordinator, _cloud = build(
            hass, make_status(operating_mode="Turbo"), device_type=device_type
        )
        mode_select = select_of(coordinator, "operating_mode")
        assert len(mode_select.options) == len(modes)
        assert mode_select.current_option is None
        assert mode_select.extra_state_attributes == {"raw_value": "Turbo"}
        await coordinator.async_shutdown()


async def test_select_refuses_options_of_other_families(hass) -> None:
    coordinator, cloud = build(
        hass, make_status(operating_mode="Auto"), device_type="Gemini"
    )
    mode_select = select_of(coordinator, "operating_mode")
    for option in ("away", "master_slave_flow", "slave_master_flow", "Auto", "", "x"):
        with pytest.raises(ServiceValidationError) as err:
            await mode_select.async_select_option(option)
        assert err.value.translation_key == "unsupported_select_option"
    assert not cloud.sent
    await coordinator.async_shutdown()


# --- switch -----------------------------------------------------------------------


async def test_schedule_switch_keeps_every_other_setting(hass) -> None:
    status = make_status(
        operating_mode="Intake",
        fan_speed="High",
        humidity_level="Moist",
        light_sensor_level="Medium",
        schedule_state="Off",
    )
    coordinator, cloud = build(hass, status)
    switch = AmbientikaScheduleSwitch(coordinator, SERIAL)
    await switch.async_turn_on()
    sent = cloud.sent[-1]
    assert sent["schedule_mode"] is True
    assert (
        sent["operating_mode"],
        sent["fan_speed"],
        sent["humidity_level"],
        sent["light_sensor_level"],
    ) == ("Intake", "High", "Moist", "Medium")
    await switch.async_turn_off()
    assert cloud.sent[-1]["schedule_mode"] is False
    await coordinator.async_shutdown()


async def test_schedule_switch_unsupported_unit_is_refused(hass) -> None:
    for state in (None, "NotAvailable"):
        coordinator, cloud = build(hass, make_status(schedule_state=state))
        switch = AmbientikaScheduleSwitch(coordinator, SERIAL)
        for call in (switch.async_turn_on(), switch.async_turn_off()):
            with pytest.raises(ServiceValidationError) as err:
                await call
            assert err.value.translation_key == "schedule_unsupported"
        assert not cloud.sent
        await coordinator.async_shutdown()


async def test_locks_allow_only_the_documented_exits(hass) -> None:
    """Schedule off and filter reset stay available under both locks."""
    coordinator, cloud = build(
        hass, make_status(schedule_state="On", filter_status="Bad")
    )
    switch = AmbientikaScheduleSwitch(coordinator, SERIAL)
    await switch.async_turn_off()
    assert cloud.sent[-1]["schedule_mode"] is False
    await coordinator.async_reset_filter(SERIAL)
    assert cloud.reset_calls == 1
    await coordinator.async_shutdown()


# --- monkey: random entity calls on random states --------------------------------


async def test_entity_monkey(hass) -> None:
    rng = random.Random(fuzz_seed(7771))
    rejected = sent = 0
    for _ in range(fuzz_iterations(250)):
        device_type = rng.choice(["Diamond", "Gemini"])
        modes = GEMINI_MODES if device_type == "Gemini" else ALL_MODES
        status = make_status(
            operating_mode=rng.choice(modes),
            fan_speed=rng.choice(("Low", "Medium", "High", "Night", "Turbo", None)),
            humidity_level=rng.choice(("Dry", "Normal", "Moist")),
            light_sensor_level=rng.choice(("Off", "Low", "Medium", "NotAvailable")),
            last_operating_mode=rng.choice((*modes, None)),
            filter_status=rng.choice(("Good", "Good", "Medium", "Bad")),
            schedule_state=rng.choice(("Off", "Off", "On", "NotAvailable")),
            turbo_available=rng.random() < 0.6,
        )
        flags = {"turboMode": rng.random() < 0.6}
        coordinator, cloud = build(hass, status, device_type=device_type, flags=flags)
        fan = AmbientikaFan(coordinator, SERIAL)
        climate = climate_of(coordinator)
        switch = AmbientikaScheduleSwitch(coordinator, SERIAL)
        pool: list[Any] = [
            lambda: fan.async_turn_on(),
            lambda: fan.async_turn_on(percentage=rng.randint(0, 100)),
            lambda: fan.async_turn_off(),
            lambda: fan.async_set_percentage(rng.randint(-5, 105)),
            lambda: fan.async_set_preset_mode(rng.choice(["night", "x"])),
            lambda: fan.async_set_state(
                **{
                    k: rng.choice(v)
                    for k, v in (
                        ("operating_mode", ["auto", "night", "intake", "off", "away"]),
                        ("fan_speed", ["low", "high", "turbo"]),
                        ("humidity_level", ["dry", "moist"]),
                        ("light_sensor_level", ["off", "medium"]),
                    )
                    if rng.random() < 0.4
                }
            ),
            lambda: climate.async_turn_on(),
            lambda: climate.async_turn_off(),
            lambda: climate.async_set_preset_mode(
                rng.choice(["smart", "night", "off"])
            ),
            lambda: climate.async_set_fan_mode(rng.choice(["low", "turbo", "night"])),
            lambda: climate.async_set_humidity(rng.randint(0, 100)),
            lambda: switch.async_turn_on(),
            lambda: switch.async_turn_off(),
            lambda: select_of(coordinator, "operating_mode").async_select_option(
                rng.choice(["smart", "away", "slave_master_flow", "off"])
            ),
            lambda: select_of(coordinator, "humidity_level").async_select_option(
                rng.choice(["dry", "moist", "x"])
            ),
            lambda: select_of(coordinator, "light_sensor_level").async_select_option(
                rng.choice(["off", "low", "medium", "not_available"])
            ),
        ]
        for _step in range(rng.randint(1, 4)):
            before = coordinator.data.devices[SERIAL].status
            count = len(cloud.sent)
            try:
                await rng.choice(pool)()
            except ServiceValidationError as err:
                assert err.translation_key, "untranslated validation error"
                assert len(cloud.sent) == count
                rejected += 1
                continue
            except HomeAssistantError as err:
                raise AssertionError(f"generic error {err!r}") from err
            for payload in cloud.sent[count:]:
                sent += 1
                if before.filter_status == "Bad" or before.schedule_state == "On":
                    # under a lock only an exit (schedule off) may be sent
                    assert payload["operating_mode"] == before.operating_mode, (
                        before,
                        payload,
                    )
                bad = payload_violations(
                    payload,
                    device_type=device_type,
                    before=before,
                    requested={},
                    turbo_allowed=bool(
                        before.turbo_available and flags.get("turboMode")
                    ),
                )
                assert not bad, (before, payload, bad)
        await coordinator.async_shutdown()
    assert sent and rejected
