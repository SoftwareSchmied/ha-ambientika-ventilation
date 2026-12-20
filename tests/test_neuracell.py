"""NeuraCell-X controller: transitions, priority, fallback, restore, storage."""

from __future__ import annotations

from typing import Any

import pytest
from custom_components.ambientika_ventilation.neuracell import (
    BASELINE_MAX_AGE_S,
    BOOT_ZERO_IGNORE_S,
    MAX_RETRIES,
    RETRY_INTERVAL_S,
    SLOW_RETRY_INTERVAL_S,
    STARTUP_GRACE_S,
    Command,
    NeuraCellConfig,
    NeuraCellController,
    SourceWatch,
    UnitState,
)

A = "AAAAAAAAAAAA"
B = "BBBBBBBBBBBB"
T0 = 1000.0
"""Well after the startup grace period."""


def unit(serial: str = A, mode: str = "Auto", fan: str = "Medium", hum: str = "Normal"):
    return UnitState(serial, mode, fan, hum)


def units(**states: UnitState) -> dict[str, UnitState]:
    return {state.serial: state for state in states.values()}


def make(now: float = 0.0, **config: Any) -> NeuraCellController:
    return NeuraCellController(NeuraCellConfig(**config), now)


def radon_controller(**config: Any) -> NeuraCellController:
    config.setdefault("radon_sources", ("sensor.radon",))
    return make(**config)


def settle(
    controller: NeuraCellController, now: float, fleet: dict[str, UnitState]
) -> list[Command]:
    """Plan, report every command as sent and return them."""
    commands = controller.plan(now, fleet)
    for command in commands:
        controller.command_done(command, now, ok=True)
    return commands


def applied(state: UnitState, command: Command) -> UnitState:
    """Return the status a unit shows after the command took effect."""
    return UnitState(
        state.serial,
        command.mode,
        command.fan_speed or state.fan_speed,
        command.humidity_level or state.humidity_level,
    )


# --- radon value, threshold, hysteresis ------------------------------------


def test_radon_threshold_and_hysteresis() -> None:
    controller = radon_controller()
    for value, expected in (
        (299, False),
        (300, True),
        (260, True),
        (251, True),
        (250, False),
        (299, False),
    ):
        controller.update_radon_value("sensor.radon", value, T0)
        controller.evaluate(T0)
        assert controller.radon_active is expected, value


def test_radon_hysteresis_larger_than_threshold_still_clears_at_zero() -> None:
    controller = radon_controller(radon_threshold=100, radon_hysteresis=500)
    controller.update_radon_value("sensor.radon", 120, T0)
    assert controller.radon_active
    controller.update_radon_value("sensor.radon", 1, T0)
    assert controller.radon_active
    controller.update_radon_value("sensor.radon", 0, T0)
    assert not controller.radon_active


def test_highest_of_several_sources_counts() -> None:
    controller = make(radon_sources=("a", "b"))
    controller.update_radon_value("a", 100, T0)
    controller.update_radon_value("b", 350, T0)
    assert controller.radon_level == 350
    assert controller.radon_active
    controller.update_radon_value("b", None, T0)
    assert controller.radon_level == 100
    # A lost source never clears the alarm, a low reading of the others neither.
    assert controller.radon_active
    controller.update_radon_value("a", 10, T0)
    assert controller.radon_active
    controller.update_radon_value("b", 20, T0 + 1)
    assert not controller.radon_active


def test_a_meter_that_stays_lost_does_not_hold_the_alarm_forever() -> None:
    controller = make(radon_sources=("a", "b"), radon_timeout_min=10)
    controller.update_radon_value("a", 100, T0)
    controller.update_radon_value("b", 350, T0)
    controller.update_radon_value("b", None, T0 + 1)
    controller.update_radon_value("a", 50, T0 + 2)
    assert controller.radon_active  # b is only briefly out
    controller.update_radon_value("a", 50, T0 + 2 + 700)
    assert not controller.radon_active  # b counts as disconnected now


def test_unknown_source_is_ignored() -> None:
    controller = radon_controller()
    controller.update_radon_value("sensor.other", 900, T0)
    controller.update_dew_input("block", True, T0)
    controller.update_radon_alarm(True, T0)
    assert not controller.radon_active
    assert controller.radon_level is None


