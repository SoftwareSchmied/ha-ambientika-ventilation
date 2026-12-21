"""Battery: modes, probe, restart, issues and refresh limiting of the manager."""

from __future__ import annotations

import asyncio
import json
import random
from typing import Any

import pytest
from custom_components.ambientika_ventilation.const import (
    DOMAIN,
    ISSUE_LOCAL_UDP_BIND,
    ISSUE_LOCAL_UDP_NO_FRAMES,
    NO_FRAMES_AFTER,
    UDP_REFRESH_MIN_INTERVAL,
)
from custom_components.ambientika_ventilation.local.listener import probe
from custom_components.ambientika_ventilation.local.models import Freshness
from custom_components.ambientika_ventilation.local_manager import (
    PROBE_DETECTED,
    PROBE_NOTHING,
    AmbientikaLocal,
    local_mode,
    make_store,
)
from homeassistant.helpers import issue_registry as ir

from .battery_local_helpers import HOUSE as PROBE_HOUSE
from .battery_local_helpers import frame_bytes, iterations
from .hub_helpers import HOUSE, MASTER, SLAVE, cloud, device, local
from .test_local_manager import OTHER_HOUSE, build, build_again, stored
from .test_local_udp_listener import Sender, free_range
from .wiring_helpers import FakeListener, fake_listeners


def issue(hass, entry, key: str):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{key}_{entry.entry_id}")


# --- mode matrix ----------------------------------------------------------------


@pytest.mark.parametrize("detected", [False, True])
@pytest.mark.parametrize(
    ("mode", "expect_listener", "expect_probe"),
    [
        ("off", False, False),
        ("on", True, False),
        ("auto", None, None),  # depends on the stored probe result
        ("AUTO", None, None),  # unknown spelling falls back to the default (auto)
        ("", None, None),
        (None, None, None),
    ],
)
async def test_mode_matrix_with_and_without_a_stored_detection(
    hass, hass_storage, mode, expect_listener, expect_probe, detected
) -> None:
    options = {} if mode is None else {"local_udp": mode}
    with fake_listeners(probe_result={1: []}) as probe_mock:
        manager, _hub, _clock, _coordinator, entry = build(hass, options)
        hass_storage[f"{DOMAIN}.{entry.entry_id}"] = stored(entry, detected=detected)
        await manager.async_load()
        await manager.async_start()
        await hass.async_block_till_done(wait_background_tasks=True)
        if expect_listener is None:  # auto
            expect_listener = detected
            expect_probe = not detected
        assert bool(FakeListener.instances) is expect_listener
        assert (probe_mock.await_count == 1) is expect_probe
        await manager.async_stop()
        assert all(item.stopped for item in FakeListener.instances)


async def test_off_wins_over_a_stored_detection_and_never_touches_ports(
    hass, hass_storage
) -> None:
    with fake_listeners() as probe_mock:
        manager, hub, *_ = build(hass, {"local_udp": "off"})
        entry = manager._entry
        hass_storage[f"{DOMAIN}.{entry.entry_id}"] = stored(entry, detected=True)
        await manager.async_load()
        await manager.async_start()
        hub.update_cloud(cloud(device(MASTER), device(SLAVE, zone=3)))
        await hass.async_block_till_done(wait_background_tasks=True)
    assert FakeListener.instances == []
    probe_mock.assert_not_awaited()
    assert manager.diagnostics()["enabled"] is False


async def test_a_detection_survives_a_restart_and_skips_the_probe(
    hass, hass_storage
) -> None:
    with fake_listeners(probe_result={1: [object()]}) as probe_mock:
        manager, _hub, _clock, _coordinator, entry = build(hass, {"local_udp": "auto"})
        await manager.async_start()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert manager.probe_state == PROBE_DETECTED
        await manager.async_stop()
        assert probe_mock.await_count == 1

        second, *_ = build_again(hass, entry)
        await second.async_load()
        await second.async_start()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert probe_mock.await_count == 1  # remembered
        assert len(FakeListener.instances) == 2 and FakeListener.instances[1].running
        await second.async_stop()


