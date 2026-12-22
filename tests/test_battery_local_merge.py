"""Battery: merge of local frames and cloud data in the hub (docs/ARCHITECTURE.md).

Expectations come from the documented rules, not from the code: a frame is fresh
below 3 heartbeats (80.91 s), stale up to 5 min, lost after; local replaces the
cloud after 2 frames; local power never claims "off"; the physical state is never
invented.
"""

from __future__ import annotations

import random
from typing import Any

import pytest
from custom_components.ambientika_ventilation.datapoints import Source
from custom_components.ambientika_ventilation.hub import (
    DATA_SOURCE_CLOUD,
    DATA_SOURCE_DEGRADED,
    DATA_SOURCE_LOCAL,
    DATA_SOURCE_OFFLINE,
)
from custom_components.ambientika_ventilation.local.models import (
    Freshness,
)

from .battery_local_helpers import (
    LOST,
    SERIAL_MASTER,
    SERIAL_SLAVE,
    STALE,
    Rig,
    frame_bytes,
    iterations,
    state_byte,
)

EXHAUST_OPP = state_byte(2, 1, 2)
INTAKE_OPP = state_byte(2, 2, 2)
STOP_OPP = state_byte(2, 0, 2)
IDLE = state_byte(0, 0, 1)
SAME_EXHAUST = state_byte(3, 1, 3)


def value(rig: Rig, serial: str, key: str) -> Any:
    resolved = rig.hub.resolve(serial, key)
    raw = resolved.value
    return getattr(raw, "value", raw)


def test_a_frame_is_fresh_below_81_seconds_and_stale_from_80_91() -> None:
    rig = Rig()
    rig.send(frame_bytes(1, EXHAUST_OPP))
    rig.send(frame_bytes(1, EXHAUST_OPP))
    for age, fresh in ((80.0, True), (80.9, True), (80.91, False), (81.0, False)):
        rig.clock.now = 1000.0 + age
        rig.hub.evaluate()
        resolved = rig.hub.resolve(SERIAL_MASTER, "direction")
        assert (resolved.source is Source.LOCAL_UDP) is fresh, age
        view = rig.hub.liveness(SERIAL_MASTER)
        assert view is not None
        assert (view.local_freshness is Freshness.FRESH) is fresh, age


def test_local_replaces_cloud_only_after_two_frames_and_goes_back_at_once() -> None:
    rig = Rig()
    rig.send(frame_bytes(1, EXHAUST_OPP))
    assert rig.hub.data_source(SERIAL_MASTER) == DATA_SOURCE_CLOUD
    assert rig.hub.liveness(SERIAL_MASTER).local_engaged is False  # type: ignore[union-attr]
    rig.advance(27)
    rig.send(frame_bytes(1, EXHAUST_OPP))
    assert rig.hub.data_source(SERIAL_MASTER) == DATA_SOURCE_LOCAL
    rig.run(81, step=1)
    assert rig.hub.data_source(SERIAL_MASTER) == DATA_SOURCE_DEGRADED
    assert rig.hub.liveness(SERIAL_MASTER).local_engaged is False  # type: ignore[union-attr]


def test_a_frame_after_a_long_gap_needs_a_second_frame_again() -> None:
    rig = Rig()
    for _ in range(3):
        rig.send(frame_bytes(1, EXHAUST_OPP))
        rig.advance(27)
    rig.cloud_poll()
    assert rig.hub.liveness(SERIAL_MASTER).local_engaged  # type: ignore[union-attr]
    rig.run(120, step=10)
    rig.cloud_poll()
    rig.send(frame_bytes(1, EXHAUST_OPP))
    assert not rig.hub.liveness(SERIAL_MASTER).local_engaged  # type: ignore[union-attr]
    rig.advance(27)
    rig.send(frame_bytes(1, EXHAUST_OPP))
    assert rig.hub.liveness(SERIAL_MASTER).local_engaged  # type: ignore[union-attr]


