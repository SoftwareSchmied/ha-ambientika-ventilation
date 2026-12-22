"""Tests of coordinator robustness fixes: retries, backoff and read-backs."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from custom_components.ambientika_ventilation import coordinator as coordinator_module
from custom_components.ambientika_ventilation.api import (
    AmbientikaApiError,
    AmbientikaAuthError,
    AmbientikaNotFoundError,
    AmbientikaScheduleOverlapError,
    AmbientikaServerError,
    AmbientikaStatusUnavailableError,
    RequestMetrics,
)
from custom_components.ambientika_ventilation.const import (
    DOMAIN,
    MAX_BACKOFF_INTERVAL,
    SCHEDULE_REFRESH_INTERVAL,
)
from custom_components.ambientika_ventilation.coordinator import (
    AmbientikaCoordinator,
    _int_option,
)
from custom_components.ambientika_ventilation.hub import AmbientikaHub
from custom_components.ambientika_ventilation.models import (
    AmbientikaStatus,
    parse_houses,
)
from custom_components.ambientika_ventilation.unit_health import (
    FailedReadingTracker,
)
from custom_components.ambientika_ventilation.unit_sensors import (
    AmbientikaFailedReadingsSensor,
    AmbientikaFilterResetStatusSensor,
    new_unit_health_sensors,
)
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from .ha_testing import MockConfigEntry
from .test_coordinator_robustness import batch
from .test_offline_readback import OFF_STATUS, packet
from .test_resilience import GEMINI, MASTER, write_coordinator
from .test_schedule_coordinator import NEW, build, payload_of, real_validation, slot


def make(
    hass, houses_payload, *, flags: dict[str, bool] | None = None, **options: Any
) -> tuple[AmbientikaCoordinator, AsyncMock]:
    """Return a polling coordinator with the given options."""
    entry = MockConfigEntry(domain=DOMAIN, data={}, options=options)
    entry.add_to_hass(hass)
    api = AsyncMock()
    api.metrics = RequestMetrics()
    api.async_houses_info.return_value = houses_payload
    api.async_houses.return_value = []
    api.async_feature_flags.return_value = flags or {"weeklyScheduler": False}
    coordinator = AmbientikaCoordinator(hass, entry, api)
    coordinator._known_devices = parse_houses(houses_payload)
    coordinator._last_discovery = datetime.now(UTC)
    return coordinator, api


# --- 1. backoff overflow ----------------------------------------------------


async def test_backoff_exponent_is_capped(hass, houses_payload) -> None:
    """Hundreds of failures neither overflow nor leave the ten minute limit."""
    coordinator, _api = make(hass, houses_payload)

    for failures in (6, 44, 45, 500, 10**6):
        coordinator.consecutive_failures = failures
        coordinator._apply_interval()
        assert coordinator.update_interval == MAX_BACKOFF_INTERVAL

    coordinator.consecutive_failures = 1
    coordinator._apply_interval()
    assert coordinator.update_interval == coordinator.base_interval * 2


async def test_long_outage_does_not_raise_overflow(hass, houses_payload) -> None:
    """The failure path keeps raising UpdateFailed after 60 failed polls."""
    coordinator, api = make(hass, houses_payload)
    api.async_house_devices_status.side_effect = AmbientikaServerError(status=503)
    api.async_device_status.side_effect = AmbientikaServerError(status=503)

    for _ in range(60):
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    assert coordinator.consecutive_failures == 60
    assert coordinator.update_interval == MAX_BACKOFF_INTERVAL


# --- 2. and 3. schedule reads -----------------------------------------------


def scheduled(hass, houses_payload, status_payload):
    coordinator, api = make(hass, houses_payload, flags={"weeklyScheduler": True})
    api.async_house_devices_status.return_value = batch(
        status_payload, isScheduled="Off"
    )
    return coordinator, api


@pytest.mark.parametrize(
    "error",
    [AmbientikaServerError(status=503), TimeoutError(), AmbientikaApiError("x")],
)
async def test_failed_schedule_read_is_retried_with_the_next_poll(
    hass, houses_payload, status_payload, error
) -> None:
    """A timeout, 5xx or 429 keeps the schedule due until it is read."""
    coordinator, api = scheduled(hass, houses_payload, status_payload)
    coordinator._schedule_due = {MASTER}
    api.async_schedule.side_effect = [error, payload_of(slot(1))]

    first = await coordinator._async_update_data()
    assert first.devices[MASTER].schedule is None
    assert MASTER in coordinator._schedule_due

    second = await coordinator._async_update_data()
    assert api.async_schedule.await_count == 2
    assert second.devices[MASTER].schedule is not None
    assert MASTER not in coordinator._schedule_due

    await coordinator._async_update_data()
    assert api.async_schedule.await_count == 2


async def test_failed_first_read_of_a_new_schedule_is_retried(
    hass, houses_payload, status_payload
) -> None:
    """The state change that triggered the read is not lost with the failure."""
    coordinator, api = scheduled(hass, houses_payload, status_payload)
    api.async_schedule.side_effect = [
        AmbientikaServerError(status=503),
        payload_of(slot(1)),
    ]

    await coordinator._async_update_data()
    assert MASTER in coordinator._schedule_due
    data = await coordinator._async_update_data()

    assert data.devices[MASTER].schedule is not None


async def test_missing_schedule_is_not_retried(
    hass, houses_payload, status_payload
) -> None:
    """NotFound means there is none: the unit is asked again only much later."""
    coordinator, api = scheduled(hass, houses_payload, status_payload)
    coordinator._schedule_due = {MASTER}
    api.async_schedule.side_effect = AmbientikaNotFoundError(status=404)

    for _ in range(3):
        await coordinator._async_update_data()

    assert api.async_schedule.await_count == 1
    assert MASTER not in coordinator._schedule_due


async def test_schedule_is_read_again_on_a_slow_cadence(
    hass, houses_payload, status_payload
) -> None:
    """Edits made in the app show up after the refresh interval."""
    coordinator, api = scheduled(hass, houses_payload, status_payload)
    coordinator._schedule_due = {MASTER}
    api.async_schedule.return_value = payload_of(slot(1))

    await coordinator._async_update_data()
    await coordinator._async_update_data()
    assert api.async_schedule.await_count == 1

    coordinator._schedule_read_at[MASTER] = (
        time.monotonic() - SCHEDULE_REFRESH_INTERVAL.total_seconds() - 1
    )
    api.async_schedule.return_value = payload_of(slot(1), slot(2, "Tuesday"))
    data = await coordinator._async_update_data()

    assert api.async_schedule.await_count == 2
    assert len(data.devices[MASTER].schedule.time_slots) == 2


async def test_schedule_is_read_before_the_overlap_check(hass) -> None:
    """A slot deleted in the app no longer blocks a new one."""
    coordinator, api = build(hass, slots=(slot(1),))
    api.async_schedule.side_effect = [payload_of(), payload_of(slot(2))]
    real = real_validation(api)

    # 07:30-08:30 overlaps the stale slot 1 (07:00-09:00) but not the cloud's.
    await coordinator.async_create_time_slot(
        SERIAL_UNIT,
        **{**NEW, "start_time": "07:30", "end_time": "08:30"},
    )

    real._request.assert_awaited_once()
    assert api.async_schedule.await_count == 2


async def test_update_and_clear_read_the_schedule_first(hass) -> None:
    """Updates and clears work on the cloud's slots, not on the cached ones."""
    coordinator, api = build(hass, slots=(slot(1),))
    api.async_schedule.side_effect = [
        payload_of(slot(1, "Friday"), slot(5, "Tuesday")),
        payload_of(),
    ]

    assert await coordinator.async_clear_schedule(SERIAL_UNIT) == 2
    assert [call.args for call in api.async_delete_time_slot.await_args_list] == [
        (101, 1),
        (101, 5),
    ]

    coordinator, api = build(hass, slots=(slot(1),))
    api.async_schedule.side_effect = [payload_of(slot(1, "Friday")), payload_of()]
    await coordinator.async_update_time_slot(SERIAL_UNIT, 1, end_time="09:30")
    assert api.async_update_time_slot.await_args.kwargs["day_of_week"] == 5