async def test_start_stop_cycles_leave_no_listener_issue_or_task(hass) -> None:
    with fake_listeners():
        manager, _hub, _clock, _coordinator, entry = build(hass, {"local_udp": "on"})
        FakeListener.failing_ports = {45001}
        for _ in range(5):
            await manager.async_start()
            assert issue(hass, entry, ISSUE_LOCAL_UDP_BIND) is not None
            await manager.async_stop()
            assert issue(hass, entry, ISSUE_LOCAL_UDP_BIND) is None
            assert manager.diagnostics()["listeners"] == []
        assert all(item.stopped for item in FakeListener.instances)
        await hass.async_block_till_done(wait_background_tasks=True)


# --- issues ---------------------------------------------------------------------


async def test_no_frames_issue_raised_once_after_five_minutes_and_cleared_by_a_frame(
    hass,
) -> None:
    with fake_listeners():
        manager, _hub, clock, _coordinator, entry = build(hass, {"local_udp": "on"})
        await manager.async_start()
        (listener,) = FakeListener.instances
        clock.advance(NO_FRAMES_AFTER - 0.5)
        manager.check()
        assert issue(hass, entry, ISSUE_LOCAL_UDP_NO_FRAMES) is None
        clock.advance(0.5)
        manager.check()
        created = issue(hass, entry, ISSUE_LOCAL_UDP_NO_FRAMES)
        assert created is not None
        assert created.translation_placeholders == {"ports": "45001"}
        manager.check()  # idempotent
        listener.on_state(local(clock, n=1), False)  # a plain heartbeat clears it
        assert issue(hass, entry, ISSUE_LOCAL_UDP_NO_FRAMES) is None
        clock.advance(NO_FRAMES_AFTER)
        manager.check()
        assert issue(hass, entry, ISSUE_LOCAL_UDP_NO_FRAMES) is not None
        await manager.async_stop()
        assert issue(hass, entry, ISSUE_LOCAL_UDP_NO_FRAMES) is None


async def test_watchdog_reports_never_clear_the_no_frames_issue(hass) -> None:
    with fake_listeners():
        manager, _hub, clock, _coordinator, entry = build(hass, {"local_udp": "on"})
        await manager.async_start()
        (listener,) = FakeListener.instances
        clock.advance(NO_FRAMES_AFTER)
        manager.check()
        listener.on_state(local(clock, n=1, freshness=Freshness.LOST), True)
        assert issue(hass, entry, ISSUE_LOCAL_UDP_NO_FRAMES) is not None


async def test_auto_and_off_never_raise_issues_even_when_ports_fail(hass) -> None:
    for mode in ("auto", "off"):
        with fake_listeners():
            manager, _hub, clock, _coordinator, entry = build(hass, {"local_udp": mode})
            FakeListener.failing_ports = {45001}
            await manager.async_start()
            await hass.async_block_till_done(wait_background_tasks=True)
            clock.advance(NO_FRAMES_AFTER * 3)
            manager.check()
            assert issue(hass, entry, ISSUE_LOCAL_UDP_BIND) is None
            assert issue(hass, entry, ISSUE_LOCAL_UDP_NO_FRAMES) is None
            await manager.async_stop()


async def test_bind_issue_follows_the_ports_when_the_topology_moves_zones(hass) -> None:
    with fake_listeners():
        manager, hub, _clock, _coordinator, entry = build(hass, {"local_udp": "on"})
        FakeListener.failing_ports = {45001}
        await manager.async_start()
        assert issue(hass, entry, ISSUE_LOCAL_UDP_BIND) is not None
        # the master moves to a zone whose port binds
        hub.update_cloud(cloud(device(MASTER, zone=2)))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert issue(hass, entry, ISSUE_LOCAL_UDP_BIND) is None
        # and back to the failing one
        hub.update_cloud(cloud(device(MASTER, zone=1)))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert issue(hass, entry, ISSUE_LOCAL_UDP_BIND) is not None


# --- refresh limiting -----------------------------------------------------------


