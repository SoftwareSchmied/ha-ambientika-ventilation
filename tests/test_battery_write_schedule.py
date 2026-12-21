# ruff: noqa: RUF059, RUF007
"""Battery T2: random cloud faults against the schedule write operations."""

from __future__ import annotations

import random
from datetime import time
from typing import Any

import pytest
from custom_components.ambientika_ventilation.api import AmbientikaTimeSlotNotFoundError
from homeassistant.exceptions import HomeAssistantError

from .battery_write_helpers import fuzz_iterations, fuzz_seed
from .test_schedule_coordinator import SERIAL, slot
from .test_write_safety import cloud_build

FAULT_POOL = (
    None,
    None,
    None,
    "timeout",
    "applied_timeout",
    "5xx",
    "applied_5xx",
    "429",
)
SOURCE = (
    slot(1, "Monday", "07:00:00", "09:00:00", fan_speed="Low"),
    slot(2, "Monday", "18:00:00", "20:00:00", operating_mode="Night"),
)
TARGETS = (
    slot(3, "Tuesday", "10:00:00", "11:00:00"),
    slot(4, "Wednesday", "06:00:00", "07:00:00", operating_mode="Intake"),
)


def day_values(cloud, day: int) -> list[tuple[Any, ...]]:
    return [item for item in cloud.values() if item[0] == day]


def full_values(cloud) -> list[tuple[Any, ...]]:
    return sorted(
        (
            item.day_of_week,
            item.start_time,
            item.end_time,
            item.operating_mode,
            item.fan_speed,
            item.humidity_level,
            item.light_sensor_level,
        )
        for item in cloud.slots
    )


def assert_cloud_is_sane(cloud) -> None:
    keys = full_values(cloud)
    assert len(keys) == len(set(keys)), f"duplicate slot: {keys}"
    by_day: dict[str, list[tuple[str, str]]] = {}
    for item in cloud.slots:
        by_day.setdefault(str(item.day_of_week), []).append(
            (item.start_time, item.end_time)
        )
    for spans in by_day.values():
        spans.sort()
        for (_s1, e1), (s2, _e2) in zip(spans, spans[1:], strict=False):
            assert e1 <= s2, f"overlap: {spans}"


@pytest.mark.parametrize("seed", [11, 12, 13])
async def test_schedule_operations_with_random_faults(hass, seed: int) -> None:
    rng = random.Random(fuzz_seed(seed))
    for _ in range(fuzz_iterations(60)):
        coordinator, _api, cloud = cloud_build(hass, *SOURCE, *TARGETS)
        for kind in ("create", "delete"):
            cloud.faults[kind] = [rng.choice(FAULT_POOL) for _ in range(8)]
        operation = rng.choice(("create", "delete", "clear", "copy"))
        before = full_values(cloud)
        try:
            if operation == "create":
                start = rng.choice((time(12, 0), time(14, 30), time(21, 0)))
                end = time(start.hour + 1, start.minute)
                await coordinator.async_create_time_slot(
                    SERIAL,
                    day_of_week=rng.choice(("monday", "thursday")),
                    start_time=start,
                    end_time=end,
                    operating_mode="Night",
                )
                outcome = "ok"
            elif operation == "delete":
                await coordinator.async_delete_time_slot(SERIAL, rng.randint(1, 5))
                outcome = "ok"
            elif operation == "clear":
                deleted = await coordinator.async_clear_schedule(SERIAL)
                assert not cloud.slots, "cleared but slots remain"
                assert deleted <= len(before)
                outcome = "ok"
            else:
                targets = rng.choice(
                    (["tuesday"], ["tuesday", "wednesday"], ["friday"])
                )
                await coordinator.async_copy_schedule_day(SERIAL, "monday", targets)
                outcome = "ok"
        except HomeAssistantError as err:
            assert getattr(err, "translation_key", None), repr(err)
            outcome = err.translation_key
        assert_cloud_is_sane(cloud)
        if operation == "copy" and outcome == "ok":
            for index, day in ((2, "tuesday"), (3, "wednesday"), (5, "friday")):
                if day in targets:
                    assert [v[1:] for v in day_values(cloud, index)] == [
                        v[1:] for v in day_values(cloud, 1)
                    ], (day, cloud.values())
        if operation == "copy" and outcome not in (
            "ok",
            "schedule_copy_restore_failed",
        ):
            # a refused copy leaves the schedule as it was
            assert full_values(cloud) == before, (outcome, targets)
        if operation == "create" and outcome == "ok":
            assert len(cloud.slots) == len(before) + 1
        if operation == "create":
            assert len(cloud.slots) <= len(before) + 1
        await coordinator.async_shutdown()


async def test_delete_of_a_missing_slot_never_fails(hass) -> None:
    coordinator, api, cloud = cloud_build(hass, *SOURCE)
    api.async_delete_time_slot.side_effect = AmbientikaTimeSlotNotFoundError(
        "gone", status=404
    )
    await coordinator.async_delete_time_slot(SERIAL, 99)
    assert await coordinator.async_clear_schedule(SERIAL) == 0
    await coordinator.async_shutdown()
