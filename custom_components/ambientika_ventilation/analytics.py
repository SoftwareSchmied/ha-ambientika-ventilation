"""Derived-data engine ("Datenausbau", plan F4-F13, F16-F19).

Pure Python, no Home Assistant dependency. The engine turns the resolved
datapoints of each unit into derived values: runtimes, air volume, estimated
power and energy, recovered heat, humidity physics, filter prediction, hidden
automatic actions, measurement validity, alarm durations and command latency.

Usage (see docs/DERIVED_DATA.md for the full contract)::

    engine = AnalyticsEngine(AnalyticsConfig(room_volumes={"SN1": 30.0}))
    engine.import_state(stored)                       # once, at start

    snap = snapshot_from_values(
        {key: hub.resolve(serial, key).value for key in SNAPSHOT_KEYS},
        zone="zone-1",
        reversals=local_zone_state.reversals,         # optional
    )
    derived = engine.update(serial, snap, now=monotonic(), wall=dt_util.now(),
                            outdoor=weather.current(monotonic()))
    for key, value in derived.changed.items(): ...    # publish only these

``now`` is a monotonic clock in seconds, ``wall`` a timezone-aware local
datetime (day boundaries and timestamps). Integration is strictly live: the
time between two updates is credited to the *previous* state (zero-order hold)
and gaps longer than ``max_gap_s`` are not credited, so a Home Assistant
outage never produces phantom hours.
"""

from __future__ import annotations

import math
import statistics
from collections import deque
from collections.abc import Hashable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, time, timedelta
from types import MappingProxyType
from typing import Any, Final

from . import psychrometrics as psy
from .analytics_descriptions import (
    AIR_QUALITY_INDEX,
    BY_KEY,
    DIRECTIONS,
    MODE_SLUGS,
    SCOPE_KEYS,
    STAGES,
)
from .smoothing import MAX_AGE_S, MAX_GAP_POLLS, WindowMean
from .weather_input import (
    DEFAULT_HUMIDIFY_MARGIN,
    OutdoorConditions,
    drying_potential,
    would_humidify,
)

ALARM_RESTORE_GAP_S: Final = 900.0
PREDICTION_MAX_S: Final = 10 * 365.25 * 86400.0
"""A filter prediction further away than this is not shown."""
"""A running alarm keeps its start over a restart shorter than this."""
STATE_VERSION: Final = 2
"""Store format. 2 added the scope totals; version 1 is still read (the totals
then start from the sum of the unit counters, as they were shown before)."""
READABLE_VERSIONS: Final = (1, 2)
SCOPE_GRACE_DAYS: Final = 7
"""How long a unit that left a scope (or a scope without units) is remembered."""

SNAPSHOT_KEYS: Final = (
    "power",
    "running",
    "physical_stage",
    "direction",
    "coupling",
    "operating_mode",
    "fan_speed",
    "humidity_level",
    "temperature",
    "humidity",
    "air_quality",
    "filter_status",
    "night_alarm",
    "humidity_alarm",
)
"""Datapoint keys the lead resolves for :func:`snapshot_from_values`."""

DEFAULT_AIRFLOW: Final = MappingProxyType(
    {"night": 10.0, "low": 20.0, "medium": 40.0, "high": 60.0, "turbo": 60.0}
)
"""m3/h per unit (manual p.30; DIBt confirms within 5 %). Turbo: unpublished."""
DEFAULT_POWER: Final = MappingProxyType(
    {"night": 3.9, "low": 4.2, "medium": 5.5, "high": 6.7, "turbo": 6.7}
)
"""W per unit (manual p.30). Turbo: unpublished, treated as high."""
DEFAULT_HEAT_ETA: Final = MappingProxyType(
    {"night": 0.92, "low": 0.918, "medium": 0.808, "high": 0.729, "turbo": 0.729}
)
"""Temperature ratio (DIBt 7 deg C outdoor); night is extrapolated."""
DEFAULT_MOISTURE_ETA: Final = MappingProxyType(
    {"night": None, "low": 0.58, "medium": 0.475, "high": 0.383, "turbo": 0.383}
)
"""Moisture recovery (DIBt App. G2); not published for night."""
DEFAULT_SETPOINTS: Final = MappingProxyType(
    {"Dry": 40.0, "Normal": 60.0, "Moist": 75.0}
)

FAN_SPEED_STAGES: Final = MappingProxyType(
    {
        "Night": "night",
        "Low": "low",
        "Medium": "medium",
        "High": "high",
        "Turbo": "turbo",
    }
)
CYCLIC_MODES: Final = frozenset({"ManualHeatRecovery", "Night", "AwayHome"})
"""Modes that always alternate direction (heat recovery)."""
CYCLIC_WHEN_DRY_MODES: Final = frozenset({"Smart", "Auto"})
"""Alternate unless a humidity alarm switches them to constant exhaust."""

MOVING_PHASES: Final = frozenset({"exhaust", "intake", "reversing", "running"})
HALF_CYCLE_S: Final = 70.0
CYCLE_DUTY: Final = 60.0 / 70.0
"""Moving share of a half cycle (about 10 s of 70 s stand still)."""
REVERSAL_HOLD_S: Final = 20.0
"""A stop of the fan up to this long after a moving phase is a reversal pause:
the instantaneous values keep the moving figures (the pause is about 10 s)."""
FLOW_PATTERN_S: Final = 150.0
"""Constant direction longer than two half cycles means a flow mode."""
DEFAULT_AVERAGE_WINDOW_S: Final = 30 * 60.0
COMFORT_BANDS: Final = ((30.0, "too_dry"), (40.0, "dry"))
FILTER_USAGE_DAYS: Final = 7
USAGE_KEEP_DAYS: Final = 14
LATENCY_WINDOW: Final = 20
HALF_CYCLE_WINDOW: Final = 20


@dataclass(frozen=True, slots=True)
class UnitAveraging:
    """Per-unit overrides of the averaging; ``None`` keeps the global value."""

    window_s: float | None = None
    humidity_hysteresis: float | None = None
    temperature_hysteresis: float | None = None


@dataclass(frozen=True, slots=True)
class AnalyticsConfig:
    """Tunable model parameters; defaults are the measured/datasheet figures."""

    airflow: Mapping[str, float] = DEFAULT_AIRFLOW
    power_w: Mapping[str, float] = DEFAULT_POWER
    heat_eta: Mapping[str, float] = DEFAULT_HEAT_ETA
    moisture_eta: Mapping[str, float | None] = DEFAULT_MOISTURE_ETA
    standby_w: float = 0.5
    """Assumption (unpublished); calibrate with a measuring plug."""
    power_scale: float = 1.0
    """Calibration factor applied to the per-stage power."""
    room_volumes: Mapping[str, float] = field(default_factory=dict)
    """Serial -> room volume in m3 served by that unit (air change rate)."""
    settle_s: float = 300.0
    """Seconds of continuous ventilation before temperature/humidity count as
    room values (the sensor first reads the duct air)."""
    hold_max_age_s: float = 12 * 3600.0
    """Last-valid readings older than this are not used for derivations."""
    filter_limit_h: float = 3000.0
    filter_basis: str = "operating"
    """``operating`` (fan moving air) or ``on_time`` (powered on)."""
    max_gap_s: float = 300.0
    humidify_margin: float = DEFAULT_HUMIDIFY_MARGIN
    supply_share: float = 0.5
    """Share of time a unit supplies fresh air in heat recovery operation."""
    away_setpoint: float = 60.0
    timed_exhaust_s: float = 1200.0
    damper_open_s: float = 40.0
    damper_close_s: float = 300.0
    command_timeout_s: float = 60.0
    setpoints: Mapping[str, float] = DEFAULT_SETPOINTS
    average_window_s: float = DEFAULT_AVERAGE_WINDOW_S
    """Window of the averaged temperature and humidity."""
    temperature_avg_hysteresis: float = 0.0
    humidity_avg_hysteresis: float = 0.0
    averaging: Mapping[str, UnitAveraging] = field(default_factory=dict)
    """Serial -> per-unit overrides of window and hysteresis."""
    poll_interval_s: float = 60.0
    """Poll interval; the average bridges at most two of them."""


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Resolved datapoint values of one unit at one moment (plain values)."""

    power: bool | None = None
    running: bool | None = None
    physical_stage: str | None = None
    direction: str | None = None
    coupling: str | None = None
    operating_mode: str | None = None
    fan_speed: str | None = None
    humidity_level: str | None = None
    temperature: float | None = None
    humidity: float | None = None
    air_quality: str | None = None
    filter_status: str | None = None
    night_alarm: bool | None = None
    humidity_alarm: bool | None = None
    reversals: int | None = None
    """Optional ``LocalZoneState.reversals`` of the unit's zone."""
    zone: str | None = None
    """Zone key for zone totals."""
    house: str | None = None
    """House key for house totals (None: only the all-units total exists)."""
    readings_held: bool = False
    """A temperature or humidity shown is a stand-in for a held-back reading."""


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return None if text.lower() in ("unknown", "unavailable", "none", "") else text