async def test_cloud_refresh_never_exceeds_one_per_30_seconds_under_a_storm(
    hass,
) -> None:
    with fake_listeners():
        manager, _hub, clock, coordinator, _entry = build(hass, {"local_udp": "on"})
        await manager.async_start()
        (listener,) = FakeListener.instances
        rng = random.Random(5)
        elapsed = 0.0
        for n in range(1, iterations(3000)):
            step = rng.choice([0.0, 0.0, 0.2, 1.0, 5.0, 29.9])
            clock.advance(step)
            elapsed += step
            listener.on_state(local(clock, n=n), rng.random() < 0.7)
        await hass.async_block_till_done(wait_background_tasks=True)
        count = coordinator.async_request_refresh.await_count
        assert 1 <= count <= elapsed // UDP_REFRESH_MIN_INTERVAL + 1
        assert manager.diagnostics()["refreshes_requested"] == count


async def test_a_failing_change_listener_does_not_block_the_refresh_or_other_listeners(
    hass, caplog
) -> None:
    with fake_listeners():
        manager, _hub, clock, coordinator, _entry = build(hass, {"local_udp": "on"})
        await manager.async_start()
        (listener,) = FakeListener.instances
        seen: list[tuple[str, ...]] = []

        def boom(serials: tuple[str, ...]) -> None:
            raise RuntimeError("listener failure")

        manager.add_change_listener(boom)
        remove = manager.add_change_listener(seen.append)
        listener.on_state(local(clock, n=1), True)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert seen == [(MASTER,)]
        assert coordinator.async_request_refresh.await_count == 1
        remove()
        remove()  # removing twice is harmless
        clock.advance(40)
        listener.on_state(local(clock, n=2), True)
        assert seen == [(MASTER,)]


# --- chaos ----------------------------------------------------------------------


@pytest.mark.parametrize("seed", [21, 22, 23])
async def test_manager_chaos_keeps_listeners_issues_and_json_consistent(
    hass, seed
) -> None:
    rng = random.Random(seed)
    with fake_listeners():
        manager, hub, clock, _coordinator, entry = build(
            hass, {"local_udp": rng.choice(["on", "on", "auto"])}
        )
        await manager.async_start()
        n = 0
        houses_zones: dict[int, set[int]] = {HOUSE: {1}}
        refresh_budget = 1.0
        elapsed = 0.0
        for _ in range(iterations(250)):
            action = rng.random()
            if action < 0.3:
                n += 1
                for item in list(FakeListener.instances):
                    if item.running:
                        zone = rng.choice(sorted(item.zones) or [1])
                        item.on_state(
                            local(clock, n=n, house=item.house_id, zone=zone),
                            rng.random() < 0.5,
                        )
            elif action < 0.5:
                devices = []
                houses_zones = {}
                for index in range(rng.randrange(0, 4)):
                    house = rng.choice([HOUSE, OTHER_HOUSE])
                    zone = rng.randrange(0, 5)
                    devices.append(
                        device(f"AA00000001{index:02d}", house=house, zone=zone)
                    )
                    houses_zones.setdefault(house, set()).add(zone)
                hub.update_cloud(cloud(*devices))
            elif action < 0.65:
                step = rng.choice([1.0, 10.0, 31.0, 120.0, 301.0])
                clock.advance(step)
                elapsed += step
                manager.check()
            elif action < 0.75:
                FakeListener.failing_ports = {
                    45000 + z for z in range(5) if rng.random() < 0.3
                }
            elif action < 0.85:
                await manager.async_stop()
                await manager.async_start()
            await hass.async_block_till_done(wait_background_tasks=True)
            running = {i.house_id: i for i in FakeListener.instances if i.running}
            if manager._enabled:
                assert set(running) == set(houses_zones), (seed, houses_zones)
                for house, zones in houses_zones.items():
                    assert running[house].zones == zones
            else:
                assert not running or manager.mode == "auto"
            json.dumps(manager.diagnostics())
        await manager.async_stop()
        assert not any(i.running for i in FakeListener.instances)
        assert issue(hass, entry, ISSUE_LOCAL_UDP_BIND) is None
        assert issue(hass, entry, ISSUE_LOCAL_UDP_NO_FRAMES) is None
        assert refresh_budget  # keep flake8 quiet about the unused budget


