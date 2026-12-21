"""Battery T1: the polling cycle of the coordinator against a simulated cloud."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

import pytest
from custom_components.ambientika_ventilation.api import AmbientikaApiClient
from custom_components.ambientika_ventilation.const import (
    DISCOVERY_INTERVAL,
    DOMAIN,
    MAX_BACKOFF_INTERVAL,
    MIN_SCAN_INTERVAL,
)
from custom_components.ambientika_ventilation.coordinator import AmbientikaCoordinator
from custom_components.ambientika_ventilation.hub import AmbientikaHub
from homeassistant.core import HomeAssistant

from .battery_cloud_helpers import (
    GEMINI,
    MASTER,
    SLAVE,
    CloudSim,
    VirtualClock,
    make_client,
    virtual_time,
)
from .ha_testing import MockConfigEntry


@pytest.fixture
def clock():
    with virtual_time(VirtualClock()) as vclock:
        yield vclock


@pytest.fixture
def sim(clock):
    cloud = CloudSim(clock)
    cloud.add_unit(10, MASTER, device_id=1, zone_index=1)
    cloud.add_unit(10, SLAVE, device_id=2, zone_index=1, role="SlaveEqualMaster")
    cloud.add_unit(10, GEMINI, device_id=3, gemini=True, zone_index=2)
    return cloud


def build(
    hass: HomeAssistant,
    sim: CloudSim,
    options: dict[str, Any] | None = None,
    *,
    token: bool = True,
) -> AmbientikaCoordinator:
    entry = MockConfigEntry(domain=DOMAIN, data={}, options=options or {})
    entry.add_to_hass(hass)
    client: AmbientikaApiClient = make_client(sim, token=token)
    coordinator = AmbientikaCoordinator(hass, entry, client)
    clock = sim.clock
    coordinator.hub = AmbientikaHub(
        clock=lambda: clock.mono, wall_clock=lambda: clock.wall
    )
    return coordinator


async def poll(coordinator: AmbientikaCoordinator, sim: CloudSim, rounds: int = 1):
    """Advance one poll interval and run a refresh, like the scheduler would."""
    for _ in range(rounds):
        interval = coordinator.update_interval or coordinator.base_interval
        sim.clock.advance(interval.total_seconds())
        await coordinator.async_refresh()


def noisy(caplog) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING and r.name.startswith("custom_components")
    ]


# --- steady state and the request budget ---------------------------------------------


async def test_steady_state_request_budget_over_a_day(hass, sim, clock) -> None:
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    sim.log.clear()
    start = clock.mono

    while clock.mono - start < 24 * 3600:
        await poll(coordinator, sim)

    assert coordinator.last_update_success
    polls = 24 * 60
    batch = sim.count("house-devices-status")
    # one aggregate request per house and poll, nothing else per poll
    assert batch == polls, batch
    assert sim.count("/Device/device-status") == 0
    # discovery every six hours: houses-info, houses, feature flags
    assert 4 <= sim.count("houses-info") <= 5
    assert sum(1 for e in sim.log if e[2] == "/House/houses") == sim.count(
        "houses-info"
    )
    assert sim.count("feature-flags") == sim.count("houses-info")
    assert sim.logins == 0 and sim.refreshes == 0
    assert len(sim.log) <= polls + 3 * 5 + 5


async def test_one_request_per_house_with_many_houses(hass, sim, clock) -> None:
    for house in range(20, 25):
        sim.add_unit(house, f"BB00000000{house}", device_id=house * 10)
        sim.add_unit(
            house,
            f"CC00000000{house}",
            device_id=house * 10 + 1,
            role="SlaveOppositeMaster",
        )
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    sim.log.clear()

    await poll(coordinator, sim, 5)

    assert sim.count("house-devices-status") == 5 * 6
    assert sim.count("/Device/device-status") == 0


async def test_all_devices_of_all_houses_appear(hass, sim) -> None:
    sim.add_unit(20, "BB0000000020", device_id=200)
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    assert set(coordinator.data.devices) == {MASTER, SLAVE, GEMINI, "BB0000000020"}
    assert all(d.status is not None for d in coordinator.data.devices.values())


# --- tolerance, backoff and recovery --------------------------------------------------


@pytest.mark.parametrize("threshold", [1, 3, 10])
@pytest.mark.parametrize("fault", ["timeout", "connection", "503", "429", "html"])
async def test_tolerance_threshold_then_unavailable_then_recovery(
    hass, sim, clock, threshold, fault
) -> None:
    coordinator = build(hass, sim, {"availability_failure_threshold": threshold})
    await coordinator.async_refresh()
    first = coordinator.data
    assert coordinator.last_update_success

    sim.global_fault = fault
    for failure in range(1, threshold + 4):
        await poll(coordinator, sim)
        assert coordinator.consecutive_failures == failure
        if failure < threshold:
            assert coordinator.last_update_success, failure
            assert coordinator.data is first
        else:
            assert not coordinator.last_update_success, failure
        assert coordinator.update_interval <= max(
            coordinator.base_interval, MAX_BACKOFF_INTERVAL
        )

    sim.global_fault = None
    await poll(coordinator, sim)
    assert coordinator.last_update_success
    assert coordinator.consecutive_failures == 0
    assert coordinator.update_interval == coordinator.base_interval


async def test_interval_grows_monotonically_and_is_capped(hass, sim, clock) -> None:
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    sim.global_fault = "503"
    seen = []
    for _ in range(20):
        await poll(coordinator, sim)
        seen.append(coordinator.update_interval)
    assert seen == sorted(seen)
    assert max(seen) == MAX_BACKOFF_INTERVAL
    assert min(seen) > coordinator.base_interval


@pytest.mark.parametrize("base", [30, 60, 600])
async def test_requests_per_hour_in_a_long_outage_stay_small(
    hass, sim, clock, base
) -> None:
    coordinator = build(hass, sim, {"scan_interval": base})
    await coordinator.async_refresh()
    sim.global_fault = "503"
    for _ in range(10):  # let the backoff settle
        await poll(coordinator, sim)
    sim.log.clear()
    start = clock.mono
    while clock.mono - start < 3600:
        await poll(coordinator, sim)

    # at most one probe per house per poll and a ten minute pace
    assert len(sim.log) <= 3600 // min(base * 2, 600) + 6, len(sim.log)


@pytest.mark.parametrize("fault", ["timeout", "503", "429", "401", "html"])
async def test_first_refresh_failure_has_no_data_and_recovers(
    hass, sim, clock, fault
) -> None:
    coordinator = build(hass, sim)
    sim.global_fault = fault
    if fault == "401":
        sim.password = "x"
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert coordinator.data is None

    sim.global_fault = None
    sim.password = "pw-for-tests"
    clock.advance(31)
    await poll(coordinator, sim, 2)
    assert coordinator.last_update_success
    assert len(coordinator.data.devices) == 3


async def test_rate_limited_poll_never_hammers(hass, sim, clock) -> None:
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    sim.global_fault = "429"
    sim.log.clear()
    await poll(coordinator, sim)
    # one batch request per house, the probe, and nothing else
    assert len(sim.log) <= 3


# --- offline units --------------------------------------------------------------------


async def test_offline_unit_is_flagged_and_polled_every_cycle(hass, sim, clock) -> None:
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    sim.offline.add(MASTER)

    for _ in range(12):  # far beyond the four rejections that mean "unsupported"
        await poll(coordinator, sim)
        assert coordinator.last_update_success
        assert MASTER in coordinator.data.offline_devices
        assert coordinator.update_interval == coordinator.base_interval
        assert coordinator.consecutive_failures == 0
    assert coordinator.offline_transitions == 1
    assert MASTER not in coordinator._unsupported_status

    sim.offline.clear()
    await poll(coordinator, sim)
    assert not coordinator.data.offline_devices
    assert coordinator.data.devices[MASTER].status is not None


async def test_all_units_offline_is_not_a_cloud_outage(hass, sim, clock) -> None:
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    sim.offline.update({MASTER, SLAVE, GEMINI})

    for _ in range(6):
        await poll(coordinator, sim)
        assert coordinator.consecutive_failures == 0
        assert coordinator.update_interval == coordinator.base_interval

    sim.offline.clear()
    await poll(coordinator, sim)
    assert coordinator.last_update_success
    assert not coordinator.data.offline_devices


async def test_offline_unit_in_cloud_outage_is_not_double_counted(
    hass, sim, clock
) -> None:
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    sim.offline.add(GEMINI)
    await poll(coordinator, sim)
    sim.global_fault = "503"
    await poll(coordinator, sim, 3)
    assert coordinator.consecutive_failures == 3
    sim.global_fault = None
    sim.offline.clear()
    await poll(coordinator, sim)
    assert coordinator.consecutive_failures == 0
    assert not coordinator.offline_devices


async def test_status_404_other_text_backs_off_then_marks_unsupported(
    hass, sim, clock
) -> None:
    """Four rejections in a row: unsupported until the next discovery."""
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    # the unit vanishes from the batch and answers a different 404
    original = sim._serve

    def serve(method, path, params, body, headers):
        if path == "/Device/house-devices-status":
            response = original(method, path, params, body, headers)
            data = response._text
            import json

            payload = json.loads(data)
            payload["zoneDevicesInfo"] = [
                i
                for i in payload["zoneDevicesInfo"]
                if i["statusPacket"]["deviceSerialNumber"] != MASTER
            ]
            from .battery_cloud_helpers import FakeResponse

            return FakeResponse(200, payload)
        if path == "/Device/device-status" and params["deviceSerialNumber"] == MASTER:
            from .battery_cloud_helpers import FakeResponse

            return FakeResponse(404, {"message": "something else"})
        return original(method, path, params, body, headers)

    sim._serve = serve  # type: ignore[method-assign]
    sim.log.clear()
    for _ in range(40):
        await poll(coordinator, sim)
    asked = sum(1 for _, _, p, q in sim.log if p == "/Device/device-status" and q)
    # 1, 2, 5, 15 minutes between the four probes, then silence
    assert asked == 4, asked
    assert MASTER in coordinator._unsupported_status
    assert coordinator.last_update_success


# --- discovery ------------------------------------------------------------------------


async def test_empty_discovery_keeps_the_known_devices(
    hass, sim, clock, caplog
) -> None:
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    sim.houses_backup = dict(sim.houses)
    sim.houses.clear()
    clock.advance(DISCOVERY_INTERVAL.total_seconds() + 1)
    caplog.clear()

    await coordinator.async_refresh()

    assert set(coordinator.data.devices) == {MASTER, SLAVE, GEMINI}
    assert coordinator.discovery_failures == 1
    assert coordinator.next_discovery_attempt is not None


async def test_discovery_retry_pace_after_failures(hass, sim, clock) -> None:
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    sim.endpoint_faults = {"/House/houses-info": "503"}
    clock.advance(DISCOVERY_INTERVAL.total_seconds() + 1)
    sim.log.clear()
    start = clock.mono
    while clock.mono - start < 24 * 3600:
        await poll(coordinator, sim)
        assert coordinator.last_update_success
    attempts = sim.count("houses-info")
    # 5, 10, 30 min, then doubling up to six hours, three attempts each
    assert attempts <= 3 * 12, attempts
    assert coordinator.discovery_failures >= 6


async def test_removed_unit_leaves_no_state_behind(hass, sim, clock) -> None:
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    sim.offline.add(GEMINI)
    await poll(coordinator, sim, 3)
    sim.remove_unit(GEMINI)
    clock.advance(DISCOVERY_INTERVAL.total_seconds() + 1)
    await coordinator.async_refresh()
    await poll(coordinator, sim, 2)

    assert GEMINI not in coordinator.data.devices
    leaks = []
    for name, value in vars(coordinator).items():
        if isinstance(value, dict | set | frozenset | list):
            items = value.keys() if isinstance(value, dict) else value
            if any(
                item == GEMINI or (isinstance(item, tuple) and GEMINI in item)
                for item in items
            ):
                leaks.append(name)
    assert leaks == [] or set(leaks) <= {"_unknown_batch_serials"}, leaks


async def test_devices_churn_never_grows_the_state(hass, sim, clock) -> None:
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    sizes = []
    for round_ in range(40):
        serial = f"DD{round_:010d}"
        sim.add_unit(10, serial, device_id=1000 + round_)
        clock.advance(DISCOVERY_INTERVAL.total_seconds() + 1)
        await coordinator.async_refresh()
        await poll(coordinator, sim)
        assert serial in coordinator.data.devices
        sim.remove_unit(serial)
        clock.advance(DISCOVERY_INTERVAL.total_seconds() + 1)
        await coordinator.async_refresh()
        sizes.append(
            sum(
                len(v)
                for v in vars(coordinator).values()
                if isinstance(v, dict | set | list)
            )
        )
    assert sizes[-1] <= sizes[5] + 4, sizes


async def test_new_unit_in_batch_triggers_one_early_discovery(hass, sim, clock) -> None:
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    sim.add_unit(10, "AA0000000077", device_id=77)
    before = sim.count("houses-info")
    await poll(coordinator, sim, 3)
    assert sim.count("houses-info") - before <= 1
    assert "AA0000000077" in coordinator.data.devices


async def test_duplicate_serial_in_two_places_is_one_device(hass, sim, clock) -> None:
    sim.houses[10]["geminiDevices"].append(dict(sim.houses[10]["geminiDevices"][0]))
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    assert len(coordinator.data.devices) == 3


async def test_wall_clock_jumps_do_not_break_discovery(hass, sim, clock) -> None:
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    for jump in (-600, 3 * 86400, -7200, 86400 * 400, -86400 * 400, 0.5):
        clock.jump_wall(jump)
        sim.log.clear()
        await poll(coordinator, sim, 3)
        assert coordinator.last_update_success, jump
        # never a discovery storm
        assert sim.count("houses-info") <= 1, (jump, sim.count("houses-info"))


async def test_slow_cycle_is_reported_as_failure_not_hang(
    hass, sim, clock, monkeypatch
) -> None:
    """A status fetch that exceeds the cycle budget fails the poll cleanly."""
    import asyncio

    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    real = coordinator.api.async_house_devices_status

    async def hang(house_id):
        await asyncio.sleep(3600)
        return await real(house_id)

    monkeypatch.setattr(type(coordinator), "cycle_budget", property(lambda self: 0.05))
    coordinator.api.async_house_devices_status = hang  # type: ignore[method-assign]
    await poll(coordinator, sim)
    assert coordinator.consecutive_failures == 1
    assert "cycle" in " ".join(coordinator.last_failure_causes)
    # the hanging task does not linger
    pending = [
        t
        for t in asyncio.all_tasks()
        if getattr(t.get_coro(), "__qualname__", "").endswith(".<locals>.hang")
        and not t.done()
    ]
    assert pending == []


# --- minimum interval, option values --------------------------------------------------


@pytest.mark.parametrize("value", [None, "abc", -5, 0, 1, 29, 30.7, "45", [], True])
async def test_scan_interval_option_is_clamped(hass, sim, value) -> None:
    coordinator = build(hass, sim, {"scan_interval": value})
    assert coordinator.base_interval >= timedelta(seconds=MIN_SCAN_INTERVAL)
    assert coordinator.base_interval <= timedelta(seconds=600)


# --- the cloud answers although every unit is off -------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-CLOUD-03: the cloud reachable sensor turns off after 150 s when every "
        "unit is offline although the cloud answers every request"
    ),
)
async def test_cloud_reachable_while_every_unit_is_offline(hass, sim, clock) -> None:
    """The cloud answers every request; only the units are off (power cut)."""
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    sim.offline.update({MASTER, SLAVE, GEMINI})
    for _ in range(8):  # ten minutes: far longer than the freshness of values
        await poll(coordinator, sim)

    assert coordinator.consecutive_failures == 0
    assert sim.global_fault is None
    assert coordinator.hub.cloud_reachable(), (
        "the cloud is reachable, the units are not"
    )


async def test_token_revoked_in_the_middle_of_a_poll(hass, sim, clock) -> None:
    """A token that dies between the batch and the fallback request costs no poll."""
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    sim.offline.add(GEMINI)  # forces a second request in the cycle
    calls = {"n": 0}

    def revoke(method, path, params):
        if path == "/Device/house-devices-status":
            calls["n"] += 1
            if calls["n"] == 1:
                sim.hooks.append(lambda *_: None)
        if (
            path == "/Device/device-status"
            and calls["n"] == 1
            and not calls.get("done")
        ):
            calls["done"] = True
            sim.invalidate_tokens()

    sim.hooks.append(revoke)
    await poll(coordinator, sim)

    assert coordinator.last_update_success
    assert sim.logins == 1
    assert GEMINI in coordinator.data.offline_devices


# --- a unit that drops out of discovery and comes back --------------------------------


def hide_in_discovery(sim: CloudSim, hidden: set[str]) -> None:
    """Make /House/houses-info omit units while the status batch still has them."""
    import copy
    import json

    from .battery_cloud_helpers import FakeResponse

    original = sim._serve

    def serve(method, path, params, body, headers):
        response = original(method, path, params, body, headers)
        if path == "/House/houses-info" and response.status == 200:
            houses = copy.deepcopy(json.loads(response._text))
            for house in houses:
                house["geminiDevices"] = [
                    d for d in house["geminiDevices"] if d["serialNumber"] not in hidden
                ]
                for zone in house["nonGeminiZones"]:
                    for room in zone["rooms"]:
                        room["devices"] = [
                            d
                            for d in room["devices"]
                            if d["serialNumber"] not in hidden
                        ]
            return FakeResponse(200, houses)
        return response

    sim._serve = serve  # type: ignore[method-assign]


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-CLOUD-06: a unit that disappeared from discovery a second time is not "
        "rediscovered early, because its serial stays in _unknown_batch_serials"
    ),
)
async def test_unit_missing_from_discovery_twice_is_found_again_early(
    hass, sim, clock
) -> None:
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    hidden: set[str] = set()
    hide_in_discovery(sim, hidden)

    for round_ in (1, 2):
        hidden.add(GEMINI)
        clock.advance(DISCOVERY_INTERVAL.total_seconds() + 1)
        await coordinator.async_refresh()  # a discovery that lacks the unit
        assert GEMINI not in coordinator.data.devices, round_
        hidden.discard(GEMINI)
        # The status batch still lists the unit, so the very next polls
        # rediscover it (docs/RELIABILITY: devices missing from the tree).
        await poll(coordinator, sim, 3)
        assert GEMINI in coordinator.data.devices, f"round {round_}"


# --- optional resources fail alone ----------------------------------------------------


async def test_failing_optional_resources_do_not_block_the_statuses(
    hass, sim, clock
) -> None:
    sim.statuses[MASTER]["isScheduled"] = "Off"
    coordinator = build(hass, sim)
    sim.endpoint_faults = {
        "/House/houses": "403",
        "/Users/feature-flags": "503",
        "/Schedule/1": "503",
    }
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert set(coordinator.data.devices) == {MASTER, SLAVE, GEMINI}
    sim.log.clear()
    await poll(coordinator, sim, 5)
    # the schedule read is repeated with each poll, one request per poll
    assert sim.count("/Schedule/") == 5
    assert coordinator.last_update_success

    sim.endpoint_faults = {}
    await poll(coordinator, sim, 2)
    assert coordinator.data.devices[MASTER].schedule is not None


async def test_feature_flags_fall_back_to_the_last_stored_ones(
    hass, sim, clock
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    first = AmbientikaCoordinator(hass, entry, make_client(sim))
    await first.async_refresh()
    assert first.data.feature_flags == {"turboMode": True, "weeklyScheduler": True}

    sim.endpoint_faults = {"/Users/feature-flags": "503"}
    second = AmbientikaCoordinator(hass, entry, make_client(sim))
    await second.async_refresh()
    assert second.last_update_success
    assert second.data.feature_flags.get("turboMode") is True


async def test_status_of_a_slow_house_does_not_block_other_houses(
    hass, sim, clock
) -> None:
    sim.add_unit(20, "BB0000000020", device_id=200)
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    original = sim._serve

    def serve(method, path, params, body, headers):
        if path == "/Device/house-devices-status" and params["houseId"] == "20":
            from .battery_cloud_helpers import FakeResponse

            return FakeResponse(503, {"title": "down"})
        return original(method, path, params, body, headers)

    sim._serve = serve  # type: ignore[method-assign]
    sim.statuses[MASTER]["temperature"] = 25
    await poll(coordinator, sim)
    assert coordinator.last_update_success
    assert coordinator.data.devices[MASTER].status.temperature == 25
    # the batch of house 20 is down: one probe read still succeeds individually
    assert coordinator.data.devices["BB0000000020"].status is not None
    assert not coordinator.data.failed_devices


async def test_request_budget_in_every_fault_stays_bounded(hass, sim, clock) -> None:
    from .test_battery_cloud_chaos import FAULTS

    for fault in FAULTS:
        coordinator = build(hass, sim)
        await coordinator.async_refresh()
        sim.global_fault = fault
        sim.password = "other"
        for _ in range(12):
            await poll(coordinator, sim)
        sim.log.clear()
        start = clock.mono
        rounds = 0
        while clock.mono - start < 3600:
            await poll(coordinator, sim)
            rounds += 1
        # a settled outage never polls faster than every ten minutes
        assert rounds <= 8, (fault, rounds)
        assert len(sim.log) <= 8 * 12, (fault, len(sim.log))
        sim.global_fault = None
        sim.password = "pw-for-tests"


async def test_schedule_reads_follow_the_documented_cadence(hass, sim, clock) -> None:
    """Docs: start + every 30 min while the unit reports a schedule."""
    sim.statuses[MASTER]["isScheduled"] = "Off"
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    sim.log.clear()
    start = clock.mono
    while clock.mono - start < 24 * 3600:
        await poll(coordinator, sim)
    reads = sim.count("/Schedule/")
    # every 30 minutes, plus one extra read after each six hourly discovery
    assert 46 <= reads <= 48 + 6, reads


async def test_flapping_schedule_state_is_bounded(hass, sim, clock) -> None:
    sim.statuses[MASTER]["isScheduled"] = "Off"
    coordinator = build(hass, sim)
    await coordinator.async_refresh()
    sim.log.clear()
    for index in range(60):
        sim.statuses[MASTER]["isScheduled"] = "NotAvailable" if index % 2 else "Off"
        await poll(coordinator, sim)
    assert sim.count("/Schedule/") <= 31
