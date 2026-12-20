"""Safety tests of the write paths: retries, duplicates, ordering and outages."""

from __future__ import annotations

import asyncio
from datetime import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from custom_components.ambientika_ventilation.api import (
    AmbientikaConnectionError,
    AmbientikaRateLimitError,
    AmbientikaScheduleOverlapError,
    AmbientikaServerError,
    AmbientikaStatusUnavailableError,
    AmbientikaTimeSlotNotFoundError,
)
from custom_components.ambientika_ventilation.models import (
    DAYS_OF_WEEK,
    AmbientikaStatus,
    AmbientikaTimeSlot,
)
from custom_components.ambientika_ventilation.schedule import (
    ScheduleValidationError,
    format_clock,
    parse_clock,
    parse_day,
    slot_interval,
)
from homeassistant.exceptions import HomeAssistantError

from .test_api import FakeResponse, make_client
from .test_app_parity import MON_A, MON_B, TUE_OLD, rename_coordinator
from .test_coordinator_robustness import batch
from .test_offline_readback import OFF_STATUS, packet
from .test_read_backs_and_options import FakeProtection, status
from .test_resilience import MASTER, polling_coordinator, write_coordinator
from .test_schedule_coordinator import NEW, SERIAL, build, key_of, payload_of, slot

SLEEP = "custom_components.ambientika_ventilation.api.asyncio.sleep"
MANUAL = AmbientikaStatus(
    serial_number=MASTER,
    operating_mode="ManualHeatRecovery",
    fan_speed="Low",
    humidity_level="Normal",
    light_sensor_level="Low",
    schedule_state="Off",
)


async def settle(times: int = 6) -> None:
    for _ in range(times):
        await asyncio.sleep(0)


# --- a fake schedule cloud ----------------------------------------

# fault -> (the cloud applied the request, the error the caller sees)
FAULTS: dict[str, tuple[bool, type[Exception]]] = {
    "timeout": (False, AmbientikaConnectionError),
    "applied_timeout": (True, AmbientikaConnectionError),
    "5xx": (False, AmbientikaServerError),
    "applied_5xx": (True, AmbientikaServerError),
    "429": (False, AmbientikaRateLimitError),
}


class FakeCloud:
    """A stateful schedule whose answers can get lost after the request applied."""

    def __init__(self, api: AsyncMock, *slots: AmbientikaTimeSlot) -> None:
        self.slots = list(slots)
        self.next_id = 100
        self.posts = 0
        self.deletes = 0
        self.faults: dict[str, list[Any]] = {"create": [], "delete": [], "update": []}
        self.read_faults: list[Exception | None] = []
        api.async_schedule.side_effect = self.read
        api.async_create_time_slot.side_effect = self.create
        api.async_delete_time_slot.side_effect = self.delete
        api.async_update_time_slot.side_effect = self.update

    def values(self) -> list[tuple[Any, ...]]:
        return sorted(
            (parse_day(i.day_of_week), i.start_time, i.end_time, i.operating_mode)
            for i in self.slots
        )

    def _fault(self, kind: str) -> tuple[bool, Exception | None]:
        """Return whether to apply the request and which error to raise."""
        fault = self.faults[kind].pop(0) if self.faults[kind] else None
        if fault is None:
            return True, None
        if isinstance(fault, Exception):
            return False, fault
        applied, error = FAULTS[fault]
        return applied, error(
            "lost", status=500
        ) if error is AmbientikaServerError else error("lost")

    async def read(self, device_id: int) -> dict[str, Any]:
        if self.read_faults:
            fault = self.read_faults.pop(0)
            if fault is not None:
                raise fault
        return payload_of(*self.slots)

    async def create(self, device_id: int, **kwargs: Any) -> None:
        self.posts += 1
        apply, error = self._fault("create")
        if apply:
            day = parse_day(kwargs["day_of_week"])
            start = parse_clock(kwargs["start_time"])
            end = parse_clock(kwargs["end_time"])
            assert day is not None and start is not None and end is not None
            for item in self.slots:
                interval = slot_interval(item)
                if (
                    interval
                    and interval[0] == day
                    and start < interval[2]
                    and interval[1] < end
                ):
                    raise AmbientikaScheduleOverlapError("overlap", status=400)
            self.next_id += 1
            self.slots.append(
                slot(
                    self.next_id,
                    DAYS_OF_WEEK[day],
                    format_clock(start),
                    format_clock(end),
                    operating_mode=kwargs["operating_mode"],
                    fan_speed=kwargs["fan_speed"],
                    humidity_level=kwargs["humidity_level"],
                    light_sensor_level=kwargs["light_sensor_level"],
                )
            )
        if error is not None:
            raise error

    async def update(self, device_id: int, slot_id: int, **kwargs: Any) -> None:
        _apply, error = self._fault("update")
        if error is not None:
            raise error

    async def delete(self, device_id: int, slot_id: int) -> None:
        self.deletes += 1
        apply, error = self._fault("delete")
        found = [item for item in self.slots if item.slot_id == slot_id]
        if apply and found:
            self.slots.remove(found[0])
        if error is not None:
            raise error
        if not found:
            raise AmbientikaTimeSlotNotFoundError("gone", status=404)