async def test_cloud_overlap_on_update_publishes_the_current_schedule(hass) -> None:
    """After the cloud reports an overlap the known slots are refreshed."""
    coordinator, api = build(hass, slots=(slot(1),))
    api.async_update_time_slot.side_effect = AmbientikaScheduleOverlapError(
        "o", status=400
    )
    api.async_schedule.side_effect = [
        payload_of(slot(1)),
        payload_of(slot(1), slot(2, "Monday", "10:00:00", "11:00:00")),
    ]

    with pytest.raises(Exception) as error:
        await coordinator.async_update_time_slot(SERIAL_UNIT, 1, end_time="09:30")

    assert error.value.translation_key == "time_slot_overlap"
    assert len(coordinator.data.devices[SERIAL_UNIT].schedule.time_slots) == 2


SERIAL_UNIT = "AABBCCDDEEFF"


# --- 9. availability tolerance ----------------------------------------------


async def test_options_are_limited_to_their_range(hass, houses_payload) -> None:
    """Out of range or unusable option values fall back to safe values."""
    coordinator, _api = make(
        hass,
        houses_payload,
        availability_failure_threshold=99,
        command_coalesce_ms=-5,
    )
    assert coordinator.availability_failure_threshold == 10
    assert coordinator.command_coalesce_delay == 0

    coordinator, _api = make(
        hass,
        houses_payload,
        availability_failure_threshold="many",
        command_coalesce_ms=250,
    )
    assert coordinator.availability_failure_threshold == 1  # patched default
    assert coordinator.command_coalesce_delay == 0.25
    entry = MagicMock()
    entry.options = {"x": None}
    assert _int_option(entry, "x", 7, 1, 9) == 7


