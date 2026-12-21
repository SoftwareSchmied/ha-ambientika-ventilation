"""Battery: end-to-end entity behaviour of local data over simulated minutes.

Documented behaviour (docs/LOCAL_DATA.md, docs/ARCHITECTURE.md): the local
connection is unavailable until the first frame, on while frames are fresh and off
after about 81 s with ``last_contact``; local-only values stay "unknown" (not
"unavailable") while the cloud is fresh and the local silence is under 5 minutes;
settings never follow the broadcast.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from custom_components.ambientika_ventilation.local.models import (
    Coupling,
    Direction,
    LocalSpeed,
)
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.helpers import entity_registry as er

from .test_local_wiring import cloud, setup_entry, state_of  # noqa: F401
from .wiring_helpers import MASTER, zone_state

pytestmark = pytest.mark.usefixtures("cloud")


class HubClock:
    """Controllable monotonic clock shared by the hub and the fed frames."""

    def __init__(self) -> None:
        self.now = 50_000.0

    def __call__(self) -> float:
        return self.now


async def boot(hass, options: dict[str, Any] | None = None):
    entry = await setup_entry(hass, options)
    runtime = entry.runtime_data
    clock = HubClock()
    runtime.hub._clock = clock
    runtime.local._clock = clock
    poll(runtime, clock)
    await hass.async_block_till_done()
    return entry, runtime, clock


def poll(runtime, clock: HubClock) -> None:
    """Feed the coordinator's data to the hub as a successful poll at the fake time."""
    data = runtime.coordinator.data
    runtime.hub.update_cloud(
        replace(data, failed_devices=data.failed_devices | data.offline_devices),
        at=clock.now,
    )


class Zone:
    """Feeds frames of the master's zone as the listener would."""

    def __init__(self, runtime, clock: HubClock) -> None:
        self.runtime = runtime
        self.clock = clock
        self.n = 0

    def frame(self, changed: bool = False, **kwargs: Any) -> None:
        self.n += 1
        self.runtime.local._on_state(
            zone_state(n=self.n, at=self.clock.now, **kwargs), changed or self.n == 1
        )


async def advance(
    hass, runtime, clock: HubClock, seconds: float, *, cloud_ok=True
) -> None:
    """Move the fake clock; keep the cloud fresh with a poll when requested."""
    clock.now += seconds
    if cloud_ok:
        poll(runtime, clock)
    runtime.hub.evaluate()
    await hass.async_block_till_done()


def connection(hass):
    return state_of(hass, "binary_sensor", f"{MASTER}_local_connection")


async def test_local_connection_and_local_values_through_silence_and_recovery(
    hass,
) -> None:
    _entry, runtime, clock = await boot(hass)
    zone = Zone(runtime, clock)
    assert connection(hass).state == STATE_UNAVAILABLE
    assert state_of(hass, "sensor", f"{MASTER}_direction").state == STATE_UNAVAILABLE

    zone.frame()
    await hass.async_block_till_done()
    assert connection(hass).state == "on"
    assert "last_contact" not in connection(hass).attributes
    assert state_of(hass, "sensor", f"{MASTER}_direction").state == "exhaust"
    assert state_of(hass, "sensor", f"{MASTER}_data_source").state == "cloud"

    await advance(hass, runtime, clock, 27)
    zone.frame()
    await hass.async_block_till_done()
    assert state_of(hass, "sensor", f"{MASTER}_data_source").state == "local_udp"

    # silence: 80.9 s after the last frame it is still on, 81 s later it is off
    await advance(hass, runtime, clock, 80.9)
    assert connection(hass).state == "on"
    assert state_of(hass, "sensor", f"{MASTER}_direction").state == "exhaust"
    await advance(hass, runtime, clock, 0.1)
    off = connection(hass)
    assert off.state == "off"
    assert "last_contact" in off.attributes
    # local-only values: unknown (holding), not unavailable; the source degraded
    for key in ("direction", "coupling", "physical_stage"):
        assert state_of(hass, "sensor", f"{MASTER}_{key}").state == STATE_UNKNOWN, key
    assert state_of(hass, "sensor", f"{MASTER}_data_source").state == "degraded"
    # the control entities keep following the cloud setting
    assert state_of(hass, "select", f"{MASTER}_operating_mode").state == "heat_recovery"
    assert state_of(hass, "fan", f"{MASTER}_ventilation").state == "on"

    # up to 5 minutes the values stay "unknown"
    await advance(hass, runtime, clock, 150)
    assert state_of(hass, "sensor", f"{MASTER}_direction").state == STATE_UNKNOWN
    # after 5 minutes of silence: unavailable; the connection sensor stays available
    await advance(hass, runtime, clock, 100)
    for key in ("direction", "coupling", "physical_stage"):
        assert state_of(hass, "sensor", f"{MASTER}_{key}").state == STATE_UNAVAILABLE, (
            key
        )
    assert connection(hass).state == "off"
    assert state_of(hass, "sensor", f"{MASTER}_data_source").state == "degraded"

    # a single frame brings the local-only values back at once, and clears last_contact
    zone.frame()
    await hass.async_block_till_done()
    assert connection(hass).state == "on"
    assert "last_contact" not in connection(hass).attributes
    assert state_of(hass, "sensor", f"{MASTER}_direction").state == "exhaust"