def _flag(value: Any) -> bool | None:
    return None if value is None else bool(value)


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def snapshot_from_values(
    values: Mapping[str, Any],
    *,
    zone: str | None = None,
    reversals: int | None = None,
    house: str | None = None,
    readings_held: bool = False,
) -> Snapshot:
    """Build a :class:`Snapshot` from ``{key: ResolvedValue.value}``.

    Enums (``Direction``, ``Coupling``, ``LocalSpeed``) are normalised to their
    string value; ``unknown`` and unavailable values become None.
    """
    return Snapshot(
        power=_flag(values.get("power")),
        running=_flag(values.get("running")),
        physical_stage=_text(values.get("physical_stage")),
        direction=_text(values.get("direction")),
        coupling=_text(values.get("coupling")),
        operating_mode=_text(values.get("operating_mode")),
        fan_speed=_text(values.get("fan_speed")),
        humidity_level=_text(values.get("humidity_level")),
        temperature=_number(values.get("temperature")),
        humidity=_number(values.get("humidity")),
        air_quality=_text(values.get("air_quality")),
        filter_status=_text(values.get("filter_status")),
        night_alarm=_flag(values.get("night_alarm")),
        humidity_alarm=_flag(values.get("humidity_alarm")),
        reversals=reversals,
        zone=zone,
        house=house,
        readings_held=readings_held,
    )


@dataclass(frozen=True, slots=True)
class Derived:
    """Result of an update: all values, and those the recorder budget lets through."""

    values: dict[str, Any]
    changed: dict[str, Any]


def effective_stage(snap: Snapshot) -> str | None:
    """Return the fan stage: UDP stage first, then mode Night, then fan speed."""
    if snap.physical_stage in STAGES:
        return snap.physical_stage
    if snap.operating_mode == "Night":
        return "night"
    if snap.fan_speed is None:
        return None
    return FAN_SPEED_STAGES.get(snap.fan_speed)


def is_cyclic(snap: Snapshot) -> bool:
    """Return whether the unit alternates direction (heat recovery operation)."""
    if snap.coupling == "opposite":
        return True
    if snap.coupling in ("same", "idle"):
        return False
    mode = snap.operating_mode
    if mode in CYCLIC_MODES:
        return True
    return mode in CYCLIC_WHEN_DRY_MODES and not snap.humidity_alarm


def ventilation_phase(snap: Snapshot) -> str | None:
    """Return exhaust, intake, reversing, running, stopped or None (unknown).

    ``reversing``: direction stopped while the zone is coupled (the ~10 s stop
    between two half cycles). ``running``: air moves but the direction is
    unknown (cloud only).
    """
    if snap.direction in ("exhaust", "intake"):
        return snap.direction
    if snap.direction == "stopped":
        if snap.power is False or snap.coupling == "idle":
            return "stopped"
        return "reversing"
    moving = snap.running if snap.running is not None else snap.power
    if moving is None:
        return None
    return "running" if moving else "stopped"


def comfort_class(humidity: float) -> str:
    """Classify RH: <30 too_dry, <40 dry, <=60 ok, <=70 humid, else too_humid."""
    for limit, name in COMFORT_BANDS:
        if humidity < limit:
            return name
    if humidity <= 60.0:
        return "comfortable"
    return "humid" if humidity <= 70.0 else "too_humid"


@dataclass(slots=True)
class _Moment:
    """Derived state held until the next update (what time is credited to)."""

    phase: str | None = None
    ventilating: bool | None = None
    power_on: bool | None = None
    mode: str | None = None
    stage: str | None = None
    direction: str | None = None
    flow_fraction: float = 0.0
    airflow: float | None = None
    fresh: float | None = None
    power_w: float | None = None
    recovered_w: float | None = None
    loss_w: float | None = None
    moisture_gh: float | None = None
    humidity_alarm: bool = False
    night_alarm: bool = False


@dataclass(slots=True)
class _Command:
    sent: float
    confirmed: bool = False
    sources: set[str] = field(default_factory=set)


@dataclass(slots=True)
class _Device:
    zone: str | None = None
    house: str | None = None
    # runtimes (seconds)
    operating_s: float = 0.0
    on_s: float = 0.0
    mode_s: dict[str, float] = field(default_factory=dict)
    stage_s: dict[str, float] = field(default_factory=dict)
    direction_s: dict[str, float] = field(default_factory=dict)
    reversals: int = 0
    # accumulators
    volume_m3: float = 0.0
    energy_kwh: float = 0.0
    recovered_kwh: float = 0.0
    loss_kwh: float = 0.0
    # alarms
    humidity_alarm_s: float = 0.0
    night_alarm_s: float = 0.0
    humidity_today_s: float = 0.0
    night_today_s: float = 0.0
    today_op_s: float = 0.0
    today: str | None = None
    # filter
    filter_s: float = 0.0
    filter_status: str | None = None
    filter_reset: datetime | None = None
    tracking_since: datetime | None = None
    filter_medium_s: float | None = None
    filter_bad_s: float | None = None
    usage: dict[str, float] = field(default_factory=dict)
    # held measurement
    held_temperature: float | None = None
    held_humidity: float | None = None
    held_at: datetime | None = None
    held_temperature_at: datetime | None = None
    held_humidity_at: datetime | None = None
    avg_temperature: WindowMean = field(default_factory=WindowMean)
    avg_humidity: WindowMean = field(default_factory=WindowMean)
    avg_last: dict[str, tuple[float, datetime]] = field(default_factory=dict)
    """Last live mean per quantity and when it was computed (held afterwards)."""
    timed_started: datetime | None = None
    # command statistics
    cmd_sent: int = 0
    cmd_confirmed: int = 0
    cmd_unconfirmed: int = 0
    cmd_rejected: int = 0
    # live-only state (not persisted)
    moment: _Moment | None = None
    last_now: float | None = None
    last_wall: datetime | None = None
    vent_since: float | None = None
    stop_since: float | None = None
    damper_open_since: float | None = None
    hum_alarm_since: float | None = None
    night_alarm_since: float | None = None
    hum_alarm_wall: datetime | None = None
    night_alarm_wall: datetime | None = None
    """Wall clock start of a running alarm (the monotonic one is lost on restart)."""
    alarm_restore: tuple[datetime | None, datetime | None, datetime | None] | None = (
        None
    )
    """Stored (humidity start, night start, saved at), applied by the first update."""
    alarm_unconfirmed: dict[str, float] = field(default_factory=dict)
    """Restored alarm starts the unit has not confirmed yet, with their deadline."""
    dir_since: float | None = None
    last_dir: str | None = None
    last_moving_dir: str | None = None
    last_moving: _Moment | None = None
    last_reversal: float | None = None
    ext_reversals: int | None = None
    half_cycles: deque[float] = field(
        default_factory=lambda: deque(maxlen=HALF_CYCLE_WINDOW)
    )
    pending: dict[Hashable, _Command] = field(default_factory=dict)
    latencies: deque[float] = field(
        default_factory=lambda: deque(maxlen=LATENCY_WINDOW)
    )
    latency_last: float | None = None
    latency_cloud: float | None = None
    latency_local: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)


_COUNTERS: Final = ("energy_kwh", "volume_m3", "recovered_kwh")
"""Unit counters the zone and house totals accumulate."""


@dataclass(slots=True)
class _Member:
    """What a scope last saw of one of its units."""

    base: dict[str, float]
    away: bool = False
    gone: bool = False
    seen: datetime | None = None


@dataclass(slots=True)
class _Scope:
    """Zone or house totals, accumulated from the increments of the units."""

    totals: dict[str, float] = field(default_factory=dict)
    members: dict[str, _Member] = field(default_factory=dict)
    seen: datetime | None = None


