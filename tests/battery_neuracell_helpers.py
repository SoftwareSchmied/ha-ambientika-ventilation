"""Shared helpers of the NeuraCell-X battery tests: a unit fleet and a random driver."""

from __future__ import annotations

import os
import random
from dataclasses import dataclass, field
from typing import Any

from custom_components.ambientika_ventilation.const import (
    WRITABLE_FAN_SPEEDS,
    mode_allows_setting,
)
from custom_components.ambientika_ventilation.neuracell import (
    KIND_PROTECT,
    KIND_RESTORE,
    LOST_ACTIONS,
    SOURCE_BLOCK,
    SOURCE_COMPUTED,
    SOURCE_CONTROLLER,
    Command,
    NeuraCellConfig,
    NeuraCellController,
    UnitState,
    writable_fan,
)

SERIALS = ("AA0000000001", "AA0000000002", "AA0000000003")
USER_MODES = (
    "Smart",
    "Auto",
    "ManualHeatRecovery",
    "Night",
    "Surveillance",
    "Expulsion",
    "Off",
)
FANS = ("Low", "Medium", "High")
HUMS = ("Dry", "Normal", "Moist")
VALID_MODES = frozenset(
    {
        "Smart",
        "Auto",
        "ManualHeatRecovery",
        "Night",
        "AwayHome",
        "Surveillance",
        "TimedExpulsion",
        "Expulsion",
        "Intake",
        "MasterSlaveFlow",
        "SlaveMasterFlow",
        "Off",
    }
)
COMPUTED_KEYS = ("indoor_t", "indoor_h", "outdoor_t", "outdoor_h")


def fuzz_iterations(default: int) -> int:
    """Return the number of random runs (AMB_FUZZ_ITERATIONS overrides)."""
    raw = os.environ.get("AMB_FUZZ_ITERATIONS")
    return int(raw) if raw else default


def seeds(default: int, base: int = 0) -> list[int]:
    """Return fixed seeds, as many as the iteration setting asks for."""
    return [base + index for index in range(fuzz_iterations(default))]


@dataclass(slots=True)
class Intent:
    """What the user wants a unit to be once no protection holds it."""

    mode: str
    fan: str | None
    hum: str | None


@dataclass
class Fleet:
    """A set of simulated units that obey (or ignore) protective commands."""

    states: dict[str, UnitState]
    intent: dict[str, Intent] = field(default_factory=dict)
    offline: set[str] = field(default_factory=set)

    @classmethod
    def create(cls, rng: random.Random, serials: tuple[str, ...] = SERIALS) -> Fleet:
        states = {
            serial: UnitState(
                serial,
                rng.choice(USER_MODES),
                rng.choice(FANS),
                rng.choice(HUMS),
            )
            for serial in serials
        }
        fleet = cls(states)
        for serial in serials:
            fleet.sync_intent(serial)
        return fleet

    def sync_intent(self, serial: str) -> None:
        state = self.states[serial]
        self.intent[serial] = Intent(
            state.mode or "Off",
            writable_fan(state.fan_speed),
            state.humidity_level,
        )

    def view(self) -> dict[str, UnitState]:
        return {s: u for s, u in self.states.items() if s not in self.offline}

    def apply(self, command: Command) -> None:
        state = self.states[command.serial]
        self.states[command.serial] = UnitState(
            state.serial,
            command.mode,
            command.fan_speed or state.fan_speed,
            command.humidity_level or state.humidity_level,
        )

    def user_write(
        self, controller: NeuraCellController, serial: str, rng: random.Random
    ) -> None:
        """A user change: kept by the controller while it holds the unit."""
        mode = rng.choice(USER_MODES)
        fields: dict[str, Any] = {"operating_mode": mode}
        if mode_allows_setting(mode, "fan_speed") and rng.random() < 0.7:
            fields["fan_speed"] = rng.choice(FANS)
        if mode_allows_setting(mode, "humidity_level") and rng.random() < 0.7:
            fields["humidity_level"] = rng.choice(HUMS)
        if controller.held(serial):
            # What the user did not touch stays what the unit had before.
            before = controller.held_baseline(serial)
            assert before is not None
            assert controller.defer_write(serial, fields)
            intent = self.intent[serial]
            intent.mode = mode
            intent.fan = writable_fan(fields.get("fan_speed", before["fan_speed"]))
            intent.hum = fields.get("humidity_level", before["humidity_level"])
            return
        state = self.states[serial]
        self.states[serial] = UnitState(
            serial,
            mode,
            fields.get("fan_speed", state.fan_speed),
            fields.get("humidity_level", state.humidity_level),
        )
        self.sync_intent(serial)

    def matches_intent(self, serial: str) -> bool:
        state, intent = self.states[serial], self.intent[serial]
        if state.mode != intent.mode:
            return False
        if (
            intent.fan in WRITABLE_FAN_SPEEDS
            and mode_allows_setting(intent.mode, "fan_speed")
            and state.fan_speed != intent.fan
        ):
            return False
        return not (
            intent.hum is not None
            and mode_allows_setting(intent.mode, "humidity_level")
            and state.humidity_level != intent.hum
        )