def test_alarm_entity_and_value_are_or_combined() -> None:
    controller = make(radon_sources=("sensor.radon",), radon_alarm_source="alarm")
    controller.update_radon_alarm(True, T0)
    assert controller.radon_active and controller.radon_signal_alarm
    controller.update_radon_value("sensor.radon", 400, T0)
    controller.update_radon_alarm(False, T0)
    assert controller.radon_active and controller.radon_value_alarm
    controller.update_radon_value("sensor.radon", 100, T0)
    assert not controller.radon_active
    controller.update_radon_alarm(True, T0)
    controller.update_radon_alarm(None, T0)  # unavailable keeps the last state
    assert controller.radon_active


def test_boot_zero_of_a_returning_meter_is_ignored() -> None:
    controller = radon_controller()
    controller.update_radon_value("sensor.radon", 120, T0)
    controller.update_radon_value("sensor.radon", None, T0 + 10)
    controller.update_radon_value("sensor.radon", 0, T0 + 20)
    assert controller.radon_level is None
    assert controller.radon_connected(T0 + 20) is True
    later = T0 + 20 + BOOT_ZERO_IGNORE_S + 1
    controller.update_radon_value("sensor.radon", 0, later)
    assert controller.radon_level == 0


def test_a_zero_at_the_first_reading_counts() -> None:
    controller = radon_controller()
    controller.update_radon_value("sensor.radon", 0, T0)
    assert controller.radon_level == 0


# --- connection judgement --------------------------------------------------


def test_source_watch_states() -> None:
    watch = SourceWatch(0.0)
    assert watch.connected(10.0, 0.0) is None  # grace, never seen
    assert watch.connected(STARTUP_GRACE_S + 1, 0.0) is False
    assert watch.connected(100.0, 600.0) is None  # never seen, within timeout
    assert watch.connected(700.0, 600.0) is False
    watch.update(True, 800.0)
    assert watch.connected(801.0, 600.0) is True
    assert watch.connected(801.0, 600.0, 60.0) is True
    assert watch.connected(900.0, 600.0, 60.0) is False  # silent too long
    watch.update(False, 1000.0)
    assert watch.connected(1100.0, 600.0) is True  # still within the timeout
    assert watch.connected(1700.0, 600.0) is False
    assert watch.connected(1001.0, 0.0) is False
    watch.update(False, 1200.0)  # stays bad: the start is not moved
    assert watch.connected(1700.0, 600.0) is False


def test_radon_meter_connection_follows_the_sources() -> None:
    controller = make(radon_sources=("a", "b"), radon_timeout_min=10)
    assert controller.radon_connected(5.0) is None
    controller.update_radon_value("a", 10, T0)
    assert controller.radon_connected(T0) is True
    controller.update_radon_value("a", None, T0 + 1)
    assert controller.radon_connected(T0 + 2) is True  # within the timeout
    assert controller.radon_connected(T0 + 700) is False
    # a silent but available sensor is disconnected after the timeout
    controller.update_radon_value("a", 10, T0 + 5)
    assert controller.radon_connected(T0 + 5 + 601) is False


def test_radon_meter_connection_without_sources_is_unknown() -> None:
    assert make().radon_connected(T0) is None
    assert make().dew_connected(T0) is None


def test_radon_connection_combines_values_and_alarm() -> None:
    controller = make(radon_sources=("a",), radon_alarm_source="x", radon_timeout_min=0)
    controller.update_radon_alarm(False, T0)
    controller.update_radon_value("a", None, T0)
    assert controller.radon_connected(T0) is True  # the alarm entity is there
    controller.update_radon_alarm(None, T0 + 1)
    assert controller.radon_connected(T0 + 1) is False


# --- protection and baselines ----------------------------------------------


