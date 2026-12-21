"""Battery: listener and tracker under hostile input (spoofing, replay, floods)."""

from __future__ import annotations

import logging
import random
from typing import Any

from custom_components.ambientika_ventilation.local.decoder import RejectReason
from custom_components.ambientika_ventilation.local.listener import (
    AmbientikaUdpListener,
)
from custom_components.ambientika_ventilation.local.models import (
    LOCAL_LOST_AFTER,
    LOCAL_STALE_AFTER,
    Freshness,
)

from .battery_local_helpers import (
    HOST,
    HOUSE,
    OTHER_HOST,
    Rig,
    frame_bytes,
    iterations,
    port_for,
    source_for,
    state_byte,
)
from .hub_helpers import FakeClock

EXHAUST = state_byte(2, 1, 2)
INTAKE = state_byte(2, 2, 2)
IDLE = state_byte(0, 0, 1)


def make(clock: FakeClock, zones=(1,)):
    calls: list[Any] = []
    listener = AmbientikaUdpListener(
        HOUSE, zones, lambda s, c: calls.append((s, c)), clock=clock
    )
    return listener, calls


def feed(listener, data, host=HOST, zone=1, src=None, dest=None):
    addr = (host, src if src is not None else source_for(zone)[1])
    listener._on_datagram(dest if dest is not None else port_for(zone), data, addr)


def test_replayed_old_frame_after_a_change_shows_the_old_state_but_is_counted() -> None:
    """No sequence numbers exist: the last accepted frame wins, counters stay honest."""
    clock = FakeClock()
    listener, _calls = make(clock)
    feed(listener, frame_bytes(1, EXHAUST))
    clock.advance(27)
    feed(listener, frame_bytes(1, INTAKE))
    clock.advance(1)
    feed(listener, frame_bytes(1, EXHAUST))  # replay of the first frame
    state = listener.tracker.state(1)
    assert state is not None
    assert state.frames_total == 3
    assert state.changes == 3 and state.heartbeats == 0
    assert state.reversals == 2
    assert state.frame is not None and state.frame.raw == frame_bytes(1, EXHAUST)


def test_foreign_house_frames_never_touch_the_state_and_are_counted_per_zone() -> None:
    clock = FakeClock()
    listener, calls = make(clock)
    feed(listener, frame_bytes(1, EXHAUST))
    before = listener.tracker.state(1)
    for n in range(50):
        clock.advance(0.1)
        feed(listener, frame_bytes(1, INTAKE, house=HOUSE ^ (1 << (n % 32))))
    after = listener.tracker.state(1)
    assert after is not None and before is not None
    assert after.frame == before.frame
    assert after.frames_total == before.frames_total
    assert after.received_at == before.received_at
    assert after.rejected == 50
    assert listener.tracker.rejects[RejectReason.HOUSE_ID] == 50
    assert len(calls) == 1


def test_frames_of_untracked_zones_are_counted_but_never_create_state() -> None:
    clock = FakeClock()
    listener, calls = make(clock, zones=(1,))
    for zone in (0, 2, 7, 15):
        feed(listener, frame_bytes(zone, EXHAUST), zone=zone, dest=port_for(zone))
    assert not calls
    assert listener.tracker.zones == (1,)
    assert listener.tracker.rejects[RejectReason.UNKNOWN_ZONE] == 4


def test_a_spoofer_cannot_displace_a_pinned_unit_while_it_keeps_talking() -> None:
    clock = FakeClock()
    listener, _calls = make(clock)
    for _ in range(3):
        feed(listener, frame_bytes(1, EXHAUST))
        clock.advance(27)
    accepted_before = listener.tracker.state(1).frames_total  # type: ignore[union-attr]
    for n in range(40):
        feed(listener, frame_bytes(1, IDLE), host=OTHER_HOST)
        clock.advance(2)
        if n % 13 == 12:
            feed(listener, frame_bytes(1, EXHAUST))  # the real unit keeps beating
    state = listener.tracker.state(1)
    assert state is not None and state.frame is not None
    assert state.frame.raw == frame_bytes(1, EXHAUST)
    assert state.frames_total == accepted_before + 3
    assert listener.tracker.rejects[RejectReason.SENDER_PINNED] == 40


