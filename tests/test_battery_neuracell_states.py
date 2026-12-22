"""NeuraCell-X state machine: every event sequence up to a depth, against a model.

The reference model below is written from docs/NEURACELL_X.md and the option
texts, not from the code: radon starts at the threshold and ends at threshold
minus hysteresis, either radon source keeps it on, a block source decides the
dew-point block, a lost source follows the chosen action, the fallback needs a
block that is held while every source stays lost for the fallback timeout, and
radon has priority over the block.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass
from typing import Any

import pytest
from custom_components.ambientika_ventilation.neuracell import (
    LOST_BLOCK,
    LOST_KEEP,
    LOST_RELEASE,
    SOURCE_BLOCK,
    NeuraCellConfig,
    NeuraCellController,
    UnitState,
)

from .battery_neuracell_helpers import fuzz_iterations

U = "AA0000000001"
T0 = 10_000.0
MIN31 = 31 * 60.0


def depth() -> int:
    iterations = fuzz_iterations(0)
    return 4 + (iterations >= 1000) + (iterations >= 20000)


@dataclass
class Sim:
    controller: NeuraCellController
    unit: UnitState
    now: float = T0

    def step(self) -> None:
        commands = self.controller.plan(self.now, {U: self.unit}, fresh=True)
        for command in commands:
            self.controller.command_done(command, self.now, ok=True)
            self.unit = UnitState(
                U,
                command.mode,
                command.fan_speed or self.unit.fan_speed,
                command.humidity_level or self.unit.humidity_level,
            )
        # a second pass confirms the commands and ends the restore
        self.controller.plan(self.now, {U: self.unit}, fresh=True)


def make_sim(**config: Any) -> Sim:
    controller = NeuraCellController(NeuraCellConfig(**config), T0 - 5000)
    return Sim(controller, UnitState(U, "Auto", "Medium", "Normal"))


# --- radon: sensor and alarm entity -------------------------------------------

RADON_EVENTS = (
    ("R", 400.0),
    ("R", 280.0),
    ("R", 100.0),
    ("R", None),
    ("A", True),
    ("A", False),
    ("A", None),
    ("T", 10.0),
    ("T", MIN31),
)


def run_radon(sequence: tuple[tuple[str, Any], ...]) -> None:
    sim = make_sim(radon_sources=("R",), radon_alarm_source="A")
    c = sim.controller
    c.update_radon_value("R", 100.0, sim.now)
    c.update_radon_alarm(False, sim.now)
    value_alarm, signal = False, False
    for index, (kind, arg) in enumerate(sequence):
        if kind == "R":
            c.update_radon_value("R", arg, sim.now)
            if arg is not None:
                if not value_alarm and arg >= 300.0:
                    value_alarm = True
                elif value_alarm and arg <= 250.0:
                    value_alarm = False
        elif kind == "A":
            c.update_radon_alarm(arg, sim.now)
            if arg is not None:
                signal = arg
        else:
            sim.now += arg
        sim.step()
        active = value_alarm or signal
        where = f"{sequence[: index + 1]}"
        assert c.radon_active == active, where
        assert sim.unit.mode == ("Intake" if active else "Auto"), where
        assert (
            (sim.unit.fan_speed == "Low")
            if active
            else (sim.unit.fan_speed == "Medium")
        ), where
        assert (not active) == (not c.held(U)), where


def test_radon_every_event_sequence() -> None:
    for sequence in itertools.product(RADON_EVENTS, repeat=depth()):
        run_radon(sequence)


# --- dew-point block entity: lost action and fallback -----------------------------

DEW_EVENTS = (("B", True), ("B", False), ("B", None), ("T", 10.0), ("T", MIN31))


def run_dew(lost: str, sequence: tuple[tuple[str, Any], ...]) -> None:
    sim = make_sim(
        dew_source=SOURCE_BLOCK,
        dew_lost_action=lost,
        dew_timeout_min=30.0,
        dew_fallback_timeout_min=30.0,
    )
    c = sim.controller
    c.update_dew_input(SOURCE_BLOCK, False, sim.now)
    block, fallback = False, False
    known = True
    bad_since = 0.0
    blind_since: float | None = None
    for index, (kind, arg) in enumerate(sequence):
        if kind == "B":
            c.update_dew_input(SOURCE_BLOCK, arg, sim.now)
            if arg is None and known:
                bad_since = sim.now
            known = arg is not None
            if arg is not None:
                block = bool(arg)
        else:
            sim.now += arg
        lost_now = (not known) and sim.now - bad_since > 30 * 60
        if not known and lost_now:
            if lost == LOST_RELEASE:
                block = False
            elif lost == LOST_BLOCK:
                block = True
        # fallback: documented as running heat recovery once everything stayed lost
        if fallback:
            if not block or known:
                fallback, blind_since = False, None
        else:
            if not (block and lost_now):
                blind_since = None
            elif blind_since is None:
                blind_since = sim.now
            elif sim.now - blind_since >= 30 * 60:
                fallback = True
        sim.step()
        where = f"{lost} {sequence[: index + 1]}"
        assert c.dew_block == block, where
        assert c.fallback == fallback, where
        want = "Auto" if not block else ("ManualHeatRecovery" if fallback else "Off")
        assert sim.unit.mode == want, where
        if want == "Off":
            assert sim.unit.fan_speed == "Medium", where  # kept
        if want == "ManualHeatRecovery":
            assert sim.unit.fan_speed == "Low", where
        if want == "Auto":
            assert (sim.unit.fan_speed, sim.unit.humidity_level) == (
                "Medium",
                "Normal",
            ), where
            assert not c.held(U), where


@pytest.mark.parametrize("lost", [LOST_KEEP, LOST_RELEASE, LOST_BLOCK])
def test_dew_block_every_event_sequence(lost: str) -> None:
    for sequence in itertools.product(DEW_EVENTS, repeat=depth()):
        run_dew(lost, sequence)


# --- radon priority over the block ----------------------------------------------

BOTH_EVENTS = (
    ("R", 400.0),
    ("R", 100.0),
    ("B", True),
    ("B", False),
    ("B", None),
    ("T", MIN31),
)


def run_both(lost: str, sequence: tuple[tuple[str, Any], ...]) -> None:
    sim = make_sim(
        radon_sources=("R",),
        dew_source=SOURCE_BLOCK,
        dew_lost_action=lost,
        dew_fallback_timeout_min=0.0,
    )
    c = sim.controller
    c.update_radon_value("R", 100.0, sim.now)
    c.update_dew_input(SOURCE_BLOCK, False, sim.now)
    radon, block, known, bad_since = False, False, True, 0.0
    for index, (kind, arg) in enumerate(sequence):
        if kind == "R":
            c.update_radon_value("R", arg, sim.now)
            radon = arg >= 300.0 if not radon else arg > 250.0
        elif kind == "B":
            c.update_dew_input(SOURCE_BLOCK, arg, sim.now)
            if arg is None and known:
                bad_since = sim.now
            known = arg is not None
            if arg is not None:
                block = bool(arg)
        else:
            sim.now += arg
        if not known and sim.now - bad_since > 30 * 60:
            if lost == LOST_RELEASE:
                block = False
            elif lost == LOST_BLOCK:
                block = True
        sim.step()
        where = f"{lost} {sequence[: index + 1]}"
        want = "Intake" if radon else ("Off" if block else "Auto")
        assert sim.unit.mode == want, where
        assert c.held(U) == (want != "Auto"), where


@pytest.mark.parametrize("lost", [LOST_KEEP, LOST_RELEASE, LOST_BLOCK])
def test_radon_priority_every_event_sequence(lost: str) -> None:
    for sequence in itertools.product(BOTH_EVENTS, repeat=max(depth() - 1, 3)):
        run_both(lost, sequence)


# --- edges of threshold and hysteresis -----------------------------------------


def test_radon_starts_at_the_threshold_and_ends_at_threshold_minus_hysteresis() -> None:
    c = NeuraCellController(
        NeuraCellConfig(radon_sources=("R",), radon_threshold=300, radon_hysteresis=50),
        0.0,
    )
    for value, alarm in (
        (299.9, False),
        (300.0, True),
        (299.0, True),
        (251.0, True),
        (250.0, False),
        (299.0, False),
        (300.0, True),
        (1000.0, True),
        (0.5, False),
    ):
        c.update_radon_value("R", value, 1.0)
        assert c.radon_active is alarm, value


@pytest.mark.xfail(
    strict=True,
    reason="BUG-NEURACELL-02: with hysteresis 0 a reading exactly at the threshold "
    "starts and ends the protection on every evaluation (neuracell.py:411/417)",
)
def test_no_flapping_at_exactly_the_threshold_with_zero_hysteresis() -> None:
    c = NeuraCellController(
        NeuraCellConfig(radon_sources=("R",), radon_threshold=300, radon_hysteresis=0),
        0.0,
    )
    c.update_radon_value("R", 300.0, 1.0)
    states = []
    for tick in range(6):
        c.evaluate(2.0 + tick)
        states.append(c.radon_active)
    assert len(set(states)) == 1, states


def test_a_hysteresis_of_one_does_not_flap_at_the_edges() -> None:
    c = NeuraCellController(
        NeuraCellConfig(radon_sources=("R",), radon_threshold=300, radon_hysteresis=1),
        0.0,
    )
    for value in (300.0, 299.0, 300.0, 299.0):
        c.update_radon_value("R", value, 1.0)
        before = c.radon_active
        for tick in range(4):
            c.evaluate(2.0 + tick)
        assert c.radon_active == before


# --- a lost source never keeps units off for ever --------------------------------


@pytest.mark.parametrize("lost", [LOST_KEEP, LOST_BLOCK])
@pytest.mark.parametrize("source", ["block", "controller", "computed"])
def test_units_do_not_stay_off_for_ever_without_any_source(
    lost: str, source: str
) -> None:
    sim = make_sim(
        dew_source=source,
        dew_lost_action=lost,
        dew_timeout_min=30,
        dew_fallback_timeout_min=30,
    )
    feeds = {
        "block": {"block": True},
        "controller": {"controller": False},
        "computed": {
            "indoor_t": 21.0,
            "indoor_h": 50.0,
            "outdoor_t": 15.0,
            "outdoor_h": 95.0,
        },
    }[source]
    for key, value in feeds.items():
        sim.controller.update_dew_input(key, value, sim.now)
    sim.step()
    assert sim.unit.mode == "Off"
    for key in feeds:
        sim.controller.update_dew_input(key, None, sim.now)
    seen = set()
    for _ in range(240):  # four hours in 60 s steps
        sim.now += 60.0
        sim.step()
        seen.add(sim.unit.mode)
    assert sim.unit.mode == "ManualHeatRecovery", seen
    assert sim.unit.fan_speed == "Low"


def test_a_released_lost_source_hands_the_units_back() -> None:
    sim = make_sim(dew_source="block", dew_lost_action=LOST_RELEASE, dew_timeout_min=30)
    sim.controller.update_dew_input("block", True, sim.now)
    sim.step()
    assert sim.unit.mode == "Off"
    sim.controller.update_dew_input("block", None, sim.now)
    sim.now += 29 * 60
    sim.step()
    assert sim.unit.mode == "Off"
    sim.now += 2 * 60
    sim.step()
    assert sim.unit.mode == "Auto"


def test_fallback_timeout_zero_keeps_the_block_as_documented() -> None:
    sim = make_sim(
        dew_source="block",
        dew_lost_action=LOST_KEEP,
        dew_timeout_min=30,
        dew_fallback_timeout_min=0,
    )
    sim.controller.update_dew_input("block", True, sim.now)
    sim.step()
    sim.controller.update_dew_input("block", None, sim.now)
    sim.now += 10 * 3600
    sim.step()
    assert sim.unit.mode == "Off"
    assert not sim.controller.fallback


def test_a_reporting_radon_meter_prevents_the_fallback() -> None:
    sim = make_sim(
        radon_sources=("R",),
        dew_source="block",
        dew_lost_action=LOST_KEEP,
        dew_timeout_min=30,
        dew_fallback_timeout_min=30,
        radon_timeout_min=30,
    )
    c = sim.controller
    c.update_dew_input("block", True, sim.now)
    c.update_radon_value("R", 20.0, sim.now)
    sim.step()
    c.update_dew_input("block", None, sim.now)
    for _ in range(300):  # meter keeps reporting every minute
        sim.now += 60.0
        c.update_radon_value("R", 20.0, sim.now)
        sim.step()
    assert sim.unit.mode == "Off"
    assert not c.fallback
    # the meter goes silent: the fallback starts after the meter timeout and the delay
    for _ in range(150):
        sim.now += 60.0
        sim.step()
    assert c.fallback
    assert sim.unit.mode == "ManualHeatRecovery"


# --- a lost radon meter ---------------------------------------------------------


def test_a_lost_meter_never_ends_an_alarm_by_itself() -> None:
    sim = make_sim(radon_sources=("R",), radon_timeout_min=30)
    c = sim.controller
    c.update_radon_value("R", 500.0, sim.now)
    sim.step()
    assert sim.unit.mode == "Intake"
    c.update_radon_value("R", None, sim.now)
    for _ in range(48):
        sim.now += 1800.0
        sim.step()
    assert c.radon_active
    assert sim.unit.mode == "Intake"
    assert not c.radon_connected(sim.now)


def test_the_alarm_waits_for_the_missing_meter_then_follows_the_other() -> None:
    sim = make_sim(radon_sources=("A", "B"), radon_timeout_min=30)
    c = sim.controller
    c.update_radon_value("A", 20.0, sim.now)
    c.update_radon_value("B", 500.0, sim.now)
    sim.step()
    assert c.radon_active
    c.update_radon_value("B", None, sim.now)  # the high one is out
    c.update_radon_value("A", 20.0, sim.now)
    sim.now += 10 * 60
    c.update_radon_value("A", 20.0, sim.now)
    sim.step()
    assert c.radon_active, "must not end on the low reading of the other meter"
    sim.now += 25 * 60
    c.update_radon_value("A", 20.0, sim.now)
    sim.step()
    assert not c.radon_active
    assert sim.unit.mode == "Auto"


def test_a_returning_meter_with_zero_is_ignored_for_three_minutes() -> None:
    sim = make_sim(radon_sources=("R",))
    c = sim.controller
    c.update_radon_value("R", 500.0, sim.now)
    sim.step()
    c.update_radon_value("R", None, sim.now)
    sim.now += 600
    c.update_radon_value("R", 0.0, sim.now)  # boot value
    sim.step()
    assert c.radon_active
    sim.now += 120
    c.update_radon_value("R", 0.0, sim.now)
    sim.step()
    assert c.radon_active
    sim.now += 120  # 4 minutes after the return
    c.update_radon_value("R", 0.0, sim.now)
    sim.step()
    assert not c.radon_active


# --- restore after a restart (docs: "Restore is confirmed by the next real status") ---


def _loaded_hold_after_restart() -> tuple[NeuraCellController, UnitState]:
    config = NeuraCellConfig(radon_sources=("R",))
    first = NeuraCellController(config, 0.0)
    first.update_radon_value("R", 500.0, 1.0)
    unit = UnitState(U, "Auto", "Medium", "Normal")
    for command in first.plan(1.0, {U: unit}):
        first.command_done(command, 1.0, ok=True)
    snapshot = first.snapshot(1_800_000_000.0)
    second = NeuraCellController(config, 10_000.0)
    assert second.load(snapshot, 1_800_000_000.0 + 10) == 1
    second.update_radon_value("R", 20.0, 10_000.0)
    return second, UnitState(U, "Intake", "Low", "Normal")


@pytest.mark.xfail(
    strict=True,
    reason="BUG-NEURACELL-01: a hold loaded from the store keeps from_disk after its "
    "own restore command, so the next pass drops it as 'changed while Home "
    "Assistant was down' (neuracell.py:631-639)",
)
def test_restore_after_a_restart_is_verified_and_repeated_like_any_other() -> None:
    controller, intake = _loaded_hold_after_restart()
    now = 10_200.0  # past the startup grace period
    [command] = controller.plan(now, {U: intake})
    assert command.kind == "restore"
    # The write was accepted but the read-back did not confirm it; the unit
    # status only shows what the command wrote.
    controller.command_done(command, now, ok=True, confirmed=False)
    optimistic = UnitState(U, command.mode, command.fan_speed, command.humidity_level)
    assert controller.plan(now + 30, {U: optimistic}, fresh=False) == []
    assert controller.held(U), "dropped before a real status confirmed the restore"
    # The real status shows that the unit never changed: the restore is repeated.
    [again] = controller.plan(now + 60, {U: intake}, fresh=True)
    assert again.kind == "restore"


@pytest.mark.xfail(
    strict=True,
    reason="BUG-NEURACELL-01: a change made while a restore after a restart is "
    "pending is reported as held but then dropped (neuracell.py:631-639)",
)
def test_a_change_during_a_pending_restore_after_a_restart_is_applied() -> None:
    controller, intake = _loaded_hold_after_restart()
    now = 10_200.0
    [command] = controller.plan(now, {U: intake})
    controller.command_done(command, now, ok=True, confirmed=True)
    restored = UnitState(U, command.mode, command.fan_speed, command.humidity_level)
    # The user changes the fan speed before the next pass.
    assert controller.defer_write(U, {"fan_speed": "High"})
    sent = controller.plan(now + 30, {U: restored}, fresh=True)
    assert [(c.kind, c.fan_speed) for c in sent] == [("restore", "High")], (
        "a change that was accepted and reported as held is lost"
    )


def test_restore_after_a_restart_waits_for_the_startup_grace_period() -> None:
    controller, intake = _loaded_hold_after_restart()
    assert controller.plan(10_000.0 + 89.0, {U: intake}) == []
    [command] = controller.plan(10_000.0 + 91.0, {U: intake})
    assert command.kind == "restore"
    assert (command.mode, command.fan_speed) == ("Auto", "Medium")


def test_nothing_is_ever_planned_for_a_unit_that_is_not_offered() -> None:
    sim = make_sim(radon_sources=("R",))
    sim.controller.update_radon_value("R", 900.0, sim.now)
    assert sim.controller.plan(sim.now, {}) == []
    assert not sim.controller.holds


def test_values_are_never_nan_or_infinite_for_the_levels() -> None:
    c = NeuraCellController(NeuraCellConfig(radon_sources=("R",)), 0.0)
    for value in (None, 0.0, 12.5, 999999.0):
        c.update_radon_value("R", value, 1.0)
        level = c.radon_level
        assert level is None or math.isfinite(level)
