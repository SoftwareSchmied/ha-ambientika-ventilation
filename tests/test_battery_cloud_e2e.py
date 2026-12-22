"""Battery T1: the whole integration over the real client and a simulated cloud."""

from __future__ import annotations

import json
import logging
import math
import random
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from custom_components.ambientika_ventilation.const import DOMAIN
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity

from .battery_cloud_helpers import (
    BASE_URL,
    GEMINI,
    MASTER,
    SLAVE,
    CloudSim,
    VirtualClock,
    iterations,
    mutate,
    virtual_time,
)
from .ha_testing import MockConfigEntry
from .wiring_helpers import fake_listeners

PASSWORD = "password"
DATA = {
    "base_url": BASE_URL,
    "username": "user@example.com",
    "password": PASSWORD,
    "user_id": 42,
    "token": "token",
    "expires_at": "2099-01-01T00:00:00+00:00",
}


@pytest.fixture
def everything_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        Entity, "entity_registry_enabled_default", property(lambda self: True)
    )


@contextmanager
def cloud_env(clock: VirtualClock) -> Iterator[CloudSim]:
    sim = CloudSim(clock)
    sim.password = PASSWORD
    sim.valid_tokens.add("token")
    sim.add_unit(10, MASTER, device_id=1, zone_index=1, scheduled="Off")
    sim.add_unit(10, SLAVE, device_id=2, zone_index=1, role="SlaveEqualMaster")
    sim.add_unit(10, GEMINI, device_id=3, gemini=True, zone_index=2)
    session = MagicMock()
    session.request = sim.request
    session.close = AsyncMock()
    with (
        patch(
            "custom_components.ambientika_ventilation.create_session",
            return_value=session,
        ),
        fake_listeners(),
    ):
        yield sim


class Env:
    """Drives one set-up entry with virtual time, like the scheduler would."""

    def __init__(self, hass: HomeAssistant, sim: CloudSim, entry: MockConfigEntry):
        self.hass = hass
        self.sim = sim
        self.entry = entry
        self.clock = sim.clock
        self.runtime = entry.runtime_data
        self.coordinator = self.runtime.coordinator
        self.hub = self.runtime.hub
        self.hub._clock = lambda: self.clock.mono
        self.hub._wall_clock = lambda: self.clock.wall
        self._next_poll = self.clock.mono + self._interval()

    def _interval(self) -> float:
        interval = self.coordinator.update_interval or self.coordinator.base_interval
        return interval.total_seconds()

    async def run(self, seconds: float, step: float = 10.0) -> None:
        """Advance in ``step`` seconds: hub timer every step, polls when due."""
        end = self.clock.mono + seconds
        while self.clock.mono < end:
            self.clock.advance(min(step, end - self.clock.mono))
            self.hub.evaluate(self.clock.mono)
            if self.clock.mono >= self._next_poll and not self.auth_failed:
                await self.coordinator.async_refresh()
                self._next_poll = self.clock.mono + self._interval()
            await self.hass.async_block_till_done()

    @property
    def auth_failed(self) -> bool:
        return any(
            flow["context"].get("source") == "reauth"
            for flow in self.hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        )

    def states(self) -> dict[str, tuple[str, dict[str, Any]]]:
        registry = er.async_get(self.hass)
        out = {}
        for item in er.async_entries_for_config_entry(registry, self.entry.entry_id):
            state = self.hass.states.get(item.entity_id)
            if state is not None:
                out[item.entity_id] = (state.state, dict(state.attributes))
        return out


async def setup_env(
    hass: HomeAssistant, sim: CloudSim, options: dict[str, Any] | None = None
) -> Env:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{DOMAIN}_42",
        data=DATA,
        options={"local_udp": "off", **(options or {})},
    )
    entry.add_to_hass(hass)
    ok = await hass.config_entries.async_setup(entry.entry_id)
    assert ok, (entry.state, entry.reason, sim.log[-3:])
    await hass.async_block_till_done()
    return Env(hass, sim, entry)


@pytest.fixture
def clock():
    vclock = VirtualClock()
    vclock.mono = time.monotonic()
    with virtual_time(vclock):
        yield vclock


# Entities that legitimately report the outage itself.
HEALTH_WORDS = (
    "cloud_reachable",
    "cloud_connection",
    "data_source",
    "request",
    "failure",
    "latency",
    "poll",
    "success",
    "last_",
    "outage",
    "connection",
    "update",
    "response",
    "token",
    "consecutive",
    "discovery",
)