def test_radon_protection_intake_at_the_chosen_fan_then_restore() -> None:
    controller = radon_controller(radon_fan="High")
    fleet = units(
        a=unit(A, "Auto", "Low", "Dry"), b=unit(B, "Surveillance", "High", "Moist")
    )
    assert controller.plan(T0, fleet) == []
    controller.update_radon_value("sensor.radon", 400, T0)
    commands = settle(controller, T0 + 1, fleet)
    assert {
        (c.serial, c.kind, c.mode, c.fan_speed, c.humidity_level) for c in commands
    } == {
        (A, "protect", "Intake", "High", "Dry"),
        (B, "protect", "Intake", "High", "Moist"),
    }
    assert controller.dirty
    protected = {s: applied(fleet[s], c) for c in commands for s in (c.serial,)}
    assert settle(controller, T0 + 100, protected) == []  # confirmed, nothing to do

    controller.update_radon_value("sensor.radon", 100, T0 + 200)
    commands = settle(controller, T0 + 201, protected)
    assert {
        (c.serial, c.kind, c.mode, c.fan_speed, c.humidity_level) for c in commands
    } == {
        (A, "restore", "Auto", "Low", "Dry"),
        (B, "restore", "Surveillance", "High", "Moist"),
    }
    restored = {s: applied(protected[s], c) for c in commands for s in (c.serial,)}
    assert settle(controller, T0 + 230, restored) == []
    assert controller.holds == {}


def test_protection_is_reasserted_but_not_faster_than_every_20_seconds() -> None:
    controller = radon_controller()
    fleet = units(a=unit())
    controller.update_radon_value("sensor.radon", 400, T0)
    assert len(settle(controller, T0, fleet)) == 1
    assert controller.plan(T0 + RETRY_INTERVAL_S - 1, fleet) == []
    assert len(settle(controller, T0 + RETRY_INTERVAL_S, fleet)) == 1


def test_protection_retries_slow_down_after_repeated_failures() -> None:
    controller = radon_controller()
    fleet = units(a=unit())
    controller.update_radon_value("sensor.radon", 400, T0)
    now = T0
    for _ in range(MAX_RETRIES + 1):
        assert settle(controller, now, fleet)
        now += RETRY_INTERVAL_S
    assert controller.plan(now, fleet) == []
    assert controller.plan(now - RETRY_INTERVAL_S + SLOW_RETRY_INTERVAL_S, fleet)


def test_failed_command_still_counts_as_an_attempt() -> None:
    controller = radon_controller()
    fleet = units(a=unit())
    controller.update_radon_value("sensor.radon", 400, T0)
    command = controller.plan(T0, fleet)[0]
    controller.command_done(command, T0, ok=False)
    assert controller.holds[A].applied is None
    assert controller.plan(T0 + 1, fleet) == []
    controller.command_done(
        Command("nobody", "protect", "Off", None, None), T0, ok=True
    )


def test_fan_stays_unset_when_the_unit_reports_none() -> None:
    controller = radon_controller()
    fleet = units(a=UnitState(A, "Auto", None, None))
    controller.update_radon_value("sensor.radon", 400, T0)
    command = controller.plan(T0, fleet)[0]
    assert command.humidity_level is None


def test_timed_extraction_baseline_is_the_mode_it_returns_to() -> None:
    controller = radon_controller()
    controller.update_radon_value("sensor.radon", 400, T0)
    controller.plan(T0, {A: UnitState(A, "TimedExpulsion", "High", "Normal", "Auto")})
    assert controller.holds[A].mode == "Auto"
    controller.plan(T0, {B: UnitState(B, "TimedExpulsion", "High", "Normal", None)})
    assert controller.holds[B].mode == "TimedExpulsion"


def test_restore_gives_up_after_three_retries() -> None:
    controller = radon_controller()
    fleet = units(a=unit())
    controller.update_radon_value("sensor.radon", 400, T0)
    settle(controller, T0, fleet)
    controller.update_radon_value("sensor.radon", 0, T0 + 50)
    stuck = units(a=unit(A, "Intake", "Low"))
    now = T0 + 100
    sent = 0
    while commands := settle(controller, now, stuck):
        assert commands[0].kind == "restore"
        sent += 1
        assert controller.plan(now + RETRY_INTERVAL_S - 1, stuck) == []
        now += RETRY_INTERVAL_S
    assert sent == 1 + MAX_RETRIES
    assert controller.gave_up == {A}
    assert A not in controller.holds


def test_restore_confirmation_checks_only_settings_the_mode_has() -> None:
    controller = radon_controller()
    fleet = units(a=unit(A, "Night", "Medium", "Normal"))
    controller.update_radon_value("sensor.radon", 400, T0)
    settle(controller, T0, fleet)
    controller.update_radon_value("sensor.radon", 0, T0 + 50)
    # Night has no fan speed or humidity level: the mode alone confirms.
    back = units(a=unit(A, "Night", "Low", "Dry"))
    assert settle(controller, T0 + 60, back) == []
    assert controller.holds == {}