async def test_failed_polls_below_the_threshold_keep_the_data(
    hass, houses_payload, status_payload
) -> None:
    """Entities stay available while fewer polls than the threshold failed."""
    coordinator, api = make(hass, houses_payload, availability_failure_threshold=3)
    hub = AmbientikaHub()
    coordinator.hub = hub
    api.async_house_devices_status.return_value = batch(status_payload)
    await coordinator.async_refresh()
    good = coordinator.data
    assert good is not None
    polled = MagicMock()
    coordinator.async_add_poll_listener(polled)
    polled.reset_mock()

    api.async_house_devices_status.side_effect = AmbientikaServerError(status=503)
    api.async_device_status.side_effect = AmbientikaServerError(status=503)
    for expected in (1, 2):
        await coordinator.async_refresh()
        assert coordinator.last_update_success is True
        assert coordinator.data is good
        assert coordinator.consecutive_failures == expected
        assert hub.cloud_health.consecutive_failures == expected
    assert coordinator.tolerated_failures == 2
    polled.assert_not_called()  # a kept result is no new poll for the analytics

    await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    assert coordinator.consecutive_failures == 3
    # The real failures reached the hub: the cloud counts as unreachable.
    assert not hub.cloud_reachable()

    api.async_house_devices_status.side_effect = None
    api.async_house_devices_status.return_value = batch(status_payload)
    await coordinator.async_refresh()
    assert coordinator.last_update_success is True
    assert coordinator.consecutive_failures == 0


async def test_threshold_one_reports_the_first_failure(
    hass, houses_payload, status_payload
) -> None:
    """With the threshold at 1 nothing is tolerated."""
    coordinator, api = make(hass, houses_payload, availability_failure_threshold=1)
    api.async_house_devices_status.return_value = batch(status_payload)
    await coordinator.async_refresh()
    api.async_house_devices_status.side_effect = AmbientikaServerError(status=503)
    api.async_device_status.side_effect = AmbientikaServerError(status=503)

    await coordinator.async_refresh()

    assert coordinator.last_update_success is False


async def test_a_unit_without_status_packet_is_unavailable_at_once(
    hass, houses_payload, status_payload
) -> None:
    """The 404 "Status packet not found" answer is not tolerated."""
    coordinator, api = make(hass, houses_payload, availability_failure_threshold=5)
    api.async_house_devices_status.return_value = batch(status_payload)
    await coordinator.async_refresh()
    api.async_house_devices_status.return_value = {"zoneDevicesInfo": []}
    api.async_device_status.side_effect = AmbientikaStatusUnavailableError(status=404)

    await coordinator.async_refresh()

    assert coordinator.last_update_success is False
    assert coordinator.consecutive_failures == 0  # a unit outage is no cloud outage
    assert coordinator.tolerated_failures == 0


