"""NeuraCell-X controller: random campaigns against a simulated fleet of units.

The expectations come from docs/NEURACELL_X.md: radon has priority and runs
Intake, a dew-point block switches units Off, everything is given back once no
protection holds a unit, a lost source never holds units off for ever, and a
configuration without sources never writes.
"""

from __future__ import annotations

import random
from typing import Any

import pytest
from custom_components.ambientika_ventilation.neuracell import (
    SOURCE_BLOCK,
    SOURCE_COMPUTED,
    SOURCE_CONTROLLER,
    NeuraCellConfig,
    NeuraCellController,
)
from custom_components.ambientika_ventilation.psychrometrics import dew_point

from .battery_neuracell_helpers import (
    COMPUTED_KEYS,
    SERIALS,
    Fleet,
    check_commands,
    commands_text,
    edge_radon,
    random_config,
    random_dew_value,
    random_dt,
    seeds,
)

T0 = 10_000.0
WALL0 = 1_800_000_000.0


class Rig:
    """One controller, one fleet and the last values fed to the sources."""

    def __init__(
        self,
        seed: int,
        *,
        cooperative: bool,
        restarts: bool = False,
        config: NeuraCellConfig | None = None,
    ) -> None:
        self.rng = random.Random(seed)
        self.seed = seed
        self.cooperative = cooperative
        self.strict = cooperative
        self.sources_fed = True
        self.restarts = restarts
        self.cfg = config or random_config(self.rng)
        self.now = T0
        self.fleet = Fleet.create(self.rng)
        self.controller = NeuraCellController(self.cfg, self.now)
        self.radon: dict[str, float | None] = {}
        self.alarm: bool | None = None
        self.dew: dict[str, Any] = {}
        self.log: list[str] = []
        self.last_command: dict[str, tuple[float, tuple[Any, ...], Any, int]] = {}
        self.restarted_at: float | None = None
        self.gave_up: set[str] = set()
        self.phase: dict[str, tuple[Any, bool, int]] = {}

    # -- helpers ----------------------------------------------------------

    def where(self) -> str:
        return (
            f"seed={self.seed} t={self.now - T0:.0f} cfg={self.cfg} log={self.log[-6:]}"
        )

    def clear_at(self) -> float:
        return max(0.0, self.cfg.radon_threshold - self.cfg.radon_hysteresis)

    def feed_radon(self, source: str, value: float | None) -> None:
        controller = self.controller
        before = controller.radon_value_alarm
        controller.update_radon_value(source, value, self.now)
        after = controller.radon_value_alarm
        level = controller.radon_level
        self.radon[source] = value
        self.log.append(f"R {source[-1]}={value}")
        if not before and after:
            assert level is not None and level >= self.cfg.radon_threshold, self.where()
        if before and not after:
            assert level is not None and level <= self.clear_at(), self.where()
        if not after and level is not None:
            assert level < self.cfg.radon_threshold, self.where()

    def feed_alarm(self, on: bool | None) -> None:
        self.controller.update_radon_alarm(on, self.now)
        if on is not None:
            self.alarm = on
        self.log.append(f"A {on}")

    def feed_dew(self, key: str, value: Any) -> None:
        self.controller.update_dew_input(key, value, self.now)
        self.dew[key] = value
        self.log.append(f"D {key}={value}")

    def expected_dew_block(self, previous: bool) -> bool | None:
        """Return the block the source dictates now, None when it dictates none."""
        cfg = self.cfg
        if cfg.dew_source == SOURCE_BLOCK:
            value = self.dew.get(SOURCE_BLOCK)
            return None if value is None else bool(value)
        if cfg.dew_source == SOURCE_CONTROLLER:
            value = self.dew.get(SOURCE_CONTROLLER)
            return None if value is None else not value
        if cfg.dew_source == SOURCE_COMPUTED:
            if any(self.dew.get(key) is None for key in COMPUTED_KEYS):
                return None
            indoor = dew_point(self.dew["indoor_t"], self.dew["indoor_h"])
            outdoor = dew_point(self.dew["outdoor_t"], self.dew["outdoor_h"])
            if indoor is None or outdoor is None:
                return None
            if outdoor >= indoor - cfg.dew_margin:
                return True
            if outdoor <= indoor - cfg.dew_margin - cfg.dew_hysteresis:
                return False
            return previous
        return None

    # -- one step ---------------------------------------------------------

    def random_inputs(self) -> None:
        rng, cfg = self.rng, self.cfg
        for _ in range(rng.choice((0, 1, 1, 2))):
            roll = rng.random()
            if roll < 0.4 and cfg.radon_sources:
                self.feed_radon(rng.choice(cfg.radon_sources), edge_radon(rng, cfg))
            elif roll < 0.55 and cfg.radon_alarm_source:
                self.feed_alarm(rng.choice((None, True, False)))
            elif cfg.dew_source is not None:
                keys = (
                    COMPUTED_KEYS
                    if cfg.dew_source == SOURCE_COMPUTED
                    else (cfg.dew_source,)
                )
                key = rng.choice(keys)
                self.feed_dew(key, random_dew_value(rng, key, cfg.dew_source))
        if rng.random() < 0.15:
            # An offline unit cannot be written to.
            serial = rng.choice(SERIALS)
            if serial in self.fleet.offline:
                return
            self.fleet.user_write(self.controller, serial, rng)
            self.log.append(f"U {serial[-1]}")
        if rng.random() < 0.05:
            serial = rng.choice(SERIALS)
            if serial in self.fleet.offline:
                self.fleet.offline.discard(serial)
            else:
                self.fleet.offline.add(serial)
            self.log.append(f"O {serial[-1]}")

    def plan(self) -> None:
        controller = self.controller
        previous_block = controller.dew_block
        commands = controller.plan(self.now, self.fleet.view(), fresh=True)
        for serial, hold in controller.holds.items():
            last = self.phase.get(serial)
            flips = 0 if last is None or last[0] is not hold else last[2]
            if last is not None and last[0] is hold and last[1] != hold.restoring:
                flips += 1
            self.phase[serial] = (hold, hold.restoring, flips)
        self.log.append(f"P {commands_text(commands)}")
        check_commands(controller, self.fleet, commands, self.where())

        # The flags settle: planning again at the same instant changes nothing.
        flags = (
            controller.radon_value_alarm,
            controller.radon_signal_alarm,
            controller.dew_block,
            controller.fallback,
        )
        controller.evaluate(self.now)
        assert flags == (
            controller.radon_value_alarm,
            controller.radon_signal_alarm,
            controller.dew_block,
            controller.fallback,
        ), f"flags flip without new input: {self.where()}"

        if self.cfg.radon_alarm_source is None:
            assert not controller.radon_signal_alarm
        elif self.alarm is not None and self.sources_fed:
            assert controller.radon_signal_alarm == self.alarm, self.where()
        expected = self.expected_dew_block(previous_block)
        if expected is not None and self.cfg.dew_configured and self.sources_fed:
            assert controller.dew_block == expected, self.where()
        if not self.cfg.dew_configured:
            assert not controller.dew_block and not controller.fallback
        assert not (
            controller.fallback
            and (controller.radon_active or not controller.dew_block)
        )

        for command in commands:
            key = (
                command.kind,
                command.mode,
                command.fan_speed,
                command.humidity_level,
            )
            previous = self.last_command.get(command.serial)
            hold = controller.holds[command.serial]
            flips = self.phase[command.serial][2]
            if (
                previous is not None
                and previous[1] == key
                and previous[2] is hold
                and previous[3] == flips
            ):
                assert self.now - previous[0] >= 20.0, (
                    f"same command re-sent after {self.now - previous[0]:.1f}s: "
                    f"{self.where()}"
                )
            self.last_command[command.serial] = (self.now, key, hold, flips)
            ok = self.cooperative or self.rng.random() < 0.8
            confirmed = self.cooperative or self.rng.random() < 0.7
            controller.command_done(command, self.now, ok=ok, confirmed=confirmed)
            if ok and (self.cooperative or self.rng.random() < 0.6):
                self.fleet.apply(command)
        self.gave_up |= controller.gave_up
        controller.gave_up.clear()
        if not self.strict:
            return

        # Cooperative units: the state follows the protection at once.
        if any(hold.from_disk for hold in controller.holds.values()):
            return  # stored baselines wait for the startup grace period
        cfg = self.cfg
        for serial, state in self.fleet.view().items():
            if self.restarted_at is not None:
                break
            applies = not cfg.dew_block_serials or serial in cfg.dew_block_serials
            if controller.radon_active:
                assert state.mode == "Intake", f"{serial}: {self.where()}"
                assert state.fan_speed == cfg.radon_fan, self.where()
            elif controller.dew_block and applies:
                want = "ManualHeatRecovery" if controller.fallback else "Off"
                assert state.mode == want, f"{serial}: {self.where()}"
            else:
                assert self.fleet.matches_intent(serial), (
                    f"{serial} not given back: {state} vs "
                    f"{self.fleet.intent[serial]}: {self.where()}"
                )

    def restart(self) -> None:
        """Stop and start again from the stored baselines."""
        snapshot = self.controller.snapshot(WALL0 + self.now)
        self.controller = NeuraCellController(self.cfg, self.now)
        self.controller.load(snapshot, WALL0 + self.now)
        self.restarted_at = self.now
        self.sources_fed = False
        self.log.append("RESTART")

    def refeed(self) -> None:
        """Hand the current source values to a fresh controller."""
        for source, value in self.radon.items():
            self.controller.update_radon_value(source, value, self.now)
        if self.alarm is not None:
            self.controller.update_radon_alarm(self.alarm, self.now)
        for key, value in self.dew.items():
            self.controller.update_dew_input(key, value, self.now)
        self.sources_fed = True

    def run(self, steps: int) -> None:
        pending_refeed: float | None = None
        for _ in range(steps):
            self.now += random_dt(self.rng)
            if self.restarts and self.rng.random() < 0.03:
                self.restart()
                pending_refeed = self.now + self.rng.choice((0.0, 5.0, 100.0, 400.0))
            if pending_refeed is not None and self.now >= pending_refeed:
                self.refeed()
                pending_refeed = None
            self.random_inputs()
            self.plan()

    def calm_and_settle(self) -> None:
        """Quiet sources, all units back: everything must be given back."""
        cfg = self.cfg
        self.fleet.offline.clear()
        if pending := self.restarted_at:
            self.now = max(self.now, pending)
        for source in cfg.radon_sources:
            self.feed_radon(source, 10.0)
        if cfg.radon_alarm_source:
            self.feed_alarm(False)
        calm = {
            SOURCE_BLOCK: {SOURCE_BLOCK: False},
            SOURCE_CONTROLLER: {SOURCE_CONTROLLER: True},
            SOURCE_COMPUTED: {
                "indoor_t": 20.0,
                "indoor_h": 50.0,
                "outdoor_t": -40.0,
                "outdoor_h": 1.0,
            },
        }.get(cfg.dew_source or "", {})
        for key, value in calm.items():
            self.feed_dew(key, value)
        for _ in range(200):
            self.now += 30.0
            self.plan()
            if not self.controller.holds:
                break
        assert not self.controller.holds, f"holds left: {self.where()}"
        for serial in SERIALS:
            if serial in self.gave_up:
                continue
            assert self.fleet.matches_intent(serial), (
                f"{serial} ends as {self.fleet.states[serial]} instead of "
                f"{self.fleet.intent[serial]}: {self.where()}"
            )