def cloud_build(hass, *slots: AmbientikaTimeSlot, **options: Any):
    coordinator, api = build(hass, slots=slots, **options)
    return coordinator, api, FakeCloud(api, *slots)


# --- create: a lost answer never creates a second slot ------------------------


@pytest.mark.parametrize("fault", ["applied_timeout", "applied_5xx"])
async def test_create_whose_answer_was_lost_is_not_sent_again(hass, fault) -> None:
    coordinator, _api, cloud = cloud_build(hass, slot(1))
    cloud.faults["create"] = [fault]

    await coordinator.async_create_time_slot(SERIAL, **NEW)

    assert cloud.posts == 1
    assert len(cloud.slots) == 2
    assert len(coordinator.data.devices[SERIAL].schedule.time_slots) == 2


@pytest.mark.parametrize("fault", ["timeout", "5xx", "429"])
async def test_create_that_never_arrived_is_repeated_after_a_read(hass, fault) -> None:
    coordinator, api, cloud = cloud_build(hass, slot(1))
    cloud.faults["create"] = [fault]

    await coordinator.async_create_time_slot(SERIAL, **NEW)

    assert cloud.posts == 2
    assert len(cloud.slots) == 2
    # read before the write, read to verify the first attempt, read after
    assert api.async_schedule.await_count == 3


async def test_create_gives_up_after_three_unanswered_attempts(hass) -> None:
    coordinator, _api, cloud = cloud_build(hass, slot(1))
    cloud.faults["create"] = ["timeout"] * 5

    assert (
        await key_of(coordinator.async_create_time_slot(SERIAL, **NEW))
        == "schedule_cloud_unreachable"
    )

    assert cloud.posts == 3
    assert len(cloud.slots) == 1


async def test_create_is_not_repeated_when_the_outcome_cannot_be_read(hass) -> None:
    """No blind retry: without a readable schedule the first request stands."""
    coordinator, _api, cloud = cloud_build(hass, slot(1))
    cloud.faults["create"] = ["applied_timeout"]
    cloud.read_faults = [None, AmbientikaConnectionError("down")]

    assert (
        await key_of(coordinator.async_create_time_slot(SERIAL, **NEW))
        == "schedule_cloud_unreachable"
    )

    assert cloud.posts == 1
    assert len(cloud.slots) == 2
    assert SERIAL in coordinator._schedule_due  # the next poll shows the truth


