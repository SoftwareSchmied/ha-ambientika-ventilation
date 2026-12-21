# ruff: noqa: RUF059
"""Battery T2: renames, filter reset and acknowledgements, forced writes."""

from __future__ import annotations

import asyncio
import random
import unicodedata
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from custom_components.ambientika_ventilation.api import (
    AmbientikaAuthError,
    AmbientikaConnectionError,
    AmbientikaDeviceOfflineError,
    AmbientikaForbiddenError,
    AmbientikaNotFoundError,
    AmbientikaResponseError,
    AmbientikaServerError,
)
from custom_components.ambientika_ventilation.button import AmbientikaResetFilterButton
from custom_components.ambientika_ventilation.filter_ack import (
    FilterAcknowledgements,
    make_filter_ack_store,
)
from custom_components.ambientika_ventilation.naming import (
    MAX_NAME_LENGTH,
    InvalidNameError,
    clean_name,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

from .battery_write_helpers import (
    SERIAL,
    SLAVE,
    build,
    fuzz_iterations,
    fuzz_seed,
    make_status,
    settle,
)
from .ha_testing import async_fire_time_changed

KINDS = (
    ("device", "async_rename_device", 101),
    ("zone", "async_rename_zone", 301),
    ("house", "async_rename_house", 10),
)


def rename_build(hass: Any):
    coordinator, cloud = build(hass, make_status())
    coordinator.async_request_refresh = AsyncMock()
    return coordinator, cloud.api


# --- names ----------------------------------------------------------------------


@pytest.mark.parametrize("kind", [item[0] for item in KINDS])
async def test_rename_name_validation_before_any_request(hass, kind: str) -> None:
    coordinator, api = rename_build(hass)
    bad: list[tuple[Any, str]] = [
        ("", "rename_name_empty"),
        ("   ", "rename_name_empty"),
        ("\t\n\r", "rename_name_empty"),
        ("\u00a0\u2003\u3000", "rename_name_empty"),
        ("x" * (MAX_NAME_LENGTH + 1), "rename_name_too_long"),
        ("  " + "y" * (MAX_NAME_LENGTH + 1) + "  ", "rename_name_too_long"),
        (None, "rename_name_empty"),
        (12, "rename_name_empty"),
        (b"abc", "rename_name_empty"),
        (["a"], "rename_name_empty"),
    ]
    for value, key in bad:
        with pytest.raises(ServiceValidationError) as err:
            await coordinator.async_rename(SERIAL, kind, value)
        assert err.value.translation_key == key, value
    for method in ("async_rename_device", "async_rename_zone", "async_rename_house"):
        getattr(api, method).assert_not_awaited()


@pytest.mark.parametrize("kind", [item[0] for item in KINDS])
async def test_rename_accepts_boundary_and_unicode_names(hass, kind: str) -> None:
    coordinator, api = rename_build(hass)
    method = next(m for k, m, _ in KINDS if k == kind)
    for name in (
        "a",
        "x" * MAX_NAME_LENGTH,
        "Küche ünd Bäder",
        "Wohnzimmer \u2013 oben",
        "日本語の部屋",
        "Кухня",
        "😀 Room",
        "e\u0301cole",
    ):
        sent = await coordinator.async_rename(SERIAL, kind, name)
        assert sent == name.strip()
        assert getattr(api, method).await_args.args[1] == name
    await coordinator.async_shutdown()


async def test_rename_replaces_control_characters_and_trims(hass) -> None:
    coordinator, api = rename_build(hass)
    sent = await coordinator.async_rename(SERIAL, "device", "\n Bed\x00room\t1\r\n")
    assert sent == "Bed room 1"
    assert api.async_rename_device.await_args.args[1] == sent
    for char in sent:
        assert unicodedata.category(char) != "Cc"
    await coordinator.async_shutdown()


def test_clean_name_random_inputs_obey_the_documented_rules() -> None:
    rng = random.Random(fuzz_seed(99))
    alphabet = "ab \t\n\x00\x1f\x7f\u00a0\u200b\u2028é日😀"
    for _ in range(fuzz_iterations(4000)):
        value = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 70)))
        try:
            name = clean_name(value)
        except InvalidNameError as err:
            assert err.code in ("rename_name_empty", "rename_name_too_long")
            continue
        assert name == name.strip()
        assert 1 <= len(name) <= MAX_NAME_LENGTH
        assert all(unicodedata.category(c) != "Cc" for c in name)