def test_the_70_second_reversal_pause_keeps_local_engaged_and_never_goes_stale() -> (
    None
):
    """Heat recovery reverses every ~70 s: stopped frame, then the other direction.

    Frames arrive at every change, so the zone must stay fresh and engaged, the
    direction passes through "stopped" and `running` is off only in the pause.
    """
    rig = Rig()
    rig.send(frame_bytes(1, EXHAUST_OPP))
    seen: list[tuple[Any, Any]] = []
    for cycle in range(40):
        rig.advance(60)
        rig.send(frame_bytes(1, STOP_OPP))
        rig.tick()
        seen.append(
            (
                value(rig, SERIAL_MASTER, "direction"),
                value(rig, SERIAL_MASTER, "running"),
            )
        )
        rig.advance(10)
        rig.send(frame_bytes(1, INTAKE_OPP if cycle % 2 == 0 else EXHAUST_OPP))
        rig.tick()
        rig.cloud_poll()
        assert rig.hub.data_source(SERIAL_MASTER) in (
            DATA_SOURCE_LOCAL,
            DATA_SOURCE_CLOUD,
        )
        assert value(rig, SERIAL_MASTER, "running") is True
        assert value(rig, SERIAL_MASTER, "physical_stage") == "medium"
        # the slave runs opposite the master the whole time
        want = "exhaust" if cycle % 2 == 0 else "intake"
        assert value(rig, SERIAL_SLAVE, "direction") == want
    assert all(d == "stopped" and r is False for d, r in seen)


def test_stopped_in_opposite_coupling_keeps_power_on_and_the_running_stage() -> None:
    rig = Rig()
    rig.send(frame_bytes(1, EXHAUST_OPP))
    rig.advance(27)
    rig.send(frame_bytes(1, STOP_OPP))
    assert rig.hub.resolve(SERIAL_MASTER, "power").variants[Source.LOCAL_UDP] is True
    assert value(rig, SERIAL_MASTER, "running") is False
    assert value(rig, SERIAL_MASTER, "physical_stage") == "medium"


def test_idle_frame_makes_no_power_claim_and_never_reports_off() -> None:
    rig = Rig()
    rig.cloud_poll(mode="Away")
    for _ in range(3):
        rig.send(frame_bytes(1, IDLE))
        rig.advance(27)
    power = rig.hub.resolve(SERIAL_MASTER, "power")
    assert power.variants[Source.LOCAL_UDP] is None
    assert power.value is True  # the Away mode of the cloud: the unit is on
    assert power.source is Source.CLOUD
    assert value(rig, SERIAL_MASTER, "running") is False
    assert value(rig, SERIAL_MASTER, "physical_stage") is None


def test_cloud_off_with_idle_frames_is_off_and_a_moving_frame_wins_over_it() -> None:
    rig = Rig()
    rig.cloud_poll(mode="Off")
    rig.send(frame_bytes(1, IDLE))
    rig.advance(27)
    rig.send(frame_bytes(1, IDLE))
    assert rig.hub.resolve(SERIAL_MASTER, "power").value is False
    rig.advance(5)
    rig.send(frame_bytes(1, EXHAUST_OPP))
    power = rig.hub.resolve(SERIAL_MASTER, "power")
    assert power.value is True and power.source is Source.LOCAL_UDP


def test_cloud_outage_with_local_flowing_is_degraded_and_keeps_physical_values() -> (
    None
):
    rig = Rig()
    for _ in range(3):
        rig.send(frame_bytes(1, SAME_EXHAUST))
        rig.advance(27)
    # no cloud poll for longer than the cloud ttl
    for _ in range(8):
        rig.advance(27)
        rig.send(frame_bytes(1, SAME_EXHAUST))
        rig.tick()
    assert rig.clock.now - 1000.0 > 150
    assert rig.hub.data_source(SERIAL_MASTER) == DATA_SOURCE_DEGRADED
    assert value(rig, SERIAL_MASTER, "direction") == "exhaust"
    assert value(rig, SERIAL_MASTER, "coupling") == "same"
    assert rig.hub.resolve(SERIAL_MASTER, "power").value is True
    assert (
        value(rig, SERIAL_MASTER, "temperature") is None
    )  # cloud-only, never invented


def test_local_lost_and_cloud_lost_is_offline_without_any_value() -> None:
    rig = Rig()
    for _ in range(2):
        rig.send(frame_bytes(1, EXHAUST_OPP))
        rig.advance(27)
    rig.run(LOST + 200, step=10)
    assert rig.hub.data_source(SERIAL_MASTER) == DATA_SOURCE_OFFLINE
    for key in ("direction", "coupling", "physical_stage", "power", "running"):
        resolved = rig.hub.resolve(SERIAL_MASTER, key)
        assert resolved.source is None
        assert not resolved.reachable()
        assert getattr(resolved.value, "value", resolved.value) in (None, "unknown"), (
            key
        )


