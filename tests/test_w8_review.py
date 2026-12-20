"""Final review fixes: filtered read-backs, protection, option pages, pruning."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from custom_components.ambientika_ventilation.const import DOMAIN
from custom_components.ambientika_ventilation.models import (
    AmbientikaDevice,
    parse_status,
)
from custom_components.ambientika_ventilation.neuracell import (
    Hold,
    NeuraCellConfig,
    NeuraCellController,
    UnitState,
    writable_fan,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .options_helpers import open_page
from .test_resilience import MASTER, write_coordinator
from .test_schedule_coordinator import SERIAL, build

BASE = {
    "deviceSerialNumber": MASTER,
    "operatingMode": "ManualHeatRecovery",
    "fanSpeed": "Medium",
    "humidityLevel": "Normal",
    "lightSensorLevel": "Low",
    "temperature": 21,
    "humidity": 60,
}


def status(**fields: Any):
    return parse_status({**BASE, **fields}, MASTER)


# --- 1. read-backs go through the plausibility filter ------------------------


async def test_read_back_status_is_filtered(hass) -> None:
    coordinator, api = write_coordinator(hass, status())
    coordinator._filter_status(MASTER, status())  # a plausible reading first
    api.async_device_status.return_value = {**BASE, "humidity": 6}

    latest, matched = await coordinator._async_read_back(MASTER, lambda s: True)

    assert matched
    assert latest is not None
    assert latest.humidity == 60  # the lone dry reading is held back
    assert latest.humidity_raw == 6
    assert latest.plausibility_checked is True


async def test_a_raw_status_is_never_carried_over_unfiltered(hass) -> None:
    coordinator, _api = write_coordinator(hass, status())
    coordinator._filter_status(MASTER, status())
    raw = status(humidity=6)
    assert raw.plausibility_checked is False

    result = coordinator._filter_readings({MASTER: raw})

    assert result[MASTER].humidity == 60
    assert result[MASTER].plausibility_checked is True
    # A filtered status is carried over as it is.
    again = coordinator._filter_readings({MASTER: result[MASTER]})
    assert again[MASTER] is result[MASTER]


# --- 2 and 3. protection and queued or invalid writes ------------------------


class FakeProtection:
    """The NeuraCell-X hook on top of a real controller."""

    def __init__(self) -> None:
        self.controller = NeuraCellController(NeuraCellConfig(), 0.0)

    def hold(self) -> None:
        self.controller.holds[MASTER] = Hold("ManualHeatRecovery", "Medium", "Normal")

    def held_baseline(self, serial):
        return self.controller.held_baseline(serial)

    def defer_write(self, serial, fields):
        return self.controller.defer_write(serial, fields)


async def test_queued_write_is_held_back_when_protection_engages(hass) -> None:
    coordinator, api = write_coordinator(hass, status())
    coordinator.command_coalesce_delay = 0.05
    protection = FakeProtection()
    coordinator.protection = protection  # type: ignore[assignment]

    task = asyncio.create_task(
        coordinator.async_write_state(MASTER, operating_mode="Night")
    )
    await asyncio.sleep(0)
    protection.hold()  # protection engages while the write waits
    await task

    api.async_change_mode.assert_not_called()
    assert protection.controller.holds[MASTER].mode == "Night"


async def test_write_waiting_for_the_lock_is_held_back(hass) -> None:
    coordinator, api = write_coordinator(hass, status())
    protection = FakeProtection()
    coordinator.protection = protection  # type: ignore[assignment]
    result = await _run_locked(coordinator, protection)
    assert result is False
    api.async_change_mode.assert_not_called()


async def _run_locked(coordinator, protection):
    async with coordinator._write_lock(MASTER):
        task = asyncio.create_task(
            coordinator._async_execute_write(MASTER, {"fan_speed": "High"})
        )
        await asyncio.sleep(0)
        protection.hold()
    return await task


async def test_partly_held_write_still_sends_the_rest(hass) -> None:
    coordinator, api = write_coordinator(hass, status(isscheduled="Off"))
    api.async_device_status.return_value = BASE
    protection = FakeProtection()
    protection.hold()
    coordinator.protection = protection  # type: ignore[assignment]

    await coordinator.async_write_state(MASTER, fan_speed="High", schedule_mode=True)

    assert protection.controller.holds[MASTER].fan_speed == "High"
    assert api.async_change_mode.await_args.kwargs["schedule_mode"] is True

    # Nothing is held back when the rest is not valid.
    api.async_change_mode.reset_mock()
    with pytest.raises(ServiceValidationError):
        await coordinator.async_write_state(
            MASTER, fan_speed="Low", light_sensor_level="High"
        )
    assert protection.controller.holds[MASTER].fan_speed == "High"
    api.async_change_mode.assert_not_called()


async def test_invalid_deferred_change_raises_the_normal_error(hass) -> None:
    coordinator, api = write_coordinator(hass, status())
    protection = FakeProtection()
    protection.hold()
    coordinator.protection = protection  # type: ignore[assignment]

    with pytest.raises(ServiceValidationError) as error:
        await coordinator.async_write_state(MASTER, operating_mode="NoSuchMode")
    assert error.value.translation_key == "unsupported_operating_mode"
    # The baseline mode has no fan speed: the same error as without protection.
    protection.controller.holds[MASTER].mode = "Off"
    with pytest.raises(ServiceValidationError) as error:
        await coordinator.async_write_state(MASTER, fan_speed="High")
    assert error.value.translation_key == "setting_unavailable"
    assert protection.controller.holds[MASTER].fan_speed == "Medium"
    api.async_change_mode.assert_not_called()


async def test_valid_deferred_change_ignores_the_locks(hass) -> None:
    coordinator, api = write_coordinator(hass, status(filterStatus="Bad"))
    protection = FakeProtection()
    protection.hold()
    coordinator.protection = protection  # type: ignore[assignment]

    await coordinator.async_write_state(MASTER, fan_speed="High")

    assert protection.controller.holds[MASTER].fan_speed == "High"
    api.async_change_mode.assert_not_called()


async def test_deferred_change_is_logged_once_per_hold(
    hass, caplog: pytest.LogCaptureFixture
) -> None:
    from custom_components.ambientika_ventilation.neuracell_ha import (
        NeuraCellManager,
    )

    coordinator, _api = write_coordinator(hass, status())
    manager = NeuraCellManager.__new__(NeuraCellManager)
    manager.controller = NeuraCellController(NeuraCellConfig(), 0.0)
    manager.controller.holds[MASTER] = Hold("ManualHeatRecovery", "Medium", "Normal")
    manager._schedule = MagicMock()  # type: ignore[method-assign]
    del coordinator
    with caplog.at_level(logging.INFO):
        assert manager.defer_write(MASTER, {"fan_speed": "High"})
        assert manager.defer_write(MASTER, {"fan_speed": "Low"})
    messages = [r for r in caplog.records if "held until protection ends" in r.message]
    assert len(messages) == 1
    assert manager.held_baseline(MASTER)["fan_speed"] == "Low"
    assert manager.held_baseline("other") is None
    assert not manager.defer_write("other", {"fan_speed": "Low"})


# --- 4. dew-point page keeps the unit selection --------------------------------

DATA = {"username": "u", "password": "p"}


async def test_dewpoint_page_aborts_when_the_entry_is_not_loaded(hass) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=DATA,
        options={
            "dewpoint_block_entity": "binary_sensor.b",
            "dewpoint_block_devices": [MASTER],
        },
    )
    entry.add_to_hass(hass)
    result = await open_page(hass, entry.entry_id, "dewpoint")
    assert result["type"] == "abort"
    assert result["reason"] == "entry_not_loaded"


async def test_dewpoint_page_keeps_a_selection_it_did_not_offer(hass) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=DATA,
        options={"dewpoint_block_devices": [MASTER]},
    )
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace()
    with patch(
        "custom_components.ambientika_ventilation.config_flow."
        "AmbientikaOptionsFlow._unit_labels",
        return_value={},
    ):
        result = await open_page(hass, entry.entry_id, "dewpoint")
        assert result["step_id"] == "dewpoint"
        with patch.object(hass.config_entries, "async_schedule_reload"):
            await hass.config_entries.options.async_configure(
                result["flow_id"], {"dewpoint_block_entity": "binary_sensor.b"}
            )
    assert entry.options["dewpoint_block_devices"] == [MASTER]
    assert entry.options["dewpoint_block_entity"] == "binary_sensor.b"


# --- 5. fan speeds that cannot be written --------------------------------------


@pytest.mark.parametrize(
    ("speed", "turbo", "expected"),
    [
        ("Low", False, "Low"),
        ("Night", True, None),
        ("Standby", True, None),
        ("Turbo", False, None),
        ("Turbo", True, "Turbo"),
        (None, True, None),
    ],
)
def test_writable_fan(speed, turbo, expected) -> None:
    assert writable_fan(speed, turbo) == expected


def test_baseline_and_restore_do_not_wait_for_a_speed_that_cannot_be_written() -> None:
    controller = NeuraCellController(
        NeuraCellConfig(radon_sources=("sensor.radon",)), 0.0
    )
    night = UnitState(MASTER, "Auto", "Night", "Normal")
    controller.update_radon_value("sensor.radon", 400, 1000.0)
    controller.plan(1000.0, {MASTER: night})
    hold = controller.holds[MASTER]
    assert hold.fan_speed is None

    controller.update_radon_value("sensor.radon", 100, 1100.0)
    command = controller.plan(1101.0, {MASTER: replace(night, mode="Intake")})[0]
    assert command.kind == "restore"
    assert command.fan_speed is None
    # The unit is back in its mode but still shows Night: that is confirmed.
    controller.command_done(command, 1101.0, ok=True)
    assert controller.plan(1130.0, {MASTER: night}) == []
    assert controller.holds == {}


def test_turbo_without_permission_is_not_a_baseline_speed() -> None:
    controller = NeuraCellController(
        NeuraCellConfig(radon_sources=("sensor.radon",)), 0.0
    )
    controller.update_radon_value("sensor.radon", 400, 1000.0)
    controller.plan(1000.0, {MASTER: UnitState(MASTER, "Auto", "Turbo", "Normal")})
    assert controller.holds[MASTER].fan_speed is None
    controller.plan(
        1001.0,
        {MASTER: UnitState(MASTER, "Auto", "Turbo", "Normal", turbo_available=True)},
    )
    controller.holds.clear()
    controller.plan(
        1002.0,
        {MASTER: UnitState(MASTER, "Auto", "Turbo", "Normal", turbo_available=True)},
    )
    assert controller.holds[MASTER].fan_speed == "Turbo"


def test_stored_baseline_speed_is_normalised() -> None:
    controller = NeuraCellController(NeuraCellConfig(), 0.0)
    controller.load(
        {
            "holds": {
                MASTER: {
                    "mode": "Auto",
                    "fan_speed": "Night",
                    "humidity_level": "Normal",
                    "saved_at": 100.0,
                }
            }
        },
        100.0,
    )
    assert controller.holds[MASTER].fan_speed is None


# --- 6. rename actions accept an area ------------------------------------------


async def test_rename_accepts_an_area_with_one_unit(hass) -> None:
    from custom_components.ambientika_ventilation.actions import (
        async_register_actions,
    )

    coordinator, _ = build(hass)
    entry = coordinator.config_entry
    entry.runtime_data = SimpleNamespace(coordinator=coordinator)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    coordinator.async_rename = AsyncMock(return_value="x")
    registry = dr.async_get(hass)
    area = ar.async_get(hass).async_create("Kitchen")
    unit = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, SERIAL)}
    )
    registry.async_update_device(unit.id, area_id=area.id)
    entities = er.async_get(hass)
    entities.async_get_or_create(
        "sensor", DOMAIN, "a1", config_entry=entry, device_id=unit.id
    )
    async_register_actions(hass)

    await hass.services.async_call(
        DOMAIN,
        "rename_device",
        {"area_id": area.id, "name": "Cook"},
        blocking=True,
    )
    coordinator.async_rename.assert_awaited_with(SERIAL, "device", "Cook")

    # A second unit in the same area is ambiguous for a device, one house for all.
    second = "112233445566"
    coordinator.data.devices[second] = replace(
        coordinator.data.devices[SERIAL],
        device=replace(
            coordinator.data.devices[SERIAL].device,
            serial_number=second,
            device_id=102,
        ),
    )
    other = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, second)}
    )
    registry.async_update_device(other.id, area_id=area.id)
    entities.async_get_or_create(
        "sensor", DOMAIN, "a2", config_entry=entry, device_id=other.id
    )
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            DOMAIN,
            "rename_device",
            {"area_id": area.id, "name": "Cook"},
            blocking=True,
        )
    assert error.value.translation_key == "rename_one_target"
    await hass.services.async_call(
        DOMAIN, "rename_house", {"area_id": area.id, "name": "Home"}, blocking=True
    )
    assert coordinator.async_rename.await_args.args[1:] == ("house", "Home")


# --- 7. removed units are pruned -------------------------------------------------


async def test_removed_units_lose_their_per_unit_state(hass) -> None:
    coordinator, api = write_coordinator(hass, status())
    other = "112233445566"
    for serial in (MASTER, other):
        coordinator.reading_filter.apply(serial, serial, 21, 50, 0.0)
        coordinator.failed_readings.record(
            serial, failed=True, kind="x", at=__import__("datetime").datetime.now()
        )
        coordinator.unconfirmed_modes_by_serial[serial] = 1
        coordinator._last_writable[serial] = {"fan_speed": "Low"}
        coordinator._filter_reset_status[serial] = "confirmed"
        coordinator._schedule_due.add(serial)
        coordinator._generation[serial] = 3
        coordinator.firmware_history[serial] = [{}]
    coordinator._known_devices = {
        MASTER: AmbientikaDevice(
            serial_number=MASTER, name="A", role="Master", device_id=1
        ),
        other: AmbientikaDevice(
            serial_number=other, name="B", role="Master", device_id=2
        ),
    }
    api.async_houses_info.return_value = [
        {
            "houseId": 10,
            "devices": [
                {"id": 1, "serialNumber": MASTER, "name": "A", "role": "Master"}
            ],
        }
    ]
    api.async_houses.return_value = []
    api.async_feature_flags.return_value = {}

    await coordinator._async_discover()

    assert set(coordinator.reading_filter.held_back_counts()) == {MASTER}
    assert coordinator.failed_readings.stats(other).total == 0
    assert coordinator.failed_readings.stats(MASTER).total == 1
    assert other not in coordinator.unconfirmed_modes_by_serial
    assert other not in coordinator._last_writable
    assert other not in coordinator._filter_reset_status
    assert other not in coordinator._schedule_due
    assert other not in coordinator._generation
    assert other not in coordinator.firmware_history
    assert MASTER in coordinator._last_writable