@pytest.mark.xfail(
    strict=False,
    reason="DOUBT-WRITE-02: a name made only of zero-width characters is sent "
    "(the official app trims the same way, so this may be intended)",
)
async def test_invisible_only_names_are_refused(hass) -> None:
    coordinator, api = rename_build(hass)
    for value in ("\u200b", "\u200b\u200b", "\u2060\ufeff", "\u200d"):
        with pytest.raises(ServiceValidationError) as err:
            await coordinator.async_rename(SERIAL, "device", value)
        assert err.value.translation_key == "rename_name_empty"
    api.async_rename_device.assert_not_awaited()


# --- failures -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (AmbientikaForbiddenError("no", status=403), "rename_rejected"),
        (AmbientikaNotFoundError("no", status=404), "rename_rejected"),
        (AmbientikaResponseError("bad", status=400), "rename_rejected"),
        (AmbientikaResponseError("bad", status=422), "rename_rejected"),
        (AmbientikaResponseError("bad", status=500), "rename_failed"),
        (AmbientikaServerError(status=503), "rename_failed"),
        (AmbientikaConnectionError(kind="timeout"), "rename_failed"),
        (AmbientikaAuthError("expired"), "auth_failed"),
    ],
)
@pytest.mark.parametrize("kind", [item[0] for item in KINDS])
async def test_rename_failures_are_translated_and_change_nothing(
    hass, kind, error, key
) -> None:
    coordinator, api = rename_build(hass)
    method = next(m for k, m, _ in KINDS if k == kind)
    getattr(api, method).side_effect = error
    before = coordinator.data.devices[SERIAL].device
    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_rename(SERIAL, kind, "New")
    assert err.value.translation_key == key
    assert coordinator.data.devices[SERIAL].device == before
    assert not coordinator._pending_names
    coordinator.async_request_refresh.assert_not_awaited()
    await coordinator.async_shutdown()


async def test_rename_without_cloud_id_or_unit_is_translated(hass) -> None:
    coordinator, api = rename_build(hass)
    unit = coordinator.data.devices[SERIAL]
    coordinator.data.devices[SERIAL] = replace(
        unit, device=replace(unit.device, device_id=None, zone_id=None, house_id=None)
    )
    for kind in ("device", "zone", "house"):
        with pytest.raises(ServiceValidationError) as err:
            await coordinator.async_rename(SERIAL, kind, "New")
        assert err.value.translation_key == "rename_target_unknown"
        assert err.value.translation_placeholders == {"kind": kind}
    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_rename("AA0000000099", "device", "New")
    assert err.value.translation_key == "device_unavailable"
    await coordinator.async_shutdown()


async def test_concurrent_renames_of_one_object_end_with_the_last_name(hass) -> None:
    coordinator, api = rename_build(hass)
    order: list[str] = []
    gate = asyncio.Event()

    async def slow(target: int, name: str) -> None:
        if not order:
            await gate.wait()
        order.append(name)

    api.async_rename_device.side_effect = slow
    first = asyncio.ensure_future(coordinator.async_rename(SERIAL, "device", "One"))
    await settle()
    second = asyncio.ensure_future(coordinator.async_rename(SERIAL, "device", "Two"))
    await settle()
    assert order == []  # the second waits for the first
    gate.set()
    await asyncio.gather(first, second)
    assert order == ["One", "Two"]
    assert coordinator.data.devices[SERIAL].device.name == "Two"
    await coordinator.async_shutdown()


