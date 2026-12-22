"""Recorder budget: a steady state writes no row for time or contact alone.

Home Assistant stores a ``states`` row only for ``state_changed`` events, that
is when the state or an attribute changes. An unchanged rewrite fires
``state_reported`` instead, which only moves ``last_reported`` of the stored
row. An integration cannot exclude its entities from the recorder, so the
entities must not change without a reason.

These tests set up every entity (disabled ones, raw variants and the analytics
entities included), let ten minutes pass with unchanged device data (polls,
heartbeats, freshness and analytics ticks) and count the events per entity.
"""

from __future__ import annotations

import time
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

import pytest
from custom_components.ambientika_ventilation import make_evaluate_hub
from custom_components.ambientika_ventilation.analytics_descriptions import (
    DESCRIPTIONS,
    TOTAL_INCREASING,
)
from custom_components.ambientika_ventilation.api import AmbientikaApiError
from custom_components.ambientika_ventilation.const import DOMAIN
from custom_components.ambientika_ventilation.local.models import Coupling, Direction
from homeassistant.const import (
    EVENT_STATE_CHANGED,
    EVENT_STATE_REPORTED,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.util import dt as dt_util

from .ha_testing import MockConfigEntry
from .test_local_wiring import DATA, GEMINI
from .wiring_helpers import MASTER, fake_listeners, mock_api, patch_session, zone_state

MINUTES = 10
WARM_UP_MINUTES = 4
OPTIONS = {
    "local_udp": "on",
    "raw_variants": True,
    "outdoor_temperature": "sensor.out_t",
    "outdoor_humidity": "sensor.out_h",
    "room_volumes": {MASTER: 40.0, GEMINI: 30.0},
}

# Analytics values that integrate the running time. They change while a unit
# runs because the unit really moved air; with a stopped unit they are silent.
ACCUMULATORS = {d.key for d in DESCRIPTIONS if d.state_class == TOTAL_INCREASING} | {
    "operating_hours_today",
}
RUNTIME_PREFIX = "runtime_"
"""Time spent per mode, stage and direction: it accumulates in every state."""
CONNECTIVITY = ("cloud_connection", "local_connection")


@pytest.fixture
def cloud(houses_payload, status_payload):
    api = mock_api(houses_payload, status_payload)
    with patch_session(api), fake_listeners():
        yield api


@pytest.fixture
def everything_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Create every entity enabled, as if the user had enabled all of them."""
    monkeypatch.setattr(
        Entity, "entity_registry_enabled_default", property(lambda self: True)
    )


def _monotonic() -> float:
    return time.monotonic()


async def setup_all(
    hass: HomeAssistant, options: dict[str, Any] | None = None
) -> MockConfigEntry:
    """Set up the integration; its clocks follow the frozen test time."""
    hass.states.async_set("sensor.out_t", "8", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.out_h", "70", {"unit_of_measurement": "%"})
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{DOMAIN}_42",
        data=DATA,
        options={**OPTIONS, **(options or {})},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    runtime = entry.runtime_data
    # The clocks default to the unpatched monotonic function: follow frozen time.
    runtime.hub._clock = _monotonic
    runtime.analytics._clock = _monotonic
    runtime.local._clock = _monotonic
    return entry


def registry_of(
    hass: HomeAssistant, entry: MockConfigEntry
) -> dict[str, er.RegistryEntry]:
    return {
        item.entity_id: item
        for item in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
    }


class Recorder:
    """Count ``state_changed`` and ``state_reported`` events per entity."""

    def __init__(self, hass: HomeAssistant, entity_ids: set[str]) -> None:
        self.changed: Counter[str] = Counter()
        self.reported: Counter[str] = Counter()
        self._ids = entity_ids
        self._unsubscribe = [
            hass.bus.async_listen(EVENT_STATE_CHANGED, self._on_changed),
            hass.bus.async_listen(
                EVENT_STATE_REPORTED, self._on_reported, event_filter=self._wanted
            ),
        ]

    @callback
    def _wanted(self, data: dict[str, Any]) -> bool:
        return data["entity_id"] in self._ids

    @callback
    def _on_changed(self, event: Event) -> None:
        if event.data["entity_id"] in self._ids:
            self.changed[event.data["entity_id"]] += 1

    @callback
    def _on_reported(self, event: Event) -> None:
        self.reported[event.data["entity_id"]] += 1

    def stop(self) -> None:
        for unsubscribe in self._unsubscribe:
            unsubscribe()


class Frames:
    """Local heartbeat source: identical frames every 30 seconds."""

    def __init__(self, entry: MockConfigEntry, **frame: Any) -> None:
        self.entry = entry
        self.frame = frame
        self.n = 0

    def send(self, first: bool = False) -> None:
        self.n += 1
        self.entry.runtime_data.local._on_state(
            zone_state(n=self.n, wall=dt_util.utcnow(), **self.frame), first
        )


async def half_minute(
    hass: HomeAssistant,
    freezer,
    entry: MockConfigEntry,
    frames: Frames | None,
    poll: bool,
) -> None:
    """Advance 30 s: a heartbeat, the freshness timer and optionally a poll."""
    runtime = entry.runtime_data
    freezer.tick(timedelta(seconds=30))
    if frames is not None:
        frames.send()
    make_evaluate_hub(runtime.hub, runtime.local)(dt_util.utcnow())
    if poll:
        await runtime.coordinator.async_refresh()
        runtime.analytics._on_tick(dt_util.utcnow())
    await hass.async_block_till_done()


async def minutes(
    hass: HomeAssistant,
    freezer,
    entry: MockConfigEntry,
    frames: Frames | None,
    count: int,
) -> None:
    for _ in range(count):
        await half_minute(hass, freezer, entry, frames, poll=False)
        await half_minute(hass, freezer, entry, frames, poll=True)


def unique_ids(registry: dict[str, er.RegistryEntry]) -> dict[str, str]:
    return {entity_id: item.unique_id for entity_id, item in registry.items()}


def accumulates(unique_id: str) -> bool:
    """Return whether the entity integrates the running time of a unit."""
    return any(unique_id.endswith(f"_{key}") for key in ACCUMULATORS) or (
        f"_{RUNTIME_PREFIX}" in unique_id
    )


def last_reported(hass: HomeAssistant, entity_id: str) -> datetime:
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.last_reported


# --- the regression guard ----------------------------------------------------


async def test_a_running_unit_in_steady_state_writes_no_row_for_time_alone(
    hass: HomeAssistant, cloud, everything_enabled, freezer
) -> None:
    """Ten minutes of unchanged data: only real accumulation writes a row."""
    entry = await setup_all(hass)
    frames = Frames(entry)
    frames.send(first=True)
    await hass.async_block_till_done()
    registry = registry_of(hass, entry)
    assert len(registry) > 250  # the analytics and the raw variants are in
    await minutes(hass, freezer, entry, frames, WARM_UP_MINUTES)

    recorder = Recorder(hass, set(registry))
    before = {entity_id: last_reported(hass, entity_id) for entity_id in registry}
    await minutes(hass, freezer, entry, frames, MINUTES)
    recorder.stop()

    ids = unique_ids(registry)
    noisy = {
        ids[entity_id]: count
        for entity_id, count in recorder.changed.items()
        if not accumulates(ids[entity_id])
    }
    assert not noisy, f"entities that changed without a real change: {noisy}"
    # An accumulator is written at most every five minutes, not every minute.
    heavy = {
        ids[entity_id]: count
        for entity_id, count in recorder.changed.items()
        if count > 2
    }
    assert not heavy, f"accumulators that wrote more than twice: {heavy}"

    # The connectivity sensors were rewritten on every contact instead.
    connected = {
        entity_id: item.unique_id
        for entity_id, item in registry.items()
        if item.unique_id.endswith(("_cloud_connection", "_local_connection"))
        or item.unique_id.endswith("_cloud_reachable")
    }
    assert len(connected) == 5  # two cloud and two local connections, the hub
    for entity_id, unique_id in connected.items():
        state = hass.states.get(entity_id)
        assert state is not None
        if state.state == STATE_UNAVAILABLE:
            # The second unit is in no local zone: it never saw a frame.
            assert unique_id == f"{GEMINI}_local_connection"
            continue
        assert state.state == STATE_ON, unique_id
        assert recorder.changed[entity_id] == 0, unique_id
        assert recorder.reported[entity_id] >= MINUTES, unique_id
        assert last_reported(hass, entity_id) > before[entity_id], unique_id
        assert "last_contact" not in state.attributes


def _set_readings(cloud, temperature: float, humidity: float) -> None:
    """Make the cloud report these room readings for every unit."""
    base = cloud.async_device_status.side_effect(MASTER)
    packet = {**base, "temperature": temperature, "humidity": humidity}
    cloud.async_device_status.side_effect = lambda serial: {
        **packet,
        "deviceSerialNumber": serial,
    }
    cloud.async_house_devices_status.return_value["zoneDevicesInfo"][0][
        "statusPacket"
    ] = packet


# The raw cloud readings write on every change. Everything derived from them is
# throttled: the first change after a quiet window, then at most every 5 minutes
# plus the exact value at the end of the window.
RAW_READINGS = ("_humidity", "_temperature", "_humidity_raw")
DERIVED_READINGS = (
    "absolute_humidity",
    "dew_point",
    "humidity_setpoint_distance",
    "room_humidity",
    "room_temperature",
    "humidity_avg",
    "temperature_avg",
    "comfort",
    "drying_potential",
)


async def test_readings_that_change_every_minute_write_each_derived_value_rarely(
    hass: HomeAssistant, cloud, everything_enabled, freezer
) -> None:
    """Ten minutes of new readings every minute: at most three rows per value."""
    entry = await setup_all(hass)
    frames = Frames(entry)
    frames.send(first=True)
    await hass.async_block_till_done()
    registry = registry_of(hass, entry)
    await minutes(hass, freezer, entry, frames, WARM_UP_MINUTES)
    derived = {
        eid: item.unique_id
        for eid, item in registry.items()
        if item.unique_id.startswith(f"{MASTER}_")
        and item.unique_id.removeprefix(f"{MASTER}_") in DERIVED_READINGS
    }
    assert len(derived) == len(DERIVED_READINGS)

    recorder = Recorder(hass, set(derived))
    for minute in range(MINUTES):
        _set_readings(cloud, 21.0 + 0.6 * minute, 45.0 + 1.5 * minute)
        await minutes(hass, freezer, entry, frames, 1)
    # The window of the last change ends: its exact value is written.
    await minutes(hass, freezer, entry, frames, 5)
    recorder.stop()

    rows = {unique: recorder.changed[eid] for eid, unique in derived.items()}
    assert max(rows.values()) <= 3, rows
    # The exact end value is there: the humidity follows the last reading.
    humidity = next(
        eid for eid, unique in derived.items() if unique.endswith("_room_humidity")
    )
    final = hass.states.get(humidity)
    assert final is not None and float(final.state) == pytest.approx(59.0, abs=1.0)


async def test_a_stopped_unit_in_steady_state_changes_nothing_at_all(
    hass: HomeAssistant, houses_payload, status_payload, everything_enabled, freezer
) -> None:
    """Without a running unit not even the counters move: no entity may write."""
    stopped = {**status_payload, "operatingMode": "Off"}
    with patch_session(mock_api(houses_payload, stopped)), fake_listeners():
        await _stopped_unit_is_quiet(hass, freezer)


async def _stopped_unit_is_quiet(hass: HomeAssistant, freezer) -> None:
    entry = await setup_all(hass)
    frames = Frames(entry, coupling=Coupling.IDLE, direction=Direction.STOPPED)
    frames.send(first=True)
    await hass.async_block_till_done()
    registry = registry_of(hass, entry)
    await minutes(hass, freezer, entry, frames, WARM_UP_MINUTES)

    recorder = Recorder(hass, set(registry))
    await minutes(hass, freezer, entry, frames, MINUTES)
    recorder.stop()

    ids = unique_ids(registry)
    noisy = {
        ids[entity_id]: count
        for entity_id, count in recorder.changed.items()
        if f"_{RUNTIME_PREFIX}" not in ids[entity_id]
    }
    assert not noisy, f"entities that changed in a quiet steady state: {noisy}"


async def test_the_default_setup_is_quiet_too(
    hass: HomeAssistant, cloud, freezer
) -> None:
    """The same guard for the entities a user gets without changing anything."""
    entry = await setup_all(
        hass,
        {"raw_variants": False, "outdoor_temperature": None, "room_volumes": {}},
    )
    frames = Frames(entry)
    frames.send(first=True)
    await hass.async_block_till_done()
    registry = {
        entity_id: item
        for entity_id, item in registry_of(hass, entry).items()
        if item.disabled_by is None
    }
    await minutes(hass, freezer, entry, frames, WARM_UP_MINUTES)

    recorder = Recorder(hass, set(registry))
    await minutes(hass, freezer, entry, frames, MINUTES)
    recorder.stop()

    ids = unique_ids(registry)
    noisy = {
        ids[entity_id]: count
        for entity_id, count in recorder.changed.items()
        if not accumulates(ids[entity_id])
    }
    assert not noisy, f"entities that changed without a real change: {noisy}"


# --- contact lost, contact regained -----------------------------------------


async def test_lost_and_regained_contact_changes_each_sensor_once(
    hass: HomeAssistant, cloud, status_payload, freezer
) -> None:
    """One change each way; the last contact is named while the sensor is off."""
    entry = await setup_all(hass, {"raw_variants": False})
    registry = registry_of(hass, entry)
    by_unique = {item.unique_id: entity_id for entity_id, item in registry.items()}
    sensors = {
        "cloud": by_unique[f"{MASTER}_cloud_connection"],
        "local": by_unique[f"{MASTER}_local_connection"],
        "hub": by_unique[f"{entry.entry_id}_cloud_reachable"],
    }
    frames = Frames(entry)
    frames.send(first=True)
    await minutes(hass, freezer, entry, frames, 2)
    for entity_id in sensors.values():
        state = hass.states.get(entity_id)
        assert state is not None and state.state == STATE_ON
        assert "last_contact" not in state.attributes
    last_contact = dt_util.utcnow().replace(microsecond=0)

    recorder = Recorder(hass, set(sensors.values()))
    cloud.async_house_devices_status.side_effect = AmbientikaApiError("outage")
    cloud.async_device_status.side_effect = AmbientikaApiError("outage")
    # The cloud and the local frames stay away for several minutes.
    for _ in range(8):
        await half_minute(hass, freezer, entry, None, poll=True)
        await half_minute(hass, freezer, entry, None, poll=False)
    off = {name: hass.states.get(entity_id) for name, entity_id in sensors.items()}
    assert {name: state.state for name, state in off.items()} == {
        "cloud": STATE_OFF,
        "local": STATE_OFF,
        "hub": STATE_OFF,
    }
    # Exactly one change so far, however many polls and ticks went by.
    assert {eid: recorder.changed[eid] for eid in sensors.values()} == {
        eid: 1 for eid in sensors.values()
    }
    for name, state in off.items():
        contact = dt_util.parse_datetime(state.attributes["last_contact"])
        assert contact is not None
        # The last contact lies before the outage began, not at "now".
        assert last_contact - timedelta(seconds=60) <= contact <= last_contact, name

    cloud.async_house_devices_status.side_effect = None
    cloud.async_device_status.side_effect = lambda serial: {
        **status_payload,
        "deviceSerialNumber": serial,
    }
    frames.send()
    await half_minute(hass, freezer, entry, frames, poll=True)
    recorder.stop()
    for entity_id in sensors.values():
        state = hass.states.get(entity_id)
        assert state is not None and state.state == STATE_ON, entity_id
        assert "last_contact" not in state.attributes, entity_id
        assert recorder.changed[entity_id] == 2, entity_id  # off, then on again


async def test_the_last_contact_stays_fixed_while_the_sensor_is_off(
    hass: HomeAssistant, cloud, freezer
) -> None:
    """No attribute moves while the state stays: later ticks write nothing."""
    entry = await setup_all(hass, {"raw_variants": False})
    registry = registry_of(hass, entry)
    local = next(
        entity_id
        for entity_id, item in registry.items()
        if item.unique_id == f"{MASTER}_local_connection"
    )
    frames = Frames(entry)
    frames.send(first=True)
    await minutes(hass, freezer, entry, frames, 1)
    for _ in range(6):  # stale after ~81 s without frames, lost after 5 min
        await half_minute(hass, freezer, entry, None, poll=True)
    stale = hass.states.get(local)
    assert stale is not None and stale.state == STATE_OFF
    contact = stale.attributes["last_contact"]

    recorder = Recorder(hass, {local})
    for _ in range(6):
        await half_minute(hass, freezer, entry, None, poll=True)
    recorder.stop()
    assert recorder.changed[local] == 0
    final = hass.states.get(local)
    assert final is not None and final.attributes["last_contact"] == contact


# --- a running night alarm ---------------------------------------------------


async def test_a_night_alarm_writes_its_start_once_and_its_sums_rarely(
    hass: HomeAssistant, houses_payload, status_payload, everything_enabled, freezer
) -> None:
    """The start is one row per alarm; the sums follow the five-minute pattern."""
    alarm = {**status_payload, "nightAlarm": True}
    with patch_session(mock_api(houses_payload, alarm)), fake_listeners():
        entry = await setup_all(hass)
        frames = Frames(entry)
        frames.send(first=True)
        await hass.async_block_till_done()
        registry = registry_of(hass, entry)
        await minutes(hass, freezer, entry, frames, WARM_UP_MINUTES)
        by_unique = {item.unique_id: eid for eid, item in registry.items()}
        names = ("night_alarm_current", "night_alarm_today", "night_alarm_duration")
        watched = {name: by_unique[f"{MASTER}_{name}"] for name in names}
        started = hass.states.get(watched["night_alarm_current"])
        assert started is not None and started.state not in ("unknown", "unavailable")

        recorder = Recorder(hass, set(watched.values()))
        await minutes(hass, freezer, entry, frames, MINUTES)
        recorder.stop()

        assert recorder.changed[watched["night_alarm_current"]] == 0
        assert recorder.changed[watched["night_alarm_today"]] <= 2
        assert recorder.changed[watched["night_alarm_duration"]] <= 2
        still = hass.states.get(watched["night_alarm_current"])
        assert still is not None and still.state == started.state


async def test_the_exact_value_is_written_when_the_unit_stops(
    hass: HomeAssistant, cloud, everything_enabled, freezer
) -> None:
    """A value held back by the five-minute window is written at the stop."""
    entry = await setup_all(hass)
    frames = Frames(entry)
    frames.send(first=True)
    await hass.async_block_till_done()
    registry = registry_of(hass, entry)
    volume = next(
        eid
        for eid, item in registry.items()
        if item.unique_id == f"{MASTER}_air_volume"
    )
    await minutes(hass, freezer, entry, frames, WARM_UP_MINUTES)
    engine = entry.runtime_data.analytics.engine
    # The unit stops: the shown value equals the counter, however recent the
    # last write was.
    stopped = {**cloud.async_device_status.side_effect(MASTER), "operatingMode": "Off"}
    cloud.async_device_status.side_effect = lambda serial: {
        **stopped,
        "deviceSerialNumber": serial,
    }
    cloud.async_house_devices_status.return_value["zoneDevicesInfo"][0][
        "statusPacket"
    ] = stopped
    frames.frame.update(coupling=Coupling.IDLE, direction=Direction.STOPPED)
    await half_minute(hass, freezer, entry, frames, poll=True)
    await half_minute(hass, freezer, entry, frames, poll=True)
    shown = float(hass.states.get(volume).state)
    exact = engine.export_state()["devices"][MASTER]["volume_m3"]
    assert shown == pytest.approx(exact, abs=0.05)


async def test_flush_all_writes_the_held_back_values_at_midnight_and_stop(
    hass: HomeAssistant, cloud, everything_enabled, freezer
) -> None:
    """The midnight and unload paths write the values the window held back."""
    entry = await setup_all(hass)
    analytics = entry.runtime_data.analytics
    frames = Frames(entry)
    frames.send(first=True)
    await minutes(hass, freezer, entry, frames, 2)
    written: list[str] = []
    real = analytics.engine.flush

    def spy(now, *, force=False):
        result = real(now, force=force)
        written.append("force" if force else "window")
        return result

    analytics.engine.flush = spy
    analytics._wall_clock = dt_util.now  # follow the frozen time
    freezer.move_to(dt_util.now().replace(hour=23, minute=59, second=45))
    analytics._on_tick(dt_util.utcnow())
    freezer.tick(timedelta(seconds=30))
    analytics._on_tick(dt_util.utcnow())  # the date changed
    assert written[-2:] == ["force", "force"]
    await analytics.async_stop()
    assert written[-1] == "force"


# --- the last contact survives a restart ------------------------------------


async def test_the_last_contact_is_restored_after_a_restart(
    hass: HomeAssistant,
) -> None:
    """A sensor that is off after the start shows the contact it had before."""
    from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

    from custom_components.ambientika_ventilation.binary_sensor import (
        AmbientikaCloudConnection,
        AmbientikaCloudReachable,
        AmbientikaLocalConnection,
    )
    from homeassistant.core import State

    from .hub_helpers import cloud as cloud_data
    from .hub_helpers import device, make_hub
    from .test_entities import SERIAL, coordinator_with_status

    previous = State(
        "binary_sensor.x", "off", {"last_contact": "2026-12-20T10:00:00+00:00"}
    )
    hub, _clock = make_hub()
    hub.update_cloud(cloud_data(device(SERIAL)))
    coordinator = coordinator_with_status()
    coordinator.async_add_poll_listener = MagicMock(return_value=lambda: None)
    entities = [
        AmbientikaCloudConnection(coordinator, SERIAL),
        AmbientikaLocalConnection(coordinator, hub, SERIAL),
        AmbientikaCloudReachable("entry", hub),
    ]
    for entity in entities:
        entity.hass = hass
        entity.async_get_last_state = AsyncMock(return_value=previous)
        with patch.object(
            type(entity), "is_on", new_callable=PropertyMock, return_value=False
        ):
            await entity.async_added_to_hass()
            assert entity.extra_state_attributes == {
                "last_contact": "2026-12-20T10:00:00+00:00"
            }, type(entity).__name__
        # Contact is back: the attribute is removed again.
        with patch.object(
            type(entity), "is_on", new_callable=PropertyMock, return_value=True
        ):
            entity._note_contact(True)
            assert entity.extra_state_attributes is None
        entity.async_get_last_state = AsyncMock(return_value=None)
    fresh = AmbientikaCloudConnection(coordinator, SERIAL)
    fresh.hass = hass
    fresh.async_get_last_state = AsyncMock(return_value=State("a.b", "off", {}))
    with patch.object(
        AmbientikaCloudConnection,
        "is_on",
        new_callable=PropertyMock,
        return_value=False,
    ):
        await fresh.async_added_to_hass()
        assert fresh.extra_state_attributes is None  # nothing to restore


async def test_the_last_contact_of_a_sensor_that_was_on_is_its_last_report(
    hass: HomeAssistant,
) -> None:
    """A sensor that was on at the stop and is off after the start keeps a time."""
    from datetime import UTC
    from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

    from custom_components.ambientika_ventilation.binary_sensor import (
        AmbientikaCloudConnection,
    )
    from homeassistant.core import State

    from .test_entities import SERIAL, coordinator_with_status

    reported = datetime(2026, 12, 20, 10, 0, 7, 500000, tzinfo=UTC)
    previous = State("binary_sensor.x", "on", {}, last_reported=reported)
    coordinator = coordinator_with_status()
    coordinator.async_add_poll_listener = MagicMock(return_value=lambda: None)
    entity = AmbientikaCloudConnection(coordinator, SERIAL)
    entity.hass = hass
    entity.async_get_last_state = AsyncMock(return_value=previous)
    with patch.object(
        AmbientikaCloudConnection,
        "is_on",
        new_callable=PropertyMock,
        return_value=False,
    ):
        await entity.async_added_to_hass()
        assert entity.extra_state_attributes == {
            "last_contact": "2026-12-20T10:00:07+00:00"
        }