async def test_create_is_not_taken_for_done_because_a_similar_slot_exists(hass) -> None:
    """A slot that was there before the request is not the request's slot."""
    twin = slot(
        1, "Monday", "10:00:00", "11:00:00", operating_mode="Night", fan_speed="Low"
    )
    coordinator, _api, cloud = cloud_build(hass, twin)
    cloud.faults["create"] = ["timeout"]

    assert (
        await key_of(coordinator.async_create_time_slot(SERIAL, **NEW))
        == "time_slot_overlap"
    )

    assert len(cloud.slots) == 1


# --- copy day ----------------------------------------


def day_values(cloud: FakeCloud, day: int) -> list[tuple[Any, ...]]:
    return [item for item in cloud.values() if item[0] == day]


async def test_copy_day_with_a_lost_create_answer_has_no_duplicate(hass) -> None:
    coordinator, _api, cloud = cloud_build(hass, MON_A, MON_B, TUE_OLD)
    cloud.faults["create"] = [None, "applied_timeout"]

    assert await coordinator.async_copy_schedule_day(SERIAL, "monday", ["tuesday"]) == 2

    assert cloud.posts == 2
    assert day_values(cloud, 2) == [
        (2, "07:00:00", "09:00:00", "ManualHeatRecovery"),
        (2, "18:00:00", "20:00:00", "Night"),
    ]


async def test_copy_day_repeats_a_create_that_never_arrived(hass) -> None:
    coordinator, _api, cloud = cloud_build(hass, MON_A, TUE_OLD)
    cloud.faults["create"] = ["5xx"]

    await coordinator.async_copy_schedule_day(SERIAL, "monday", ["tuesday"])

    assert cloud.posts == 2
    assert day_values(cloud, 2) == [(2, "07:00:00", "09:00:00", "ManualHeatRecovery")]


@pytest.mark.parametrize("fault", ["timeout", "applied_timeout"])
async def test_copy_day_with_a_timed_out_delete_restores_the_day_once(
    hass, fault
) -> None:
    coordinator, _api, cloud = cloud_build(hass, MON_A, MON_B, TUE_OLD)
    cloud.faults["delete"] = [fault]

    assert (
        await key_of(coordinator.async_copy_schedule_day(SERIAL, "monday", ["tuesday"]))
        == "schedule_cloud_unreachable"
    )

    # Whether or not the delete reached the cloud, Tuesday is as it was, once.
    assert day_values(cloud, 2) == [(2, "10:00:00", "11:00:00", "ManualHeatRecovery")]
    assert len(day_values(cloud, 1)) == 2
    assert len(coordinator.data.devices[SERIAL].schedule.time_slots) == 3


async def test_copy_day_rolls_back_on_a_rejection_in_the_middle(hass) -> None:
    coordinator, _api, cloud = cloud_build(hass, MON_A, MON_B, TUE_OLD)
    cloud.faults["create"] = [
        None,
        ScheduleValidationError("schedule_invalid_value", field="x", value="y"),
    ]

    assert (
        await key_of(coordinator.async_copy_schedule_day(SERIAL, "monday", ["tuesday"]))
        == "schedule_invalid_value"
    )

    assert day_values(cloud, 2) == [(2, "10:00:00", "11:00:00", "ManualHeatRecovery")]


async def test_restore_keeps_slots_with_a_fan_speed_the_cloud_never_takes(hass) -> None:
    odd = slot(3, "Tuesday", "10:00:00", "11:00:00", fan_speed="Night")
    coordinator, _api, cloud = cloud_build(hass, MON_A, odd)
    cloud.faults["create"] = [ScheduleValidationError("schedule_invalid_value")]

    await key_of(coordinator.async_copy_schedule_day(SERIAL, "monday", ["tuesday"]))

    assert day_values(cloud, 2) == [(2, "10:00:00", "11:00:00", "ManualHeatRecovery")]
    assert cloud.slots[-1].fan_speed == "Low"


# --- update, delete, clear ------------------------------------------------------