def _differs(key: str, value: Any, last: Any) -> bool:
    desc = BY_KEY[key]
    if isinstance(value, bool) or isinstance(last, bool):
        return bool(value != last)
    if isinstance(value, datetime) and isinstance(last, datetime):
        seconds = abs((value - last).total_seconds())
        return seconds >= desc.min_change - 1e-9 if desc.min_change > 0 else seconds > 0
    if isinstance(value, int | float) and isinstance(last, int | float):
        diff = abs(value - last)
        return diff >= desc.min_change - 1e-9 if desc.min_change > 0 else diff > 0
    return bool(value != last)


def _round(key: str, value: Any) -> Any:
    desc = BY_KEY.get(key)
    if desc is None or value is None or isinstance(value, bool):
        return value
    if isinstance(value, datetime):
        return value.replace(second=0, microsecond=0)
    if isinstance(value, int | float) and desc.precision is not None:
        return round(value) if desc.precision == 0 else round(value, desc.precision)
    return value


class _Gate:
    """Recorder budget (C6): report a value only on a meaningful change.

    A change inside the throttle window is not lost: the newest value is kept
    and written when the window ends (:meth:`flush`, run by the manager's tick)
    or by the next update, whichever comes first. The value itself is never
    smoothed.
    """

    def __init__(self) -> None:
        self._last: dict[tuple[str, str], tuple[Any, float]] = {}
        self._pending: dict[tuple[str, str], Any] = {}

    def filter(
        self, scope_id: str, values: Mapping[str, Any], now: float
    ) -> dict[str, Any]:
        changed: dict[str, Any] = {}
        for key, value in values.items():
            desc = BY_KEY.get(key)
            if desc is None:
                continue
            slot = (scope_id, key)
            record = self._last.get(slot)
            if record is None:
                write = True
            else:
                last, at = record
                if value is None or last is None:
                    write = value is not last
                else:
                    differs = _differs(key, value, last)
                    write = now - at >= desc.min_interval_s and differs
                    if differs and not write:
                        self._pending[slot] = value
                    else:
                        self._pending.pop(slot, None)
            if write:
                self._last[slot] = (value, now)
                self._pending.pop(slot, None)
                changed[key] = value
        return changed

    def flush(self, now: float, *, force: bool = False) -> dict[str, dict[str, Any]]:
        """Write the held back values whose throttle window has ended.

        ``force`` writes all of them now (a unit stopped, midnight, unload), so
        the shown value is exact.
        """
        written: dict[str, dict[str, Any]] = {}
        for slot, value in list(self._pending.items()):
            record = self._last.get(slot)
            desc = BY_KEY.get(slot[1])
            if record is None or desc is None:
                del self._pending[slot]
                continue
            last, at = record
            if not force and now - at < desc.min_interval_s:
                continue
            del self._pending[slot]
            if _differs(slot[1], value, last):
                self._last[slot] = (value, now)
                written.setdefault(slot[0], {})[slot[1]] = value
        return written

    def force(self, scope_id: str, key: str, value: Any, now: float) -> None:
        """Record that ``value`` was written regardless of the budget."""
        self._last[(scope_id, key)] = (value, now)
        self._pending.pop((scope_id, key), None)

    def forget(self, scope_id: str) -> None:
        for slot in [k for k in self._last if k[0] == scope_id]:
            del self._last[slot]
            self._pending.pop(slot, None)


def _dt(raw: Any) -> datetime | None:
    """Return a stored time, None for anything that is not a plausible aware time."""
    if not isinstance(raw, str):
        return None
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if value.tzinfo is None or not 2000 <= value.year <= 2200:
        return None
    return value


def _elapsed(later: datetime, earlier: datetime) -> float:
    """Return the seconds between two times, as real time across a clock change."""
    return (later.astimezone(UTC) - earlier.astimezone(UTC)).total_seconds()


def _before(wall: datetime, seconds: float) -> datetime:
    """Return the time ``seconds`` before ``wall``, in real time over clock changes."""
    return (wall.astimezone(UTC) - timedelta(seconds=seconds)).astimezone(wall.tzinfo)


def _fl(raw: Any) -> float:
    number = _number(raw)
    return max(number, 0.0) if number is not None else 0.0


def _fl_map(raw: Any) -> dict[str, float]:
    if not isinstance(raw, dict):
        return {}
    return {str(k): _fl(v) for k, v in raw.items()}


def _opt_fl(raw: Any) -> float | None:
    number = _number(raw)
    return None if number is None else max(number, 0.0)


def _int(raw: Any) -> int:
    number = _number(raw)
    return max(int(number), 0) if number is not None else 0


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