def test_restore_checks_fan_and_humidity_where_the_mode_has_them() -> None:
    controller = radon_controller()
    controller.update_radon_value("sensor.radon", 400, T0)
    settle(controller, T0, units(a=unit(A, "Auto", "Medium", "Dry")))
    controller.update_radon_value("sensor.radon", 0, T0 + 50)
    # Auto has a humidity level but no fan speed.
    wrong = units(a=unit(A, "Auto", "High", "Moist"))
    assert settle(controller, T0 + 60, wrong)[0].kind == "restore"
    right = units(a=unit(A, "Auto", "High", "Dry"))
    assert settle(controller, T0 + 100, right) == []
    controller.update_radon_value("sensor.radon", 400, T0 + 200)
    settle(controller, T0 + 200, units(a=unit(A, "ManualHeatRecovery", "Low", "Dry")))
    controller.update_radon_value("sensor.radon", 0, T0 + 300)
    fan_wrong = units(a=unit(A, "ManualHeatRecovery", "High", "Dry"))
    assert settle(controller, T0 + 310, fan_wrong)[0].fan_speed == "Low"


def test_an_unconfirmed_command_is_only_believed_after_a_real_status() -> None:
    controller = radon_controller()
    fleet = units(a=unit(A, "Auto", "Low", "Normal"))
    controller.update_radon_value("sensor.radon", 400, T0)
    command = controller.plan(T0, fleet)[0]
    controller.command_done(command, T0, ok=True, confirmed=False)
    optimistic = units(a=applied(fleet[A], command))
    # The optimistic status matches but proves nothing: still waiting, no resend.
    assert controller.plan(T0 + 1, optimistic, fresh=False) == []
    assert controller.holds[A].unverified
    # A real status that still differs: the protection is sent again when due.
    assert controller.plan(T0 + 5, fleet, fresh=True) == []
    again = controller.plan(T0 + RETRY_INTERVAL_S, fleet, fresh=True)
    assert again and again[0].kind == "protect"
    controller.command_done(again[0], T0 + RETRY_INTERVAL_S, ok=True, confirmed=False)
    # A real status that matches settles it.
    assert controller.plan(T0 + 30, optimistic, fresh=True) == []
    assert not controller.holds[A].unverified

    controller.update_radon_value("sensor.radon", 0, T0 + 100)
    restore = controller.plan(T0 + 100, optimistic)[0]
    controller.command_done(restore, T0 + 100, ok=True, confirmed=False)
    back = units(a=applied(optimistic[A], restore))
    assert controller.plan(T0 + 101, back, fresh=False) == []
    assert A in controller.holds
    assert controller.plan(T0 + 130, back, fresh=True) == []
    assert controller.holds == {}


def test_protection_resumes_while_a_restore_is_still_pending() -> None:
    controller = radon_controller()
    fleet = units(a=unit(A, "Auto", "Low", "Normal"))
    controller.update_radon_value("sensor.radon", 400, T0)
    settle(controller, T0, fleet)
    controller.update_radon_value("sensor.radon", 0, T0 + 50)
    assert settle(controller, T0 + 60, units(a=unit(A, "Intake", "Low")))
    assert controller.holds[A].restoring
    controller.update_radon_value("sensor.radon", 400, T0 + 70)
    controller.plan(T0 + 70, units(a=unit(A, "Intake", "Low")))
    assert not controller.holds[A].restoring
    assert controller.holds[A].mode == "Auto"


def test_a_new_target_is_sent_at_once_not_after_the_retry_interval() -> None:
    controller = make(dew_source="block", radon_sources=("r",))
    fleet = units(a=unit(A, "Auto", "Low", "Normal"))
    controller.update_dew_input("block", True, T0)
    settle(controller, T0, fleet)
    controller.update_radon_value("r", 400, T0 + 1)
    command = controller.plan(T0 + 1, fleet)[0]
    assert (command.kind, command.mode) == ("protect", "Intake")


def test_unit_without_status_is_left_alone_and_a_hold_is_kept() -> None:
    controller = radon_controller()
    controller.update_radon_value("sensor.radon", 400, T0)
    settle(controller, T0, units(a=unit()))
    assert controller.plan(T0 + 50, {}) == []
    assert A in controller.holds


