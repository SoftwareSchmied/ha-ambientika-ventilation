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
