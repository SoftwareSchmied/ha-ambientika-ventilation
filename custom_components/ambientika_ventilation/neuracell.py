"""NeuraCell-X: radon protection and dew-point ventilation control (pure logic).

Radon protection has priority: while it is active every controllable unit runs
Intake at a configured fan speed. A dew-point block switches the selected units
Off while ventilating would bring moisture in. When neither holds a unit any
more it gets back the mode, fan speed and humidity level it had before (its
baseline).

The controller never talks to Home Assistant or the cloud. The glue
(``neuracell_ha``) feeds it readings, asks it for commands with :meth:`plan`,
sends them and reports the outcome. All times are monotonic seconds passed in
by the caller; baselines are stored with wall-clock seconds.

Written from the documented behaviour of the vendor integration; untested on
real hardware.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from .const import WRITABLE_FAN_SPEEDS, mode_allows_setting
from .psychrometrics import dew_point

LOGGER = logging.getLogger(__name__)

RADON_MODE: Final = "Intake"
BLOCK_MODE: Final = "Off"
FALLBACK_MODE: Final = "ManualHeatRecovery"
TIMED_MODE: Final = "TimedExpulsion"

STARTUP_GRACE_S: Final = 90.0
"""After a start, sources get this long to report and stored baselines wait."""
RETRY_INTERVAL_S: Final = 20.0
"""Least time between two sends to the same unit."""
MAX_RETRIES: Final = 3
"""A restore is repeated at most this often when the status does not confirm it."""
SLOW_RETRY_INTERVAL_S: Final = 600.0
"""A protection the unit keeps refusing is re-sent this rarely."""
BOOT_ZERO_IGNORE_S: Final = 180.0
"""A radon meter that comes back reports 0 until it has measured."""
BASELINE_MAX_AGE_S: Final = 7 * 24 * 3600.0
STORE_REFRESH_S: Final = 12 * 3600.0

SOURCE_BLOCK: Final = "block"
SOURCE_CONTROLLER: Final = "controller"
SOURCE_COMPUTED: Final = "computed"
DEW_SOURCES: Final = (SOURCE_BLOCK, SOURCE_CONTROLLER, SOURCE_COMPUTED)
COMPUTED_KEYS: Final = ("indoor_t", "indoor_h", "outdoor_t", "outdoor_h")

LOST_KEEP: Final = "keep"
LOST_RELEASE: Final = "release"
LOST_BLOCK: Final = "block"
LOST_ACTIONS: Final = (LOST_KEEP, LOST_RELEASE, LOST_BLOCK)

KIND_PROTECT: Final = "protect"
KIND_RESTORE: Final = "restore"


@dataclass(frozen=True, slots=True)
class NeuraCellConfig:
    """Settings of both protections; empty sources switch a protection off."""

    radon_sources: tuple[str, ...] = ()
    """Identifiers of the numeric radon sources (Bq/m3)."""
    radon_alarm_source: str | None = None
    """Identifier of the source that is on while a radon alarm is active."""
    radon_threshold: float = 300.0
    radon_hysteresis: float = 50.0
    radon_fan: str = "Low"
    radon_timeout_min: float = 30.0
    """Minutes without a usable radon source until it counts as disconnected."""
    dew_source: str | None = None
    dew_margin: float = 1.0
    dew_hysteresis: float = 0.5
    dew_timeout_min: float = 30.0
    dew_lost_action: str = LOST_KEEP
    dew_fallback_timeout_min: float = 30.0
    """Minutes both sources stay disconnected until the fallback starts (0 = never)."""
    dew_fallback_fan: str = "Low"
    dew_block_serials: frozenset[str] = frozenset()
    """Units a dew-point block applies to; empty means every unit."""

    @property
    def radon_configured(self) -> bool:
        """Return whether any radon source is configured."""
        return bool(self.radon_sources) or self.radon_alarm_source is not None

    @property
    def dew_configured(self) -> bool:
        """Return whether a dew-point source is configured."""
        return self.dew_source in DEW_SOURCES

    @property
    def configured(self) -> bool:
        """Return whether any protection is configured."""
        return self.radon_configured or self.dew_configured


@dataclass(frozen=True, slots=True)
class UnitState:
    """What the controller needs to know about one controllable unit."""

    serial: str
    mode: str | None
    fan_speed: str | None
    humidity_level: str | None
    last_mode: str | None = None
    turbo_available: bool = False


@dataclass(frozen=True, slots=True)
class Target:
    """A protection state; ``None`` fields are left as they are."""

    mode: str
    fan_speed: str | None
    humidity_level: str | None


@dataclass(frozen=True, slots=True)
class Command:
    """One protective write the glue has to send."""

    serial: str
    kind: str
    mode: str
    fan_speed: str | None
    humidity_level: str | None


@dataclass(slots=True)
class Hold:
    """A unit held by a protection, with the state it returns to."""

    mode: str | None
    fan_speed: str | None
    humidity_level: str | None
    applied: Target | None = None
    from_disk: bool = False
    last_send: float | None = None
    last_target: Target | None = None
    attempts: int = 0
    restoring: bool = False
    unverified: bool = False
    """The last command was not confirmed by a read-back: wait for a real status."""
    deferred: bool = False
    """A user change was already kept for this hold (logged once per hold)."""


class SourceWatch:
    """Judge whether one source is connected."""

    __slots__ = ("bad_since", "had_bad", "last_ok", "ok", "online_since", "started")

    def __init__(self, now: float) -> None:
        """Start watching; a source that never reported is unknown at first."""
        self.started = now
        self.ok = False
        self.last_ok: float | None = None
        self.bad_since = now
        self.had_bad = False
        self.online_since: float | None = None

    def update(self, ok: bool, now: float) -> None:
        """Record whether the source delivers a usable value right now."""
        if ok:
            if not self.ok and self.had_bad:
                self.online_since = now
            self.ok = True
            self.last_ok = now
            return
        if self.ok or not self.had_bad:
            self.bad_since = now
        self.ok = False
        self.had_bad = True

    def just_online(self, now: float) -> bool:
        """Return whether the source came back from unavailable a moment ago."""
        return (
            self.online_since is not None
            and now - self.online_since < BOOT_ZERO_IGNORE_S
        )

    def connected(
        self, now: float, timeout_s: float, silent_s: float = 0.0
    ) -> bool | None:
        """Return True, False, or None while not judged yet.

        A source that stops delivering keeps counting as connected until
        ``timeout_s`` has passed (0 = disconnected at once). ``silent_s`` > 0
        also disconnects a source that is available but has not reported for
        that long.
        """
        if self.ok:
            silent = (
                silent_s > 0
                and self.last_ok is not None
                and now - self.last_ok > silent_s
            )
            return not silent
        if timeout_s <= 0:
            if self.last_ok is None and now - self.started < STARTUP_GRACE_S:
                return None
            return False
        if now - self.bad_since > timeout_s:
            return False
        return None if self.last_ok is None else True


def _combine(states: list[bool | None]) -> bool | None:
    """Return False if any is False, True if all are True, else None."""
    if any(state is False for state in states):
        return False
    if all(state is True for state in states):
        return True
    return None


def writable_fan(value: str | None, turbo_available: bool = True) -> str | None:
    """Return a fan speed that can be written back, else ``None``.

    Night and Standby are reported but cannot be written; Turbo only can when
    the unit allows it.
    """
    if value == "Turbo" and not turbo_available:
        return None
    return value if value in WRITABLE_FAN_SPEEDS else None


def _confirms(
    unit: UnitState, mode: str | None, fan: str | None, hum: str | None
) -> bool:
    """Return whether the unit's status shows the wanted state."""
    if mode is None or unit.mode != mode:
        return False
    if (
        fan in WRITABLE_FAN_SPEEDS
        and mode_allows_setting(mode, "fan_speed")
        and unit.fan_speed != fan
    ):
        return False
    return not (
        hum is not None
        and mode_allows_setting(mode, "humidity_level")
        and unit.humidity_level != hum
    )