@pytest.mark.parametrize("fault", ["timeout", "5xx"])
async def test_update_with_a_lost_answer_publishes_what_the_cloud_has(
    hass, fault
) -> None:
    coordinator, api, cloud = cloud_build(hass, slot(1))
    cloud.faults["update"] = [AmbientikaConnectionError("lost")]
    reads = api.async_schedule.await_count

    key = await key_of(
        coordinator.async_update_time_slot(SERIAL, 1, operating_mode="Night")
    )

    assert key == "schedule_cloud_unreachable"
    assert api.async_schedule.await_count == reads + 2  # before, and after the failure


async def test_delete_with_a_lost_answer_publishes_what_the_cloud_has(hass) -> None:
    coordinator, _api, cloud = cloud_build(hass, slot(1), slot(2, start="12:00:00"))
    cloud.faults["delete"] = ["applied_timeout"]

    assert (
        await key_of(coordinator.async_delete_time_slot(SERIAL, 1))
        == "schedule_cloud_unreachable"
    )

    assert [
        item.slot_id for item in coordinator.data.devices[SERIAL].schedule.time_slots
    ] == [2]


async def test_delete_of_a_slot_that_is_gone_is_success(hass) -> None:
    coordinator, _api, cloud = cloud_build(hass, slot(2))
    await coordinator.async_delete_time_slot(SERIAL, 1)
    assert cloud.deletes == 1


# --- schedule writes and polls / fan commands -------------------------------------


async def test_poll_read_of_the_schedule_does_not_overwrite_a_newer_write(hass) -> None:
    coordinator, api, cloud = cloud_build(hass, slot(1))
    coordinator._feature_flags = {"weeklyScheduler": True}
    unit = coordinator.data.devices[SERIAL]
    coordinator._known_devices = {SERIAL: unit.device}
    coordinator._schedule_due.add(SERIAL)
    stale = payload_of(slot(1))
    gate = asyncio.Event()
    first = True

    async def read(device_id: int) -> dict[str, Any]:
        nonlocal first
        if first:
            first = False
            await gate.wait()
            return stale  # a read that started before the write
        return await cloud.read(device_id)

    api.async_schedule.side_effect = read
    poll = asyncio.create_task(coordinator._async_refresh_schedules({SERIAL: MANUAL}))
    await settle()
    await coordinator.async_create_time_slot(SERIAL, **NEW)
    gate.set()
    await poll

    assert len(coordinator._schedules[SERIAL].time_slots) == 2
    assert len(coordinator.data.devices[SERIAL].schedule.time_slots) == 2


async def test_a_long_schedule_write_does_not_hold_back_fan_commands(hass) -> None:
    coordinator, api = write_coordinator(hass, OFF_STATUS)
    api.async_device_status.return_value = packet(operatingMode="Auto")

    async with coordinator._schedule_write(MASTER):
        await asyncio.wait_for(
            coordinator.async_write_state(MASTER, operating_mode="Auto"), 2
        )

    api.async_change_mode.assert_awaited_once()


async def test_fan_commands_do_not_hold_back_schedule_writes(hass) -> None:
    coordinator, _api, cloud = cloud_build(hass)
    async with coordinator._write_lock(SERIAL):
        await asyncio.wait_for(coordinator.async_create_time_slot(SERIAL, **NEW), 2)
    assert cloud.posts == 1


async def test_schedule_writes_of_one_unit_run_one_after_the_other(hass) -> None:
    coordinator, api, cloud = cloud_build(hass)
    gate = asyncio.Event()
    entered = 0
    real = cloud.create

    async def slow(device_id: int, **kwargs: Any) -> None:
        nonlocal entered
        entered += 1
        await gate.wait()
        await real(device_id, **kwargs)

    api.async_create_time_slot.side_effect = slow
    other = {**NEW, "start_time": time(12, 0), "end_time": time(13, 0)}
    first = asyncio.create_task(coordinator.async_create_time_slot(SERIAL, **NEW))
    second = asyncio.create_task(coordinator.async_create_time_slot(SERIAL, **other))
    await settle()
    assert entered == 1
    gate.set()
    await asyncio.gather(first, second)

    assert entered == 2
    assert len(cloud.slots) == 2