def test_a_hold_without_a_mode_is_just_dropped() -> None:
    controller = radon_controller()
    controller.update_radon_value("sensor.radon", 400, T0)
    controller.plan(T0, {A: UnitState(A, None, None, None)})
    controller.update_radon_value("sensor.radon", 0, T0 + 10)
    assert controller.plan(T0 + 20, units(a=unit(A, "Intake"))) == []
    assert controller.holds == {}


# --- dew point -------------------------------------------------------------


def block_controller(**config: Any) -> NeuraCellController:
    return make(dew_source="block", **config)


def test_block_entity_switches_units_off_keeping_fan_and_humidity() -> None:
    controller = block_controller()
    fleet = units(a=unit(A, "Auto", "High", "Dry"))
    controller.update_dew_input("block", False, T0)
    assert controller.plan(T0, fleet) == []
    controller.update_dew_input("block", True, T0 + 1)
    command = settle(controller, T0 + 2, fleet)[0]
    assert (command.mode, command.fan_speed, command.humidity_level) == (
        "Off",
        "High",
        "Dry",
    )
    off = {A: applied(fleet[A], command)}
    controller.update_dew_input("block", False, T0 + 100)
    command = settle(controller, T0 + 101, off)[0]
    assert (command.kind, command.mode, command.fan_speed, command.humidity_level) == (
        "restore",
        "Auto",
        "High",
        "Dry",
    )


def test_controller_entity_off_blocks_and_on_releases() -> None:
    controller = make(dew_source="controller")
    controller.update_dew_input("controller", True, T0)
    controller.evaluate(T0)
    assert not controller.dew_block
    controller.update_dew_input("controller", False, T0)
    controller.evaluate(T0)
    assert controller.dew_block
    controller.update_dew_input("controller", True, T0)
    controller.evaluate(T0)
    assert not controller.dew_block


def computed(**config: Any) -> NeuraCellController:
    return make(dew_source="computed", **config)


def feed(controller: NeuraCellController, it, ih, ot, oh, now: float = T0) -> None:
    for key, value in (
        ("indoor_t", it),
        ("indoor_h", ih),
        ("outdoor_t", ot),
        ("outdoor_h", oh),
    ):
        controller.update_dew_input(key, value, now)
    controller.evaluate(now)


def test_computed_block_with_margin_and_hysteresis() -> None:
    # Indoor dew point is about 10.2; at 100 % the outdoor dew point equals the
    # outdoor temperature. Block from 9.2 up, release at 8.7 and below.
    controller = computed(dew_margin=1.0, dew_hysteresis=0.5)
    feed(controller, 21, 50, 5, 40)
    assert controller.indoor_dew_point == pytest.approx(10.2, abs=0.1)
    assert controller.outdoor_dew_point is not None
    assert not controller.dew_block  # outdoor air is much drier
    feed(controller, 21, 50, 9.0, 100)  # inside the hysteresis band, still off
    assert not controller.dew_block
    feed(controller, 21, 50, 9.3, 100)
    assert controller.dew_block
    feed(controller, 21, 50, 9.0, 100)  # band again, stays on
    assert controller.dew_block
    feed(controller, 21, 50, 8.6, 100)
    assert not controller.dew_block


def test_computed_needs_all_four_inputs() -> None:
    controller = computed()
    feed(controller, 21, 50, None, 90)
    assert not controller.dew_block
    assert controller.outdoor_dew_point is None
    feed(controller, 21, 50, 18, 90)
    assert controller.dew_block
    feed(controller, 21, 50, 18, None)
    assert controller.dew_block  # lost action keep


def test_dew_block_applies_to_selected_units_only_and_radon_to_all() -> None:
    controller = make(
        dew_source="block", radon_sources=("r",), dew_block_serials=frozenset({A})
    )
    fleet = units(a=unit(A), b=unit(B))
    controller.update_dew_input("block", True, T0)
    commands = settle(controller, T0, fleet)
    assert [c.serial for c in commands] == [A]
    controller.update_radon_value("r", 400, T0 + 100)
    commands = settle(controller, T0 + 101, fleet)
    assert {(c.serial, c.mode) for c in commands} == {(A, "Intake"), (B, "Intake")}