@dataclass(slots=True)
class _Flags:
    radon_value_alarm: bool = False
    radon_signal_alarm: bool = False
    dew_block: bool = False
    fallback: bool = False
    blind_since: float | None = None
    radon_values: dict[str, float] = field(default_factory=dict)


class NeuraCellController:
    """Radon protection with priority, dew-point block, fallback and restore."""

    def __init__(self, config: NeuraCellConfig, now: float) -> None:
        """Create a controller that started at ``now``."""
        self.config = config
        self._started = now
        self._flags = _Flags()
        self._radon_watches = {
            source: SourceWatch(now) for source in config.radon_sources
        }
        self._alarm_watch = (
            SourceWatch(now) if config.radon_alarm_source is not None else None
        )
        self._dew_watches: dict[str, SourceWatch] = {}
        self._dew_values: dict[str, Any] = {}
        if config.dew_source == SOURCE_COMPUTED:
            for key in COMPUTED_KEYS:
                self._dew_watches[key] = SourceWatch(now)
        elif config.dew_source in (SOURCE_BLOCK, SOURCE_CONTROLLER):
            self._dew_watches[config.dew_source] = SourceWatch(now)
        self._decision: bool | None = None
        self.holds: dict[str, Hold] = {}
        self.dirty = False
        self.gave_up: set[str] = set()
        """Units whose restore was not confirmed after all retries."""
        self.indoor_dew_point: float | None = None
        self.outdoor_dew_point: float | None = None

    # ------------------------------------------------------------------
    # Inputs
    # ------------------------------------------------------------------

    def update_radon_value(self, source: str, value: float | None, now: float) -> None:
        """Feed one numeric radon reading (None = unavailable or not a number)."""
        watch = self._radon_watches.get(source)
        if watch is None:
            return
        watch.update(value is not None, now)
        values = self._flags.radon_values
        if value is None or (value == 0 and watch.just_online(now)):
            values.pop(source, None)
        else:
            values[source] = value
        self._evaluate_radon(now)

    def update_radon_alarm(self, on: bool | None, now: float) -> None:
        """Feed the explicit radon alarm (None = unavailable)."""
        if self._alarm_watch is None:
            return
        self._alarm_watch.update(on is not None, now)
        if on is not None:
            self._flags.radon_signal_alarm = on

    def update_dew_input(self, key: str, value: Any, now: float) -> None:
        """Feed one dew-point input: a bool for block/controller, else a number."""
        watch = self._dew_watches.get(key)
        if watch is None:
            return
        watch.update(value is not None, now)
        if value is None:
            self._dew_values.pop(key, None)
        else:
            self._dew_values[key] = value

    # ------------------------------------------------------------------
    # Derived state
    # ------------------------------------------------------------------

    @property
    def radon_active(self) -> bool:
        """Return whether radon protection holds the units."""
        return self._flags.radon_value_alarm or self._flags.radon_signal_alarm

    @property
    def radon_value_alarm(self) -> bool:
        """Return whether the radon value alone calls for protection."""
        return self._flags.radon_value_alarm

    @property
    def radon_signal_alarm(self) -> bool:
        """Return whether the explicit radon alarm calls for protection."""
        return self._flags.radon_signal_alarm

    @property
    def dew_block(self) -> bool:
        """Return whether the dew-point block is on."""
        return self._flags.dew_block

    @property
    def fallback(self) -> bool:
        """Return whether the fallback ventilation runs."""
        return self._flags.fallback

    @property
    def radon_level(self) -> float | None:
        """Return the highest current radon value, or None."""
        values = self._flags.radon_values
        return max(values.values()) if values else None

    def radon_connected(self, now: float) -> bool | None:
        """Return whether the radon meter counts as connected."""
        states: list[bool | None] = [
            watch.connected(
                now,
                self.config.radon_timeout_min * 60,
                self.config.radon_timeout_min * 60,
            )
            for watch in self._radon_watches.values()
        ]
        if self._alarm_watch is not None:
            states.append(
                self._alarm_watch.connected(now, self.config.radon_timeout_min * 60)
            )
        if not states:
            return None
        if any(state is True for state in states):
            return True
        return _combine(states)

    def dew_connected(self, now: float) -> bool | None:
        """Return whether the dew-point source counts as connected."""
        if not self._dew_watches:
            return None
        timeout = self.config.dew_timeout_min * 60
        return _combine([w.connected(now, timeout) for w in self._dew_watches.values()])

    def _source_missing(self, now: float) -> bool:
        """Return whether a meter that reported before is only briefly unavailable.

        The alarm must not end on the low reading of another meter while the one
        that may read high is out; once that one counts as disconnected it no
        longer holds the alarm.
        """
        timeout = self.config.radon_timeout_min * 60
        return any(
            watch.last_ok is not None
            and not watch.ok
            and watch.connected(now, timeout) is not False
            for watch in self._radon_watches.values()
        )

    def _evaluate_radon(self, now: float) -> None:
        cfg = self.config
        level = self.radon_level
        if level is None:
            return
        # A hysteresis of the threshold or more would never end the protection.
        clear_at = cfg.radon_threshold - min(
            cfg.radon_hysteresis, max(cfg.radon_threshold - 1, 0.0)
        )
        if not self._flags.radon_value_alarm and level >= cfg.radon_threshold:
            LOGGER.warning(
                "Radon %.0f Bq/m3 reached the threshold: protection on", level
            )
            self._flags.radon_value_alarm = True
        elif (
            self._flags.radon_value_alarm
            and (level <= clear_at if cfg.radon_hysteresis > 0 else level < clear_at)
            and not self._source_missing(now)
        ):
            LOGGER.warning("Radon %.0f Bq/m3 is back to safe: protection off", level)
            self._flags.radon_value_alarm = False

    def _decide_dew(self) -> bool | None:
        """Return the block decision of the source, or None without a usable one."""
        cfg = self.config
        values = self._dew_values
        if cfg.dew_source == SOURCE_BLOCK:
            value = values.get(SOURCE_BLOCK)
            return None if value is None else bool(value)
        if cfg.dew_source == SOURCE_CONTROLLER:
            value = values.get(SOURCE_CONTROLLER)
            return None if value is None else not bool(value)
        self.indoor_dew_point = dew_point(
            values.get("indoor_t"), values.get("indoor_h")
        )
        self.outdoor_dew_point = dew_point(
            values.get("outdoor_t"), values.get("outdoor_h")
        )
        indoor, outdoor = self.indoor_dew_point, self.outdoor_dew_point
        if indoor is None or outdoor is None:
            return None
        if outdoor >= indoor - cfg.dew_margin:
            return True
        if outdoor <= indoor - cfg.dew_margin - cfg.dew_hysteresis:
            return False
        return self._flags.dew_block

    def evaluate(self, now: float) -> None:
        """Recompute the dew-point block and the fallback; call before planning."""
        self._evaluate_radon(now)
        cfg = self.config
        if cfg.dew_configured:
            decision = self._decide_dew()
            connected = self.dew_connected(now)
            if connected is False and decision is None:
                if cfg.dew_lost_action == LOST_RELEASE:
                    self._flags.dew_block = False
                elif cfg.dew_lost_action == LOST_BLOCK:
                    self._flags.dew_block = True
            elif decision is not None:
                self._flags.dew_block = decision
        else:
            self._flags.dew_block = False
        self._evaluate_fallback(now)

    def _radon_watching(self, now: float) -> bool:
        return self.radon_connected(now) is True

    def _evaluate_fallback(self, now: float) -> None:
        cfg = self.config
        flags = self._flags
        limit = cfg.dew_fallback_timeout_min * 60
        dew_conn = self.dew_connected(now)
        radon_ok = self._radon_watching(now)
        if flags.fallback:
            if (
                limit <= 0
                or not flags.dew_block
                or self.radon_active
                or dew_conn is True
                or (radon_ok and self.radon_level is not None)
            ):
                flags.fallback = False
                flags.blind_since = None
                LOGGER.warning("Fallback ventilation ended")
            return
        blind = (
            limit > 0
            and flags.dew_block
            and not self.radon_active
            and dew_conn is False
            and not radon_ok
        )
        if not blind:
            flags.blind_since = None
            return
        if flags.blind_since is None:
            flags.blind_since = now
            return
        if now - flags.blind_since >= limit:
            flags.fallback = True
            LOGGER.warning(
                "Fallback ventilation: no source reported for %.0f min while the "
                "dew-point block holds the units off",
                cfg.dew_fallback_timeout_min,
            )

    # ------------------------------------------------------------------
    # Planning
    # ------------------------------------------------------------------

    def _applies(self, serial: str) -> bool:
        """Return whether the dew-point block applies to this unit."""
        selected = self.config.dew_block_serials
        return not selected or serial in selected

    def _target(self, serial: str, hold: Hold) -> Target | None:
        """Return the protection state a unit should be in, or None."""
        flags = self._flags
        if self.radon_active:
            return Target(RADON_MODE, self.config.radon_fan, hold.humidity_level)
        if flags.dew_block and self._applies(serial):
            if flags.fallback:
                return Target(
                    FALLBACK_MODE, self.config.dew_fallback_fan, hold.humidity_level
                )
            return Target(BLOCK_MODE, hold.fan_speed, hold.humidity_level)
        return None

    @staticmethod
    def _baseline(unit: UnitState) -> Hold:
        mode = unit.mode
        if mode == TIMED_MODE and unit.last_mode not in (None, TIMED_MODE):
            # The timed extraction ends by itself and returns to this mode.
            mode = unit.last_mode
        return Hold(
            mode,
            writable_fan(unit.fan_speed, unit.turbo_available),
            unit.humidity_level,
        )

    def _protected(self, serial: str, unit: UnitState, hold: Hold) -> bool:
        """Return whether a unit loaded from disk still is in the state we set."""
        applied = hold.applied
        if applied is not None:
            return unit.mode == applied.mode
        return unit.mode in (RADON_MODE, BLOCK_MODE, FALLBACK_MODE)

    def plan(
        self, now: float, units: Mapping[str, UnitState], *, fresh: bool = True
    ) -> list[Command]:
        """Evaluate the inputs and return the writes that are due now.

        ``fresh`` says that the unit states come from a real status (a poll or a
        read-back) and not from the values a command wrote optimistically.
        """
        self.evaluate(now)
        commands: list[Command] = []
        for serial, unit in units.items():
            hold = self.holds.get(serial)
            if hold is None:
                if not (
                    self.radon_active
                    or (self._flags.dew_block and self._applies(serial))
                ):
                    continue
                hold = self._baseline(unit)
                self.holds[serial] = hold
                self.dirty = True
            target = self._target(serial, hold)
            if target is not None:
                command = self._protect(serial, unit, hold, target, now, fresh)
            else:
                command = self._restore(serial, unit, hold, now, fresh)
            if command is not None:
                commands.append(command)
        return commands

    @staticmethod
    def _due(
        hold: Hold, now: float, wanted: Target, interval: float = RETRY_INTERVAL_S
    ) -> bool:
        """Return whether a send is due: a new target at once, a retry spaced."""
        return (
            hold.last_send is None
            or hold.last_target != wanted
            or now - hold.last_send >= interval
        )

    def _protect(
        self,
        serial: str,
        unit: UnitState,
        hold: Hold,
        target: Target,
        now: float,
        fresh: bool,
    ) -> Command | None:
        if hold.restoring:
            hold.restoring = False
            hold.attempts = 0
        hold.from_disk = False
        if hold.last_target not in (None, target):
            hold.attempts = 0
        if _confirms(unit, target.mode, target.fan_speed, target.humidity_level):
            if hold.unverified and not fresh:
                return None
            hold.unverified = False
            hold.attempts = 0
            if hold.applied != target:
                hold.applied = target
                self.dirty = True
            return None
        interval = (
            RETRY_INTERVAL_S if hold.attempts <= MAX_RETRIES else SLOW_RETRY_INTERVAL_S
        )
        if not self._due(hold, now, target, interval):
            return None
        return Command(
            serial, KIND_PROTECT, target.mode, target.fan_speed, target.humidity_level
        )

    def _drop(self, serial: str) -> None:
        self.holds.pop(serial, None)
        self.dirty = True

    def _restore(
        self, serial: str, unit: UnitState, hold: Hold, now: float, fresh: bool
    ) -> Command | None:
        if hold.from_disk:
            if now - self._started < STARTUP_GRACE_S:
                return None
            if not self._protected(serial, unit, hold):
                LOGGER.info(
                    "Unit changed while Home Assistant was down; baseline dropped"
                )
                self._drop(serial)
                return None
        hold.from_disk = False
        if not hold.restoring:
            hold.restoring = True
            hold.attempts = 0
            hold.last_send = None
            self.dirty = True
        if hold.mode is None or _confirms(
            unit, hold.mode, hold.fan_speed, hold.humidity_level
        ):
            if hold.unverified and not fresh:
                return None
            self._drop(serial)
            return None
        wanted = Target(hold.mode, hold.fan_speed, hold.humidity_level)
        if not self._due(hold, now, wanted):
            return None
        if hold.attempts > MAX_RETRIES:
            LOGGER.warning(
                "Restore of a unit was not confirmed after %d retries", MAX_RETRIES
            )
            self.gave_up.add(serial)
            self._drop(serial)
            return None
        return Command(
            serial, KIND_RESTORE, hold.mode, hold.fan_speed, hold.humidity_level
        )

    def command_done(
        self, command: Command, now: float, *, ok: bool, confirmed: bool = True
    ) -> None:
        """Record that a command was sent (or failed) so retries are spaced.

        ``confirmed`` tells that a read-back showed the written values; if not,
        the units' status is only believed after the next real status.
        """
        hold = self.holds.get(command.serial)
        if hold is None:
            return
        hold.last_send = now
        hold.last_target = Target(
            command.mode, command.fan_speed, command.humidity_level
        )
        hold.unverified = ok and not confirmed
        hold.attempts += 1
        if ok and command.kind == KIND_PROTECT:
            hold.applied = Target(
                command.mode, command.fan_speed, command.humidity_level
            )
            self.dirty = True

    def defer_write(self, serial: str, fields: Mapping[str, Any]) -> bool:
        """Hold a user's mode change back while protection holds the unit.

        The values replace the baseline, so they are applied when protection
        clears. Returns whether the write was deferred.
        """
        hold = self.holds.get(serial)
        if hold is None:
            return False
        for name in ("mode", "fan_speed", "humidity_level"):
            value = fields.get("operating_mode" if name == "mode" else name)
            if name == "fan_speed":
                value = writable_fan(value)
            if value is not None:
                setattr(hold, name, value)
        hold.deferred = True
        hold.attempts = 0
        self.dirty = True
        return True

    def held_baseline(self, serial: str) -> dict[str, str | None] | None:
        """Return the state a held unit returns to, or None when it is not held."""
        hold = self.holds.get(serial)
        if hold is None:
            return None
        return {
            "operating_mode": hold.mode,
            "fan_speed": hold.fan_speed,
            "humidity_level": hold.humidity_level,
        }

    def held(self, serial: str) -> bool:
        """Return whether protection holds this unit (or is restoring it)."""
        return serial in self.holds

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def snapshot(self, epoch: float) -> dict[str, Any]:
        """Return the baselines for storage; ``epoch`` refreshes their age."""
        holds: dict[str, Any] = {}
        for serial, hold in self.holds.items():
            applied = hold.applied
            holds[serial] = {
                "mode": hold.mode,
                "fan_speed": hold.fan_speed,
                "humidity_level": hold.humidity_level,
                "saved_at": epoch,
                "applied": (
                    None
                    if applied is None
                    else [applied.mode, applied.fan_speed, applied.humidity_level]
                ),
            }
        self.dirty = False
        return {"version": 1, "holds": holds}

    def load(self, data: object, epoch: float) -> int:
        """Load stored baselines; stale or malformed entries are ignored."""
        if not isinstance(data, dict):
            return 0
        stored = data.get("holds")
        if not isinstance(stored, dict):
            return 0
        loaded = 0
        for serial, raw in stored.items():
            if not isinstance(serial, str) or not isinstance(raw, dict):
                continue
            saved_at = raw.get("saved_at")
            if (
                not isinstance(saved_at, int | float)
                or epoch - saved_at > BASELINE_MAX_AGE_S
            ):
                continue
            fields = [raw.get(n) for n in ("mode", "fan_speed", "humidity_level")]
            if any(not (value is None or isinstance(value, str)) for value in fields):
                continue
            applied: Target | None = None
            raw_applied = raw.get("applied")
            if (
                isinstance(raw_applied, list)
                and len(raw_applied) == 3
                and isinstance(raw_applied[0], str)
                and all(v is None or isinstance(v, str) for v in raw_applied[1:])
            ):
                applied = Target(raw_applied[0], raw_applied[1], raw_applied[2])
            self.holds[serial] = Hold(
                fields[0],
                writable_fan(fields[1]),
                fields[2],
                applied=applied,
                from_disk=True,
            )
            loaded += 1
        return loaded