async def test_first_refresh_failure_is_not_tolerated(hass, houses_payload) -> None:
    """Without earlier data there is nothing to keep."""
    coordinator, api = make(hass, houses_payload, availability_failure_threshold=5)
    api.async_house_devices_status.side_effect = AmbientikaServerError(status=503)
    api.async_device_status.side_effect = AmbientikaServerError(status=503)

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


async def test_auth_failure_is_never_tolerated(
    hass, houses_payload, status_payload
) -> None:
    """Rejected credentials start the reauthentication at once."""
    coordinator, api = make(hass, houses_payload, availability_failure_threshold=5)
    api.async_house_devices_status.return_value = batch(status_payload)
    await coordinator.async_refresh()
    api.async_house_devices_status.side_effect = AmbientikaAuthError

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


# --- 10. optimistic writes --------------------------------------------------


async def test_optimistic_write_does_not_clear_a_failed_device(hass) -> None:
    """A command accepted for an offline unit does not make it look available."""
    coordinator, api = write_coordinator(hass, OFF_STATUS)
    coordinator.data = replace(coordinator.data, failed_devices=frozenset({MASTER}))
    api.async_device_status.side_effect = AmbientikaStatusUnavailableError(status=404)

    await coordinator.async_write_state(MASTER, operating_mode="Auto")

    assert MASTER in coordinator.data.failed_devices
    assert coordinator.data.devices[MASTER].status.operating_mode == "Auto"


async def test_confirmed_read_back_clears_a_failed_device(hass) -> None:
    """A status actually read from the unit makes it available again."""
    coordinator, api = write_coordinator(hass, OFF_STATUS)
    coordinator.data = replace(coordinator.data, failed_devices=frozenset({MASTER}))
    api.async_device_status.side_effect = [packet(operatingMode="Auto")]

    await coordinator.async_write_state(MASTER, operating_mode="Auto")

    assert MASTER not in coordinator.data.failed_devices


# --- 11. filter reset -------------------------------------------------------


FILTER_BAD = AmbientikaStatus(
    serial_number=MASTER,
    operating_mode="Auto",
    fan_speed="Low",
    humidity_level="Normal",
    light_sensor_level="Low",
    filter_status="Bad",
)


async def _verified(coordinator) -> None:
    """Wait for the background verification of a filter reset."""
    for task in list(coordinator._filter_reset_tasks.values()):
        await task


async def test_filter_reset_reads_up_to_three_times(hass, caplog) -> None:
    """The reset succeeds as soon as the unit reports Good."""
    coordinator, api = write_coordinator(hass, FILTER_BAD)
    api.async_device_status.side_effect = [
        packet(filtersStatus="Bad"),
        packet(filtersStatus="Bad"),
        packet(filtersStatus="Good"),
    ]
    seen: list[str] = []
    coordinator.async_add_health_listener(
        lambda: seen.append(coordinator.filter_reset_status(MASTER))
    )

    await coordinator.async_reset_filter(MASTER)
    await _verified(coordinator)

    assert seen == ["running", "confirmed"]
    assert api.async_device_status.await_count == 3
    assert coordinator.data.devices[MASTER].status.filter_status == "Good"
    assert "filter reset" not in caplog.text


async def test_unconfirmed_filter_reset_keeps_the_reported_status(hass, caplog) -> None:
    """No optimistic Good: the status stays as reported and is logged once."""
    caplog.set_level(logging.WARNING)
    coordinator, api = write_coordinator(hass, FILTER_BAD)
    api.async_device_status.side_effect = AmbientikaApiError("down")

    await coordinator.async_reset_filter(MASTER)
    await _verified(coordinator)

    assert coordinator.filter_reset_status(MASTER) == "unconfirmed"
    assert coordinator.data.devices[MASTER].status.filter_status == "Bad"
    assert caplog.text.count("filter reset") == 1
    assert "unknown" in caplog.text


