"""Tests of fixes outside the coordinator: variants, errors, hub and UDP tracking."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from custom_components.ambientika_ventilation import (
    disable_variant_entities,
    enable_variant_entities,
)
from custom_components.ambientika_ventilation.api import (
    AmbientikaResponseError,
    AmbientikaScheduleOverlapError,
    _http_error,
)
from custom_components.ambientika_ventilation.binary_sensor import (
    AmbientikaHubBinarySensor,
)
from custom_components.ambientika_ventilation.const import CONF_VARIANTS_ENABLED
from custom_components.ambientika_ventilation.datapoints import Source
from custom_components.ambientika_ventilation.hub import ResolvedValue
from custom_components.ambientika_ventilation.local.decoder import RejectReason
from custom_components.ambientika_ventilation.local.models import Coupling, Direction
from custom_components.ambientika_ventilation.local.tracker import (
    PIN_AFTER_FRAMES,
    UdpZoneTracker,
)
from custom_components.ambientika_ventilation.sensor import AmbientikaHubSensor
from homeassistant.helpers import entity_registry as er

from .hub_helpers import cloud, device, local, make_hub
from .test_api import FakeResponse, make_client
from .test_entities import SERIAL, coordinator_with_status
from .test_hub_entities import hub_entity
from .test_local_udp import HOUSE, Clock, frame
from .test_local_wiring import MASTER, entity_id, setup_entry
from .test_local_wiring import cloud as cloud_api  # noqa: F401

ROOT = Path(__file__).parents[1] / "custom_components" / "ambientika_ventilation"

# --- 4. empty-body 400 ------------------------------------------------------

SLOT = {
    "schedule_id": 7,
    "day_of_week": "monday",
    "start_time": "07:00",
    "end_time": "09:00",
    "operating_mode": "ManualHeatRecovery",
    "fan_speed": "Medium",
    "humidity_level": "Normal",
    "light_sensor_level": "Off",
}


async def test_empty_400_on_delete_is_no_overlap() -> None:
    """Only creating or replacing a slot can overlap another one."""
    client = make_client([FakeResponse(400)])

    with pytest.raises(AmbientikaResponseError) as error:
        await client.async_delete_time_slot(101, 4)

    assert not isinstance(error.value, AmbientikaScheduleOverlapError)
    assert error.value.kind == "http_4xx"
    assert client._session.request.await_count == 1


@pytest.mark.parametrize("method", ["POST", "PUT", "post", None])
def test_empty_400_on_write_methods_stays_an_overlap(method) -> None:
    error = _http_error(
        400, None, "", authenticated=True, context="schedule_write", method=method
    )

    assert isinstance(error, AmbientikaScheduleOverlapError)


@pytest.mark.parametrize("method", ["DELETE", "GET"])
def test_overlap_text_on_other_methods_is_a_plain_rejection(method) -> None:
    error = _http_error(
        400,
        {"detail": "Schedule.OverlapError"},
        "",
        authenticated=True,
        context="schedule_write",
        method=method,
    )

    assert not isinstance(error, AmbientikaScheduleOverlapError)


async def test_empty_400_on_create_is_still_an_overlap_through_the_client() -> None:
    """The client passes its HTTP method on to the classifier (POST here)."""
    client = make_client([FakeResponse(400, None)])
    with pytest.raises(AmbientikaResponseError) as error:
        await client.async_create_time_slot(101, **SLOT)
    assert isinstance(error.value, AmbientikaScheduleOverlapError)


# --- 5. removed devices -----------------------------------------------------


def test_subscribers_of_a_removed_device_become_unavailable() -> None:
    """A device that left the account is announced to its entities."""
    hub, _clock = make_hub()
    hub.update_cloud(cloud(device("AA0000000001"), device("AA0000000002", zone=2)))
    seen: list[ResolvedValue] = []
    other: list[ResolvedValue] = []
    hub.subscribe("AA0000000002", "power", seen.append)
    hub.subscribe("AA0000000002", "data_source", seen.append)
    hub.subscribe("AA0000000001", "power", other.append)
    assert hub.resolve("AA0000000002", "power").value is True

    hub.update_cloud(cloud(device("AA0000000001")))

    assert [(item.key, item.value) for item in seen] == [
        ("power", None),
        ("data_source", None),
    ]
    assert not any(item.reachable() for item in seen)
    assert other == []
    assert "AA0000000002" not in hub.serials

    hub.update_cloud(cloud(device("AA0000000001")))
    assert len(seen) == 2  # announced once


def test_entity_of_a_removed_device_is_unavailable_after_the_notification() -> None:
    hub, _clock = make_hub()
    hub.update_cloud(cloud(device(SERIAL)))
    coordinator = coordinator_with_status()
    entity = hub_entity(AmbientikaHubBinarySensor, "power", hub, coordinator)
    entity.async_write_ha_state = MagicMock()
    hub.subscribe(SERIAL, "power", entity._on_resolved)
    assert entity.available

    hub.update_cloud(cloud())

    entity.async_write_ha_state.assert_called_once()
    assert not entity.available


# --- 15. unknown instead of unavailable -------------------------------------


def idle_hub():
    hub, clock = make_hub()
    hub.update_cloud(cloud(device(SERIAL)))
    hub.update_local(
        local(
            clock,
            n=2,
            coupling=Coupling.IDLE,
            direction=Direction.STOPPED,
        )
    )
    return hub, clock


def test_idle_unit_shows_unknown_not_unavailable() -> None:
    """A fresh local source without a claim is "unknown"."""
    hub, _clock = idle_hub()
    coordinator = coordinator_with_status()

    stage = hub_entity(AmbientikaHubSensor, "physical_stage", hub, coordinator)
    local_power = hub_entity(AmbientikaHubBinarySensor, "power_local", hub, coordinator)
    cloud_power = hub_entity(AmbientikaHubBinarySensor, "power_cloud", hub, coordinator)

    assert stage.native_value is None and stage.available
    assert local_power.is_on is None and local_power.available
    assert cloud_power.is_on is True and cloud_power.available
    resolved = hub.resolve(SERIAL, "physical_stage")
    assert resolved.value is None
    assert Source.LOCAL_UDP in resolved.fresh


def test_stale_sources_are_unavailable() -> None:
    """Without any usable source the entity is unavailable."""
    hub, clock = idle_hub()
    coordinator = coordinator_with_status()
    stage = hub_entity(AmbientikaHubSensor, "physical_stage", hub, coordinator)
    local_power = hub_entity(AmbientikaHubBinarySensor, "power_local", hub, coordinator)

    clock.advance(200)
    for entity, key in ((stage, "physical_stage"), (local_power, "power")):
        entity._resolved = hub.resolve(SERIAL, key)
        assert not entity.available


def test_failed_cloud_unit_is_unavailable_not_unknown() -> None:
    """A unit whose status could not be read has no usable cloud source."""
    hub, _clock = make_hub()
    hub.update_cloud(cloud(device(SERIAL), failed=frozenset({SERIAL})))
    coordinator = coordinator_with_status()

    cloud_power = hub_entity(AmbientikaHubBinarySensor, "power_cloud", hub, coordinator)
    temperature_like = hub.resolve(SERIAL, "temperature")

    assert not cloud_power.available
    assert not temperature_like.reachable()


def test_cloud_without_a_value_is_unknown() -> None:
    """A fresh cloud status that lacks a value shows "unknown"."""
    hub, _clock = make_hub()
    from custom_components.ambientika_ventilation.models import AmbientikaStatus

    status = AmbientikaStatus(serial_number=SERIAL, operating_mode="Auto")
    hub.update_cloud(cloud(device(SERIAL, status=status)))

    resolved = hub.resolve(SERIAL, "temperature")

    assert resolved.value is None
    assert resolved.reachable()
    assert not resolved.reachable([Source.LOCAL_UDP])


def test_variant_signature_notifies_when_a_source_turns_fresh() -> None:
    """Fresh-but-silent is a state change that entities must be told about."""
    hub, clock = make_hub()
    hub.update_cloud(cloud(device(SERIAL)))
    seen: list[ResolvedValue] = []
    hub.subscribe(SERIAL, "physical_stage", seen.append)

    hub.update_local(
        local(clock, n=1, coupling=Coupling.IDLE, direction=Direction.STOPPED)
    )

    assert len(seen) == 1
    assert seen[0].value is None and seen[0].reachable()


# --- 8. sender pinning ------------------------------------------------------


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def tracker(clock: Clock) -> UdpZoneTracker:
    return UdpZoneTracker(
        HOUSE, [0, 1], clock=clock, wall_clock=lambda: datetime(2026, 1, 1)
    )


def test_a_single_spoofed_frame_cannot_pin_itself(
    tracker: UdpZoneTracker, clock: Clock
) -> None:
    """The real unit keeps being accepted after one frame of another host."""
    assert PIN_AFTER_FRAMES == 2
    assert tracker.process(frame(host="10.0.0.9")).reason is None  # spoof
    clock.now += 5
    assert tracker.process(frame(host="10.0.0.1")).reason is None
    clock.now += 5
    assert tracker.process(frame(host="10.0.0.9")).reason is None  # still no pin
    clock.now += 5
    assert tracker.process(frame(host="10.0.0.1")).reason is None
    assert tracker.state(0).rejected == 0


def test_two_consecutive_frames_pin_the_sender(
    tracker: UdpZoneTracker, clock: Clock
) -> None:
    """Once pinned, another host is rejected while the first is fresh."""
    tracker.process(frame(host="10.0.0.1"))
    clock.now += 5
    tracker.process(frame(host="10.0.0.1"))
    clock.now += 5

    assert tracker.process(frame(host="10.0.0.9")).reason is RejectReason.SENDER_PINNED
    assert tracker.diagnostics()["zones"]["0"]["sender"] == "10.*.*.*"


def test_a_new_host_takes_over_only_after_the_old_one_went_silent(
    tracker: UdpZoneTracker, clock: Clock
) -> None:
    """The first frames of the new host are accepted, then it pins itself."""
    tracker.process(frame(host="10.0.0.1"))
    tracker.process(frame(host="10.0.0.1"))
    clock.now += 100  # stale

    assert tracker.process(frame(host="10.0.0.2")).reason is None
    clock.now += 27
    assert tracker.process(frame(host="10.0.0.2")).reason is None  # pinned now
    clock.now += 27
    assert tracker.process(frame(host="10.0.0.1")).reason is RejectReason.SENDER_PINNED


# --- 7. DHCP abort text -----------------------------------------------------


def test_already_in_progress_abort_is_translated() -> None:
    """A second discovery of the same unit shows a translated reason."""
    for name in ("strings.json", "translations/en.json", "translations/de.json"):
        data = json.loads((ROOT / name).read_text("utf-8"))
        assert data["config"]["abort"]["already_in_progress"]


# --- 6. raw variants are reversible -----------------------------------------


@pytest.mark.usefixtures("cloud_api")
async def test_switching_the_variants_off_disables_only_ours(hass) -> None:
    """The integration disables again what it enabled, nothing else."""
    entry = await setup_entry(hass)
    registry = er.async_get(hass)
    ours = entity_id(hass, "binary_sensor", f"{MASTER}_power_local")
    ours_unique = f"{MASTER}_power_local"
    users = entity_id(hass, "binary_sensor", f"{MASTER}_running_cloud")
    blocked = entity_id(hass, "binary_sensor", f"{MASTER}_running_local")
    assert await hass.config_entries.async_unload(entry.entry_id)
    registry.async_update_entity(users, disabled_by=None)  # the user's own choice
    registry.async_update_entity(blocked, disabled_by=er.RegistryEntryDisabler.USER)

    hass.config_entries.async_update_entry(
        entry, options={"local_udp": "on", "raw_variants": True}
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(ours).disabled_by is None
    remembered = set(entry.data[CONF_VARIANTS_ENABLED])
    assert ours_unique in remembered
    assert f"{MASTER}_running_cloud" not in remembered
    assert f"{MASTER}_running_local" not in remembered

    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.config_entries.async_update_entry(
        entry, options={"local_udp": "on", "raw_variants": False}
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert registry.async_get(ours).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    state = hass.states.get(ours)
    assert state is None or state.attributes.get("restored")  # no live entity
    assert registry.async_get(users).disabled_by is None  # the user's choice
    assert registry.async_get(blocked).disabled_by is er.RegistryEntryDisabler.USER
    assert CONF_VARIANTS_ENABLED not in entry.data


@pytest.mark.usefixtures("cloud_api")
async def test_variants_created_enabled_are_disabled_with_the_option(
    hass,
) -> None:
    """A fresh installation with the option on tracks the entities it created."""
    entry = await setup_entry(hass, {"raw_variants": True})
    registry = er.async_get(hass)
    created = entity_id(hass, "binary_sensor", f"{MASTER}_power_cloud")
    assert registry.async_get(created).disabled_by is None
    assert f"{MASTER}_power_cloud" in entry.data[CONF_VARIANTS_ENABLED]

    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.config_entries.async_update_entry(
        entry, options={"local_udp": "on", "raw_variants": False}
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert (
        registry.async_get(created).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    )


@pytest.mark.usefixtures("cloud_api")
async def test_variant_helpers_are_idempotent(hass) -> None:
    """Without remembered entities nothing happens."""
    entry = await setup_entry(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)

    assert disable_variant_entities(hass, entry) == 0
    assert enable_variant_entities(hass, entry) > 0
    assert enable_variant_entities(hass, entry) == 0
    assert disable_variant_entities(hass, entry) > 0
    assert disable_variant_entities(hass, entry) == 0
