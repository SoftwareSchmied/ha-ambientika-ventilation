"""Tests for the filter maintenance record of slave units."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from custom_components.ambientika_ventilation import async_remove_entry
from custom_components.ambientika_ventilation import (
    filter_ack as filter_ack_module,
)
from custom_components.ambientika_ventilation.analytics_manager import (
    AmbientikaAnalytics,
)
from custom_components.ambientika_ventilation.api import (
    AmbientikaApiError,
    AmbientikaAuthError,
    AmbientikaDeviceOfflineError,
    RequestMetrics,
)
from custom_components.ambientika_ventilation.binary_sensor import (
    BINARY_SENSORS,
    AmbientikaBinarySensor,
)
from custom_components.ambientika_ventilation.button import (
    AmbientikaResetFilterButton,
)
from custom_components.ambientika_ventilation.const import DOMAIN
from custom_components.ambientika_ventilation.coordinator import AmbientikaCoordinator
from custom_components.ambientika_ventilation.filter_ack import (
    FilterAcknowledgements,
    make_filter_ack_store,
)
from custom_components.ambientika_ventilation.models import (
    AmbientikaData,
    AmbientikaDevice,
    AmbientikaDeviceData,
    AmbientikaStatus,
)
from custom_components.ambientika_ventilation.sensor import SENSORS, AmbientikaSensor
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from .options_helpers import open_general

MASTER = "AABBCCDDEEFF"
SLAVE = "FFEEDDCCBBAA"
OTHER_ZONE_MASTER = "010203040506"
ON = {"slave_filter_soft_reset": True}


def status(serial: str, filter_status: str, role: str = "Master") -> AmbientikaStatus:
    return AmbientikaStatus(
        serial_number=serial,
        operating_mode="Auto",
        fan_speed="Low",
        humidity_level="Normal",
        light_sensor_level="Low",
        filter_status=filter_status,
        device_role=role,
    )


def payload(serial: str, filter_status: str) -> dict[str, Any]:
    return {
        "deviceSerialNumber": serial,
        "operatingMode": "Auto",
        "fanSpeed": "Low",
        "humidityLevel": "Normal",
        "lightSensorLevel": "Low",
        "filtersStatus": filter_status,
    }


class Clock:
    """A settable wall clock for the maintenance record."""

    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now

    def days(self, count: float) -> None:
        self.now += count * 86400.0


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(filter_ack_module, "_now", clock)
    return clock


created: list[AmbientikaCoordinator] = []


@pytest.fixture(autouse=True)
async def stop_records():
    """Cancel the expiry timers of the records a test left behind."""
    yield
    for coordinator in created:
        await coordinator.filter_acks.async_stop()
    created.clear()


def make(
    hass, reported: dict[str, str] | None = None, **options: Any
) -> tuple[AmbientikaCoordinator, AsyncMock, dict[str, str]]:
    """Return a coordinator with one zone (master and slave) and a foreign master."""
    entry = MockConfigEntry(domain=DOMAIN, data={}, options=options)
    entry.add_to_hass(hass)
    unit_values = {MASTER: "Bad", SLAVE: "Bad", **(reported or {})}
    api = AsyncMock()
    api.metrics = RequestMetrics()

    async def device_status(serial: str) -> dict[str, Any]:
        return payload(serial, unit_values[serial])

    api.async_device_status.side_effect = device_status
    coordinator = AmbientikaCoordinator(hass, entry, api)
    created.append(coordinator)
    devices = {
        MASTER: ("Master", 1),
        SLAVE: ("SlaveEqualMaster", 1),
        OTHER_ZONE_MASTER: ("Master", 2),
    }
    coordinator.data = AmbientikaData(
        devices={
            serial: AmbientikaDeviceData(
                device=AmbientikaDevice(
                    serial_number=serial,
                    name=serial,
                    role=role,
                    house_id=10,
                    zone_index=zone,
                ),
                status=status(serial, "Bad", role),
            )
            for serial, (role, zone) in devices.items()
        }
    )
    return coordinator, api, unit_values


async def finish(coordinator: AmbientikaCoordinator) -> None:
    for task in list(coordinator._filter_reset_tasks.values()):
        await task


def shown(coordinator: AmbientikaCoordinator, serial: str = SLAVE) -> str | None:
    effective = coordinator.effective_status(serial)
    return effective.filter_status if effective else None


def reported(coordinator: AmbientikaCoordinator, serial: str = SLAVE) -> str | None:
    return coordinator.data.devices[serial].status.filter_status


# --- reset path --------------------------------------------------------------


async def test_slave_reset_goes_to_the_unit_and_its_zone_master(hass, clock) -> None:
    coordinator, api, _values = make(hass)

    await coordinator.async_reset_filter(SLAVE)
    await finish(coordinator)

    sent = [call.args[0] for call in api.async_reset_filter.await_args_list]
    assert sent == [SLAVE, MASTER]


async def test_master_reset_goes_to_the_master_only(hass, clock) -> None:
    coordinator, api, values = make(hass)
    values[MASTER] = "Good"

    await coordinator.async_reset_filter(MASTER)
    await finish(coordinator)

    assert [c.args[0] for c in api.async_reset_filter.await_args_list] == [MASTER]
    assert coordinator.filter_reset_status(MASTER) == "confirmed"


async def test_slave_without_master_is_reset_alone(hass, clock) -> None:
    coordinator, api, _values = make(hass)
    coordinator.data.devices.pop(MASTER)

    await coordinator.async_reset_filter(SLAVE)
    await finish(coordinator)

    assert [c.args[0] for c in api.async_reset_filter.await_args_list] == [SLAVE]


async def test_zone_master_is_found_by_zone_id_too(hass, clock) -> None:
    coordinator, _api, _values = make(hass)
    devices = coordinator.data.devices
    for serial, zone_id in ((MASTER, 7), (SLAVE, 7)):
        devices[serial] = replace(
            devices[serial],
            device=replace(devices[serial].device, zone_index=None, zone_id=zone_id),
        )

    assert coordinator.zone_master_serial(SLAVE) == MASTER
    assert coordinator.zone_master_serial(MASTER) is None
    assert coordinator.zone_master_serial("unknown") is None


async def test_option_off_reports_the_slave_counter_as_unconfirmed(
    hass, clock, caplog
) -> None:
    caplog.set_level(logging.INFO)
    coordinator, _api, _values = make(hass)

    await coordinator.async_reset_filter(SLAVE)
    await finish(coordinator)

    assert coordinator.filter_reset_status(SLAVE) == "unconfirmed"
    assert shown(coordinator) == "Bad"
    assert not coordinator.filter_acks.has_record(SLAVE)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "cannot clear" in warnings[0].getMessage()
    assert "Switch on the option" in warnings[0].getMessage()


async def test_option_on_records_the_maintenance(hass, clock, caplog) -> None:
    caplog.set_level(logging.INFO)
    coordinator, _api, _values = make(hass, **ON)

    await coordinator.async_reset_filter(SLAVE)
    await finish(coordinator)

    assert coordinator.filter_reset_status(SLAVE) == "acknowledged"
    assert shown(coordinator) == "Good"
    assert reported(coordinator) == "Bad"
    assert coordinator.filter_acks.record(SLAVE) == {
        "acked_at": clock.now,
        "raw": "Bad",
    }
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_option_on_keeps_the_pre_reset_value_when_reading_back_fails(
    hass, clock
) -> None:
    coordinator, api, _values = make(hass, **ON)
    api.async_device_status.side_effect = AmbientikaApiError("down")

    await coordinator.async_reset_filter(SLAVE)
    await finish(coordinator)

    assert coordinator.filter_reset_status(SLAVE) == "acknowledged"
    assert coordinator.filter_acks.record(SLAVE)["raw"] == "Bad"


async def test_option_on_without_any_value_cannot_record(hass, clock, caplog) -> None:
    coordinator, api, _values = make(hass, **ON)
    api.async_device_status.side_effect = AmbientikaApiError("down")
    devices = coordinator.data.devices
    devices[SLAVE] = replace(
        devices[SLAVE], status=replace(devices[SLAVE].status, filter_status=None)
    )

    await coordinator.async_reset_filter(SLAVE)
    await finish(coordinator)

    assert coordinator.filter_reset_status(SLAVE) == "unconfirmed"
    assert "No filter value was read" in caplog.text
    assert not coordinator.filter_acks.has_record(SLAVE)


async def test_a_slave_that_really_clears_is_confirmed(hass, clock) -> None:
    coordinator, _api, values = make(hass, **ON)
    coordinator.filter_acks.write(SLAVE, "Bad")
    values[SLAVE] = "Good"

    await coordinator.async_reset_filter(SLAVE)
    await finish(coordinator)

    assert coordinator.filter_reset_status(SLAVE) == "confirmed"
    assert not coordinator.filter_acks.has_record(SLAVE)
    assert shown(coordinator) == "Good"
    assert reported(coordinator) == "Good"


async def test_zone_master_is_read_again_after_the_reset(hass, clock) -> None:
    coordinator, api, values = make(hass)
    values[MASTER] = "Good"

    await coordinator.async_reset_filter(SLAVE)
    await finish(coordinator)

    assert reported(coordinator, MASTER) == "Good"
    assert [c.args[0] for c in api.async_device_status.await_args_list][-1] == MASTER


async def test_failed_master_reread_is_tolerated(hass, clock) -> None:
    coordinator, api, _values = make(hass, **ON)
    real = api.async_device_status.side_effect

    async def flaky(serial: str) -> dict[str, Any]:
        if serial == MASTER:
            raise AmbientikaApiError("down")
        return await real(serial)

    api.async_device_status.side_effect = flaky

    await coordinator.async_reset_filter(SLAVE)
    await finish(coordinator)

    assert coordinator.filter_reset_status(SLAVE) == "acknowledged"
    assert reported(coordinator, MASTER) == "Bad"


async def test_master_reset_failure_does_not_fail_the_slave_reset(hass, clock) -> None:
    coordinator, api, _values = make(hass, **ON)
    api.async_reset_filter.side_effect = [None, AmbientikaApiError("no")]

    await coordinator.async_reset_filter(SLAVE)
    await finish(coordinator)

    assert coordinator.filter_reset_status(SLAVE) == "acknowledged"
    assert api.async_device_status.await_count == 3  # three reads of the slave


async def test_master_reset_auth_failure_starts_reauth(hass, clock) -> None:
    coordinator, api, _values = make(hass, **ON)
    api.async_reset_filter.side_effect = [None, AmbientikaAuthError("no")]
    coordinator.config_entry.async_start_reauth = MagicMock()

    await coordinator.async_reset_filter(SLAVE)
    await finish(coordinator)

    coordinator.config_entry.async_start_reauth.assert_called_once()
    assert coordinator.filter_reset_status(SLAVE) == "acknowledged"


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (AmbientikaDeviceOfflineError("off"), "device_offline"),
        (AmbientikaApiError("x"), "filter_reset_failed"),
        (AmbientikaAuthError("x"), "auth_failed"),
    ],
)
async def test_slave_reset_errors_are_reported(hass, clock, error, key) -> None:
    coordinator, api, _values = make(hass, **ON)
    api.async_reset_filter.side_effect = error
    coordinator.config_entry.async_start_reauth = MagicMock()

    with pytest.raises(Exception) as raised:
        await coordinator.async_reset_filter(SLAVE)

    assert key in str(raised.value.translation_key)
    assert api.async_reset_filter.await_count == 1
    assert coordinator.filter_reset_status(SLAVE) == "idle"
    assert not coordinator.filter_acks.has_record(SLAVE)


async def test_a_slave_without_status_or_a_notconfigured_unit_is_refused(
    hass, clock
) -> None:
    coordinator, api, _values = make(hass)
    devices = coordinator.data.devices
    devices[SLAVE] = replace(devices[SLAVE], status=None)

    with pytest.raises(ServiceValidationError):
        await coordinator.async_reset_filter(SLAVE)
    with pytest.raises(ServiceValidationError):
        await coordinator.async_reset_filter("unknown")
    api.async_reset_filter.assert_not_awaited()


# --- effective filter status -------------------------------------------------


async def test_master_never_shows_a_record(hass, clock) -> None:
    coordinator, _api, _values = make(hass, **ON)
    coordinator.filter_acks.write(MASTER, "Bad")

    assert shown(coordinator, MASTER) == "Good"  # the record would apply ...
    coordinator.filter_acks.discard(MASTER, "test")

    await coordinator.async_reset_filter(MASTER)
    await finish(coordinator)

    # ... but a master reset never writes one.
    assert coordinator.filter_reset_status(MASTER) == "unconfirmed"
    assert not coordinator.filter_acks.has_record(MASTER)
    assert shown(coordinator, MASTER) == "Bad"


async def test_acknowledgement_ends_after_the_ttl(hass, clock) -> None:
    coordinator, _api, _values = make(hass, filter_ack_ttl_days=30, **ON)
    coordinator.filter_acks.write(SLAVE, "Bad")

    clock.days(29.9)
    assert shown(coordinator) == "Good"
    clock.days(0.2)
    assert shown(coordinator) == "Bad"
    assert not coordinator.filter_acks.has_record(SLAVE)


async def test_ttl_option_is_bounded(hass, clock) -> None:
    low, _a, _v = make(hass, filter_ack_ttl_days=-5, **ON)
    high, _a, _v = make(hass, filter_ack_ttl_days=99999, **ON)
    text, _a, _v = make(hass, filter_ack_ttl_days="x", **ON)
    low.filter_acks.write(SLAVE, "Bad")
    high.filter_acks.write(SLAVE, "Bad")
    text.filter_acks.write(SLAVE, "Bad")

    clock.days(1.5)
    assert shown(low) == "Bad"  # one day at least
    clock.days(3000)
    assert shown(high) == "Good"  # ten years at most
    assert shown(text) == "Bad"  # 90 days by default


async def test_expiry_timer_wakes_the_entities(hass, clock) -> None:
    woken = MagicMock()
    acks = FilterAcknowledgements(
        hass,
        store_of(hass, "timer"),
        enabled=True,
        ttl_days=2,
        on_change=woken,
    )
    acks.write(SLAVE, "Bad")
    assert acks.effective(SLAVE, "Bad") == "Good"

    clock.days(3)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(days=3))
    await hass.async_block_till_done()

    woken.assert_called_once_with()
    assert acks.effective(SLAVE, "Bad") == "Bad"
    assert SLAVE not in acks._records
    await acks.async_stop()


@pytest.mark.parametrize("new", ["Good", "Medium"])
async def test_change_of_the_unit_value_ends_the_record(hass, clock, new) -> None:
    coordinator, _api, _values = make(hass, **ON)
    coordinator.filter_acks.write(SLAVE, "Bad")
    assert shown(coordinator) == "Good"

    coordinator._apply_status(
        SLAVE, status(SLAVE, new, "SlaveEqualMaster"), confirmed=True
    )

    assert not coordinator.filter_acks.has_record(SLAVE)
    assert shown(coordinator) == new
    assert reported(coordinator) == new


async def test_same_value_and_unknown_value_keep_the_record(hass, clock) -> None:
    coordinator, _api, _values = make(hass, **ON)
    coordinator.filter_acks.write(SLAVE, "Bad")

    coordinator._apply_status(
        SLAVE, status(SLAVE, "Bad", "SlaveEqualMaster"), confirmed=True
    )
    unknown = replace(status(SLAVE, "Bad", "SlaveEqualMaster"), filter_status=None)
    coordinator._apply_status(SLAVE, unknown, confirmed=True)
    # an unconfirmed (optimistic) status never ends a record
    coordinator._apply_status(SLAVE, status(SLAVE, "Good", "SlaveEqualMaster"))

    assert coordinator.filter_acks.has_record(SLAVE)
    assert shown(coordinator) == "Good"
    assert coordinator.filter_acks.effective(SLAVE, None) is None


async def test_poll_ends_the_record_when_the_value_changes(hass, clock) -> None:
    coordinator, api, values = make(hass, **ON)
    coordinator.filter_acks.write(SLAVE, "Bad")
    coordinator._known_devices = {
        serial: data.device for serial, data in coordinator.data.devices.items()
    }
    values[SLAVE] = "Medium"
    api.async_houses_info.return_value = []
    api.async_houses.return_value = []
    api.async_feature_flags.return_value = {}
    api.async_house_devices_status.return_value = {"zoneDevicesInfo": []}
    from datetime import UTC, datetime

    coordinator._last_discovery = datetime.now(UTC)
    coordinator._known_devices[MASTER] = replace(
        coordinator._known_devices[MASTER], role="Master"
    )

    await coordinator.async_refresh()

    assert coordinator.last_update_success
    assert reported(coordinator) == "Medium"
    assert not coordinator.filter_acks.has_record(SLAVE)


async def test_removed_unit_drops_its_record(hass, clock) -> None:
    coordinator, _api, _values = make(hass, **ON)
    coordinator.filter_acks.write(SLAVE, "Bad")

    coordinator._forget_units({SLAVE})

    assert not coordinator.filter_acks.has_record(SLAVE)


# --- entities and analytics ----------------------------------------------------


def description(key: str):
    return next(item for item in SENSORS if item.key == key)


async def test_status_sensor_shows_good_while_the_raw_sensors_keep_the_unit_value(
    hass, clock
) -> None:
    coordinator, _api, _values = make(hass, **ON)
    coordinator.filter_acks.write(SLAVE, "Bad")
    shown_sensor = AmbientikaSensor(coordinator, SLAVE, description("filter_status"))
    raw_sensor = AmbientikaSensor(coordinator, SLAVE, description("filter_status_raw"))
    num_sensor = AmbientikaSensor(coordinator, SLAVE, description("filter_status_num"))

    assert shown_sensor.native_value == "good"
    assert raw_sensor.native_value == "bad"
    assert num_sensor.native_value == 2
    assert shown_sensor.extra_state_attributes is None
    assert raw_sensor.entity_registry_enabled_default is False
    assert raw_sensor.unique_id == f"{SLAVE}_filter_status_raw"

    problem = AmbientikaBinarySensor(
        coordinator,
        SLAVE,
        next(item for item in BINARY_SENSORS if item.key == "filter_problem"),
    )
    assert problem.is_on is False
    clock.days(100)
    assert problem.is_on is True
    assert shown_sensor.native_value == "bad"


async def test_unit_without_status_reads_unknown(hass, clock) -> None:
    coordinator, _api, _values = make(hass, **ON)
    devices = coordinator.data.devices
    devices[SLAVE] = replace(devices[SLAVE], status=None)
    sensor = AmbientikaSensor(coordinator, SLAVE, description("filter_status"))
    problem = AmbientikaBinarySensor(
        coordinator,
        SLAVE,
        next(item for item in BINARY_SENSORS if item.key == "filter_problem"),
    )

    assert sensor.native_value is None
    assert sensor.extra_state_attributes is None
    assert problem.is_on is None
    assert coordinator.effective_status("unknown") is None


async def test_button_is_available_for_a_slave_by_its_reported_status(
    hass, clock
) -> None:
    coordinator, _api, _values = make(hass, **ON)
    coordinator.filter_acks.write(SLAVE, "Bad")
    button = AmbientikaResetFilterButton(coordinator, SLAVE)

    assert button.available is True  # the raw value is Bad although Good is shown


async def test_filter_bad_lock_of_a_master_follows_the_reported_status(
    hass, clock
) -> None:
    coordinator, _api, _values = make(hass, **ON)
    coordinator.filter_acks.write(MASTER, "Bad")  # never written in practice

    with pytest.raises(ServiceValidationError) as error:
        await coordinator.async_write_state(MASTER, fan_speed="High")

    assert error.value.translation_key == "controls_locked_filter"


async def test_slave_record_does_not_touch_the_controls(hass, clock) -> None:
    coordinator, api, _values = make(hass, **ON)
    coordinator.filter_acks.write(SLAVE, "Bad")

    with pytest.raises(ServiceValidationError) as error:
        await coordinator.async_write_state(SLAVE, fan_speed="High")

    assert error.value.translation_key == "device_not_controllable"
    api.async_change_mode.assert_not_awaited()


def snapshot_of(coordinator: AmbientikaCoordinator, raw: Any) -> Any:
    unit = SimpleNamespace(
        serial=SLAVE, zone=None, house=None, device=AmbientikaDevice(SLAVE, "x")
    )
    fake = SimpleNamespace(
        _hub=SimpleNamespace(
            resolve=lambda _s, key: SimpleNamespace(
                value=raw if key == "filter_status" else None
            ),
            local_state=lambda *_a: None,
        ),
        _coordinator=coordinator,
    )
    return AmbientikaAnalytics._snapshot(fake, unit)


async def test_analytics_sees_good_while_the_record_holds(hass, clock) -> None:
    coordinator, _api, _values = make(hass, **ON)

    assert snapshot_of(coordinator, "Bad").filter_status == "Bad"
    coordinator.filter_acks.write(SLAVE, "Bad")
    assert snapshot_of(coordinator, "Bad").filter_status == "Good"
    assert snapshot_of(coordinator, "Medium").filter_status == "Medium"
    assert snapshot_of(coordinator, None).filter_status is None
    clock.days(91)
    assert snapshot_of(coordinator, "Bad").filter_status == "Bad"


# --- store ---------------------------------------------------------------------


def store_of(hass, entry_id: str):
    return make_filter_ack_store(hass, entry_id)


async def test_records_persist_across_a_restart(hass, clock) -> None:
    coordinator, _api, _values = make(hass, **ON)
    await coordinator.async_reset_filter(SLAVE)
    await finish(coordinator)
    await coordinator.filter_acks.async_stop()
    clock.days(10)

    again = AmbientikaCoordinator(hass, coordinator.config_entry, AsyncMock())
    await again.filter_acks.async_load()

    assert again.filter_acks.record(SLAVE) == {
        "acked_at": clock.now - 10 * 86400.0,
        "raw": "Bad",
    }
    assert again.filter_acks.effective(SLAVE, "Bad") == "Good"
    assert again.filter_acks.effective(SLAVE, "Medium") == "Medium"
    await again.filter_acks.async_stop()


async def test_expired_and_broken_records_are_not_restored(hass, clock) -> None:
    coordinator, _api, _values = make(hass, filter_ack_ttl_days=5, **ON)
    store = store_of(hass, coordinator.config_entry.entry_id)
    now = clock.now
    await store.async_save(
        {
            "records": {
                "old": {"acked_at": now - 6 * 86400, "raw": "Bad"},
                "future": {"acked_at": now + 60, "raw": "Bad"},
                "good": {"acked_at": now - 86400, "raw": "Medium"},
                "no_raw": {"acked_at": now, "raw": 3},
                "bool": {"acked_at": True, "raw": "Bad"},
                "nan": {"acked_at": float("nan"), "raw": "Bad"},
                "text": "garbage",
            }
        }
    )

    await coordinator.filter_acks.async_load()

    assert set(coordinator.filter_acks._records) == {"good"}
    await coordinator.filter_acks.async_stop()


@pytest.mark.parametrize("stored", [None, [], {"records": "x"}])
async def test_unusable_store_content_means_no_records(hass, clock, stored) -> None:
    coordinator, _api, _values = make(hass, **ON)
    if stored is not None:
        await store_of(hass, coordinator.config_entry.entry_id).async_save(stored)

    await coordinator.filter_acks.async_load()

    assert not coordinator.filter_acks._records


async def test_unreadable_store_means_no_records(hass, clock) -> None:
    coordinator, _api, _values = make(hass, **ON)
    coordinator.filter_acks._store.async_load = AsyncMock(side_effect=OSError("disk"))

    await coordinator.filter_acks.async_load()

    assert not coordinator.filter_acks._records


async def test_switching_the_option_off_forgets_the_records(hass, clock) -> None:
    coordinator, _api, _values = make(hass, **ON)
    coordinator.filter_acks.write(SLAVE, "Bad")
    await coordinator.filter_acks.async_stop()

    off, _a, _v = make(hass)
    off.config_entry = coordinator.config_entry
    plain = FilterAcknowledgements(
        hass,
        store_of(hass, coordinator.config_entry.entry_id),
        enabled=False,
        ttl_days=90,
        on_change=lambda: None,
    )
    await plain.async_load()
    assert plain.effective(SLAVE, "Bad") == "Bad"
    await plain.async_stop()
    assert await store_of(hass, coordinator.config_entry.entry_id).async_load() == {
        "records": {}
    }


async def test_unload_cancels_timers_and_writes_the_records(hass, clock) -> None:
    coordinator, _api, _values = make(hass, **ON)
    coordinator.filter_acks.write(SLAVE, "Bad")
    assert coordinator.filter_acks._timers

    await coordinator.filter_acks.async_stop()

    assert not coordinator.filter_acks._timers
    saved = await store_of(hass, coordinator.config_entry.entry_id).async_load()
    assert saved["records"][SLAVE]["raw"] == "Bad"


async def test_option_off_unload_writes_nothing(hass, clock) -> None:
    coordinator, _api, _values = make(hass)

    await coordinator.filter_acks.async_stop()

    assert await store_of(hass, coordinator.config_entry.entry_id).async_load() is None


async def test_removing_the_entry_removes_the_store(hass, clock) -> None:
    coordinator, _api, _values = make(hass, **ON)
    entry = coordinator.config_entry
    coordinator.filter_acks.write(SLAVE, "Bad")
    await coordinator.filter_acks.async_stop()

    await async_remove_entry(hass, entry)

    assert await store_of(hass, entry.entry_id).async_load() is None


async def test_discard_is_quiet_for_an_unknown_unit(hass, clock) -> None:
    coordinator, _api, _values = make(hass, **ON)

    assert coordinator.filter_acks.discard("nope", "test") is False
    coordinator.filter_acks.observe("nope", "Bad")


# --- options -------------------------------------------------------------------


async def test_options_flow_offers_and_stores_the_filter_record_options(hass) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)

    result = await open_general(hass, entry.entry_id)
    defaults = {
        str(key): key.default()
        for key in result["data_schema"].schema
        if callable(key.default)
    }
    assert defaults["slave_filter_soft_reset"] is False
    assert defaults["filter_ack_ttl_days"] == 90

    with patch.object(hass.config_entries, "async_schedule_reload"):
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "scan_interval": 60,
                "local_udp": "auto",
                "raw_variants": False,
                "filter_basis": "operating",
                "slave_filter_soft_reset": True,
                "filter_ack_ttl_days": 30,
            },
        )

    assert entry.options["slave_filter_soft_reset"] is True
    assert entry.options["filter_ack_ttl_days"] == 30
    again = await open_general(hass, entry.entry_id)
    stored = {
        str(key): key.default()
        for key in again["data_schema"].schema
        if callable(key.default)
    }
    assert stored["slave_filter_soft_reset"] is True
    assert stored["filter_ack_ttl_days"] == 30


async def test_analytics_filter_counters_restart_for_the_maintained_units(
    hass, clock
) -> None:
    on, _api, _values = make(hass, **ON)
    on.command_observer = MagicMock()
    await on.async_reset_filter(SLAVE)
    await finish(on)
    assert [c.args[0] for c in on.command_observer.filter_reset.call_args_list] == [
        MASTER,
        SLAVE,
    ]

    off, _api, _values = make(hass)
    off.command_observer = MagicMock()
    await off.async_reset_filter(SLAVE)
    await finish(off)
    assert [c.args[0] for c in off.command_observer.filter_reset.call_args_list] == [
        MASTER
    ]


async def test_a_second_record_replaces_the_first(hass, clock) -> None:
    coordinator, _api, _values = make(hass, **ON)
    coordinator.filter_acks.write(SLAVE, "Bad")
    clock.days(40)
    coordinator.filter_acks.write(SLAVE, "Medium")
    clock.days(60)

    assert coordinator.filter_acks.record(SLAVE) == {
        "acked_at": clock.now - 60 * 86400.0,
        "raw": "Medium",
    }
    assert len(coordinator.filter_acks._timers) == 1