def test_the_pin_expires_exactly_at_the_stale_boundary() -> None:
    clock = FakeClock()
    listener, _ = make(clock)
    for _ in range(2):
        feed(listener, frame_bytes(1, EXHAUST))
        clock.advance(1)
    last = clock.now - 1
    clock.now = last + LOCAL_STALE_AFTER - 0.01
    feed(listener, frame_bytes(1, IDLE), host=OTHER_HOST)
    assert listener.tracker.rejects[RejectReason.SENDER_PINNED] == 1
    clock.now = last + LOCAL_STALE_AFTER
    feed(listener, frame_bytes(1, IDLE), host=OTHER_HOST)
    state = listener.tracker.state(1)
    assert state is not None and state.frame is not None
    assert state.frame.raw == frame_bytes(1, IDLE)


def test_a_unit_that_gets_a_new_address_is_taken_over_after_the_pin_expires() -> None:
    rig = Rig()
    for _ in range(3):
        rig.send(frame_bytes(1, EXHAUST))
        rig.advance(27)
    rig.advance(60)  # silence of the old address, > 81 s since the last frame
    for _ in range(3):
        rig.send(frame_bytes(1, INTAKE), host=OTHER_HOST)
        rig.advance(27)
    state = rig.listener.tracker.state(1)
    assert state is not None and state.frame is not None
    assert state.frame.raw == frame_bytes(1, INTAKE)
    # the old address is now the foreigner
    rig.send(frame_bytes(1, EXHAUST), host=HOST)
    assert rig.listener.tracker.rejects[RejectReason.SENDER_PINNED] >= 1


def test_a_single_spoofed_frame_does_not_pin_the_spoofer() -> None:
    clock = FakeClock()
    listener, _ = make(clock)
    feed(listener, frame_bytes(1, IDLE), host=OTHER_HOST)
    for _ in range(3):
        clock.advance(27)
        feed(listener, frame_bytes(1, EXHAUST))
    assert listener.tracker.rejects[RejectReason.SENDER_PINNED] == 0
    state = listener.tracker.state(1)
    assert state is not None and state.frame is not None
    assert state.frame.raw == frame_bytes(1, EXHAUST)


def test_a_flood_keeps_every_window_under_the_limit_and_the_real_unit_recovers() -> (
    None
):
    clock = FakeClock()
    listener, calls = make(clock)
    log: list[float] = []
    for _ in range(3000):
        clock.advance(0.01)
        before = len(calls)
        feed(listener, frame_bytes(1, EXHAUST))
        if len(calls) > before:
            log.append(clock.now)
    for index, stamp in enumerate(log):
        window = [t for t in log[index:] if t - stamp < 10.0]
        assert len(window) <= 10
    assert len(log) < 40
    clock.advance(11)
    feed(listener, frame_bytes(1, INTAKE))
    state = listener.tracker.state(1)
    assert state is not None and state.frame is not None
    assert state.frame.raw == frame_bytes(1, INTAKE)
    tracker = listener.tracker
    zone = tracker._zones[1]
    assert len(zone.recent) <= 10
    assert len(zone.histogram) <= 256


def test_flood_of_distinct_senders_and_states_keeps_memory_bounded() -> None:
    clock = FakeClock()
    listener, _ = make(clock)
    rng = random.Random(99)
    total = iterations(5000)
    for _ in range(total):
        clock.advance(rng.choice([0.0, 0.001, 0.5, 2.0]))
        host = f"198.51.{rng.randrange(256)}.{rng.randrange(256)}"
        feed(listener, frame_bytes(1, rng.randrange(256)), host=host)
    zone = listener.tracker._zones[1]
    assert len(zone.recent) <= 10
    assert len(zone.histogram) <= 256
    assert listener.tracker.diagnostics()["zones"]["1"]["frames_total"] <= total