def test_radon_has_priority_and_clearing_restores_the_unselected_units_at_once() -> (
    None
):
    controller = make(
        dew_source="block", radon_sources=("r",), dew_block_serials=frozenset({A})
    )
    fleet = units(a=unit(A, "Auto", "Low"), b=unit(B, "Auto", "Low"))
    controller.update_dew_input("block", True, T0)
    controller.update_radon_value("r", 400, T0)
    commands = settle(controller, T0, fleet)
    assert {c.mode for c in commands} == {"Intake"}
    fleet = {c.serial: applied(fleet[c.serial], c) for c in commands}
    controller.update_radon_value("r", 0, T0 + 100)
    commands = settle(controller, T0 + 101, fleet)
    by_serial = {c.serial: c for c in commands}
    assert (by_serial[A].kind, by_serial[A].mode) == ("protect", "Off")
    assert (by_serial[B].kind, by_serial[B].mode) == ("restore", "Auto")
    # Off keeps the fan of the baseline, not the radon fan.
    assert by_serial[A].fan_speed == "Low"


def test_no_dew_source_never_blocks() -> None:
    controller = make(radon_sources=("r",))
    controller.update_dew_input("block", True, T0)
    controller.evaluate(T0)
    assert not controller.dew_block


# --- lost source -----------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "expected_while_lost"),
    [("keep", True), ("release", False), ("block", True)],
)
def test_lost_action_when_the_block_source_disconnects(
    action: str, expected_while_lost: bool
) -> None:
    controller = block_controller(dew_lost_action=action, dew_timeout_min=1)
    controller.update_dew_input("block", True, T0)
    controller.evaluate(T0)
    assert controller.dew_block
    controller.update_dew_input("block", None, T0 + 10)
    controller.evaluate(T0 + 20)
    assert controller.dew_block  # within the timeout everything is kept
    controller.evaluate(T0 + 200)
    assert controller.dew_connected(T0 + 200) is False
    assert controller.dew_block is expected_while_lost
    controller.update_dew_input("block", False, T0 + 300)
    controller.evaluate(T0 + 300)
    assert not controller.dew_block  # the live decision counts again


def test_lost_action_block_blocks_from_a_released_state() -> None:
    controller = block_controller(dew_lost_action="block", dew_timeout_min=0)
    controller.update_dew_input("block", False, T0)
    controller.evaluate(T0)
    assert not controller.dew_block
    controller.update_dew_input("block", None, T0 + 1)
    controller.evaluate(T0 + 1)
    assert controller.dew_block


# --- fallback --------------------------------------------------------------


def fallback_controller(**config: Any) -> NeuraCellController:
    config.setdefault("dew_timeout_min", 1)
    config.setdefault("dew_fallback_timeout_min", 30)
    controller = block_controller(**config)
    controller.update_dew_input("block", True, T0)
    controller.evaluate(T0)
    controller.update_dew_input("block", None, T0 + 1)
    return controller


def test_fallback_starts_after_both_sources_stay_disconnected() -> None:
    controller = fallback_controller(dew_fallback_fan="Medium")
    fleet = units(a=unit(A, "Auto", "Low", "Dry"))
    controller.evaluate(T0 + 100)  # disconnected, timer starts
    assert not controller.fallback
    controller.evaluate(T0 + 100 + 30 * 60 - 1)
    assert not controller.fallback
    commands = controller.plan(T0 + 100 + 30 * 60, fleet)
    assert controller.fallback
    assert (commands[0].mode, commands[0].fan_speed, commands[0].humidity_level) == (
        "ManualHeatRecovery",
        "Medium",
        "Dry",
    )


def test_fallback_ends_when_the_source_reports_again() -> None:
    controller = fallback_controller()
    controller.evaluate(T0 + 100)
    controller.evaluate(T0 + 100 + 1800)
    assert controller.fallback
    controller.update_dew_input("block", True, T0 + 2000)
    controller.evaluate(T0 + 2000)
    assert not controller.fallback
    assert controller.dew_block


def test_fallback_ends_when_the_block_is_released_or_radon_takes_over() -> None:
    controller = fallback_controller(radon_sources=("r",), radon_timeout_min=1)
    controller.evaluate(T0 + 100)
    controller.evaluate(T0 + 100 + 1800)
    assert controller.fallback
    controller.update_radon_value("r", 400, T0 + 2000)
    controller.evaluate(T0 + 2000)
    assert not controller.fallback