def is_health_entity(entity_id: str) -> bool:
    return any(word in entity_id for word in HEALTH_WORDS)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-CLOUD-01: the hub-backed power and running entities turn unavailable "
        "150 s after the last good poll although the failures are still tolerated"
    ),
)
@pytest.mark.parametrize("threshold", [3, 10])
async def test_tolerated_failures_keep_every_unit_entity_unchanged(
    hass, clock, everything_enabled, threshold
) -> None:
    """Docs: until the threshold is reached the entities keep their last values."""
    with cloud_env(clock) as sim:
        env = await setup_env(hass, sim, {"availability_failure_threshold": threshold})
        await env.run(130)  # warm up: units settled
        before = env.states()
        assert env.coordinator.last_update_success

        sim.global_fault = "503"
        changed: dict[str, set[str]] = {}
        for _ in range(60):
            await env.run(10)
            if not env.coordinator.last_update_success:
                break
            for entity_id, (state, _attrs) in env.states().items():
                if is_health_entity(entity_id):
                    continue
                if state != before[entity_id][0]:
                    changed.setdefault(entity_id, set()).add(state)
        assert env.coordinator.consecutive_failures >= 1
        flipped = {
            e: s
            for e, s in changed.items()
            if s & {STATE_UNAVAILABLE, STATE_UNKNOWN}
            and before[e][0] not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
        }
        assert not flipped, (
            f"threshold {threshold}: {len(flipped)} entities left their value "
            f"while the failures were still tolerated: {sorted(flipped)[:8]}"
        )


async def test_permanent_401_starts_one_reauth_and_stops_polling(
    hass, clock, everything_enabled
) -> None:
    with cloud_env(clock) as sim:
        env = await setup_env(hass, sim, {"availability_failure_threshold": 3})
        await env.run(130)
        sim.invalidate_tokens()
        sim.password = "changed"
        sim.log.clear()

        for _ in range(5):
            await env.run(30)
            if env.auth_failed:
                break
        assert env.auth_failed
        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        assert len(flows) == 1
        assert sim.logins <= 2
        counted = len(sim.log)

        await env.run(6 * 3600)
        assert len(hass.config_entries.flow.async_progress_by_handler(DOMAIN)) == 1
        assert len(sim.log) == counted, "requests after the reauth was requested"


async def test_short_lived_tokens_are_renewed_without_a_failed_poll(
    hass, clock, everything_enabled
) -> None:
    with cloud_env(clock) as sim:
        sim.token_lifetime = timedelta(hours=1)
        env = await setup_env(hass, sim, {"availability_failure_threshold": 1})
        api = env.coordinator.api
        api._expires_at = (clock.wall + timedelta(minutes=2)).isoformat()
        sim.log.clear()
        failures = 0
        for _ in range(8 * 60):
            await env.run(60)
            failures += not env.coordinator.last_update_success
        assert failures == 0
        assert sim.logins == 0
        assert 6 <= sim.refreshes <= 12, sim.refreshes


async def test_offline_unit_entities_follow_the_documentation(
    hass, clock, everything_enabled
) -> None:
    with cloud_env(clock) as sim:
        env = await setup_env(hass, sim, {"availability_failure_threshold": 3})
        await env.run(130)
        sim.offline.add(MASTER)
        await env.run(130)
        states = env.states()
        master = {e: s for e, (s, _) in states.items() if "unit_0001" in e}
        slave = {e: s for e, (s, _) in states.items() if "unit_0002" in e}
        assert master
        temperature = [s for e, s in master.items() if e.endswith("_temperature")]
        assert temperature == [STATE_UNAVAILABLE]
        # the diagnostic cloud connection stays available and says "off"
        connection = [s for e, s in master.items() if e.endswith("cloud_connection")]
        assert connection == ["off"], connection
        assert slave and not all(s == STATE_UNAVAILABLE for s in slave.values())

        sim.offline.clear()
        await env.run(130)
        states = env.states()
        assert (
            states[next(e for e in states if e.endswith("unit_0001_temperature"))][0]
            != STATE_UNAVAILABLE
        )


