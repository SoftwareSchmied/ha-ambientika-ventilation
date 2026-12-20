"""Parity with the official app: Turbo flag fallback, rename, copy day."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from custom_components.ambientika_ventilation.actions import (
    RENAME_ACTIONS,
    async_register_actions,
)
from custom_components.ambientika_ventilation.api import (
    AmbientikaApiError,
    AmbientikaAuthError,
    AmbientikaConnectionError,
    AmbientikaForbiddenError,
    AmbientikaNotFoundError,
    AmbientikaResponseError,
    AmbientikaServerError,
    AmbientikaTimeSlotNotFoundError,
)
from custom_components.ambientika_ventilation.calendar import SERVICE_COPY_SCHEDULE_DAY
from custom_components.ambientika_ventilation.const import DOMAIN
from custom_components.ambientika_ventilation.coordinator import (
    AmbientikaCoordinator,
    make_feature_flags_store,
)
from custom_components.ambientika_ventilation.models import turbo_usable
from custom_components.ambientika_ventilation.naming import (
    InvalidNameError,
    clean_name,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .test_calendar import make_entity
from .test_schedule_coordinator import SERIAL, build, payload_of, slot


async def key_of(call) -> str:
    with pytest.raises((ServiceValidationError, HomeAssistantError)) as error:
        await call
    return error.value.translation_key


# --- turbo flag -------------------------------------------------------------


def test_a_missing_turbo_flag_counts_as_off_like_in_the_app() -> None:
    status = SimpleNamespace(turbo_available=True)
    assert turbo_usable(status, {}) is False
    assert turbo_usable(status, {"turboMode": False}) is False
    assert turbo_usable(status, {"turboMode": True}) is True


async def _discover(coordinator: AmbientikaCoordinator) -> None:
    await coordinator._async_update_data()


@pytest.fixture
def discovery(houses_payload, status_payload):
    api = AsyncMock()
    api.async_houses_info.return_value = houses_payload
    api.async_device_status.return_value = status_payload
    return api


async def test_flags_are_persisted_and_used_when_the_call_fails(
    hass, discovery
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    discovery.async_feature_flags.return_value = {"turboMode": True}
    first = AmbientikaCoordinator(hass, entry, discovery)
    await _discover(first)
    assert await make_feature_flags_store(hass, entry).async_load() == {
        "turboMode": True
    }

    # A restart plus one failed feature flag call must not hide Turbo.
    discovery.async_feature_flags.side_effect = AmbientikaConnectionError("down")
    second = AmbientikaCoordinator(hass, entry, discovery)
    data = await second._async_update_data()
    assert data.feature_flags == {"turboMode": True}


async def test_without_stored_flags_turbo_stays_off(hass, discovery) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    discovery.async_feature_flags.side_effect = AmbientikaConnectionError("down")
    data = await AmbientikaCoordinator(hass, entry, discovery)._async_update_data()
    assert data.feature_flags == {}
    assert turbo_usable(SimpleNamespace(turbo_available=True), data.feature_flags) is (
        False
    )


async def test_live_flags_win_and_garbage_in_the_store_is_ignored(
    hass, discovery
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    store = make_feature_flags_store(hass, entry)
    await store.async_save({"turboMode": True, "x": "text"})
    discovery.async_feature_flags.side_effect = AmbientikaConnectionError("down")
    data = await AmbientikaCoordinator(hass, entry, discovery)._async_update_data()
    assert data.feature_flags == {"turboMode": True}

    discovery.async_feature_flags.side_effect = None
    discovery.async_feature_flags.return_value = {"turboMode": False}
    coordinator = AmbientikaCoordinator(hass, entry, discovery)
    assert (await coordinator._async_update_data()).feature_flags == {
        "turboMode": False
    }
    assert await store.async_load() == {"turboMode": False}


async def test_store_problems_do_not_break_discovery(hass, discovery) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    discovery.async_feature_flags.return_value = {"turboMode": True}
    coordinator = AmbientikaCoordinator(hass, entry, discovery)
    coordinator._flags_store = MagicMock(
        async_save=AsyncMock(side_effect=OSError), async_load=AsyncMock()
    )
    assert (await coordinator._async_update_data()).feature_flags == {"turboMode": True}

    discovery.async_feature_flags.side_effect = AmbientikaConnectionError("down")
    other = AmbientikaCoordinator(hass, entry, discovery)
    other._flags_store = MagicMock(async_load=AsyncMock(side_effect=OSError))
    assert (await other._async_update_data()).feature_flags == {}
    other._flags_store = MagicMock(async_load=AsyncMock(return_value=["not", "a map"]))
    assert (await other._async_update_data()).feature_flags == {}


# --- names ------------------------------------------------------------------


def test_names_are_trimmed_and_checked_like_in_the_app() -> None:
    assert clean_name("  Living room ") == "Living room"
    assert clean_name("x" * 50) == "x" * 50
    for bad, code in (
        ("", "rename_name_empty"),
        ("   ", "rename_name_empty"),
        (None, "rename_name_empty"),
        ("x" * 51, "rename_name_too_long"),
    ):
        with pytest.raises(InvalidNameError) as error:
            clean_name(bad)
        assert error.value.code == code


@pytest.mark.parametrize(
    ("method", "path", "field"),
    [
        ("async_rename_house", "/house/rename-house", "houseId"),
        ("async_rename_zone", "/house/rename-zone", "zoneId"),
        ("async_rename_device", "/house/rename-device", "deviceId"),
    ],
)
async def test_rename_requests_use_the_paths_and_fields_of_the_app(
    method, path, field
) -> None:
    from .test_api import FakeResponse, make_client

    client = make_client([FakeResponse(200)])
    await getattr(client, method)(12, "  New name ")
    call = client._session.request.await_args
    assert call.args[0] == "POST"
    assert call.args[1].endswith(path)
    assert call.kwargs["json"] == {field: 12, "newName": "New name"}


async def test_rename_request_validates_before_sending() -> None:
    from custom_components.ambientika_ventilation.schedule import (
        ScheduleValidationError,
    )

    from .test_api import make_client

    client = make_client([])
    with pytest.raises(InvalidNameError):
        await client.async_rename_zone(1, " ")
    with pytest.raises(ScheduleValidationError):
        await client.async_rename_zone(0, "ok")
    client._session.request.assert_not_called()


def rename_coordinator(hass, **device_fields):
    coordinator, api = build(hass)
    unit = coordinator.data.devices[SERIAL]
    fields = {"zone_id": 5, "house_id": 9, **device_fields}
    coordinator.data.devices[SERIAL] = replace(
        unit, device=replace(unit.device, **fields)
    )
    coordinator.async_request_refresh = AsyncMock()
    return coordinator, api


@pytest.mark.parametrize(
    ("kind", "method", "target"),
    [
        ("device", "async_rename_device", 101),
        ("zone", "async_rename_zone", 5),
        ("house", "async_rename_house", 9),
    ],
)
async def test_rename_sends_and_triggers_an_early_discovery(
    hass, kind, method, target
) -> None:
    coordinator, api = rename_coordinator(hass)
    assert await coordinator.async_rename(SERIAL, kind, " Bedroom ") == "Bedroom"
    getattr(api, method).assert_awaited_once_with(target, "Bedroom")
    assert coordinator._rediscovery_requested is True
    coordinator.async_request_refresh.assert_awaited_once()


async def test_rename_follows_in_the_registry_unless_the_user_named_it(hass) -> None:
    coordinator, _ = rename_coordinator(hass)
    registry = dr.async_get(hass)
    entry = coordinator.config_entry
    plain = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, SERIAL)}, name="Old"
    )
    house = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "house_9")},
        name="Old house",
    )
    await coordinator.async_rename(SERIAL, "device", "New")
    await coordinator.async_rename(SERIAL, "house", "New house")
    await coordinator.async_rename(SERIAL, "zone", "Zone")
    assert registry.async_get(plain.id).name == "New"
    assert registry.async_get(house.id).name == "New house"

    registry.async_update_device(plain.id, name_by_user="Mine")
    await coordinator.async_rename(SERIAL, "device", "Newer")
    after = registry.async_get(plain.id)
    assert after.name_by_user == "Mine"
    assert after.name == "New"


async def test_rename_without_registry_device_is_fine(hass) -> None:
    coordinator, _ = rename_coordinator(hass)
    await coordinator.async_rename(SERIAL, "device", "New")


async def test_rename_validation_errors(hass) -> None:
    coordinator, api = rename_coordinator(hass, zone_id=None)
    assert await key_of(coordinator.async_rename(SERIAL, "device", " ")) == (
        "rename_name_empty"
    )
    assert await key_of(coordinator.async_rename(SERIAL, "device", "x" * 51)) == (
        "rename_name_too_long"
    )
    assert await key_of(coordinator.async_rename(SERIAL, "zone", "ok")) == (
        "rename_target_unknown"
    )
    assert await key_of(coordinator.async_rename("OTHER", "device", "ok")) == (
        "device_unavailable"
    )
    api.async_rename_zone.assert_not_called()
    coordinator.async_request_refresh.assert_not_called()


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (AmbientikaForbiddenError("no"), "rename_rejected"),
        (AmbientikaNotFoundError("gone"), "rename_rejected"),
        (AmbientikaResponseError("bad", status=400), "rename_rejected"),
        (AmbientikaResponseError("odd"), "rename_failed"),
        (AmbientikaServerError("5xx", status=500), "rename_failed"),
        (AmbientikaConnectionError("down"), "rename_failed"),
        (AmbientikaApiError("other"), "rename_failed"),
        (AmbientikaAuthError("401"), "auth_failed"),
    ],
)
async def test_rename_errors_are_translated(hass, error, key) -> None:
    coordinator, api = rename_coordinator(hass)
    api.async_rename_device.side_effect = error
    with patch.object(coordinator.config_entry, "async_start_reauth") as reauth:
        assert await key_of(coordinator.async_rename(SERIAL, "device", "n")) == key
    assert reauth.called is (key == "auth_failed")
    coordinator.async_request_refresh.assert_not_called()


# --- rename actions ---------------------------------------------------------


async def test_rename_actions_resolve_the_unit_and_reject_ambiguous_targets(
    hass,
) -> None:
    coordinator, _ = rename_coordinator(hass)
    entry = coordinator.config_entry
    entry.runtime_data = SimpleNamespace(coordinator=coordinator)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    coordinator.async_rename = AsyncMock(return_value="x")
    registry = dr.async_get(hass)
    unit = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, SERIAL)}
    )
    second_serial = "112233445566"
    coordinator.data.devices[second_serial] = replace(
        coordinator.data.devices[SERIAL],
        device=replace(
            coordinator.data.devices[SERIAL].device,
            serial_number=second_serial,
            device_id=102,
        ),
    )
    other = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, second_serial)}
    )
    stranger = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("other", "abc")}
    )
    house_device = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "house_9")}
    )
    from homeassistant.helpers import entity_registry as er

    entities = er.async_get(hass)
    sensor = entities.async_get_or_create(
        "sensor", DOMAIN, "u1", config_entry=entry, device_id=unit.id
    )
    orphan = entities.async_get_or_create("sensor", DOMAIN, "u2", config_entry=entry)

    async_register_actions(hass)
    assert set(RENAME_ACTIONS) <= set(hass.services.async_services()[DOMAIN])

    async def call(action, **data):
        await hass.services.async_call(DOMAIN, action, data, blocking=True)

    await call("rename_device", device_id=unit.id, name="Kitchen")
    coordinator.async_rename.assert_awaited_with(SERIAL, "device", "Kitchen")
    await call("rename_zone", entity_id=sensor.entity_id, name="Zone")
    coordinator.async_rename.assert_awaited_with(SERIAL, "zone", "Zone")
    # Two units of one house or zone are one target.
    await call("rename_house", device_id=[unit.id, other.id], name="Home")
    assert coordinator.async_rename.await_args.args[1:] == ("house", "Home")
    assert coordinator.async_rename.await_count == 3

    # Two different devices cannot get the same name.
    with pytest.raises(ServiceValidationError) as error:
        await call("rename_device", device_id=[unit.id, other.id], name="Same")
    assert error.value.translation_key == "rename_one_target"
    # Nothing of ours (stranger, house device, orphan or missing device).
    for target in (
        {"device_id": stranger.id},
        {"device_id": house_device.id},
        {"device_id": "missing"},
        {"entity_id": orphan.entity_id},
        {"entity_id": "sensor.unknown"},
    ):
        with pytest.raises(ServiceValidationError) as error:
            await call("rename_device", name="x", **target)
        assert error.value.translation_key == "rename_no_target"

    # A unit without a cloud id still reaches the coordinator (which refuses).
    coordinator.data.devices[SERIAL] = replace(
        coordinator.data.devices[SERIAL],
        device=replace(coordinator.data.devices[SERIAL].device, zone_id=None),
    )
    await call("rename_zone", device_id=unit.id, name="Zone")
    # Unknown serial or no data yet: nothing to rename.
    coordinator.data.devices.pop(SERIAL)
    with pytest.raises(ServiceValidationError):
        await call("rename_device", device_id=unit.id, name="x")
    coordinator.data = None
    with pytest.raises(ServiceValidationError):
        await call("rename_device", device_id=unit.id, name="x")


# --- copy day ---------------------------------------------------------------

MON_A = slot(1, "Monday", "07:00:00", "09:00:00", fan_speed="Low")
MON_B = slot(2, "Monday", "18:00:00", "20:00:00", operating_mode="Night")
TUE_OLD = slot(3, "Tuesday", "10:00:00", "11:00:00")


def sequence(api: AsyncMock, *payloads) -> list[tuple[str, tuple, dict]]:
    """Record the writes of ``api`` in order and serve ``payloads`` to reads."""
    calls: list[tuple[str, tuple, dict]] = []
    api.async_schedule.side_effect = list(payloads)
    for name in ("async_delete_time_slot", "async_create_time_slot"):

        async def record(*args, _name=name, **kwargs):
            calls.append((_name, args, kwargs))

        getattr(api, name).side_effect = record
    return calls


def created(calls):
    return [
        (kw["day_of_week"], kw["start_time"].hour, kw["operating_mode"])
        for name, _a, kw in calls
        if name == "async_create_time_slot"
    ]


async def test_copy_day_replaces_the_target_days_sequentially(hass) -> None:
    coordinator, api = build(hass, slots=(MON_A, MON_B, TUE_OLD))
    full = payload_of(MON_A, MON_B, TUE_OLD)
    calls = sequence(api, full, full)

    count = await coordinator.async_copy_schedule_day(
        SERIAL, "monday", ["tuesday", "wednesday"]
    )

    assert count == 4
    assert [(n, a) for n, a, _ in calls[:1]] == [("async_delete_time_slot", (101, 3))]
    assert created(calls) == [
        (2, 7, "ManualHeatRecovery"),
        (2, 18, "Night"),
        (3, 7, "ManualHeatRecovery"),
        (3, 18, "Night"),
    ]
    assert all(kw["schedule_id"] == 7 for _n, _a, kw in calls[1:])
    # Read before and after.
    assert api.async_schedule.await_count == 2


async def test_copy_day_validates_everything_before_the_first_write(hass) -> None:
    overlapping = (
        slot(1, start="07:00:00", end="09:00:00"),
        slot(2, start="08:00:00", end="10:00:00"),
    )
    cases = [
        ((MON_A,), "monday", ["monday"], "copy_day_same_day"),
        ((MON_A,), "monday", [], "copy_day_no_target"),
        ((MON_A,), "funday", ["tuesday"], "schedule_invalid_day"),
        ((MON_A,), "monday", ["funday"], "schedule_invalid_day"),
        ((TUE_OLD,), "monday", ["tuesday"], "copy_day_no_slots"),
        (overlapping, "monday", ["tuesday"], "time_slot_overlap"),
        (
            (slot(1, operating_mode="Bogus"),),
            "monday",
            ["tuesday"],
            "schedule_invalid_value",
        ),
    ]
    for slots, source, targets, key in cases:
        coordinator, api = build(hass, slots=slots)
        calls = sequence(api, payload_of(*slots), payload_of(*slots))
        assert (
            await key_of(coordinator.async_copy_schedule_day(SERIAL, source, targets))
            == key
        ), key
        assert calls == []


async def test_copy_day_keeps_unusable_turbo_out_of_the_copies(hass) -> None:
    turbo = slot(1, "Monday", fan_speed="Turbo")
    coordinator, api = build(hass, slots=(turbo,))
    calls = sequence(api, payload_of(turbo), payload_of(turbo))
    await coordinator.async_copy_schedule_day(SERIAL, "monday", ["friday"])
    assert calls[0][2]["fan_speed"] == "High"


async def test_copy_day_restores_the_target_day_when_a_create_fails(hass) -> None:
    coordinator, api = build(hass, slots=(MON_A, MON_B, TUE_OLD))
    full = payload_of(MON_A, MON_B, TUE_OLD)
    leftover = slot(9, "Tuesday", "07:00:00", "09:00:00")
    # current read, restore read (after one copy was created), final read
    calls = sequence(api, full, payload_of(MON_A, MON_B, leftover), full)
    creates = 0

    async def flaky(*args, **kwargs):
        nonlocal creates
        creates += 1
        calls.append(("async_create_time_slot", args, kwargs))
        if creates == 2:
            raise AmbientikaServerError("boom", status=500)

    api.async_create_time_slot.side_effect = flaky

    assert await key_of(
        coordinator.async_copy_schedule_day(SERIAL, "monday", ["tuesday"])
    ) == ("schedule_write_failed")

    names = [(n, a) for n, a, _ in calls]
    # delete the old slot, create copy 1, fail on copy 2, remove the leftover
    # copy, bring the original back.
    assert names[0] == ("async_delete_time_slot", (101, 3))
    assert names[3] == ("async_delete_time_slot", (101, 9))
    restored = calls[-1][2]
    assert (restored["day_of_week"], restored["start_time"].hour) == (2, 10)
    assert restored["allow_turbo"] is True
    assert api.async_schedule.await_count == 3


async def test_copy_day_tolerates_slots_that_are_already_gone(hass) -> None:
    coordinator, api = build(hass, slots=(MON_A, TUE_OLD))
    full = payload_of(MON_A, TUE_OLD)
    calls = sequence(api, full, payload_of(MON_A, slot(8, "Tuesday")), full)
    gone = AmbientikaTimeSlotNotFoundError("gone", status=404)
    deletes = 0

    async def delete(*args, **kwargs):
        nonlocal deletes
        deletes += 1
        raise gone

    api.async_delete_time_slot.side_effect = delete
    api.async_create_time_slot.side_effect = AmbientikaApiError("no")

    await key_of(coordinator.async_copy_schedule_day(SERIAL, "monday", ["tuesday"]))
    # old slot (gone), then the restore: the leftover is gone as well
    assert deletes == 2
    assert calls == []


async def test_copy_day_reports_an_incomplete_restore(hass) -> None:
    coordinator, api = build(hass, slots=(MON_A, TUE_OLD))
    full = payload_of(MON_A, TUE_OLD)
    sequence(api, full, full)
    api.async_create_time_slot.side_effect = AmbientikaApiError("no")
    # The restore read fails as well.
    api.async_schedule.side_effect = [
        full,
        AmbientikaConnectionError("down"),
        AmbientikaConnectionError("down"),
    ]
    assert await key_of(
        coordinator.async_copy_schedule_day(SERIAL, "monday", ["tuesday"])
    ) == ("schedule_copy_restore_failed")


async def test_copy_day_skips_unreadable_slots_while_restoring(hass) -> None:
    broken = replace(TUE_OLD, start_time="late")
    nameless = replace(slot(4, "Tuesday", "12:00:00", "13:00:00"), slot_id=None)
    coordinator, api = build(hass, slots=(MON_A, broken, nameless))
    full = payload_of(MON_A, broken, nameless)
    calls = sequence(api, full, full, full)
    creates = 0

    async def flaky(*args, **kwargs):
        nonlocal creates
        creates += 1
        calls.append(("async_create_time_slot", args, kwargs))
        if creates == 1:
            raise AmbientikaServerError("boom", status=500)

    api.async_create_time_slot.side_effect = flaky
    await key_of(coordinator.async_copy_schedule_day(SERIAL, "monday", ["tuesday"]))
    # Only the readable Tuesday slot is restored; unreadable ones are skipped.
    assert created(calls)[-1][:2] == (2, 12)


async def test_calendar_entity_requires_the_confirmation_for_copy_day() -> None:
    entity, coordinator = make_entity((slot(5),))
    coordinator.async_copy_schedule_day = AsyncMock()

    with pytest.raises(ServiceValidationError) as error:
        await entity.async_copy_schedule_day("monday", ["tuesday"], False)
    assert error.value.translation_key == "copy_schedule_day_not_confirmed"
    coordinator.async_copy_schedule_day.assert_not_called()

    await entity.async_copy_schedule_day("monday", ["tuesday"], True)
    coordinator.async_copy_schedule_day.assert_awaited_once_with(
        SERIAL, "monday", ["tuesday"]
    )


def test_copy_day_schema_and_description() -> None:
    from pathlib import Path

    import voluptuous as vol
    import yaml
    from custom_components.ambientika_ventilation.calendar import (
        COPY_SCHEDULE_DAY_SCHEMA,
    )

    ok = COPY_SCHEDULE_DAY_SCHEMA(
        {"source_day": "monday", "target_days": "tuesday", "confirm": True}
    )
    assert ok["target_days"] == ["tuesday"]
    for bad in (
        {"source_day": "monday", "target_days": [], "confirm": True},
        {"source_day": "monday", "target_days": ["x"], "confirm": True},
        {"source_day": "monday", "target_days": ["tuesday"]},
    ):
        with pytest.raises(vol.Invalid):
            COPY_SCHEDULE_DAY_SCHEMA(bad)
    root = Path(__file__).parents[1] / "custom_components" / "ambientika_ventilation"
    described = yaml.safe_load((root / "services.yaml").read_text("utf-8"))
    assert SERVICE_COPY_SCHEDULE_DAY in described
    assert set(described["copy_schedule_day"]["fields"]) == {
        "source_day",
        "target_days",
        "confirm",
    }
    for name in RENAME_ACTIONS:
        assert set(described[name]["fields"]) == {"name"}