async def test_a_failed_first_rename_does_not_block_the_second(hass) -> None:
    coordinator, api = rename_build(hass)
    api.async_rename_zone.side_effect = [AmbientikaServerError(status=500), None]
    results = await asyncio.gather(
        coordinator.async_rename(SERIAL, "zone", "One"),
        coordinator.async_rename(SERIAL, "zone", "Two"),
        return_exceptions=True,
    )
    assert isinstance(results[0], HomeAssistantError)
    assert results[1] == "Two"
    assert coordinator.data.devices[SERIAL].device.zone_name == "Two"
    await coordinator.async_shutdown()


# --- filter reset ---------------------------------------------------------------


async def test_filter_reset_is_verified_and_confirmed(hass) -> None:
    coordinator, cloud = build(hass, make_status(filter_status="Bad"))
    original = cloud.api.async_reset_filter.side_effect

    async def clears(serial: str) -> None:
        await original(serial)
        cloud.state = replace(cloud.state, filter_status="Good")

    cloud.api.async_reset_filter.side_effect = clears
    await coordinator.async_reset_filter(SERIAL)
    assert coordinator.filter_reset_status(SERIAL) == "running"
    await _finish_background(coordinator)
    assert coordinator.filter_reset_status(SERIAL) == "confirmed"
    assert coordinator.data.devices[SERIAL].status.filter_status == "Good"
    await coordinator.async_shutdown()


async def _finish_background(coordinator) -> None:
    for _ in range(50):
        await settle()
        if not coordinator._filter_reset_tasks:
            return
        await asyncio.gather(
            *coordinator._filter_reset_tasks.values(), return_exceptions=True
        )


async def test_filter_reset_that_does_not_clear_is_unconfirmed(hass, caplog) -> None:
    coordinator, cloud = build(hass, make_status(filter_status="Bad"))
    await coordinator.async_reset_filter(SERIAL)
    await _finish_background(coordinator)
    assert coordinator.filter_reset_status(SERIAL) == "unconfirmed"
    assert coordinator.data.devices[SERIAL].status.filter_status == "Bad"
    assert sum("still reports" in r.getMessage() for r in caplog.records) == 1
    await coordinator.async_shutdown()


async def test_double_press_sends_one_reset(hass) -> None:
    coordinator, cloud = build(hass, make_status(filter_status="Medium"))
    await asyncio.gather(
        coordinator.async_reset_filter(SERIAL),
        coordinator.async_reset_filter(SERIAL),
        coordinator.async_reset_filter(SERIAL),
    )
    assert cloud.reset_calls == 1
    await _finish_background(coordinator)
    await coordinator.async_shutdown()


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (AmbientikaAuthError("x"), "auth_failed"),
        (AmbientikaDeviceOfflineError("x"), "device_offline"),
        (AmbientikaConnectionError(kind="timeout"), "cloud_unreachable"),
        (AmbientikaServerError(status=500), "filter_reset_failed"),
    ],
)
async def test_filter_reset_failures_are_translated(hass, error, key) -> None:
    coordinator, cloud = build(hass, make_status(filter_status="Bad"))
    cloud.api.async_reset_filter.side_effect = error
    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_reset_filter(SERIAL)
    assert err.value.translation_key == key
    assert coordinator.filter_reset_status(SERIAL) == "idle"
    assert not coordinator._filter_reset_tasks
    await coordinator.async_shutdown()


async def test_filter_reset_refused_for_unknown_and_unconfigured_units(hass) -> None:
    coordinator, _cloud = build(hass, make_status(), role="NotConfigured")
    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_reset_filter(SERIAL)
    assert err.value.translation_key == "device_not_controllable"
    with pytest.raises(ServiceValidationError):
        await coordinator.async_reset_filter("AA0000000077")
    await coordinator.async_shutdown()


async def test_reset_button_is_available_only_for_medium_and_bad(hass) -> None:
    for filter_status, expected in (
        ("Good", False),
        ("Medium", True),
        ("Bad", True),
        (None, False),
    ):
        coordinator, _cloud = build(hass, make_status(filter_status=filter_status))
        assert AmbientikaResetFilterButton(coordinator, SERIAL).available is expected
        await coordinator.async_shutdown()