def test_fallback_ends_when_the_radon_meter_reports_a_value_again() -> None:
    controller = fallback_controller(radon_sources=("r",), radon_timeout_min=1)
    controller.update_radon_value("r", 20, T0)
    controller.update_radon_value("r", None, T0 + 1)
    controller.evaluate(T0 + 100)
    controller.evaluate(T0 + 100 + 1800)
    assert controller.fallback
    controller.update_radon_value("r", 20, T0 + 2000)
    controller.evaluate(T0 + 2000)
    assert not controller.fallback


def test_fallback_ends_when_the_block_is_released_by_the_lost_action() -> None:
    controller = fallback_controller()
    controller.evaluate(T0 + 100)
    controller.evaluate(T0 + 100 + 1800)
    assert controller.fallback
    controller.config = NeuraCellConfig(
        dew_source="block", dew_lost_action="release", dew_timeout_min=1
    )
    controller.evaluate(T0 + 4000)
    assert not controller.dew_block
    assert not controller.fallback


def test_fallback_is_not_armed_while_a_radon_meter_still_reports() -> None:
    controller = fallback_controller(radon_sources=("r",), radon_timeout_min=0)
    controller.update_radon_value("r", 20, T0 + 50)
    controller.evaluate(T0 + 100)
    controller.evaluate(T0 + 100 + 3600)
    assert not controller.fallback
    # The timer restarts once the meter is lost too.
    controller.update_radon_value("r", None, T0 + 4000)
    controller.evaluate(T0 + 4000)
    assert not controller.fallback


def test_fallback_timeout_zero_means_never() -> None:
    controller = fallback_controller(dew_fallback_timeout_min=0)
    controller.evaluate(T0 + 100)
    controller.evaluate(T0 + 100_000)
    assert not controller.fallback


def test_a_pending_fallback_timer_is_cancelled_when_a_source_reports() -> None:
    controller = fallback_controller()
    controller.evaluate(T0 + 100)
    assert controller._flags.blind_since is not None
    controller.update_dew_input("block", True, T0 + 200)
    controller.evaluate(T0 + 200)
    assert controller._flags.blind_since is None


def test_fallback_command_returns_to_off_when_it_ends() -> None:
    controller = fallback_controller()
    fleet = units(a=unit(A, "Auto", "Low", "Normal"))
    controller.evaluate(T0 + 100)
    settle(controller, T0 + 100 + 1800, fleet)
    assert controller.fallback
    fleet = units(a=unit(A, "ManualHeatRecovery", "Low", "Normal"))
    controller.update_dew_input("block", True, T0 + 2500)
    command = settle(controller, T0 + 2500, fleet)[0]
    assert (command.kind, command.mode) == ("protect", "Off")


# --- deferred user commands ------------------------------------------------


def test_user_change_while_held_is_deferred_and_applied_on_release() -> None:
    controller = radon_controller()
    fleet = units(a=unit(A, "Auto", "Low", "Normal"))
    assert not controller.defer_write(A, {"operating_mode": "Night"})
    controller.update_radon_value("sensor.radon", 400, T0)
    settle(controller, T0, fleet)
    assert controller.held(A)
    assert controller.defer_write(
        A,
        {
            "operating_mode": "ManualHeatRecovery",
            "fan_speed": "High",
            "light_sensor_level": "Low",
        },
    )
    controller.update_radon_value("sensor.radon", 0, T0 + 100)
    command = settle(controller, T0 + 101, units(a=unit(A, "Intake", "Low")))[0]
    assert (command.mode, command.fan_speed, command.humidity_level) == (
        "ManualHeatRecovery",
        "High",
        "Normal",
    )
    assert not controller.held(B)


def test_a_deferred_humidity_only_change_is_kept() -> None:
    controller = radon_controller()
    controller.update_radon_value("sensor.radon", 400, T0)
    settle(controller, T0, units(a=unit(A, "Auto", "Low", "Normal")))
    assert controller.defer_write(A, {"humidity_level": "Dry"})
    assert controller.holds[A].humidity_level == "Dry"


# --- persistence -----------------------------------------------------------