def test_heartbeat_after_silence_reports_a_change_so_the_hub_can_recover() -> None:
    clock = FakeClock()
    listener, calls = make(clock)
    feed(listener, frame_bytes(1, EXHAUST))
    clock.advance(LOCAL_LOST_AFTER + 1)
    listener.tracker.evaluate()
    assert listener.tracker.state(1).freshness is Freshness.LOST  # type: ignore[union-attr]
    calls.clear()
    feed(listener, frame_bytes(1, EXHAUST))  # identical frame = plain heartbeat
    assert calls and calls[-1][1] is True
    assert calls[-1][0].freshness is Freshness.FRESH
    feed(listener, frame_bytes(1, EXHAUST))
    assert calls[-1][1] is False


def test_freshness_boundaries_in_the_tracker() -> None:
    clock = FakeClock()
    listener, _ = make(clock)
    feed(listener, frame_bytes(1, EXHAUST))
    t0 = clock.now
    cases = [
        (LOCAL_STALE_AFTER - 0.001, Freshness.FRESH),
        (LOCAL_STALE_AFTER, Freshness.STALE),
        (LOCAL_LOST_AFTER - 0.001, Freshness.STALE),
        (LOCAL_LOST_AFTER, Freshness.LOST),
    ]
    for age, want in cases:
        listener.tracker.evaluate(t0 + age)
        assert listener.tracker.state(1).freshness is want, age  # type: ignore[union-attr]


def test_clock_that_runs_backwards_never_makes_a_zone_stale_or_negative() -> None:
    clock = FakeClock()
    listener, _ = make(clock)
    feed(listener, frame_bytes(1, EXHAUST))
    listener.tracker.evaluate(clock.now - 5000)
    assert listener.tracker.state(1).freshness is Freshness.FRESH  # type: ignore[union-attr]


def test_random_hostile_traffic_keeps_counters_consistent_and_logs_nothing(
    caplog,
) -> None:
    """Mixed genuine, foreign, malformed and spoofed traffic; accounting must add up."""
    for seed in (11, 12, 13):
        rng = random.Random(seed)
        clock = FakeClock()
        listener, calls = make(clock, zones=(0, 1, 2))
        offered = {0: 0, 1: 0, 2: 0}
        caplog.clear()
        caplog.set_level(logging.DEBUG)
        for _ in range(iterations(4000)):
            clock.advance(rng.choice([0.0, 0.01, 0.3, 3.0, 27.0, 90.0, 400.0]))
            zone = rng.choice([0, 1, 2])
            kind = rng.random()
            if kind < 0.5:
                data, host = frame_bytes(zone, rng.randrange(256)), HOST
            elif kind < 0.65:
                data, host = frame_bytes(zone, rng.randrange(256)), OTHER_HOST
            elif kind < 0.75:
                data, host = (
                    frame_bytes(zone, rng.randrange(256), house=rng.getrandbits(32)),
                    HOST,
                )
            elif kind < 0.9:
                data, host = (
                    bytes(rng.randrange(256) for _ in range(rng.randrange(0, 12))),
                    HOST,
                )
            else:
                data, host = frame_bytes(zone, 0x25), HOST
            src = source_for(zone)[1] if rng.random() < 0.95 else rng.randrange(65536)
            dest = (
                port_for(zone) if rng.random() < 0.95 else port_for(rng.randrange(16))
            )
            offered[zone] += 1
            feed(listener, data, host=host, zone=zone, src=src, dest=dest)
            if rng.random() < 0.1:
                for state in listener.tracker.evaluate():
                    assert state.freshness in (Freshness.STALE, Freshness.LOST)
        tracker = listener.tracker
        diag = tracker.diagnostics()
        for zone, info in diag["zones"].items():
            state = tracker.state(int(zone))
            assert state is not None
            assert state.frames_total == state.heartbeats + state.changes
            assert info["state_histogram"].keys() <= {f"0x{b:02x}" for b in range(256)}
            assert state.reversals <= state.changes
        accepted = sum(s.frames_total for s in tracker.states().values())
        assert accepted == len([c for c in calls if c[0].freshness is Freshness.FRESH])
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