async def test_cloud_outage_with_local_frames_keeps_physical_values(hass) -> None:
    _entry, runtime, clock = await boot(hass)
    zone = Zone(runtime, clock)
    zone.frame()
    await advance(hass, runtime, clock, 27)
    zone.frame()
    for _ in range(8):  # 4 minutes of frames, no cloud poll at all
        await advance(hass, runtime, clock, 27, cloud_ok=False)
        zone.frame()
    await hass.async_block_till_done()
    assert state_of(hass, "sensor", f"{MASTER}_data_source").state == "degraded"
    assert state_of(hass, "sensor", f"{MASTER}_direction").state == "exhaust"
    assert state_of(hass, "binary_sensor", f"{MASTER}_running").state == "on"
    assert connection(hass).state == "on"
    assert not runtime.hub.liveness(MASTER).cloud_reachable
    assert runtime.hub.resolve(MASTER, "temperature").source is None


async def test_idle_unit_in_away_style_idle_is_never_reported_off_by_local(
    hass,
) -> None:
    _entry, runtime, clock = await boot(hass)
    zone = Zone(runtime, clock)
    for _ in range(6):
        zone.frame(
            coupling=Coupling.IDLE, direction=Direction.STOPPED, speed=LocalSpeed.NIGHT
        )
        await advance(hass, runtime, clock, 27)
    assert state_of(hass, "binary_sensor", f"{MASTER}_power").state == "on"  # cloud: on
    assert state_of(hass, "binary_sensor", f"{MASTER}_running").state == "off"
    assert state_of(hass, "sensor", f"{MASTER}_physical_stage").state == STATE_UNKNOWN


async def test_off_mode_creates_no_local_only_entities_and_ignores_frames(hass) -> None:
    entry, _runtime, _clock = await boot(hass, {"local_udp": "off"})
    registry = er.async_get(hass)
    unique_ids = {
        e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    for key in ("direction", "physical_stage", "coupling", "local_connection"):
        assert f"{MASTER}_{key}" not in unique_ids, key
    assert f"{MASTER}_data_source" in unique_ids
    assert state_of(hass, "sensor", f"{MASTER}_data_source").state == "cloud"


@pytest.mark.parametrize("pause", [10, 60, 70, 75, 80])
async def test_reversal_pauses_below_the_stale_limit_never_flicker_the_connection(
    hass, pause
) -> None:
    """A heat recovery reversal (frames up to ~80 s apart) keeps everything on."""
    _entry, runtime, clock = await boot(hass)
    zone = Zone(runtime, clock)
    zone.frame()
    seen: set[str] = set()
    for _ in range(6):
        await advance(hass, runtime, clock, pause)
        seen.add(connection(hass).state)
        seen.add(state_of(hass, "sensor", f"{MASTER}_direction").state)
        zone.frame(direction=Direction.INTAKE)
        await hass.async_block_till_done()
    assert seen <= {"on", "exhaust", "intake"}, seen