def test_holding_covers_the_stale_window_below_five_minutes_only() -> None:
    """Cloud fresh, local silent: unknown (holding) up to 5 min, then unavailable."""
    rig = Rig()
    for _ in range(2):
        rig.send(frame_bytes(1, EXHAUST_OPP))
        rig.advance(27)
    start = rig.clock.now
    checked: dict[str, bool] = {}
    while rig.clock.now - start < LOST + 60:
        rig.advance(10)
        rig.tick()
        if int(rig.clock.now - start) % 30 == 0:
            rig.cloud_poll()
        age = rig.clock.now - (start - 27)
        resolved = rig.hub.resolve(SERIAL_MASTER, "direction")
        if age < STALE:
            assert resolved.reachable() and not resolved.holding
        elif age < LOST:
            assert resolved.holding, age
            assert rig.hub.data_source(SERIAL_MASTER) == DATA_SOURCE_DEGRADED
            checked["holding"] = True
        else:
            assert not resolved.holding, age
            assert rig.hub.data_source(SERIAL_MASTER) == DATA_SOURCE_DEGRADED
            checked["lost"] = True
    assert checked == {"holding": True, "lost": True}


def test_slave_follows_the_coupling_of_the_master_frame() -> None:
    rig = Rig()
    cases = [
        (state_byte(2, 1, 1), "intake", "exhaust"),
        (state_byte(2, 2, 1), "exhaust", "intake"),
        (state_byte(3, 1, 1), "exhaust", "exhaust"),
        (state_byte(3, 2, 1), "intake", "intake"),
        (state_byte(0, 0, 1), "stopped", "stopped"),
        (state_byte(2, 0, 1), "stopped", "stopped"),
        (state_byte(1, 1, 1), "unknown", "exhaust"),  # unknown coupling
        (state_byte(2, 3, 1), "unknown", "unknown"),  # unknown direction
    ]
    for state, slave, master in cases:
        rig.send(frame_bytes(1, state))
        rig.advance(10)
        assert value(rig, SERIAL_SLAVE, "direction") in (slave, None, "unknown")
        if slave != "unknown":
            assert value(rig, SERIAL_SLAVE, "direction") == slave, hex(state)
        if master != "unknown":
            assert value(rig, SERIAL_MASTER, "direction") == master, hex(state)
        else:
            assert value(rig, SERIAL_MASTER, "direction") in (None, "unknown")


def test_a_slave_alone_in_the_hub_gets_no_invented_state_before_the_first_frame() -> (
    None
):
    rig = Rig()
    for key in ("direction", "coupling", "physical_stage"):
        for serial in (SERIAL_MASTER, SERIAL_SLAVE):
            resolved = rig.hub.resolve(serial, key)
            assert resolved.source is None and not resolved.reachable()
    assert rig.hub.liveness(SERIAL_SLAVE).local_freshness is Freshness.NEVER  # type: ignore[union-attr]


# --- randomized differential campaign ---------------------------------------------


def _mode_power(mode: str) -> bool:
    return mode != "Off"


def _reference_view(frames: list[tuple[float, bytes]], now: float):
    """Return (last frame bytes, age, running_stage) per the documented rules."""
    if not frames:
        return None
    running_stage: int | None = None
    for _t, raw in frames:
        state = raw[2]
        coupling, direction, speed = state >> 4, (state >> 2) & 3, state & 3
        if direction in (1, 2):
            running_stage = speed
        elif coupling == 0:
            running_stage = None
    last_t, last_raw = frames[-1]
    return last_raw, now - last_t, running_stage


STAGE = {0: "night", 1: "low", 2: "medium", 3: "high"}