async def test_filter_reset_returns_before_the_verification(hass) -> None:
    """The press returns while the read-backs run in a background task."""
    coordinator, api = write_coordinator(hass, FILTER_BAD)
    gate = asyncio.Event()

    async def slow(*_a, **_k):
        await gate.wait()
        return packet(filtersStatus="Good")

    api.async_device_status.side_effect = slow

    await coordinator.async_reset_filter(MASTER)

    assert coordinator.filter_reset_status(MASTER) == "running"
    assert MASTER in coordinator._filter_reset_tasks
    await coordinator.async_reset_filter(MASTER)
    assert api.async_reset_filter.await_count == 1
    gate.set()
    await _verified(coordinator)
    assert coordinator.filter_reset_status(MASTER) == "confirmed"
    assert not coordinator._filter_reset_tasks


async def test_filter_reset_verification_is_cancelled_on_unload(hass) -> None:
    """Cancelling the task puts the status back to idle."""
    coordinator, api = write_coordinator(hass, FILTER_BAD)
    api.async_device_status.side_effect = lambda *_a, **_k: asyncio.sleep(60)

    await coordinator.async_reset_filter(MASTER)
    task = coordinator._filter_reset_tasks[MASTER]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert coordinator.filter_reset_status(MASTER) == "idle"
    assert not coordinator._filter_reset_tasks


async def test_second_press_during_verification_is_ignored(hass) -> None:
    """Only one reset is verified at a time."""
    coordinator, api = write_coordinator(hass, FILTER_BAD)
    coordinator._filter_reset_status[MASTER] = "running"

    await coordinator.async_reset_filter(MASTER)
    await _verified(coordinator)

    api.async_reset_filter.assert_not_awaited()


async def test_filter_reset_status_sensor_follows_the_coordinator(hass) -> None:
    """The diagnostic sensor reports idle until a reset ran."""
    coordinator, _api = write_coordinator(hass, FILTER_BAD)
    sensor = AmbientikaFilterResetStatusSensor(coordinator, MASTER)
    sensor.hass = hass
    sensor.async_write_ha_state = MagicMock()

    assert sensor.native_value == "idle"
    assert sensor.available is True
    assert sensor.entity_registry_enabled_default is False
    assert sensor.options == [
        "idle",
        "running",
        "confirmed",
        "unconfirmed",
        "acknowledged",
    ]
    await sensor.async_added_to_hass()
    coordinator._set_filter_reset_status(MASTER, "running")

    assert sensor.native_value == "running"
    sensor.async_write_ha_state.assert_called()
    # The sensor subscribed to the coordinator; stop its refresh timer.
    await coordinator.async_shutdown()


# --- 12. mode that never applied --------------------------------------------


def test_unconfirmed_mode_is_warned_once_per_command(hass, caplog) -> None:
    """The hub reports an expired mode; other settings are not counted."""
    from .hub_helpers import MASTER as HUB_MASTER
    from .hub_helpers import cloud, device, make_hub

    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = AmbientikaCoordinator(hass, entry, AsyncMock())
    hub, clock = make_hub()
    hub.on_command_expired = coordinator.note_unconfirmed_command
    hub.update_cloud(cloud(device(mode="Off")))

    hub.set_expected(
        HUB_MASTER, {"operating_mode": "Auto", "fan_speed": "High"}, ttl=30
    )
    clock.advance(31)
    with caplog.at_level(logging.WARNING):
        hub.evaluate()
        hub.evaluate()

    assert coordinator.unconfirmed_modes == 1
    assert coordinator.unconfirmed_modes_by_serial == {HUB_MASTER: 1}
    warnings = [r for r in caplog.records if "did not confirm" in r.getMessage()]
    assert len(warnings) == 1
    assert HUB_MASTER not in warnings[0].getMessage()
    assert HUB_MASTER[-4:] in warnings[0].getMessage()