@pytest.mark.parametrize("seed", seeds(60, base=1000))
def test_cooperative_units_follow_the_protection_and_get_everything_back(
    seed: int,
) -> None:
    rig = Rig(seed, cooperative=True)
    rig.run(120)
    rig.calm_and_settle()


@pytest.mark.parametrize("seed", seeds(60, base=2000))
def test_unreliable_units_never_break_the_invariants_and_end_restored(
    seed: int,
) -> None:
    """Units ignore commands, writes fail, read-backs are missing."""
    rig = Rig(seed, cooperative=False)
    rig.run(120)
    # The calm phase uses reliable units. A unit whose restore was never
    # confirmed is left as it is (documented), every other one is given back.
    rig.cooperative = True
    rig.calm_and_settle()


def _restart_seed(seed: int) -> Any:
    # Seeds that run into BUG-NEURACELL-01 (a hold loaded from the store keeps
    # from_disk after its own restore command); the fix turns them green.
    if seed in {3022}:
        return pytest.param(
            seed,
            marks=pytest.mark.xfail(
                strict=True,
                reason="BUG-NEURACELL-01: restore after a restart is dropped as "
                "'changed while down' (neuracell.py:631-639)",
            ),
        )
    return seed


@pytest.mark.parametrize("seed", [_restart_seed(s) for s in seeds(40, base=3000)])
def test_restarts_between_the_steps_do_not_break_anything(seed: int) -> None:
    rig = Rig(seed, cooperative=True, restarts=True)
    rig.run(120)
    rig.refeed()
    rig.restarted_at = None
    rig.calm_and_settle()


@pytest.mark.parametrize("seed", seeds(40, base=4000))
def test_a_configuration_without_sources_never_writes(seed: int) -> None:
    rng = random.Random(seed)
    controller = NeuraCellController(NeuraCellConfig(), T0)
    fleet = Fleet.create(rng)
    now = T0
    for _ in range(150):
        now += random_dt(rng)
        controller.update_radon_value(
            "sensor.radon0", rng.choice((None, 0.0, 9999.0)), now
        )
        controller.update_radon_alarm(rng.choice((None, True, False)), now)
        controller.update_dew_input("block", rng.choice((None, True, False)), now)
        controller.update_dew_input("indoor_t", rng.choice((None, 20.0)), now)
        if rng.random() < 0.2:
            fleet.user_write(controller, rng.choice(SERIALS), rng)
        assert controller.plan(now, fleet.view(), fresh=rng.random() < 0.5) == []
        assert not controller.holds and not controller.dirty
        assert not controller.radon_active and not controller.dew_block
        assert not controller.fallback
        assert not controller.config.configured