def random_config(
    rng: random.Random, *, positive_hysteresis: bool = True
) -> NeuraCellConfig:
    """Return a random but valid (as the options page allows) configuration."""
    radon_sources: tuple[str, ...] = ()
    if rng.random() < 0.7:
        radon_sources = tuple(f"sensor.radon{i}" for i in range(rng.randint(1, 2)))
    alarm = "binary_sensor.alarm" if rng.random() < 0.4 else None
    dew = rng.choice((None, SOURCE_BLOCK, SOURCE_CONTROLLER, SOURCE_COMPUTED))
    threshold = float(rng.choice((50, 100, 300, 301, 1000)))
    low, high = (1, 500) if positive_hysteresis else (0, 500)
    hysteresis = float(rng.choice((low, 10, 50, high)))
    # A hysteresis of the threshold or more only ends at a reading of exactly 0
    # (see the report); the campaigns stay below that.
    hysteresis = min(hysteresis, threshold // 2)
    return NeuraCellConfig(
        radon_sources=radon_sources,
        radon_alarm_source=alarm,
        radon_threshold=threshold,
        radon_hysteresis=hysteresis,
        radon_fan=rng.choice(("Low", "Medium", "High")),
        radon_timeout_min=float(rng.choice((0, 1, 30, 1440))),
        dew_source=dew,
        dew_margin=rng.choice((0.0, 0.5, 1.0, 20.0)),
        dew_hysteresis=rng.choice((0.0, 0.1, 0.5, 20.0)),
        dew_timeout_min=float(rng.choice((0, 1, 30, 1440))),
        dew_lost_action=rng.choice(LOST_ACTIONS),
        dew_fallback_timeout_min=float(rng.choice((0, 1, 30, 1440))),
        dew_fallback_fan=rng.choice(("Low", "Medium", "High")),
        dew_block_serials=frozenset(s for s in SERIALS if rng.random() < 0.4),
    )


def edge_radon(rng: random.Random, cfg: NeuraCellConfig) -> float | None:
    """Return a radon reading that likes to sit on the interesting edges."""
    clear_at = max(0.0, cfg.radon_threshold - cfg.radon_hysteresis)
    return rng.choice(
        (
            None,
            None,
            0.0,
            1.0,
            clear_at - 1,
            clear_at,
            clear_at + 1,
            cfg.radon_threshold - 1,
            cfg.radon_threshold,
            cfg.radon_threshold + 1,
            cfg.radon_threshold * 3,
            rng.uniform(0, 1200),
        )
    )


def random_dew_value(rng: random.Random, key: str, source: str) -> Any:
    if source in (SOURCE_BLOCK, SOURCE_CONTROLLER):
        return rng.choice((None, True, False))
    if rng.random() < 0.2:
        return None
    if key.endswith("_t"):
        return rng.choice((-40.0, -5.0, 0.0, 5.0, 10.0, 20.0, 21.5, 35.0, 59.0))
    return rng.choice((1.0, 20.0, 40.0, 55.0, 70.0, 95.0, 100.0))


def random_dt(rng: random.Random) -> float:
    roll = rng.random()
    if roll < 0.3:
        return rng.uniform(0, 5)
    if roll < 0.7:
        return rng.uniform(20, 40)
    if roll < 0.9:
        return rng.uniform(60, 600)
    if roll < 0.98:
        return rng.uniform(1800, 4000)
    return rng.uniform(20000, 40000)


def commands_text(commands: list[Command]) -> str:
    return ", ".join(
        f"{c.serial[-2:]}:{c.kind}:{c.mode}/{c.fan_speed}/{c.humidity_level}"
        for c in commands
    )


def check_commands(
    controller: NeuraCellController,
    fleet: Fleet,
    commands: list[Command],
    where: str,
) -> None:
    """Invariants every list of commands has to satisfy."""
    cfg = controller.config
    seen: set[str] = set()
    for command in commands:
        assert command.serial in fleet.view(), f"{where}: command for absent unit"
        assert command.serial not in seen, f"{where}: two commands for one unit"
        seen.add(command.serial)
        assert command.kind in (KIND_PROTECT, KIND_RESTORE), where
        assert command.mode in VALID_MODES, f"{where}: invalid mode {command.mode}"
        assert command.fan_speed is None or command.fan_speed in (
            *WRITABLE_FAN_SPEEDS,
        ), f"{where}: invalid fan {command.fan_speed}"
        assert command.humidity_level is None or command.humidity_level in HUMS
        if command.kind == KIND_PROTECT:
            assert controller.held(command.serial), where
            if controller.radon_active:
                assert command.mode == "Intake", f"{where}: radon needs Intake"
                assert command.fan_speed == cfg.radon_fan
            else:
                assert controller.dew_block, f"{where}: protect without protection"
                assert not cfg.dew_block_serials or command.serial in (
                    cfg.dew_block_serials
                )
                if controller.fallback:
                    assert command.mode == "ManualHeatRecovery"
                    assert command.fan_speed == cfg.dew_fallback_fan
                else:
                    assert command.mode == "Off"
        else:
            assert not controller.radon_active, f"{where}: restore during radon"
            assert not (
                controller.dew_block
                and (
                    not cfg.dew_block_serials or command.serial in cfg.dew_block_serials
                )
            ), f"{where}: restore while blocked"