def test_snapshot_and_load_round_trip() -> None:
    controller = radon_controller()
    controller.update_radon_value("sensor.radon", 400, T0)
    settle(controller, T0, units(a=unit(A, "Auto", "Low", "Dry"), b=unit(B, "Night")))
    data = controller.snapshot(5000.0)
    assert not controller.dirty
    assert data["holds"][A]["applied"] == ["Intake", "Low", "Dry"]

    restored = radon_controller()
    assert restored.load(data, 5100.0) == 2
    hold = restored.holds[A]
    assert (hold.mode, hold.fan_speed, hold.humidity_level) == ("Auto", "Low", "Dry")
    assert hold.from_disk and hold.applied is not None
    assert hold.applied.mode == "Intake"


def test_old_and_malformed_entries_are_not_loaded() -> None:
    controller = radon_controller()
    good = {
        "mode": "Auto",
        "fan_speed": "Low",
        "humidity_level": None,
        "saved_at": 100.0,
    }
    data = {
        "holds": {
            "old": {**good, "saved_at": 0.0},
            "ok": good,
            "badfield": {**good, "mode": 5},
            "badtime": {**good, "saved_at": "x"},
            "notdict": 3,
            "badapplied": {**good, "applied": ["Intake", 1, None]},
            "shortapplied": {**good, "applied": ["Intake"]},
            7: good,
        }
    }
    loaded = controller.load(data, 100.0 + BASELINE_MAX_AGE_S + 1)
    assert loaded == 0
    assert controller.load(data, 200.0) == 4
    assert set(controller.holds) == {"ok", "badapplied", "shortapplied", "old"}
    assert controller.holds["badapplied"].applied is None
    assert controller.load("nope", 0.0) == 0
    assert controller.load({"holds": []}, 0.0) == 0


def stored(applied: list[str | None] | None = None) -> dict[str, Any]:
    return {
        "holds": {
            A: {
                "mode": "Auto",
                "fan_speed": "Low",
                "humidity_level": "Normal",
                "saved_at": 100.0,
                "applied": applied,
            }
        }
    }


def test_stored_baseline_waits_for_the_startup_grace_period() -> None:
    controller = radon_controller()
    controller.load(stored(["Intake", "Low", "Normal"]), 200.0)
    protected = units(a=unit(A, "Intake", "Low"))
    assert controller.plan(STARTUP_GRACE_S - 1, protected) == []
    command = controller.plan(STARTUP_GRACE_S + 1, protected)[0]
    assert (command.kind, command.mode) == ("restore", "Auto")


def test_stored_baseline_is_dropped_when_the_unit_was_changed_meanwhile() -> None:
    controller = radon_controller()
    controller.load(stored(["Intake", "Low", "Normal"]), 200.0)
    changed = units(a=unit(A, "Night"))
    assert controller.plan(T0, changed) == []
    assert controller.holds == {}
    assert controller.dirty


def test_stored_baseline_without_a_record_checks_for_a_protection_mode() -> None:
    controller = radon_controller()
    controller.load(stored(None), 200.0)
    assert controller.plan(T0, units(a=unit(A, "Off")))[0].kind == "restore"
    controller = radon_controller()
    controller.load(stored(None), 200.0)
    assert controller.plan(T0, units(a=unit(A, "Auto"))) == []
    assert controller.holds == {}


def test_stored_baseline_continues_protection_when_radon_is_still_high() -> None:
    controller = radon_controller()
    controller.load(stored(["Intake", "Low", "Normal"]), 200.0)
    controller.update_radon_value("sensor.radon", 500, T0)
    assert controller.plan(T0, units(a=unit(A, "Intake", "Low"))) == []
    assert not controller.holds[A].from_disk
    assert controller.holds[A].mode == "Auto"  # the baseline from before the restart


def test_stored_baseline_of_an_absent_unit_is_kept() -> None:
    controller = radon_controller()
    controller.load(stored(None), 200.0)
    assert controller.plan(T0, {}) == []
    assert A in controller.holds


def test_config_flags() -> None:
    assert not NeuraCellConfig().configured
    assert NeuraCellConfig(radon_alarm_source="x").radon_configured
    assert NeuraCellConfig(dew_source="block").configured
    assert not NeuraCellConfig(dew_source="nonsense").dew_configured
