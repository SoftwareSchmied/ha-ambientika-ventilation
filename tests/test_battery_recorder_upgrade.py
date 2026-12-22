"""Coming from beta.2: retired entities and the alarm start sensors."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest
from custom_components.ambientika_ventilation.const import (
    DOMAIN,
    RETIRED_UNIQUE_ID_SUFFIXES,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.util import dt as dt_util

from .battery_recorder_helpers import (
    MASTER,
    Sim,
    async_wait_recording_done,
    compile_statistics_until,
    fetch_rows,
    recorder_db_url,  # noqa: F401
    statistics_issues,
    statistics_metadata,
)
from .wiring_helpers import fake_listeners, mock_api, patch_session

START = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


@pytest.fixture
def everything_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        Entity, "entity_registry_enabled_default", property(lambda self: True)
    )


def seed_beta2(hass, entry, user_unit: str | None = None) -> dict[str, str]:
    """Register what beta.2 left behind and give it a history in the recorder."""
    registry = er.async_get(hass)
    seeded: dict[str, str] = {}
    retired = (
        (f"{MASTER}_last_seen", "timestamp", None),
        (f"{MASTER}_last_seen_cloud", "timestamp", None),
        (f"{MASTER}_last_seen_local", "timestamp", None),
        (f"{MASTER}_heartbeat_age", "duration", "s"),
        (f"{MASTER}_measurement_last_valid", "timestamp", None),
        (f"{entry.entry_id}_cloud_last_success", "timestamp", None),
    )
    for unique_id, device_class, unit in retired:
        item = registry.async_get_or_create(
            "sensor",
            DOMAIN,
            unique_id,
            config_entry=entry,
            suggested_object_id=f"old_{unique_id[-12:]}",
            original_device_class=device_class,
            unit_of_measurement=unit,
        )
        seeded[unique_id] = item.entity_id
        value = "2026-12-20T11:59:00+00:00" if unit is None else "30"
        attrs = {"device_class": device_class}
        if unit:
            attrs["unit_of_measurement"] = unit
        hass.states.async_set(item.entity_id, value, attrs)
    # The alarm start sensors were durations in minutes.
    for key in ("night_alarm_current", "humidity_alarm_current"):
        options = {"sensor": {"unit_of_measurement": user_unit}} if user_unit else None
        item = registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{MASTER}_{key}",
            config_entry=entry,
            suggested_object_id=f"living_{key}",
            original_device_class="duration",
            unit_of_measurement="min",
            capabilities=None,
        )
        if options:
            registry.async_update_entity_options(
                item.entity_id, "sensor", options["sensor"]
            )
        seeded[f"{MASTER}_{key}"] = item.entity_id
        hass.states.async_set(
            item.entity_id,
            "12",
            {"device_class": "duration", "unit_of_measurement": "min"},
        )
    return seeded


async def upgrade(
    hass, freezer, houses_payload, status_payload, caplog, *, alarm: bool, unit=None
):
    freezer.move_to(START)
    api = mock_api(houses_payload, status_payload)
    caplog.set_level(logging.WARNING)
    with patch_session(api), fake_listeners():
        sim = Sim(hass, freezer, api, houses_payload, status_payload)
        entry = sim.make_entry()
        seeded = seed_beta2(hass, entry, unit)
        await async_wait_recording_done(hass)
        for entity_id in seeded.values():  # Home Assistant was stopped since
            hass.states.async_remove(entity_id)
        await async_wait_recording_done(hass)
        if alarm:
            sim.units[MASTER].packet["nightAlarm"] = True
        await sim.start(entry)
        await sim.advance(600)
        end = dt_util.utcnow().replace(second=0, microsecond=0)
        end -= timedelta(minutes=end.minute % 5)
        await compile_statistics_until(hass, START, end)
        return sim, seeded


async def test_retired_entities_leave_no_statistics_problem(
    recorder_mock,
    hass,
    houses_payload,
    status_payload,
    freezer,
    caplog,
) -> None:
    sim, seeded = await upgrade(
        hass, freezer, houses_payload, status_payload, caplog, alarm=False
    )
    registry = er.async_get(hass)
    for unique_id, entity_id in seeded.items():
        if unique_id.endswith(RETIRED_UNIQUE_ID_SUFFIXES):
            assert registry.async_get(entity_id) is None, unique_id
            assert hass.states.get(entity_id) is None, unique_id
    issues = await statistics_issues(hass)
    assert {k: v for k, v in issues.items() if k in set(seeded.values())} == {}
    assert issues == {} or all(
        not k.startswith("sensor.") or k not in sim.registry() for k in issues
    ), issues
    metadata = await statistics_metadata(hass)
    assert not set(metadata) & set(seeded.values())
    # The old history stays in the database and does no harm.
    rows = await fetch_rows(hass)
    assert any(e in seeded.values() for e, *_ in rows)
    bad = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING
        and r.name.startswith(("homeassistant.components", "custom_components"))
    ]
    assert not bad, bad


@pytest.mark.parametrize(("alarm", "unit"), [(False, None), (True, "h")])
async def test_the_alarm_start_sensors_become_timestamps_cleanly(
    recorder_mock,
    hass,
    houses_payload,
    status_payload,
    freezer,
    caplog,
    alarm,
    unit,
) -> None:
    """Duration in minutes before, timestamp now; also with a unit the user chose."""
    _sim, seeded = await upgrade(
        hass, freezer, houses_payload, status_payload, caplog, alarm=alarm, unit=unit
    )
    entity_id = seeded[f"{MASTER}_night_alarm_current"]
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes.get("device_class") == "timestamp"
    assert "unit_of_measurement" not in state.attributes
    assert "state_class" not in state.attributes
    if alarm:
        parsed = dt_util.parse_datetime(state.state)
        assert parsed is not None and parsed <= dt_util.utcnow()
    else:
        assert state.state == "unknown"
    other = hass.states.get(seeded[f"{MASTER}_humidity_alarm_current"])
    assert other is not None and other.state == "unknown"
    # No statistics were ever made for them (no state class), none now.
    metadata = await statistics_metadata(hass)
    assert entity_id not in metadata
    issues = await statistics_issues(hass)
    assert entity_id not in issues
    bad = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING
        and r.name.startswith(("homeassistant.", "custom_components"))
        and "Mock Title" not in r.getMessage()
    ]
    assert not bad, bad
