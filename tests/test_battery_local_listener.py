"""Battery: real loopback sockets, port handling, restart and flood behaviour."""

from __future__ import annotations

import asyncio
import logging
import random
import socket
import sys

import pytest
from custom_components.ambientika_ventilation.local.listener import (
    AmbientikaUdpListener,
    UdpBindError,
    probe,
)
from custom_components.ambientika_ventilation.local.models import LocalZoneState

from .battery_local_helpers import HOUSE, frame_bytes, iterations
from .test_local_udp_listener import Sender, free_range

pytestmark = pytest.mark.usefixtures("socket_enabled")


async def settle(rounds: int = 20) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


def port_is_free(port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("127.0.0.1", port))
    except OSError:
        return False
    finally:
        sock.close()
    return True


def listener_for(
    base: int, zones, sender: Sender, events: list, source_zone: int = 0, **kwargs
):
    return AmbientikaUdpListener(
        HOUSE,
        zones,
        lambda s, c: events.append((s, c)),
        base_port=base,
        source_base_port=sender.port - source_zone,
        bind_host="127.0.0.1",
        **kwargs,
    )


async def test_start_stop_cycles_release_every_port_and_task() -> None:
    base = free_range(4)
    sender = Sender()
    events: list = []
    try:
        listener = listener_for(base, [0, 1, 2, 3], sender, events)
        for _ in range(15):
            await listener.start()
            assert listener.bound_ports == tuple(base + z for z in range(4))
            assert listener._task is not None
            await listener.stop()
            await settle()  # the transports close on the next loop iteration
            assert listener.bound_ports == ()
            assert listener._task is None
            assert all(port_is_free(base + z) for z in range(4))
        # still usable after all those cycles
        await listener.start()
        sender.send(frame_bytes(0), base)
        for _ in range(200):
            if events:
                break
            await asyncio.sleep(0.005)
        assert len(events) == 1
        await listener.stop()
    finally:
        sender.close()


async def test_set_zones_churn_always_matches_the_wanted_ports() -> None:
    base = free_range(6)
    sender = Sender()
    rng = random.Random(4242)
    listener = listener_for(base, [0], sender, [])
    try:
        await listener.start()
        for _ in range(min(iterations(60), 300)):
            zones = {z for z in range(6) if rng.random() < 0.5}
            await listener.set_zones(zones)
            await settle()
            assert listener.bound_ports == tuple(sorted(base + z for z in zones))
            assert listener.tracker.zones == tuple(sorted(zones))
            for z in range(6):
                assert port_is_free(base + z) is (z not in zones)
    finally:
        await listener.stop()
        sender.close()
    await settle()
    assert all(port_is_free(base + z) for z in range(6))


async def test_cancelling_a_probe_releases_its_ports() -> None:
    base = free_range(2)
    task = asyncio.get_running_loop().create_task(
        probe(HOUSE, [0, 1], 60.0, min_frames=1, base_port=base, bind_host="127.0.0.1")
    )
    await settle()
    assert not port_is_free(base)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await settle()
    assert port_is_free(base) and port_is_free(base + 1)


async def test_a_busy_port_is_retried_by_set_zones_once_it_is_free() -> None:
    base = free_range(2)
    blocker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    blocker.bind(("127.0.0.1", base))
    sender = Sender()
    listener = listener_for(base, [0, 1], sender, [])
    try:
        with pytest.raises(UdpBindError):
            await listener.start()
        assert listener.bound_ports == (base + 1,)
        blocker.close()
        await listener.set_zones([0, 1])
        assert listener.bound_ports == (base, base + 1)
        assert listener.diagnostics()["bind_errors"] == {}
    finally:
        await listener.stop()
        sender.close()
        blocker.close()