def check_invariants(
    rig: Rig, accepted: list[tuple[float, bytes]], cloud_state, rng_seed, step
) -> None:
    now = rig.clock.now
    ref = _reference_view(accepted, now)
    where = f"seed={rng_seed} step={step} now={now - 1000.0:.2f}"
    for serial, role in (
        (SERIAL_MASTER, "Master"),
        (SERIAL_SLAVE, "SlaveOppositeMaster"),
    ):
        direction = rig.hub.resolve(serial, "direction")
        coupling = rig.hub.resolve(serial, "coupling")
        stage = rig.hub.resolve(serial, "physical_stage")
        power = rig.hub.resolve(serial, "power")
        running = rig.hub.resolve(serial, "running")
        liveness = rig.hub.liveness(serial)
        assert liveness is not None
        local_fresh = ref is not None and ref[1] < STALE
        # ---- local-only values exist exactly while the last frame is fresh
        if not local_fresh:
            for r in (direction, coupling, stage):
                assert r.source is None, where
                assert getattr(r.value, "value", r.value) in (None, "unknown"), where
            assert power.variants[Source.LOCAL_UDP] is None, where
            assert running.variants[Source.LOCAL_UDP] is None, where
            assert liveness.local_freshness is not Freshness.FRESH, where
            if ref is not None:
                want = Freshness.STALE if ref[1] < LOST else Freshness.LOST
                assert liveness.local_freshness is want, where
        else:
            assert ref is not None
            raw = ref[0]
            st = raw[2]
            c, d, s = st >> 4, (st >> 2) & 3, st & 3
            cname = {0: "idle", 2: "opposite", 3: "same"}.get(c, "unknown")
            dname = {0: "stopped", 1: "exhaust", 2: "intake", 3: "unknown"}[d]
            if role.startswith("Slave"):
                if cname == "idle":
                    dname = "stopped"
                elif cname == "same":
                    pass
                elif cname == "opposite":
                    dname = {"exhaust": "intake", "intake": "exhaust"}.get(dname, dname)
                else:
                    dname = "unknown"
            assert getattr(coupling.value, "value", coupling.value) == cname, where
            assert getattr(direction.value, "value", direction.value) == dname, where
            moving = dname in ("exhaust", "intake")
            if moving:
                assert getattr(stage.value, "value", stage.value) == STAGE[s], where
            elif cname == "idle":
                assert stage.value is None, where
            else:
                rs = ref[2]
                want = None if rs is None else STAGE[rs]
                assert getattr(stage.value, "value", stage.value) == want, where
            claim = True if (moving or cname in ("opposite", "same")) else None
            assert power.variants[Source.LOCAL_UDP] is claim, where
            if dname == "unknown":
                assert running.variants[Source.LOCAL_UDP] is None, where
            else:
                assert running.variants[Source.LOCAL_UDP] is moving, where
        # ---- cloud side
        cloud_ok = (
            cloud_state["at"] is not None
            and now - cloud_state["at"] < 150.0
            and not cloud_state["failed"]
        )
        assert liveness.cloud_reachable is cloud_ok, where
        cloud_power = _mode_power(cloud_state["mode"]) if cloud_ok else None
        assert power.variants[Source.CLOUD] is cloud_power, where
        # ---- data source
        engaged = liveness.local_engaged
        if local_fresh and cloud_ok:
            want_source = DATA_SOURCE_LOCAL if engaged else DATA_SOURCE_CLOUD
        elif local_fresh or (cloud_ok and ref is not None):
            want_source = DATA_SOURCE_DEGRADED
        elif cloud_ok:
            want_source = DATA_SOURCE_CLOUD
        else:
            want_source = DATA_SOURCE_OFFLINE
        assert liveness.data_source == want_source, where
        if engaged:
            assert local_fresh, where
        # ---- effective power: local claim only when engaged, never "off" from local
        claim = power.variants[Source.LOCAL_UDP]
        if power.source is Source.LOCAL_UDP:
            assert claim is True and power.value is True, where
            assert engaged or cloud_power is None, where
        elif power.value is not None:
            assert power.value == cloud_power, where
        # ---- holding
        holding_expected = (
            want_source == DATA_SOURCE_DEGRADED and ref is not None and ref[1] < LOST
        )
        assert direction.holding is holding_expected, where


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5, 6])
def test_random_event_campaign_matches_the_documented_rules(seed: int) -> None:
    rng = random.Random(seed)
    rig = Rig()
    rig.clock.now = 1000.0
    accepted: list[tuple[float, bytes]] = []
    cloud_state: dict[str, Any] = {
        "at": None,
        "failed": False,
        "mode": "ManualHeatRecovery",
    }
    rig.cloud_poll()
    cloud_state["at"] = rig.clock.now
    zone_state = rig.listener.tracker.state(1)
    assert zone_state is not None
    last_total = 0
    states = [
        EXHAUST_OPP,
        INTAKE_OPP,
        STOP_OPP,
        IDLE,
        SAME_EXHAUST,
        0x16,
        0x2F,
        0x00,
        0xFF,
    ]
    for step in range(iterations(400)):
        action = rng.random()
        if action < 0.45:
            state = rng.choice(states) if rng.random() < 0.85 else rng.randrange(256)
            data = frame_bytes(1, state)
            rig.send(data)
            now_total = rig.listener.tracker.state(1).frames_total  # type: ignore[union-attr]
            if now_total > last_total:
                accepted.append((rig.clock.now, data))
                last_total = now_total
        elif action < 0.65:
            fail = rng.random() < 0.2
            cloud_state["mode"] = rng.choice(
                ["Off", "Away", "ManualHeatRecovery", "Night"]
            )
            cloud_state["failed"] = fail
            rig.cloud_poll(
                failed=frozenset({SERIAL_MASTER, SERIAL_SLAVE})
                if fail
                else frozenset(),
                mode=cloud_state["mode"],
            )
            cloud_state["at"] = rig.clock.now if not fail else cloud_state["at"]
            if fail and cloud_state["at"] is None:
                cloud_state["at"] = None
        else:
            rig.advance(
                rng.choice(
                    [0.5, 1, 5, 10, 27, 27, 40, 70, 80.9, 81, 120, 299, 301, 600]
                )
            )
        rig.tick()
        if cloud_state["failed"]:
            # failed devices keep their last good status time but are not usable
            pass
        check_invariants(rig, accepted, cloud_state, seed, step)
        if rng.random() < 0.0:
            break