def test_confirmed_or_replaced_mode_is_not_reported() -> None:
    """A mode that the cloud confirmed or a newer command replaced is fine."""
    from .hub_helpers import MASTER as HUB_MASTER
    from .hub_helpers import cloud, device, make_hub

    hub, clock = make_hub()
    expired: list[tuple[str, str, Any]] = []
    hub.on_command_expired = lambda *args: expired.append(args)
    hub.update_cloud(cloud(device(mode="Off")))

    hub.set_expected(HUB_MASTER, {"operating_mode": "Auto"}, ttl=30)
    clock.advance(5)
    hub.update_cloud(cloud(device(mode="Auto")))  # confirmed
    hub.set_expected(HUB_MASTER, {"operating_mode": "Night"}, ttl=30)
    hub.set_expected(HUB_MASTER, {"operating_mode": "Intake"}, ttl=30)  # replaced
    hub.update_cloud(cloud(device(mode="Intake")))
    clock.advance(60)
    hub.evaluate()

    assert expired == []


# --- 13. failed readings ----------------------------------------------------


def test_tracker_counts_streaks_and_outages() -> None:
    """A streak ends with the first good reading and becomes the last outage."""
    tracker = FailedReadingTracker()
    start = datetime(2026, 1, 1, tzinfo=UTC)

    assert tracker.record("S", failed=False, kind=None, at=start) is False
    assert tracker.stats("S").total == 0
    for minute, kind in ((1, "timeout"), (2, "http_5xx"), (3, "http_5xx")):
        assert tracker.record(
            "S", failed=True, kind=kind, at=start + timedelta(minutes=minute)
        )
    stats = tracker.stats("S")
    assert (stats.total, stats.streak, stats.last_kind) == (3, 3, "http_5xx")
    assert stats.attributes()["outage_running"] is True
    assert "last_outage_end" not in stats.attributes()

    assert tracker.record("S", failed=False, kind=None, at=start + timedelta(minutes=5))
    stats = tracker.stats("S")
    assert (stats.total, stats.streak, stats.outage_start) == (3, 0, None)
    assert stats.last_outage_readings == 3
    assert stats.last_outage_seconds == 4 * 60
    attributes = stats.attributes()
    assert attributes["outage_running"] is False
    assert attributes["last_outage_start"] == (start + timedelta(minutes=1)).isoformat()
    assert attributes["last_outage_end"] == (start + timedelta(minutes=5)).isoformat()

    tracker.record("S", failed=True, kind="timeout", at=start + timedelta(hours=1))
    assert tracker.stats("S").total == 4
    assert tracker.stats("S").last_outage_readings == 3  # the old outage stays
    assert tracker.export()["S"]["total"] == 4
    assert tracker.stats("other").total == 0


async def test_coordinator_counts_failed_readings_per_unit(
    hass, houses_payload, status_payload
) -> None:
    """An offline unit counts one failed reading per poll, the other none."""
    coordinator, api = make(hass, houses_payload)
    api.async_house_devices_status.return_value = {
        "zoneDevicesInfo": [{"statusPacket": status_payload}],
        "geminiDevicesInfo": [
            {"statusPacket": {**status_payload, "deviceSerialNumber": GEMINI}}
        ],
    }
    await coordinator.async_refresh()
    changes = MagicMock()
    coordinator.async_add_health_listener(changes)

    api.async_house_devices_status.return_value = {
        "zoneDevicesInfo": [{"statusPacket": status_payload}]
    }
    api.async_device_status.side_effect = AmbientikaStatusUnavailableError(status=404)
    await coordinator.async_refresh()
    await coordinator.async_refresh()

    stats = coordinator.failed_readings.stats(GEMINI)
    assert (stats.total, stats.streak, stats.last_kind) == (2, 2, "device_offline")
    assert coordinator.failed_readings.stats(MASTER).total == 0
    assert changes.call_count == 2

    api.async_house_devices_status.return_value = {
        "zoneDevicesInfo": [{"statusPacket": status_payload}],
        "geminiDevicesInfo": [
            {"statusPacket": {**status_payload, "deviceSerialNumber": GEMINI}}
        ],
    }
    await coordinator.async_refresh()
    stats = coordinator.failed_readings.stats(GEMINI)
    assert (stats.total, stats.streak, stats.last_outage_readings) == (2, 0, 2)
    assert changes.call_count == 3


async def test_cycle_timeout_counts_as_failed_reading(
    hass, houses_payload, status_payload
) -> None:
    """A poll that runs out of time fails the reading of every unit once."""
    coordinator, api = make(hass, houses_payload)

    async def slow(*_args: Any) -> None:
        raise TimeoutError

    api.async_house_devices_status.side_effect = slow
    coordinator._async_fetch_statuses = AsyncMock(side_effect=TimeoutError)

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert coordinator.failed_readings.stats(MASTER).last_kind == "cycle_timeout"
    assert coordinator.failed_readings.stats(GEMINI).total == 1