async def test_real_flood_is_bounded_and_accounting_adds_up(caplog) -> None:
    """Thousands of datagrams in a burst: no growth, no log, counters consistent."""
    base = free_range(1)
    sender = Sender()
    events: list = []
    caplog.set_level(logging.DEBUG)
    listener = listener_for(base, [0], sender, events)
    try:
        await listener.start()
        rng = random.Random(8)
        total = min(iterations(4000), 60000)
        for n in range(total):
            kind = rng.random()
            if kind < 0.5:
                data = frame_bytes(0, rng.randrange(256))
            elif kind < 0.7:
                data = frame_bytes(0, 0x25, house=rng.getrandbits(32))
            else:
                data = bytes(rng.randrange(256) for _ in range(rng.randrange(0, 40)))
            sender.send(data, base)
            if n % 40 == 0:
                await settle(3)
        await settle(200)
        received = len(events) + sum(listener.tracker.rejects.values())
        assert received <= total
        assert 0 < received <= total  # loopback may drop under pressure, never invent
        assert len(events) <= 10 * (1 + 0)  # one 10 s window, the clock is real here
        zone = listener.tracker._zones[0]
        assert len(zone.recent) <= 10 and len(zone.histogram) <= 256
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    finally:
        await listener.stop()
        sender.close()


async def test_events_only_carry_states_of_the_listened_zones() -> None:
    base = free_range(3)
    sender = Sender()
    events: list[tuple[LocalZoneState, bool]] = []
    listener = listener_for(base, [1], sender, events, source_zone=1)
    try:
        await listener.start()
        sender.send(frame_bytes(0), base)  # port not bound: lost
        sender.send(frame_bytes(2), base + 2)  # port not bound: lost
        sender.send(frame_bytes(1), base + 1)
        for _ in range(200):
            if events:
                break
            await asyncio.sleep(0.005)
        await settle()
        assert [s.zone_index for s, _ in events] == [1]
    finally:
        await listener.stop()
        sender.close()


@pytest.mark.xfail(
    strict=True,
    reason="BUG-LOCAL-01: bind() of a port above 65535 raises OverflowError, "
    "which _bind_missing does not catch (only OSError)",
)
async def test_zone_index_beyond_the_port_range_must_not_crash_the_start() -> None:
    """A zone index from the topology cache or the cloud can be any integer.

    Binding fails for such a zone; that must be reported as a bind failure
    (``UdpBindError``, an ``OSError``) like every other port that cannot be
    opened, and the valid zones of the house must keep working.
    """
    sender = Sender()
    listener = AmbientikaUdpListener(
        HOUSE,
        [70000],
        lambda s, c: None,
        source_base_port=sender.port,
        bind_host="127.0.0.1",
    )
    try:
        with pytest.raises(UdpBindError):
            await listener.start()
    finally:
        await listener.stop()
        sender.close()


@pytest.mark.skipif(sys.platform != "linux", reason="broadcast delivery semantics")
async def test_two_houses_share_a_port_and_filter_by_house() -> None:
    """One account with two houses uses the same zone port twice (REUSEPORT)."""
    base = free_range(1)
    sender = Sender()
    sender.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    house_b = HOUSE + 1
    events_a: list = []
    events_b: list = []
    a = AmbientikaUdpListener(
        HOUSE,
        [0],
        lambda s, c: events_a.append(s),
        base_port=base,
        source_base_port=sender.port,
        bind_host="0.0.0.0",
    )
    b = AmbientikaUdpListener(
        house_b,
        [0],
        lambda s, c: events_b.append(s),
        base_port=base,
        source_base_port=sender.port,
        bind_host="0.0.0.0",
    )
    try:
        await a.start()
        await b.start()
        try:
            sender.sock.sendto(frame_bytes(0, 0x25), ("127.255.255.255", base))
            sender.sock.sendto(
                frame_bytes(0, 0x29, house=house_b), ("127.255.255.255", base)
            )
        except (
            OSError
        ) as err:  # pragma: no cover - environment without loopback broadcast
            pytest.skip(f"loopback broadcast unavailable: {err}")
        for _ in range(200):
            if events_a and events_b:
                break
            await asyncio.sleep(0.005)
        if not (events_a or events_b):  # pragma: no cover
            pytest.skip("loopback broadcast is not delivered here")
        assert [s.frame.state_raw for s in events_a] == [0x25]
        assert [s.frame.state_raw for s in events_b] == [0x29]
        assert a.tracker.rejects["house_id"] == 1
        assert b.tracker.rejects["house_id"] == 1
    finally:
        await a.stop()
        await b.stop()
        sender.close()