class AnalyticsEngine:
    """Computes derived values for all units; keeps counters across restarts."""

    def __init__(self, config: AnalyticsConfig | None = None) -> None:
        """Create an engine with the given (or default) model parameters."""
        self.config = config or AnalyticsConfig()
        self._devices: dict[str, _Device] = {}
        self._scopes: dict[str, _Scope] = {}
        self._wall: datetime | None = None
        self._partial: dict[str, frozenset[str]] = {}
        self._gate = _Gate()

    # ------------------------------------------------------------ public API

    def configure(self, config: AnalyticsConfig) -> None:
        """Replace the model parameters (options changed); counters are kept."""
        self.config = config

    @property
    def serials(self) -> tuple[str, ...]:
        """Return the units the engine holds counters for."""
        return tuple(self._devices)

    def last_valid_measurements(self) -> list[str]:
        """Return the times of the last valid measurement of each unit (ISO).

        There is no entity for this: a timestamp that moves with every valid
        reading would write a recorder row per update. Diagnostics report it.
        """
        return sorted(
            dev.held_at.isoformat()
            for dev in self._devices.values()
            if dev.held_at is not None
        )

    def forget(self, serial: str) -> None:
        """Drop a unit's live state and counters (device removed)."""
        self._devices.pop(serial, None)
        self._gate.forget(serial)

    def update(
        self,
        serial: str,
        snapshot: Snapshot,
        now: float,
        wall: datetime,
        outdoor: OutdoorConditions | None = None,
    ) -> Derived:
        """Ingest one snapshot and return the derived values of the unit.

        Call at every coordinator update, on every local direction change (for
        exact cycle statistics) and at least once per minute while a unit runs.
        """
        dev = self._devices.setdefault(serial, _Device())
        dev.zone = snapshot.zone
        dev.house = snapshot.house
        self._expire(dev, now)
        self._advance(dev, now, wall)
        self._wall = wall
        if dev.tracking_since is None:
            dev.tracking_since = wall

        phase = ventilation_phase(snapshot)
        self._track_phase(dev, snapshot, phase, now)
        settled, valid = self._validity(dev, snapshot, now, wall)
        self._events(dev, snapshot, now, wall)
        held_t, held_h = self._held(dev, wall)
        moment = self._moment(snapshot, phase, outdoor, held_t, held_h)
        shown = self._shown(dev, snapshot, phase, moment, now)
        dev.moment = moment
        dev.last_now = now
        dev.last_wall = wall

        context = self._context(phase, settled)
        raw = self._values(
            dev, snapshot, (moment, shown), (valid, context), serial, now, wall, outdoor
        )
        dev.raw = raw
        return self._finish(serial, "device", raw, now)

    def zone_values(self, zone: str, now: float) -> Derived:
        """Return the totals of one zone from the units' latest values."""
        members = {s: d for s, d in self._devices.items() if d.zone == zone}
        scope_id = f"zone:{zone}"
        raw = self._totals(scope_id, "zone", members)
        return self._finish(scope_id, "zone", raw, now)

    def house_values(
        self,
        now: float,
        outdoor: OutdoorConditions | None = None,
        house: str | None = None,
    ) -> Derived:
        """Return the house totals plus the outdoor derivations.

        ``house`` limits the totals to the units of that house; without it all
        units count (accounts with a single house).
        """
        members = {
            s: d for s, d in self._devices.items() if house is None or d.house == house
        }
        scope_id = "house" if house is None else f"house:{house}"
        raw = self._totals(scope_id, "house", members)
        raw["outdoor_dew_point"] = outdoor.dew_point if outdoor else None
        raw["outdoor_absolute_humidity"] = (
            outdoor.absolute_humidity if outdoor else None
        )
        return self._finish(scope_id, "house", raw, now)

    def reset_filter(self, serial: str, wall: datetime) -> None:
        """Mark the filter as replaced/cleaned now (own reset button)."""
        dev = self._devices.setdefault(serial, _Device())
        self._reset_filter(dev, wall)

    # --------------------------------------------------- command statistics

    def command_sent(self, serial: str, token: Hashable, now: float) -> None:
        """Record that a command left for the cloud."""
        dev = self._devices.setdefault(serial, _Device())
        self._expire(dev, now)
        dev.pending[token] = _Command(sent=now)
        dev.cmd_sent += 1

    def command_confirmed(
        self, serial: str, token: Hashable, now: float, source: str = "cloud"
    ) -> float | None:
        """Record a confirmation (``cloud`` or ``local``); return the latency in s.

        The first confirmation counts the command as confirmed; the second
        source only adds its own latency. Unknown or expired tokens return None.
        """
        dev = self._devices.setdefault(serial, _Device())
        self._expire(dev, now)
        command = dev.pending.get(token)
        if command is None or source in command.sources:
            return None
        command.sources.add(source)
        latency = max(now - command.sent, 0.0)
        if source == "local":
            dev.latency_local = latency
        else:
            dev.latency_cloud = latency
        if not command.confirmed:
            command.confirmed = True
            dev.cmd_confirmed += 1
            dev.latency_last = latency
            dev.latencies.append(latency)
        return latency

    def command_rejected(self, serial: str, token: Hashable, now: float) -> None:
        """Record a rejected command (for example HTTP 406)."""
        dev = self._devices.setdefault(serial, _Device())
        self._expire(dev, now)
        # Events are counted, never un-counted: a command that was confirmed
        # and then rejected stays in both counters (a total_increasing counter
        # must not decrease).
        dev.pending.pop(token, None)
        dev.cmd_rejected += 1

    def expire_commands(self, serial: str, now: float) -> None:
        """Count commands unconfirmed after the timeout (also run by update)."""
        dev = self._devices.get(serial)
        if dev is not None:
            self._expire(dev, now)

    def _expire(self, dev: _Device, now: float) -> None:
        timeout = self.config.command_timeout_s
        for token in [t for t, c in dev.pending.items() if now - c.sent >= timeout]:
            command = dev.pending.pop(token)
            if not command.confirmed:
                dev.cmd_unconfirmed += 1

    # ------------------------------------------------------------ persistence

    @staticmethod
    def _alarm_starts(dev: _Device) -> dict[str, Any]:
        """Return the alarm starts; before the first update the stored ones stay."""
        humidity, night, saved = (
            dev.alarm_restore
            if dev.alarm_restore is not None
            else (dev.hum_alarm_wall, dev.night_alarm_wall, dev.last_wall)
        )
        return {
            "humidity": _iso(humidity),
            "night": _iso(night),
            "saved_at": _iso(saved),
        }

    def export_state(self) -> dict[str, Any]:
        """Return the persistent counters as a JSON-serialisable dict."""
        devices: dict[str, Any] = {}
        for serial, dev in self._devices.items():
            devices[serial] = {
                "operating_s": dev.operating_s,
                "on_s": dev.on_s,
                "mode_s": dict(dev.mode_s),
                "stage_s": dict(dev.stage_s),
                "direction_s": dict(dev.direction_s),
                "reversals": dev.reversals,
                "volume_m3": dev.volume_m3,
                "energy_kwh": dev.energy_kwh,
                "recovered_kwh": dev.recovered_kwh,
                "loss_kwh": dev.loss_kwh,
                "humidity_alarm_s": dev.humidity_alarm_s,
                "night_alarm_s": dev.night_alarm_s,
                "humidity_today_s": dev.humidity_today_s,
                "night_today_s": dev.night_today_s,
                "alarm_starts": self._alarm_starts(dev),
                "today_op_s": dev.today_op_s,
                "today": dev.today,
                "filter_s": dev.filter_s,
                "filter_status": dev.filter_status,
                "filter_reset": _iso(dev.filter_reset),
                "tracking_since": _iso(dev.tracking_since),
                "filter_medium_s": dev.filter_medium_s,
                "filter_bad_s": dev.filter_bad_s,
                "usage": dict(dev.usage),
                "held": {
                    "temperature": dev.held_temperature,
                    "humidity": dev.held_humidity,
                    "at": _iso(dev.held_at),
                    "temperature_at": _iso(dev.held_temperature_at),
                    "humidity_at": _iso(dev.held_humidity_at),
                },
                "average": {
                    name: {"value": value, "at": _iso(at)}
                    for name, (value, at) in dev.avg_last.items()
                },
                "timed_started": _iso(dev.timed_started),
                "latency": {
                    "last": dev.latency_last,
                    "cloud": dev.latency_cloud,
                    "local": dev.latency_local,
                    "sum": sum(dev.latencies),
                    "count": len(dev.latencies),
                },
                "commands": {
                    "sent": dev.cmd_sent,
                    "confirmed": dev.cmd_confirmed,
                    "unconfirmed": dev.cmd_unconfirmed,
                    "rejected": dev.cmd_rejected,
                },
            }
        scopes: dict[str, Any] = {}
        for scope_id, scope in self._scopes.items():
            scopes[scope_id] = {
                "totals": dict(scope.totals),
                "seen": _iso(scope.seen),
                "members": {
                    serial: {
                        "base": dict(member.base),
                        "away": member.away,
                        "gone": member.gone,
                        "seen": _iso(member.seen),
                    }
                    for serial, member in scope.members.items()
                },
            }
        return {"version": STATE_VERSION, "devices": devices, "scopes": scopes}

    def import_state(self, data: Mapping[str, Any] | None) -> None:
        """Restore counters from :meth:`export_state`; bad data is ignored."""
        if (
            not isinstance(data, Mapping)
            or data.get("version") not in READABLE_VERSIONS
        ):
            return
        devices = data.get("devices")
        if not isinstance(devices, Mapping):
            return
        for serial, stored in devices.items():
            if isinstance(stored, Mapping):
                self._devices[str(serial)] = self._import_device(stored)
        # Version 1 has no scope totals: they start from the unit counters.
        scopes = data.get("scopes") if data.get("version") == STATE_VERSION else None
        if isinstance(scopes, Mapping):
            for scope_id, stored in scopes.items():
                if isinstance(stored, Mapping):
                    self._scopes[str(scope_id)] = self._import_scope(stored)

    @staticmethod
    def _import_scope(stored: Mapping[str, Any]) -> _Scope:
        totals = _fl_map(stored.get("totals"))
        scope = _Scope(
            totals={c: max(totals.get(c, 0.0), 0.0) for c in _COUNTERS},
            seen=_dt(stored.get("seen")),
        )
        members = stored.get("members")
        if isinstance(members, Mapping):
            for serial, raw in members.items():
                if not isinstance(raw, Mapping):
                    continue
                base = _fl_map(raw.get("base"))
                scope.members[str(serial)] = _Member(
                    {c: base.get(c, 0.0) for c in _COUNTERS},
                    away=raw.get("away") is True,
                    gone=raw.get("gone") is True,
                    seen=_dt(raw.get("seen")),
                )
        return scope

    @staticmethod
    def _import_device(stored: Mapping[str, Any]) -> _Device:
        dev = _Device()
        dev.operating_s = _fl(stored.get("operating_s"))
        dev.on_s = _fl(stored.get("on_s"))
        dev.mode_s = _fl_map(stored.get("mode_s"))
        dev.stage_s = _fl_map(stored.get("stage_s"))
        dev.direction_s = _fl_map(stored.get("direction_s"))
        dev.reversals = _int(stored.get("reversals"))
        dev.volume_m3 = _fl(stored.get("volume_m3"))
        dev.energy_kwh = _fl(stored.get("energy_kwh"))
        dev.recovered_kwh = _fl(stored.get("recovered_kwh"))
        dev.loss_kwh = _fl(stored.get("loss_kwh"))
        dev.humidity_alarm_s = _fl(stored.get("humidity_alarm_s"))
        dev.night_alarm_s = _fl(stored.get("night_alarm_s"))
        dev.humidity_today_s = _fl(stored.get("humidity_today_s"))
        dev.night_today_s = _fl(stored.get("night_today_s"))
        starts = stored.get("alarm_starts")
        if isinstance(starts, Mapping):
            # Absent in stores written before: the alarms then start fresh.
            dev.alarm_restore = (
                _dt(starts.get("humidity")),
                _dt(starts.get("night")),
                _dt(starts.get("saved_at")),
            )
        dev.today_op_s = _fl(stored.get("today_op_s"))
        today = stored.get("today")
        dev.today = today if isinstance(today, str) else None
        dev.filter_s = _fl(stored.get("filter_s"))
        status = stored.get("filter_status")
        dev.filter_status = status if isinstance(status, str) else None
        dev.filter_reset = _dt(stored.get("filter_reset"))
        dev.tracking_since = _dt(stored.get("tracking_since"))
        dev.filter_medium_s = _opt_fl(stored.get("filter_medium_s"))
        dev.filter_bad_s = _opt_fl(stored.get("filter_bad_s"))
        dev.usage = _fl_map(stored.get("usage"))
        held = stored.get("held")
        if isinstance(held, Mapping):
            dev.held_temperature = _number(held.get("temperature"))
            dev.held_humidity = _number(held.get("humidity"))
            dev.held_at = _dt(held.get("at"))
            # Stores before the separate times: both values share the one time.
            dev.held_temperature_at = _dt(held.get("temperature_at")) or (
                dev.held_at if dev.held_temperature is not None else None
            )
            dev.held_humidity_at = _dt(held.get("humidity_at")) or (
                dev.held_at if dev.held_humidity is not None else None
            )
        average = stored.get("average")
        if isinstance(average, Mapping):
            # Absent in stores written before: the means start unknown.
            for name in ("temperature", "humidity"):
                item = average.get(name)
                if not isinstance(item, Mapping):
                    continue
                value, at = _number(item.get("value")), _dt(item.get("at"))
                if value is not None and at is not None:
                    dev.avg_last[name] = (value, at)
        dev.timed_started = _dt(stored.get("timed_started"))
        latency = stored.get("latency")
        if isinstance(latency, Mapping):
            # Absent in stores written before: the latencies start unknown.
            dev.latency_last = _opt_fl(latency.get("last"))
            dev.latency_cloud = _opt_fl(latency.get("cloud"))
            dev.latency_local = _opt_fl(latency.get("local"))
            count = min(_int(latency.get("count")), LATENCY_WINDOW)
            total = _fl(latency.get("sum"))
            if count > 0:
                # The window is rebuilt from its mean: the average is exact and
                # the new latencies push the restored ones out as before.
                dev.latencies.extend([total / count] * count)
        commands = stored.get("commands")
        if isinstance(commands, Mapping):
            dev.cmd_sent = _int(commands.get("sent"))
            dev.cmd_confirmed = _int(commands.get("confirmed"))
            dev.cmd_unconfirmed = _int(commands.get("unconfirmed"))
            dev.cmd_rejected = _int(commands.get("rejected"))
        return dev

    # ------------------------------------------------------------ integration

    def _roll_day(self, dev: _Device, wall: datetime) -> None:
        today = wall.date().isoformat()
        if dev.today != today:
            dev.today = today
            dev.today_op_s = 0.0
            dev.humidity_today_s = 0.0
            dev.night_today_s = 0.0
        cutoff = (wall.date() - timedelta(days=USAGE_KEEP_DAYS)).isoformat()
        for key in [k for k in dev.usage if k < cutoff]:
            del dev.usage[key]

    def _advance(self, dev: _Device, now: float, wall: datetime) -> None:
        """Credit the time since the last update, split at local midnight.

        The part before midnight goes to the old day, the rest to the new one
        (the boundary is the local midnight, so a DST day is handled by the
        zone's own rules).
        """
        moment, last, last_wall = dev.moment, dev.last_now, dev.last_wall
        dt = 0.0
        if moment is not None and last is not None and now > last:
            dt = min(now - last, self.config.max_gap_s)
        before = 0.0
        if dt > 0 and last_wall is not None and last_wall.date() != wall.date():
            boundary = datetime.combine(wall.date(), time.min, tzinfo=wall.tzinfo)
            start = last_wall.astimezone(UTC)
            span = (wall.astimezone(UTC) - start).total_seconds()
            if span > 0:
                share = (boundary.astimezone(UTC) - start).total_seconds() / span
                before = dt * min(max(share, 0.0), 1.0)
        if before > 0 and moment is not None:
            self._credit(dev, moment, before)
        self._roll_day(dev, wall)
        if dt - before > 0 and moment is not None:
            self._credit(dev, moment, dt - before)

    def _credit(self, dev: _Device, moment: _Moment, dt: float) -> None:
        """Credit ``dt`` seconds to the state held until now."""
        today = dev.today or ""
        if moment.ventilating:
            dev.operating_s += dt
            dev.today_op_s += dt
            if moment.stage:
                dev.stage_s[moment.stage] = dev.stage_s.get(moment.stage, 0.0) + dt
        if moment.power_on:
            dev.on_s += dt
        if moment.mode and (moment.mode in dev.mode_s or len(dev.mode_s) < 32):
            # (bounded: an unknown mode string must not grow the store without end)
            dev.mode_s[moment.mode] = dev.mode_s.get(moment.mode, 0.0) + dt
        if moment.direction:
            dev.direction_s[moment.direction] = (
                dev.direction_s.get(moment.direction, 0.0) + dt
            )
        basis = (
            moment.power_on
            if self.config.filter_basis == "on_time"
            else moment.ventilating
        )
        if basis:
            dev.filter_s += dt
            dev.usage[today] = dev.usage.get(today, 0.0) + dt
        fraction = moment.flow_fraction
        if moment.airflow is not None:
            dev.volume_m3 += moment.airflow * fraction * dt / 3600.0
        if moment.power_w is not None:
            dev.energy_kwh += moment.power_w * dt / 3.6e6
        if moment.recovered_w is not None:
            dev.recovered_kwh += moment.recovered_w * fraction * dt / 3.6e6
        if moment.loss_w is not None:
            dev.loss_kwh += moment.loss_w * fraction * dt / 3.6e6
        if moment.humidity_alarm:
            dev.humidity_alarm_s += dt
            dev.humidity_today_s += dt
        if moment.night_alarm:
            dev.night_alarm_s += dt
            dev.night_today_s += dt

    # ------------------------------------------------------------ live state

    def _track_phase(
        self, dev: _Device, snap: Snapshot, phase: str | None, now: float
    ) -> None:
        moving = phase in MOVING_PHASES
        if moving:
            if dev.vent_since is None:
                dev.vent_since = now
                if dev.damper_open_since is None:
                    dev.damper_open_since = now
            dev.stop_since = None
        else:
            dev.vent_since = None
            if phase == "stopped":
                dev.damper_open_since = None
                if dev.stop_since is None:
                    dev.stop_since = now
        # first observation fixes the damper at its steady state
        if dev.last_now is None:
            if moving:
                dev.damper_open_since = now - self.config.damper_open_s
            elif phase == "stopped":
                dev.stop_since = now - self.config.damper_close_s

        direction = snap.direction
        if direction != dev.last_dir:
            dev.dir_since = now
            dev.last_dir = direction
        if direction in ("exhaust", "intake"):
            if dev.last_moving_dir is not None and direction != dev.last_moving_dir:
                if snap.reversals is None:
                    dev.reversals += 1
                if dev.last_reversal is not None:
                    interval = now - dev.last_reversal
                    if 0 < interval <= 4 * HALF_CYCLE_S:
                        dev.half_cycles.append(interval)
                dev.last_reversal = now
            dev.last_moving_dir = direction
        if snap.reversals is not None:
            if dev.ext_reversals is not None:
                delta = snap.reversals - dev.ext_reversals
                dev.reversals += delta if delta >= 0 else snap.reversals
            dev.ext_reversals = snap.reversals

    def _validity(
        self, dev: _Device, snap: Snapshot, now: float, wall: datetime
    ) -> tuple[bool, bool]:
        settled = dev.vent_since is not None and (
            now - dev.vent_since >= self.config.settle_s
        )
        has_reading = snap.temperature is not None or snap.humidity is not None
        valid = settled and has_reading
        if valid:
            if psy.plausible(snap.temperature, 0.0):
                dev.held_temperature = snap.temperature
                dev.held_temperature_at = wall
            if psy.plausible(0.0, snap.humidity):
                dev.held_humidity = snap.humidity
                dev.held_humidity_at = wall
            dev.held_at = wall
        return settled, valid

    def _held(self, dev: _Device, wall: datetime) -> tuple[float | None, float | None]:
        max_age = self.config.hold_max_age_s

        def fresh(at: datetime | None) -> bool:
            return at is not None and _elapsed(wall, at) <= max_age

        # Each value ages on its own: one that stays invalid ends after the
        # hold time even while the other one is still read.
        return (
            dev.held_temperature if fresh(dev.held_temperature_at) else None,
            dev.held_humidity if fresh(dev.held_humidity_at) else None,
        )

    def _events(self, dev: _Device, snap: Snapshot, now: float, wall: datetime) -> None:
        status = snap.filter_status
        if status is not None:
            previous = dev.filter_status
            if previous in ("Medium", "Bad") and status == "Good":
                self._reset_filter(dev, wall)
            if previous is not None:
                if status == "Medium" and dev.filter_medium_s is None:
                    dev.filter_medium_s = dev.filter_s
                if status == "Bad" and dev.filter_bad_s is None:
                    dev.filter_bad_s = dev.filter_s
            dev.filter_status = status
        self._restore_alarms(dev, snap, now, wall)
        dev.hum_alarm_since = self._episode(
            dev.hum_alarm_since, snap.humidity_alarm, now
        )
        dev.night_alarm_since = self._episode(
            dev.night_alarm_since, snap.night_alarm, now
        )
        self._drop_unconfirmed_alarms(dev, snap, now)
        dev.hum_alarm_wall = self._started(dev.hum_alarm_since, now, wall)
        dev.night_alarm_wall = self._started(dev.night_alarm_since, now, wall)
        if snap.operating_mode == "TimedExpulsion" and snap.power is not False:
            if dev.timed_started is None:
                dev.timed_started = wall
        elif snap.operating_mode is not None:
            dev.timed_started = None

    @staticmethod
    def _started(since: float | None, now: float, wall: datetime) -> datetime | None:
        if since is None:
            return None
        return _before(wall, max(now - since, 0.0))

    def _restore_alarms(
        self, dev: _Device, snap: Snapshot, now: float, wall: datetime
    ) -> None:
        """Keep the start of an alarm that was running before a restart.

        Only when the gap since the stored state is short (the alarm cannot have
        ended and begun again unseen) and the alarm is not reported as over;
        otherwise the alarm starts fresh with the first update.
        """
        restore, dev.alarm_restore = dev.alarm_restore, None
        if restore is None:
            return
        humidity, night, saved = restore
        if saved is None:
            return
        gap = _elapsed(wall, saved)
        if not 0 <= gap <= ALARM_RESTORE_GAP_S:
            return
        for start, active, since in (
            (humidity, snap.humidity_alarm, "hum_alarm_since"),
            (night, snap.night_alarm, "night_alarm_since"),
        ):
            if start is not None and active is not False:
                setattr(dev, since, now - max(_elapsed(wall, start), 0.0))
                if active is None:
                    dev.alarm_unconfirmed[since] = now + ALARM_RESTORE_GAP_S

    @staticmethod
    def _drop_unconfirmed_alarms(dev: _Device, snap: Snapshot, now: float) -> None:
        """End a restored alarm the unit never reports within the restore window."""
        for since, active in (
            ("hum_alarm_since", snap.humidity_alarm),
            ("night_alarm_since", snap.night_alarm),
        ):
            deadline = dev.alarm_unconfirmed.get(since)
            if deadline is None:
                continue
            if active is not None:
                del dev.alarm_unconfirmed[since]
            elif now >= deadline:
                del dev.alarm_unconfirmed[since]
                setattr(dev, since, None)

    @staticmethod
    def _episode(since: float | None, active: bool | None, now: float) -> float | None:
        if active:
            return now if since is None else since
        return None if active is False else since

    @staticmethod
    def _reset_filter(dev: _Device, wall: datetime) -> None:
        dev.filter_s = 0.0
        dev.filter_reset = wall
        dev.filter_medium_s = None
        dev.filter_bad_s = None

    def _moment(
        self,
        snap: Snapshot,
        phase: str | None,
        outdoor: OutdoorConditions | None,
        held_t: float | None,
        held_h: float | None,
    ) -> _Moment:
        cfg = self.config
        ventilating = None if phase is None else phase in MOVING_PHASES
        stage = effective_stage(snap)
        cyclic = is_cyclic(snap)
        moment = _Moment(
            phase=phase,
            ventilating=ventilating,
            power_on=snap.power
            if snap.power is not None
            else (True if ventilating else None),
            mode=snap.operating_mode,
            stage=stage,
            humidity_alarm=bool(snap.humidity_alarm),
            night_alarm=bool(snap.night_alarm),
        )
        if phase in ("exhaust", "intake"):
            moment.direction = phase
        elif snap.direction == "stopped":
            moment.direction = "stopped"
        if phase in ("exhaust", "intake"):
            moment.flow_fraction = 1.0
        elif phase == "running":
            moment.flow_fraction = CYCLE_DUTY if cyclic else 1.0

        if ventilating is False or phase == "reversing":
            # Stopped while coupled (start-up or the ~10 s reversal): no air moves.
            moment.airflow = 0.0
            moment.fresh = 0.0
        elif ventilating and stage is not None:
            moment.airflow = cfg.airflow.get(stage)
            if moment.airflow is not None:
                moment.fresh = moment.airflow * (cfg.supply_share if cyclic else 1.0)
        # power
        if ventilating is False or phase == "reversing":
            moment.power_w = cfg.standby_w
        elif ventilating and stage is not None and stage in cfg.power_w:
            moment.power_w = cfg.power_w[stage] * cfg.power_scale
            if phase == "running" and cyclic:
                # Cloud only: the cycle standstill is unseen, count its standby share.
                moment.power_w = (
                    CYCLE_DUTY * moment.power_w + (1.0 - CYCLE_DUTY) * cfg.standby_w
                )
        # heat and moisture need an outdoor source and a valid room reading
        if outdoor is not None and held_t is not None:
            self._heat(moment, outdoor, held_t, held_h, cyclic)
        return moment

    def _heat(
        self,
        moment: _Moment,
        outdoor: OutdoorConditions,
        held_t: float,
        held_h: float | None,
        cyclic: bool,
    ) -> None:
        if moment.ventilating is False:
            moment.recovered_w = moment.loss_w = moment.moisture_gh = 0.0
            return
        if not moment.ventilating or moment.fresh is None or moment.stage is None:
            return
        delta = held_t - outdoor.temperature
        eta = self.config.heat_eta.get(moment.stage, 0.0) if cyclic else 0.0
        if delta <= 0:
            moment.recovered_w = moment.loss_w = 0.0
        else:
            total = psy.sensible_power(moment.fresh, delta)
            moment.recovered_w = eta * total
            moment.loss_w = (1.0 - eta) * total
        eps = self.config.moisture_eta.get(moment.stage) if cyclic else None
        indoor_ah = psy.absolute_humidity(held_t, held_h)
        outdoor_ah = outdoor.absolute_humidity
        if eps is not None and indoor_ah is not None and outdoor_ah is not None:
            moment.moisture_gh = eps * moment.fresh * max(indoor_ah - outdoor_ah, 0.0)

    @staticmethod
    def _shown(
        dev: _Device, snap: Snapshot, phase: str | None, moment: _Moment, now: float
    ) -> _Moment:
        """Return the moment whose instantaneous values are published.

        The ~10 s stop between two half cycles is credited as standstill, but the
        flow, power and heat values stay at the moving figures for it: the
        recorder budget keeps one value per minute, and a pause value that won
        that race would stand for most of the next cycle.
        """
        if phase in ("exhaust", "intake", "running"):
            dev.last_moving = moment
            return moment
        previous = dev.last_moving
        if (
            phase == "reversing"
            and previous is not None
            and dev.dir_since is not None
            and now - dev.dir_since <= REVERSAL_HOLD_S
            and is_cyclic(snap)
        ):
            return replace(
                moment,
                airflow=previous.airflow,
                fresh=previous.fresh,
                power_w=previous.power_w,
                recovered_w=previous.recovered_w,
                loss_w=previous.loss_w,
                moisture_gh=previous.moisture_gh,
            )
        if phase != "reversing":
            dev.last_moving = None
        return moment

    # ------------------------------------------------------------ outputs

    def _values(
        self,
        dev: _Device,
        snap: Snapshot,
        moments: tuple[_Moment, _Moment],
        validity: tuple[bool, str],
        serial: str,
        now: float,
        wall: datetime,
        outdoor: OutdoorConditions | None,
    ) -> dict[str, Any]:
        cfg = self.config
        moment, shown = moments
        valid, context = validity
        out: dict[str, Any] = {}
        hours = 1.0 / 3600.0
        # F4
        out["operating_hours"] = dev.operating_s * hours
        out["on_hours"] = dev.on_s * hours
        out["operating_hours_today"] = dev.today_op_s * hours
        for mode, slug in MODE_SLUGS.items():
            out[f"runtime_mode_{slug}"] = dev.mode_s.get(mode, 0.0) * hours
        for stage in STAGES:
            out[f"runtime_stage_{stage}"] = dev.stage_s.get(stage, 0.0) * hours
        for direction in DIRECTIONS:
            out[f"runtime_direction_{direction}"] = (
                dev.direction_s.get(direction, 0.0) * hours
            )
        out["reversals"] = dev.reversals
        out["heat_recovery_cycles"] = dev.reversals // 2
        out["half_cycle_duration"] = (
            statistics.fmean(dev.half_cycles) if dev.half_cycles else None
        )
        # F5 / F6
        out["airflow"] = shown.airflow
        out["fresh_air_flow"] = shown.fresh
        out["air_volume"] = dev.volume_m3
        volume = cfg.room_volumes.get(serial)
        out["air_change_rate"] = (
            shown.fresh / volume if volume and shown.fresh is not None else None
        )
        out["power_estimate"] = shown.power_w
        out["energy_estimate"] = dev.energy_kwh
        # F7
        out["heat_recovered_power"] = shown.recovered_w
        out["heat_recovered_energy"] = dev.recovered_kwh
        out["ventilation_loss_power"] = shown.loss_w
        out["ventilation_loss_energy"] = dev.loss_kwh
        out["moisture_recovered"] = shown.moisture_gh
        # F8 / F12
        held_t, held_h = self._held(dev, wall)
        indoor_ah = psy.absolute_humidity(held_t, held_h)
        out["dew_point"] = psy.dew_point(held_t, held_h)
        out["absolute_humidity"] = indoor_ah
        setpoint = self._setpoint(snap)
        out["humidity_setpoint"] = setpoint
        out["humidity_setpoint_distance"] = (
            held_h - setpoint if held_h is not None and setpoint is not None else None
        )
        # Like room_humidity: the last valid reading counts up to the hold time;
        # measurement_context tells whether it is current.
        out["comfort"] = comfort_class(held_h) if held_h is not None else None
        out["room_temperature"] = held_t
        out["room_humidity"] = held_h
        out["measurement_valid"] = valid
        out["measurement_context"] = context
        out.update(self._averages(dev, snap, valid, now, wall, serial))
        potential = drying_potential(indoor_ah, outdoor)
        out["drying_potential"] = potential
        out["outdoor_humidifies"] = would_humidify(potential, cfg.humidify_margin)
        # F9
        quality = snap.air_quality
        out["air_quality_index"] = AIR_QUALITY_INDEX.get(quality) if quality else None
        out["air_quality_raw"] = quality
        # F10
        out.update(self._filter_values(dev, snap, wall))
        # F11 / F19
        out.update(self._automatics(dev, snap, moment, now, wall))
        # F17
        out.update(self._alarms(dev, now, wall))
        # F18
        out.update(self._commands(dev))
        return out

    def _averages(
        self,
        dev: _Device,
        snap: Snapshot,
        valid: bool,
        now: float,
        wall: datetime,
        serial: str,
    ) -> dict[str, Any]:
        """Feed valid room readings to the sliding means; idle ones never enter.

        When the live mean ends (the unit stopped), the last one is held up to
        ``hold_max_age_s``, flagged ``<key>_held`` with ``<key>_held_since``.
        """
        cfg = self.config
        unit = cfg.averaging.get(serial) or UnitAveraging()
        feed = valid and not snap.readings_held
        window = max(
            cfg.average_window_s if unit.window_s is None else unit.window_s, 1.0
        )
        temperature_hysteresis = (
            cfg.temperature_avg_hysteresis
            if unit.temperature_hysteresis is None
            else unit.temperature_hysteresis
        )
        humidity_hysteresis = (
            cfg.humidity_avg_hysteresis
            if unit.humidity_hysteresis is None
            else unit.humidity_hysteresis
        )
        gap = MAX_GAP_POLLS * cfg.poll_interval_s
        max_age = max(MAX_AGE_S, gap)
        temperature = (
            snap.temperature if feed and psy.plausible(snap.temperature, 0.0) else None
        )
        humidity = snap.humidity if feed and psy.plausible(0.0, snap.humidity) else None
        out: dict[str, Any] = {}
        for name, window_mean, reading, hysteresis in (
            ("temperature", dev.avg_temperature, temperature, temperature_hysteresis),
            ("humidity", dev.avg_humidity, humidity, humidity_hysteresis),
        ):
            live = window_mean.update(
                now,
                reading,
                window_s=window,
                max_gap_s=gap,
                hysteresis=hysteresis,
                max_age_s=max_age,
            )
            value, since = self._hold_mean(dev, name, live, wall)
            key = f"{name}_avg"
            out[key] = value
            out[f"{key}_held"] = None if value is None else since is not None
            out[f"{key}_held_since"] = since
        return out

    def _hold_mean(
        self, dev: _Device, name: str, live: float | None, wall: datetime
    ) -> tuple[float | None, datetime | None]:
        """Return the mean to show and, when it is held, the time it was last live."""
        if live is not None:
            dev.avg_last[name] = (live, wall)
            return live, None
        last = dev.avg_last.get(name)
        if last is None:
            return None, None
        value, at = last
        if _elapsed(wall, at) > self.config.hold_max_age_s:
            return None, None
        return value, at

    def _setpoint(self, snap: Snapshot) -> float | None:
        if snap.operating_mode == "AwayHome":
            return self.config.away_setpoint
        if snap.humidity_level is None:
            return None
        return self.config.setpoints.get(snap.humidity_level)

    @staticmethod
    def _context(phase: str | None, settled: bool) -> str:
        if phase is None:
            return "unknown"
        if phase == "stopped":
            return "stopped"
        return phase if settled else "settling"

    def _filter_values(
        self, dev: _Device, snap: Snapshot, wall: datetime
    ) -> dict[str, Any]:
        limit_s = self.config.filter_limit_h * 3600.0
        hours = dev.filter_s / 3600.0
        remaining_s = max(limit_s - dev.filter_s, 0.0)
        bad = snap.filter_status == "Bad" or dev.filter_status == "Bad"
        base = dev.filter_reset or dev.tracking_since
        predicted: datetime | None = None
        if not bad and dev.tracking_since is not None:
            predicted = self._predict(dev, wall, remaining_s)
        return {
            "filter_hours": hours,
            "filter_remaining_hours": 0.0 if bad else remaining_s / 3600.0,
            "filter_alarm_predicted": predicted,
            "filter_clean_due": base + timedelta(days=91) if base else None,
            "filter_replace_due": base + timedelta(days=730) if base else None,
            "filter_last_reset": dev.filter_reset,
            "filter_medium_hours": (
                None if dev.filter_medium_s is None else dev.filter_medium_s / 3600.0
            ),
            "filter_alarm_hours": (
                None if dev.filter_bad_s is None else dev.filter_bad_s / 3600.0
            ),
        }

    @staticmethod
    def _predict(dev: _Device, wall: datetime, remaining_s: float) -> datetime | None:
        assert dev.tracking_since is not None
        if remaining_s <= 0:
            return wall
        first = wall.date() - timedelta(days=FILTER_USAGE_DAYS - 1)
        used = sum(
            seconds for day, seconds in dev.usage.items() if first.isoformat() <= day
        )
        # The buckets start at local midnight of the first day: the usage rate is
        # their sum over the time since then (or since tracking began).
        start = max(
            dev.tracking_since,
            datetime.combine(first, time.min, tzinfo=wall.tzinfo),
        )
        covered = _elapsed(wall, start)
        if covered < 3600.0 or used <= 0:
            return None
        try:
            seconds = remaining_s / (used / covered)
            if not math.isfinite(seconds) or seconds > PREDICTION_MAX_S:
                return None
            return wall + timedelta(seconds=seconds)
        except OverflowError:
            return None

    def _automatics(
        self,
        dev: _Device,
        snap: Snapshot,
        moment: _Moment,
        now: float,
        wall: datetime,
    ) -> dict[str, Any]:
        cfg = self.config
        mode = snap.operating_mode
        ventilating = moment.ventilating
        out: dict[str, Any] = {}
        # humidity exhaust: alarm in Auto/Surveillance, constant exhaust
        if snap.humidity_alarm is None or mode is None:
            humidity_exhaust: bool | None = None
        elif snap.power is False or not (
            snap.humidity_alarm and mode in ("Auto", "Surveillance")
        ):
            humidity_exhaust = False
        elif snap.coupling is not None and snap.direction is not None:
            humidity_exhaust = snap.coupling == "same" and snap.direction == "exhaust"
        else:
            humidity_exhaust = True
        out["humidity_exhaust_active"] = humidity_exhaust
        # night reduction: the automatic modes dropped to the night stage
        if mode is None:
            out["night_reduction_active"] = None
        elif mode not in ("Smart", "Auto"):
            out["night_reduction_active"] = False
        elif ventilating is None or moment.stage is None:
            out["night_reduction_active"] = None
        else:
            out["night_reduction_active"] = ventilating and moment.stage == "night"
        # timed exhaust
        if mode is None:
            out["timed_exhaust_active"] = None
        else:
            out["timed_exhaust_active"] = (
                mode == "TimedExpulsion" and snap.power is not False
            )
        out["timed_exhaust_ends"] = (
            dev.timed_started + timedelta(seconds=cfg.timed_exhaust_s)
            if dev.timed_started is not None and out["timed_exhaust_active"]
            else None
        )
        # Smart behaviour
        behaviour = self._smart(dev, snap, moment, now)
        out["smart_behaviour"] = behaviour
        if mode is None:
            out["free_cooling_active"] = None
        elif mode != "Smart":
            out["free_cooling_active"] = False
        else:
            out["free_cooling_active"] = (
                None if behaviour is None else behaviour == "free_cooling"
            )
        out["damper_state"] = self._damper(dev, moment, now)
        return out

    def _smart(
        self, dev: _Device, snap: Snapshot, moment: _Moment, now: float
    ) -> str | None:
        if snap.operating_mode == "Off":
            # The unit is off: the Smart automation has nothing to do.
            return "idle"
        if snap.operating_mode != "Smart" or moment.ventilating is None:
            return None
        if not moment.ventilating:
            return "idle"
        if snap.coupling == "same":
            return "free_cooling"
        if snap.coupling != "opposite":
            return None
        if (
            snap.direction in ("exhaust", "intake")
            and dev.dir_since is not None
            and now - dev.dir_since > FLOW_PATTERN_S
        ):
            return "free_cooling"
        return "night_heat_recovery" if moment.stage == "night" else "heat_recovery"

    def _damper(self, dev: _Device, moment: _Moment, now: float) -> str | None:
        if moment.ventilating is None:
            return None
        if moment.ventilating:
            since = dev.damper_open_since if dev.damper_open_since is not None else now
            return "opening" if now - since < self.config.damper_open_s else "open"
        since = dev.stop_since if dev.stop_since is not None else now
        return "closing" if now - since < self.config.damper_close_s else "closed"

    def _alarms(self, dev: _Device, now: float, wall: datetime) -> dict[str, Any]:
        def current(since: float | None) -> datetime | None:
            # The start of the running alarm: it changes once per alarm, a
            # running duration would change every minute.
            if since is None:
                return None
            return _before(wall, max(now - since, 0.0))

        return {
            "humidity_alarm_duration": dev.humidity_alarm_s / 3600.0,
            "humidity_alarm_today": dev.humidity_today_s / 60.0,
            "humidity_alarm_current": current(dev.hum_alarm_since),
            "night_alarm_duration": dev.night_alarm_s / 3600.0,
            "night_alarm_today": dev.night_today_s / 60.0,
            "night_alarm_current": current(dev.night_alarm_since),
        }

    @staticmethod
    def _commands(dev: _Device) -> dict[str, Any]:
        return {
            "command_latency": dev.latency_last,
            "command_latency_cloud": dev.latency_cloud,
            "command_latency_local": dev.latency_local,
            "command_latency_average": (
                statistics.fmean(dev.latencies) if dev.latencies else None
            ),
            "commands_sent": dev.cmd_sent,
            "commands_confirmed": dev.cmd_confirmed,
            "commands_unconfirmed": dev.cmd_unconfirmed,
            "commands_rejected": dev.cmd_rejected,
        }

    # ------------------------------------------------------------ totals

    def _totals(
        self, scope_id: str, scope: str, devices: Mapping[str, _Device]
    ) -> dict[str, Any]:
        """Return the totals of a scope.

        Instantaneous totals (airflow, power, recovered heat power) add the
        units that have a value; ``<key>_partial`` is True when some unit has
        none. Energy and volume totals are accumulated from the increments of
        the units (:meth:`_accrue`), so a unit joining or leaving does not make
        them jump.
        """
        units = list(devices.values())
        raw: dict[str, Any] = {}

        def total(key: str, name: str) -> None:
            values = [d.raw[key] for d in units if d.raw.get(key) is not None]
            raw[name] = sum(values) if values else None
            raw[f"{name}_partial"] = (
                True if values and len(values) < len(units) else None
            )

        total("airflow", f"{scope}_airflow")
        total("power_estimate", f"{scope}_power")
        total("heat_recovered_power", f"{scope}_heat_recovered_power")
        totals = self._accrue(scope_id, devices)
        raw[f"{scope}_energy"] = totals["energy_kwh"]
        raw[f"{scope}_air_volume"] = totals["volume_m3"]
        raw[f"{scope}_heat_recovered_energy"] = totals["recovered_kwh"]
        raw[f"{scope}_running_units"] = sum(
            1 for d in units if d.moment is not None and d.moment.ventilating
        )
        raw[f"{scope}_units"] = len(units)
        return raw

    def _accrue(
        self, scope_id: str, devices: Mapping[str, _Device]
    ) -> dict[str, float]:
        """Add the increments of the scope's units to its totals.

        A unit that appears starts at its current counters (its history is not
        added), one that leaves keeps what it contributed, and a unit whose
        counters restarted (forgotten and set up again) contributes from zero.
        The totals therefore never decrease. Units that stay away longer than
        the grace period are forgotten, and so are scopes without any visit.
        """
        wall = self._wall
        scope = self._scopes.get(scope_id)
        if scope is None:
            scope = self._scopes[scope_id] = _Scope(
                totals={
                    c: sum(getattr(d, c) for d in devices.values()) for c in _COUNTERS
                }
            )
            for serial, dev in devices.items():
                scope.members[serial] = _Member({c: getattr(dev, c) for c in _COUNTERS})
        else:
            for serial, dev in devices.items():
                member = scope.members.get(serial)
                current = {c: getattr(dev, c) for c in _COUNTERS}
                if member is None or (member.away and not member.gone):
                    # New in the scope, or moved here from elsewhere: no history.
                    scope.members[serial] = _Member(current)
                    continue
                for counter in _COUNTERS:
                    gain = current[counter] - member.base.get(counter, 0.0)
                    if member.gone or gain < 0:
                        # The unit's counters restarted from zero.
                        gain = current[counter]
                    scope.totals[counter] = scope.totals.get(counter, 0.0) + gain
                member.base = current
                member.away = member.gone = False
                member.seen = None
            for serial, member in list(scope.members.items()):
                if serial in devices:
                    continue
                member.away = True
                member.gone = member.gone or serial not in self._devices
                if wall is not None:
                    if member.seen is None:
                        member.seen = wall
                    elif wall - member.seen > timedelta(days=SCOPE_GRACE_DAYS):
                        del scope.members[serial]
        if wall is not None:
            scope.seen = wall
            self._prune_scopes(wall)
        return {c: scope.totals.get(c, 0.0) for c in _COUNTERS}

    def _prune_scopes(self, wall: datetime) -> None:
        limit = timedelta(days=SCOPE_GRACE_DAYS)
        for scope_id in [
            k
            for k, v in self._scopes.items()
            if v.seen is not None and wall - v.seen > limit
        ]:
            del self._scopes[scope_id]

    def flush(self, now: float, *, force: bool = False) -> dict[str, dict[str, Any]]:
        """Return the values the throttle held back whose window has ended.

        With ``force`` every held back value is returned, whatever its window.
        """
        return self._gate.flush(now, force=force)

    def _finish(
        self, scope_id: str, scope: str, raw: Mapping[str, Any], now: float
    ) -> Derived:
        values: dict[str, Any] = {}
        for key in SCOPE_KEYS[scope]:
            values[key] = _round(key, raw.get(key))
        for key, value in raw.items():
            if key not in BY_KEY:
                values[key] = value
        changed = self._gate.filter(scope_id, values, now)
        # A change of the "partial" mark is shown at once with the value.
        # Likewise the "held" mark of a mean that is held after the unit stopped.
        partial = frozenset(
            key.removesuffix("_partial").removesuffix("_held")
            for key, value in raw.items()
            if key.endswith(("_partial", "_held")) and value
        )
        for key in partial ^ self._partial.get(scope_id, frozenset()):
            if key in values and key not in changed:
                changed[key] = values[key]
                self._gate.force(scope_id, key, values[key], now)
        self._partial[scope_id] = partial
        return Derived(values, changed)