# --- change-mode: ordering, outages, cancellation -----------------------------------


async def test_concurrent_commands_for_one_unit_apply_in_order_and_the_last_wins(
    hass,
) -> None:
    coordinator, api = write_coordinator(hass, MANUAL)
    api.async_device_status.return_value = packet(
        operatingMode="ManualHeatRecovery", fanSpeed="Low"
    )
    gate = asyncio.Event()
    sent: list[str] = []

    async def change_mode(serial: str, **values: Any) -> None:
        sent.append(values["fan_speed"])
        await gate.wait()

    api.async_change_mode.side_effect = change_mode
    first = asyncio.create_task(coordinator.async_write_state(MASTER, fan_speed="High"))
    await settle()
    second = asyncio.create_task(coordinator.async_write_state(MASTER, fan_speed="Low"))
    await settle()
    assert sent == ["High"]  # the second waits for the unit's lock
    gate.set()
    await asyncio.gather(first, second)

    assert sent == ["High", "Low"]
    assert coordinator.data.devices[MASTER].status.fan_speed == "Low"


async def test_commands_that_arrive_together_are_one_request(hass) -> None:
    coordinator, api = write_coordinator(hass, OFF_STATUS)
    api.async_device_status.return_value = packet(
        operatingMode="Auto", humidityLevel="Dry"
    )
    await asyncio.gather(
        coordinator.async_write_state(MASTER, operating_mode="Auto"),
        coordinator.async_write_state(MASTER, humidity_level="Dry"),
    )

    api.async_change_mode.assert_awaited_once()
    assert api.async_change_mode.await_args.kwargs["operating_mode"] == "Auto"
    assert api.async_change_mode.await_args.kwargs["humidity_level"] == "Dry"


async def test_a_write_during_a_poll_is_not_overwritten_by_the_poll(
    hass, houses_payload, status_payload
) -> None:
    coordinator, api = polling_coordinator(hass, houses_payload)
    api.async_house_devices_status.return_value = batch(status_payload)
    coordinator.data = await coordinator._async_update_data()
    gate = asyncio.Event()

    async def slow_batch(house_id: int) -> dict[str, Any]:
        await gate.wait()
        return batch(status_payload)  # still the state before the command

    api.async_house_devices_status.side_effect = slow_batch
    api.async_device_status.return_value = {**status_payload, "operatingMode": "Auto"}
    poll = asyncio.create_task(coordinator._async_update_data())
    await settle()
    await coordinator.async_write_state(MASTER, operating_mode="Auto")
    gate.set()
    data = await poll

    assert data.devices[MASTER].status.operating_mode == "Auto"
    assert coordinator.discarded_polls == 1


async def test_a_stale_read_back_is_never_confirmed(hass) -> None:
    coordinator, api = write_coordinator(hass, OFF_STATUS)
    api.async_device_status.return_value = packet()  # the cloud still says Off
    observer = MagicMock()
    observer.command_sent.return_value = 7
    coordinator.command_observer = observer

    matched = await coordinator._async_execute_write(MASTER, {"operating_mode": "Auto"})

    assert matched is False
    observer.command_confirmed.assert_not_called()
    assert api.async_device_status.await_count == 2
    # The written value is shown, but only as the expected one.
    assert coordinator.data.devices[MASTER].status.operating_mode == "Auto"


async def test_read_back_checks_only_the_written_fields(hass) -> None:
    """Fields the mode ignores or the user did not touch do not block the match."""
    coordinator, api = write_coordinator(hass, MANUAL)
    api.async_device_status.return_value = packet(
        operatingMode="ManualHeatRecovery", fanSpeed="High", humidityLevel="Wet"
    )

    matched = await coordinator._async_execute_write(MASTER, {"fan_speed": "High"})

    assert matched is True
    assert api.async_device_status.await_count == 1