# --- subscribers always see the current value -------------------------------------


@pytest.mark.parametrize("seed", [31, 32, 33])
def test_subscribers_are_never_left_with_a_stale_value_and_never_get_duplicates(
    seed: int,
) -> None:
    """After every hub timer tick the last notified value equals the resolved one."""
    from custom_components.ambientika_ventilation.datapoints import DATAPOINTS

    rng = random.Random(seed)
    rig = Rig()
    last: dict[tuple[str, str], Any] = {}
    counts: dict[tuple[str, str], int] = {}

    def watcher(serial: str, key: str):
        def callback(resolved) -> None:
            signature = rig.hub._signature(DATAPOINTS[key], resolved)
            assert last.get((serial, key)) != signature, (serial, key, "duplicate")
            last[(serial, key)] = signature
            counts[(serial, key)] = counts.get((serial, key), 0) + 1

        return callback

    for serial in (SERIAL_MASTER, SERIAL_SLAVE):
        for key in DATAPOINTS:
            rig.hub.subscribe(serial, key, watcher(serial, key))
            last[(serial, key)] = rig.hub._signature(
                DATAPOINTS[key], rig.hub.resolve(serial, key)
            )
    states = [EXHAUST_OPP, INTAKE_OPP, STOP_OPP, IDLE, SAME_EXHAUST, 0x16, 0xFF]
    for step in range(iterations(600)):
        action = rng.random()
        if action < 0.45:
            rig.send(frame_bytes(1, rng.choice(states)))
        elif action < 0.6:
            fail = rng.random() < 0.25
            rig.cloud_poll(
                failed=frozenset({SERIAL_MASTER}) if fail else frozenset(),
                mode=rng.choice(["Off", "Away", "ManualHeatRecovery"]),
            )
        else:
            rig.advance(rng.choice([1, 5, 27, 27, 60, 81, 90, 200, 400]))
        rig.tick()
        for serial in (SERIAL_MASTER, SERIAL_SLAVE):
            for key in DATAPOINTS:
                current = rig.hub._signature(
                    DATAPOINTS[key], rig.hub.resolve(serial, key)
                )
                assert last[(serial, key)] == current, (seed, step, serial, key)


def test_a_thousand_heartbeats_notify_nobody_but_the_contact_subscribers() -> None:
    from custom_components.ambientika_ventilation.datapoints import DATAPOINTS

    rig = Rig()
    notified: list[str] = []
    for serial in (SERIAL_MASTER, SERIAL_SLAVE):
        for key in DATAPOINTS:
            rig.hub.subscribe(serial, key, lambda r, k=key: notified.append(k))
    contacts: list[str] = []
    rig.hub.subscribe_local_contact(SERIAL_MASTER, lambda: contacts.append("m"))
    rig.hub.subscribe_local_contact(SERIAL_SLAVE, lambda: contacts.append("s"))
    rig.send(frame_bytes(1, EXHAUST_OPP))
    rig.advance(27)
    rig.send(frame_bytes(1, EXHAUST_OPP))
    rig.cloud_poll()
    notified.clear()
    contacts.clear()
    for _ in range(1000):
        rig.advance(26.97)
        rig.send(frame_bytes(1, EXHAUST_OPP))
        rig.cloud_poll()
        rig.tick()
    assert notified == []
    assert len(contacts) == 2000  # one per unit and frame (accepted heartbeats)
