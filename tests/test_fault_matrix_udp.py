"""Fault matrix for the local UDP path: garbage, floods, spoofing, bad callbacks."""

from __future__ import annotations

import logging
import random
from typing import Any

import pytest
from custom_components.ambientika_ventilation.local.decoder import RejectReason
from custom_components.ambientika_ventilation.local.listener import (
    AmbientikaUdpListener,
)
from custom_components.ambientika_ventilation.local.models import Freshness

HOUSE = 0x0A0B0C0D
SENDER = ("192.0.2.10", 46001)


def frame(
    zone: int = 1, state: int = 0x25, house: int = HOUSE, header: int = 0x65
) -> bytes:
    """Return one broadcast frame."""
    return bytes([header, 0x30 | zone, state]) + house.to_bytes(4, "big")


class Clock:
    """Controllable monotonic clock."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


def make(clock: Clock, calls: list[Any], zones=(1,)) -> AmbientikaUdpListener:
    """Build a listener without sockets; datagrams are fed by hand."""
    return AmbientikaUdpListener(
        HOUSE,
        zones,
        lambda state, changed: calls.append((state, changed)),
        clock=clock,
    )


def feed(
    listener: AmbientikaUdpListener,
    data: bytes,
    addr: Any = SENDER,
    port: int = 45001,
) -> None:
    listener._on_datagram(port, data, addr)


def test_random_garbage_is_rejected_without_exceptions(clock, caplog) -> None:
    """Random bytes of any length from any sender never raise nor log."""
    calls: list[Any] = []
    listener = make(clock, calls)
    rng = random.Random(7)
    caplog.set_level(logging.DEBUG)
    for _ in range(5000):
        data = bytes(rng.randrange(256) for _ in range(rng.choice([0, 1, 6, 7, 8, 64])))
        addr = rng.choice(
            [SENDER, ("::1", 46001, 0, 0), ("192.0.2.1", 0), ("x", 65535)]
        )
        feed(listener, data, addr, rng.choice([45001, 45000, 45015, 1]))
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert sum(listener.tracker.rejects.values()) >= 4000
    # The listener still works afterwards.
    feed(listener, frame())
    assert calls and calls[-1][0].freshness is Freshness.FRESH


@pytest.mark.parametrize(
    ("data", "port", "reason"),
    [
        (frame(header=0x00), 45001, RejectReason.HEADER),
        (frame()[:-1], 45001, RejectReason.LENGTH),
        (frame() + b"\x00", 45001, RejectReason.LENGTH),
        (frame(zone=2), 45001, RejectReason.ZONE_PORT),
        (frame(zone=2), 45002, RejectReason.UNKNOWN_ZONE),
        (frame(house=HOUSE + 1), 45001, RejectReason.HOUSE_ID),
    ],
)
def test_frames_for_other_zones_houses_and_formats_are_counted(
    clock, data, port, reason
) -> None:
    """Foreign frames never change state; they only raise a counter."""
    calls: list[Any] = []
    listener = make(clock, calls)
    feed(listener, data, (SENDER[0], 46000 + port - 45000), port)
    assert not calls
    assert listener.tracker.rejects[reason] == 1
    state = listener.tracker.state(1)
    assert state is not None and state.frame is None


def test_flood_is_rate_limited_and_memory_stays_bounded(clock, caplog) -> None:
    """1000 frames in a second reach the callbacks at most as often as allowed."""
    calls: list[Any] = []
    listener = make(clock, calls)
    caplog.set_level(logging.DEBUG)
    rng = random.Random(1)
    for _n in range(1000):
        clock.now += 0.001
        feed(listener, frame(state=rng.choice([0x25, 0x26, 0x29])))
    assert len(calls) <= 10
    assert listener.tracker.rejects[RejectReason.RATE_LIMIT] >= 990
    assert not [r for r in caplog.records if r.levelno >= logging.INFO]
    tracker = listener.tracker
    assert len(tracker._zones[1].recent) <= 10
    assert len(tracker._zones[1].histogram) <= 256
    # After the window the zone accepts frames again (full recovery).
    clock.now += 11
    feed(listener, frame())
    assert len(calls) <= 11
    assert calls[-1][0].freshness is Freshness.FRESH


def test_spoofed_sender_cannot_lock_out_the_unit_for_long(clock) -> None:
    """A second host is blocked only while the pinned one keeps sending."""
    calls: list[Any] = []
    listener = make(clock, calls)
    for _ in range(3):
        clock.now += 1
        feed(listener, frame(), ("192.0.2.10", 46001))
    clock.now += 1
    feed(listener, frame(state=0x26), ("192.0.2.99", 46001))
    assert listener.tracker.rejects[RejectReason.SENDER_PINNED] == 1
    # The pinned unit goes silent: after the stale time another sender is taken.
    clock.now += 100
    feed(listener, frame(state=0x26), ("192.0.2.99", 46001))
    assert calls[-1][0].frame.source_host == "192.0.2.99"


@pytest.mark.parametrize("failing", ["state", "frame"])
def test_failing_callbacks_do_not_stop_reception_nor_flood_the_log(
    clock, caplog, failing
) -> None:
    """A callback that raises is logged, and rate limiting bounds the log."""

    def boom(*_args: Any) -> None:
        raise RuntimeError("callback bug")

    listener = AmbientikaUdpListener(
        HOUSE,
        (1,),
        boom,
        on_frame=boom if failing == "frame" else None,
        clock=clock,
    )
    caplog.set_level(logging.DEBUG)
    for _ in range(1000):
        clock.now += 0.001
        feed(listener, frame())
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert 1 <= len(errors) <= 10
    assert listener.tracker.state(1).frames_total <= 10


def test_a_zone_with_no_frames_goes_lost_and_recovers(clock) -> None:
    """Freshness follows the silence and returns with the next frame."""
    calls: list[Any] = []
    listener = make(clock, calls)
    feed(listener, frame())
    clock.now += 10_000
    states = listener.tracker.evaluate()
    assert states and states[0].freshness is Freshness.LOST
    feed(listener, frame())
    assert calls[-1][0].freshness is Freshness.FRESH
    assert calls[-1][1] is True