async def test_a_write_during_a_protection_hold_waits_for_nothing_and_sends_nothing(
    hass,
) -> None:
    coordinator, api = write_coordinator(hass, status())
    protection = FakeProtection()
    coordinator.protection = protection  # type: ignore[assignment]
    gate = asyncio.Event()

    async def change_mode(serial: str, **values: Any) -> None:
        await gate.wait()

    api.async_change_mode.side_effect = change_mode
    protective = asyncio.create_task(
        coordinator.async_write_state(MASTER, operating_mode="Auto", force=True)
    )
    await settle()
    protection.hold()
    # The protective write is in flight under the lock; the user's change is
    # kept as the new baseline at once and never reaches the unit.
    await asyncio.wait_for(coordinator.async_write_state(MASTER, fan_speed="High"), 1)
    gate.set()
    await protective

    api.async_change_mode.assert_awaited_once()
    assert protection.controller.holds[MASTER].fan_speed == "High"


@pytest.mark.parametrize(
    "error", [AmbientikaConnectionError("down"), AmbientikaServerError(status=503)]
)
async def test_commands_queued_behind_a_failed_one_fail_fast(hass, error) -> None:
    """During an outage nothing waits through it and replays old commands."""
    coordinator, api = write_coordinator(hass, MANUAL)
    gate = asyncio.Event()

    async def change_mode(serial: str, **values: Any) -> None:
        await gate.wait()
        raise error

    api.async_change_mode.side_effect = change_mode
    first = asyncio.create_task(coordinator.async_write_state(MASTER, fan_speed="High"))
    await settle()
    second = asyncio.create_task(coordinator.async_write_state(MASTER, fan_speed="Low"))
    await settle()
    gate.set()
    results = await asyncio.gather(first, second, return_exceptions=True)

    assert all(isinstance(result, HomeAssistantError) for result in results)
    assert api.async_change_mode.await_count == 1
    expected = (
        "cloud_unreachable"
        if isinstance(error, AmbientikaConnectionError)
        else "cloud_command_failed"
    )
    assert results[0].translation_key == expected
    assert results[1].translation_key == "cloud_unreachable"

    # A command issued after the failure is tried again.
    api.async_change_mode.side_effect = None
    api.async_device_status.return_value = packet(
        operatingMode="ManualHeatRecovery", fanSpeed="High"
    )
    await coordinator.async_write_state(MASTER, fan_speed="High")
    assert api.async_change_mode.await_count == 2


async def test_unreachable_cloud_is_reported_as_such_and_rolls_back(hass) -> None:
    coordinator, api = write_coordinator(hass, MANUAL)
    coordinator.hub = MagicMock()
    observer = MagicMock()
    observer.command_sent.return_value = 3
    coordinator.command_observer = observer
    api.async_change_mode.side_effect = AmbientikaConnectionError("down")

    with pytest.raises(HomeAssistantError) as error:
        await coordinator.async_write_state(MASTER, fan_speed="High")

    assert error.value.translation_key == "cloud_unreachable"
    coordinator.hub.clear_expected.assert_called_once()
    observer.command_rejected.assert_called_once_with(MASTER, 3)
    assert coordinator.data.devices[MASTER].status.fan_speed == "Low"


async def test_cancelled_command_does_not_leave_expected_values_behind(hass) -> None:
    coordinator, api = write_coordinator(hass, MANUAL)
    coordinator.hub = MagicMock()
    observer = MagicMock()
    observer.command_sent.return_value = 4
    coordinator.command_observer = observer
    api.async_change_mode.side_effect = asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await coordinator._async_execute_write(MASTER, {"fan_speed": "High"})

    coordinator.hub.clear_expected.assert_called_once()
    observer.command_rejected.assert_called_once_with(MASTER, 4)