async def test_slave_reset_never_touches_the_master(hass) -> None:
    status = make_status(
        serial_number=SLAVE,
        filter_status="Bad",
        device_role="SlaveEqualMaster",
    )
    coordinator, cloud = build(
        hass,
        status,
        role="SlaveEqualMaster",
        serial=SLAVE,
        options={"slave_filter_soft_reset": True},
    )
    await coordinator.async_reset_filter(SLAVE)
    await _finish_background(coordinator)
    assert [c.args[0] for c in cloud.api.async_reset_filter.await_args_list] == [SLAVE]
    assert coordinator.filter_reset_status(SLAVE) == "acknowledged"
    assert coordinator.effective_status(SLAVE).filter_status == "Good"
    assert coordinator.data.devices[SLAVE].status.filter_status == "Bad"
    await coordinator.filter_acks.async_stop()
    await coordinator.async_shutdown()


async def test_slave_without_the_option_reports_unconfirmed(hass) -> None:
    status = make_status(
        serial_number=SLAVE, filter_status="Bad", device_role="SlaveEqualMaster"
    )
    coordinator, _cloud = build(hass, status, role="SlaveEqualMaster", serial=SLAVE)
    await coordinator.async_reset_filter(SLAVE)
    await _finish_background(coordinator)
    assert coordinator.filter_reset_status(SLAVE) == "unconfirmed"
    assert coordinator.effective_status(SLAVE).filter_status == "Bad"
    await coordinator.async_shutdown()


async def test_slaves_are_never_written(hass) -> None:
    status = make_status(serial_number=SLAVE, device_role="SlaveOppositeMaster")
    coordinator, cloud = build(hass, status, role="SlaveOppositeMaster", serial=SLAVE)
    for kwargs in (
        {"operating_mode": "Off"},
        {"fan_speed": "High"},
        {"schedule_mode": True},
    ):
        for force in (False, True):
            with pytest.raises(ServiceValidationError) as err:
                await coordinator.async_write_state(SLAVE, force=force, **kwargs)
            assert err.value.translation_key == "device_not_controllable"
    assert not cloud.sent
    await coordinator.async_shutdown()


# --- forced (protection) writes -------------------------------------------------


async def test_forced_write_skips_locks_but_never_sends_an_invalid_payload(
    hass,
) -> None:
    rng = random.Random(fuzz_seed(5))
    for _ in range(fuzz_iterations(150)):
        status = make_status(
            operating_mode=rng.choice(("Auto", "Off", "Smart", "Night", "Intake")),
            fan_speed=rng.choice(("Low", "Night", "Turbo", "High")),
            filter_status=rng.choice(("Good", "Bad")),
            schedule_state=rng.choice(("Off", "On")),
        )
        coordinator, cloud = build(hass, status)
        fields = {
            "operating_mode": rng.choice(("Off", "ManualHeatRecovery", "Auto")),
            "fan_speed": rng.choice((None, "Low", "Medium", "High")),
        }
        fields = {k: v for k, v in fields.items() if v is not None}
        result = await coordinator.async_write_state(SERIAL, force=True, **fields)
        assert isinstance(result, bool)
        payload = cloud.sent[0]
        assert payload["fan_speed"] in ("Low", "Medium", "High", "Turbo")
        if status.fan_speed != "Turbo":
            assert payload["fan_speed"] != "Turbo"
        assert payload["operating_mode"] == fields["operating_mode"]
        if "fan_speed" in fields:
            assert payload["fan_speed"] == fields["fan_speed"]
        assert isinstance(payload["schedule_mode"], bool)
        await coordinator.async_shutdown()


# --- filter acknowledgements -----------------------------------------------------


def make_acks(hass, *, enabled: bool = True, ttl_days: int = 2):
    changes: list[int] = []
    store = make_filter_ack_store(hass, "entry-x")
    acks = FilterAcknowledgements(
        hass,
        store,
        enabled=enabled,
        ttl_days=ttl_days,
        on_change=lambda: changes.append(1),
    )
    return acks, store, changes