# --- out-of-range zone index ----------------------------------------------------


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.xfail(
    strict=True,
    reason="BUG-LOCAL-01: a zone index whose port is above 65535 raises "
    "OverflowError out of AmbientikaLocal.async_start (setup failure)",
)
async def test_a_wild_zone_index_in_the_topology_does_not_break_the_start(hass) -> None:
    manager, *_ = build(
        hass, {"local_udp": "on"}, devices=(device(MASTER), device(SLAVE, zone=99999))
    )
    try:
        await manager.async_start()
        assert 45001 in {
            p for item in manager._listeners.values() for p in item.bound_ports
        }
    finally:
        await manager.async_stop()


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.xfail(
    strict=True,
    reason="BUG-LOCAL-01: the automatic probe raises OverflowError for a zone port "
    "above 65535 and leaves probe_state at 'probing'",
)
async def test_a_wild_zone_index_does_not_strand_the_automatic_probe(hass) -> None:
    manager, *_ = build(
        hass, {"local_udp": "auto"}, devices=(device(MASTER, zone=99999),)
    )
    await manager.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert manager.probe_state in (PROBE_NOTHING, PROBE_DETECTED)


# --- the real probe against hostile frames --------------------------------------


@pytest.mark.usefixtures("socket_enabled")
async def test_probe_ignores_frames_of_other_houses_and_wrong_senders() -> None:
    base = free_range(2)
    sender = Sender()
    reports: list[dict[str, Any]] = []
    try:

        async def spray() -> None:
            await asyncio.sleep(0.05)
            for _ in range(5):
                sender.send(
                    frame_bytes(0, 0x25, house=PROBE_HOUSE + 1), base
                )  # foreign house
                sender.send(frame_bytes(1, 0x25), base + 1)  # source port != zone 1
                sender.send(b"\x65", base)  # truncated
                sender.send(frame_bytes(0, 0x25), base + 1)  # zone/port mismatch

        task = asyncio.get_running_loop().create_task(spray())
        frames = await probe(
            PROBE_HOUSE,
            [0, 1],
            0.6,
            min_frames=1,
            base_port=base,
            source_base_port=sender.port,
            bind_host="127.0.0.1",
            report=reports.append,
        )
        await task
    finally:
        sender.close()
    assert frames == {0: [], 1: []}
    rejects = reports[0]["rejects"]
    assert rejects.get("house_id") == 5
    assert rejects.get("length") == 5
    assert rejects.get("zone_port") == 5
    assert "127.0.0.1" not in json.dumps(reports[0])


@pytest.mark.usefixtures("socket_enabled")
async def test_probe_ends_early_only_when_every_bound_zone_was_heard() -> None:
    base = free_range(2)
    sender = Sender()
    try:

        async def send() -> None:
            await asyncio.sleep(0.05)
            sender.send(frame_bytes(0), base)

        task = asyncio.get_running_loop().create_task(send())
        loop = asyncio.get_running_loop()
        started = loop.time()
        frames = await probe(
            PROBE_HOUSE,
            [0, 1],
            0.5,
            min_frames=1,
            base_port=base,
            source_base_port=sender.port,
            bind_host="127.0.0.1",
        )
        await task
        assert loop.time() - started >= 0.45  # zone 1 never spoke, so it waited
    finally:
        sender.close()
    assert len(frames[0]) == 1 and frames[1] == []


def test_local_mode_accepts_only_the_three_documented_values() -> None:
    class Entry:
        def __init__(self, value: Any) -> None:
            self.options = {"local_udp": value}

    for value in ("on", "off", "auto"):
        assert local_mode(Entry(value)) == value  # type: ignore[arg-type]
    for value in (None, 1, "ON", " on", "yes", [], {}):
        assert local_mode(Entry(value)) == "auto"  # type: ignore[arg-type]
    assert make_store and AmbientikaLocal