async def test_404_status_packet_on_a_command_is_an_offline_unit() -> None:
    client = make_client([FakeResponse(404, "Status packet not found!")])
    with pytest.raises(AmbientikaStatusUnavailableError):
        await client.async_change_mode(
            MASTER,
            operating_mode="Auto",
            fan_speed="Low",
            humidity_level="Normal",
            light_sensor_level="Low",
        )


# --- filter reset ----------------------------------------


async def test_two_presses_of_the_filter_reset_send_one_request(hass) -> None:
    coordinator, api = write_coordinator(
        hass,
        AmbientikaStatus(
            serial_number=MASTER, operating_mode="Auto", filter_status="Bad"
        ),
    )
    api.async_device_status.return_value = packet(filtersStatus="Good")

    async def reset(serial: str) -> None:
        await settle(2)

    api.async_reset_filter.side_effect = reset
    await asyncio.gather(
        coordinator.async_reset_filter(MASTER), coordinator.async_reset_filter(MASTER)
    )

    api.async_reset_filter.assert_awaited_once()


async def test_filter_reset_during_an_outage_says_so(hass) -> None:
    coordinator, api = write_coordinator(
        hass,
        AmbientikaStatus(
            serial_number=MASTER, operating_mode="Auto", filter_status="Bad"
        ),
    )
    api.async_reset_filter.side_effect = AmbientikaConnectionError("down")

    with pytest.raises(HomeAssistantError) as error:
        await coordinator.async_reset_filter(MASTER)
    assert error.value.translation_key == "cloud_unreachable"

    # A second press right behind a failed one does not wait out the outage.
    coordinator._write_failed_at[MASTER] = float("inf")
    with pytest.raises(HomeAssistantError) as error:
        await coordinator.async_reset_filter(MASTER)
    assert error.value.translation_key == "cloud_unreachable"
    api.async_reset_filter.assert_awaited_once()


# --- rename ----------------------------------------


async def test_rename_is_repeated_safely_after_a_lost_answer() -> None:
    client = make_client([FakeResponse(503), FakeResponse(200)])

    with patch(SLEEP):
        await client.async_rename_device(5, "Kitchen")

    calls = client._session.request.await_args_list
    assert len(calls) == 2
    assert (
        calls[0].kwargs["json"]
        == calls[1].kwargs["json"]
        == {
            "deviceId": 5,
            "newName": "Kitchen",
        }
    )


async def test_renames_of_one_object_are_sent_in_order(hass) -> None:
    coordinator, api = rename_coordinator(hass)
    gate = asyncio.Event()
    sent: list[str] = []

    async def rename(target: int, name: str) -> None:
        sent.append(name)
        await gate.wait()

    api.async_rename_device.side_effect = rename
    first = asyncio.create_task(coordinator.async_rename(SERIAL, "device", "First"))
    await settle()
    second = asyncio.create_task(coordinator.async_rename(SERIAL, "device", "Second"))
    await settle()
    assert sent == ["First"]
    gate.set()
    await asyncio.gather(first, second)

    assert sent == ["First", "Second"]


async def test_renames_of_different_objects_do_not_wait_for_each_other(hass) -> None:
    coordinator, api = rename_coordinator(hass)
    gate = asyncio.Event()

    async def rename(target: int, name: str) -> None:
        await gate.wait()

    api.async_rename_device.side_effect = rename
    first = asyncio.create_task(coordinator.async_rename(SERIAL, "device", "First"))
    await settle()
    await asyncio.wait_for(coordinator.async_rename(SERIAL, "zone", "Zone"), 1)
    gate.set()
    await first
    api.async_rename_zone.assert_awaited_once()


async def test_a_failed_rename_changes_nothing_locally(hass) -> None:
    coordinator, api = rename_coordinator(hass)
    api.async_rename_device.side_effect = AmbientikaConnectionError("down")

    with pytest.raises(HomeAssistantError) as error:
        await coordinator.async_rename(SERIAL, "device", "New")

    assert error.value.translation_key == "rename_failed"
    coordinator.async_request_refresh.assert_not_called()