def _bad_numbers(value: Any, path: str = "") -> list[str]:
    """Return the paths of NaN or infinite numbers inside an attribute value."""
    if isinstance(value, float) and not math.isfinite(value):
        return [path]
    if isinstance(value, dict):
        return [p for k, v in value.items() for p in _bad_numbers(v, f"{path}.{k}")]
    if isinstance(value, list | tuple):
        return [p for i, v in enumerate(value) for p in _bad_numbers(v, f"{path}[{i}]")]
    return []


def _check_states(env: Env, where: str) -> None:
    for entity_id, (state, attributes) in env.states().items():
        numeric = (
            attributes.get("state_class") is not None
            or attributes.get("unit_of_measurement") is not None
        ) and entity_id.startswith("sensor.")
        if numeric and state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            try:
                value = float(state)
            except ValueError:
                pytest.fail(f"{where}: {entity_id} has non-numeric state {state!r}")
            assert math.isfinite(value), (where, entity_id, state)
        bad = _bad_numbers(attributes)
        assert not bad, (where, entity_id, bad)


@pytest.mark.parametrize("seed", [21, 22, 23])
async def test_fuzzed_cloud_payloads_never_break_an_entity(
    hass, clock, everything_enabled, caplog, seed
) -> None:
    """Mutated cloud answers: entities stay valid and nothing is logged as a crash."""
    rng = random.Random(seed)
    with cloud_env(clock) as sim:
        env = await setup_env(hass, sim, {"availability_failure_threshold": 1})
        await env.run(70)
        original = sim._serve
        mutating = {"on": True}

        def serve(method, path, params, body, headers):
            response = original(method, path, params, body, headers)
            if mutating["on"] and method == "GET" and response.status == 200:
                from .battery_cloud_helpers import FakeResponse

                try:
                    payload = json.loads(response._text)
                except ValueError:
                    return response
                return FakeResponse(200, mutate(rng, payload, 0.07))
            return response

        sim._serve = serve  # type: ignore[method-assign]
        caplog.clear()
        caplog.set_level(logging.DEBUG)
        for round_ in range(iterations(25)):
            for serial in list(sim.statuses):
                sim.statuses[serial]["temperature"] = rng.choice(
                    [21, 21.5, -5, 90, 10**30, "22", None, True, float("nan")]
                )
                sim.statuses[serial]["humidity"] = rng.choice(
                    [48, 101, 0, 3, 10**30, "50", None, -4, float("inf")]
                )
            await env.run(65)
            _check_states(env, f"seed {seed} round {round_}")

        crashes = [
            r
            for r in caplog.records
            if r.levelno >= logging.ERROR
            and (r.exc_info or "Error" in r.getMessage())
            and "Error fetching" not in r.getMessage()
        ]
        if crashes:
            import traceback

            details = (
                "".join(traceback.format_exception(*crashes[0].exc_info))
                if crashes[0].exc_info
                else ""
            )
            pytest.fail(
                f"{len(crashes)} crashes, first: {crashes[0].getMessage()}\n{details}"
            )
        mutating["on"] = False
        sim.statuses[MASTER]["temperature"] = 20
        await env.run(400)
        assert env.coordinator.last_update_success


@pytest.mark.parametrize(
    "name",
    [
        "A" * 200,
        "\u202eevil",
        "bad\x00name",
        "   ",
        "\u00e4" * 60,
        "\U0001f600 room",
        "../../etc",
        "<b>x</b>",
        "{{ 1/0 }}",
    ],
)
async def test_odd_cloud_names_do_not_break_setup_or_renames(
    hass, clock, everything_enabled, name, caplog
) -> None:
    with cloud_env(clock) as sim:
        for house in sim.houses.values():
            for zone in house["nonGeminiZones"]:
                zone["name"] = name
                for room in zone["rooms"]:
                    for device in room["devices"]:
                        device["name"] = name
            house["houseName"] = name
        env = await setup_env(hass, sim, {"availability_failure_threshold": 1})
        await env.run(130)
        assert env.coordinator.last_update_success
        assert env.states()
        # a rename in the cloud shows up within a poll without errors
        for house in sim.houses.values():
            for zone in house["nonGeminiZones"]:
                for room in zone["rooms"]:
                    for device in room["devices"]:
                        device["name"] = name + "2"
        await env.run(130)
        errors = [
            r
            for r in caplog.records
            if r.levelno >= logging.ERROR and "Error fetching" not in r.getMessage()
        ]
        assert not errors, [r.getMessage() for r in errors[:3]]