async def test_failed_readings_sensor(hass, houses_payload, status_payload) -> None:
    """The diagnostic sensor counts and describes the last outage."""
    coordinator, api = make(hass, houses_payload)
    api.async_house_devices_status.return_value = batch(status_payload)
    await coordinator.async_refresh()
    known: set[str] = set()
    created = new_unit_health_sensors(coordinator, known)
    assert new_unit_health_sensors(coordinator, known) == []
    assert {type(entity) for entity in created} == {
        AmbientikaFailedReadingsSensor,
        AmbientikaFilterResetStatusSensor,
    }
    sensor = next(
        e
        for e in created
        if isinstance(e, AmbientikaFailedReadingsSensor) and e._serial == MASTER
    )

    assert sensor.native_value == 0
    assert sensor.entity_registry_enabled_default is False
    assert sensor.state_class == "total_increasing"
    assert "current_streak" in sensor._unrecorded_attributes
    assert "last_outage_end" not in sensor._unrecorded_attributes

    coordinator.failed_readings.record(
        MASTER, failed=True, kind="timeout", at=datetime.now(UTC)
    )
    assert sensor.native_value == 1
    assert sensor.extra_state_attributes["last_failure_kind"] == "timeout"
    assert sensor.available is True


# --- 14. command coalescing -------------------------------------------------


async def test_coalesce_window_comes_from_the_option(hass) -> None:
    """The write waits for the configured time before sending."""
    coordinator, _api = write_coordinator(hass, OFF_STATUS)
    coordinator.command_coalesce_delay = 0.05
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def spy(delay: float, *_args: Any) -> None:
        sleeps.append(delay)
        await real_sleep(0)

    with patch.object(coordinator_module.asyncio, "sleep", spy):
        await coordinator.async_write_state(MASTER, operating_mode="Auto")

    assert sleeps[0] == 0.05


async def test_health_listeners_can_be_removed_and_may_fail(
    hass, houses_payload, caplog
) -> None:
    """A broken listener is logged and does not stop the others."""
    coordinator, _api = make(hass, houses_payload)
    good = MagicMock()
    remove = coordinator.async_add_health_listener(good)
    coordinator.async_add_health_listener(MagicMock(side_effect=ValueError("x")))

    coordinator._set_filter_reset_status(MASTER, "running")
    assert good.call_count == 1
    assert "Health listener failed" in caplog.text

    remove()
    coordinator._set_filter_reset_status(MASTER, "idle")
    assert good.call_count == 1


async def test_unsupported_and_skipped_units_count_as_failed_readings(
    hass, houses_payload, status_payload
) -> None:
    """Every way of not reading a unit gets its own kind."""
    from custom_components.ambientika_ventilation.coordinator import _failure_kind

    assert _failure_kind(AmbientikaServerError(status=503)) == "http_5xx"
    assert _failure_kind(ValueError("x")) == "ValueError"
    assert _failure_kind(None) == "house_status_outage"

    coordinator, api = make(hass, houses_payload)
    coordinator._unsupported_status = {GEMINI}
    api.async_house_devices_status.return_value = batch(status_payload)

    await coordinator._async_update_data()

    stats = coordinator.failed_readings.stats(GEMINI)
    assert (stats.total, stats.last_kind) == (1, "unsupported")


async def test_unexpected_error_in_the_verification_does_not_block_the_button(
    hass, caplog
) -> None:
    """An unforeseen exception ends the verification as unconfirmed, not running."""
    coordinator, api = write_coordinator(hass, FILTER_BAD)
    api.async_device_status.side_effect = RuntimeError("boom")

    await coordinator.async_reset_filter(MASTER)
    await _verified(coordinator)

    assert coordinator.filter_reset_status(MASTER) == "unconfirmed"
    assert not coordinator._filter_reset_tasks
    await coordinator.async_reset_filter(MASTER)
    assert api.async_reset_filter.await_count == 2
    await _verified(coordinator)