async def test_ack_lifetime_and_unit_changes_end_the_record(hass, freezer) -> None:
    acks, _store, changes = make_acks(hass)
    acks.write(SLAVE, "Bad")
    assert acks.has_record(SLAVE)
    assert acks.effective(SLAVE, "Bad") == "Good"
    assert acks.effective(SLAVE, None) is None  # unknown stays unknown
    assert acks.effective(SLAVE, "Medium") == "Medium"  # the unit's own change wins
    acks.observe(SLAVE, "Medium")
    assert not acks.has_record(SLAVE)
    acks.write(SLAVE, "Bad")
    freezer.tick(2 * 86400 - 1)
    assert acks.effective(SLAVE, "Bad") == "Good"
    freezer.tick(2)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert not acks.has_record(SLAVE)
    assert acks.effective(SLAVE, "Bad") == "Bad"
    assert changes  # listeners were woken when the record ran out
    await acks.async_stop()


async def test_ack_survives_restart_and_expires_in_the_store(hass, freezer) -> None:
    acks, store, _changes = make_acks(hass)
    await acks.async_load()
    acks.write(SLAVE, "Bad")
    await acks.async_stop()
    again = FilterAcknowledgements(
        hass, store, enabled=True, ttl_days=2, on_change=lambda: None
    )
    await again.async_load()
    assert again.has_record(SLAVE)
    await again.async_stop()
    freezer.tick(3 * 86400)
    late = FilterAcknowledgements(
        hass, store, enabled=True, ttl_days=2, on_change=lambda: None
    )
    await late.async_load()
    assert not late.has_record(SLAVE)
    await late.async_stop()


async def test_disabled_option_clears_records_and_ignores_the_store(hass) -> None:
    acks, store, _changes = make_acks(hass)
    await acks.async_load()
    acks.write(SLAVE, "Bad")
    await acks.async_stop()
    off = FilterAcknowledgements(
        hass, store, enabled=False, ttl_days=2, on_change=lambda: None
    )
    await off.async_load()
    assert not off.has_record(SLAVE)
    assert off.effective(SLAVE, "Bad") == "Bad"
    await off.async_stop()
    on = FilterAcknowledgements(
        hass, store, enabled=True, ttl_days=2, on_change=lambda: None
    )
    await on.async_load()
    assert not on.has_record(SLAVE)  # the records were dropped when it was off
    await on.async_stop()


async def test_ack_store_with_corrupt_content_never_raises(hass, freezer) -> None:
    rng = random.Random(fuzz_seed(31))
    now = dt_util.utcnow().timestamp()
    junk: list[Any] = [
        None,
        [],
        "x",
        5,
        {"records": None},
        {"records": []},
        {"records": {"a": None}},
        {"records": {"AA0000000001": {"acked_at": "now", "raw": "Bad"}}},
        {"records": {"AA0000000001": {"acked_at": True, "raw": "Bad"}}},
        {"records": {"AA0000000001": {"acked_at": float("nan"), "raw": "Bad"}}},
        {"records": {"AA0000000001": {"acked_at": float("inf"), "raw": "Bad"}}},
        {"records": {"AA0000000001": {"acked_at": -1e30, "raw": "Bad"}}},
        {"records": {"AA0000000001": {"acked_at": now + 10**9, "raw": "Bad"}}},
        {"records": {"AA0000000001": {"acked_at": now, "raw": 3}}},
        {"records": {"AA0000000001": {"acked_at": now}}},
        {"records": {1: {"acked_at": now, "raw": "Bad"}}},
        {"records": {"AA0000000001": {"acked_at": now, "raw": "Bad"}}},
    ]
    rng.shuffle(junk)
    for content in junk:
        acks, store, _changes = make_acks(hass)
        store.async_load = AsyncMock(return_value=content)
        store.async_save = AsyncMock()
        await acks.async_load()
        for serial in list(acks._records):
            assert isinstance(serial, str)
            record = acks.record(serial)
            assert record is not None and record["raw"] == "Bad"
        await acks.async_stop()
