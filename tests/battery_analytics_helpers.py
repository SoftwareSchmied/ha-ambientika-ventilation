"""Shared helpers of the analytics battery (random snapshots, clocks, oracles)."""

from __future__ import annotations

import json
import math
import os
import random
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from custom_components.ambientika_ventilation.analytics import (
    AnalyticsEngine,
    Derived,
    Snapshot,
)
from custom_components.ambientika_ventilation.analytics_descriptions import (
    DESCRIPTIONS,
    TOTAL_INCREASING,
)
from custom_components.ambientika_ventilation.weather_input import OutdoorConditions

BERLIN = ZoneInfo("Europe/Berlin")

TI_KEYS: dict[str, tuple[str, ...]] = {
    scope: tuple(
        d.key
        for d in DESCRIPTIONS
        if d.scope == scope and d.state_class == TOTAL_INCREASING
    )
    for scope in ("device", "zone", "house")
}
"""Keys of every scope that declare state class total_increasing."""


def iterations(default: int) -> int:
    """Return the fuzz iterations (``AMB_FUZZ_ITERATIONS`` overrides)."""
    raw = os.environ.get("AMB_FUZZ_ITERATIONS")
    return int(raw) if raw else default


def seeds(default_count: int) -> list[int]:
    """Return the seeds of a campaign (one per iteration unit, fixed order)."""
    return list(range(iterations(default_count)))


@dataclass
class WallClock:
    """Monotonic clock plus a local wall clock in an IANA zone."""

    mono: float = 5000.0
    utc: datetime = field(
        default_factory=lambda: datetime(2026, 11, 10, 12, tzinfo=UTC)
    )
    tz: ZoneInfo = BERLIN

    @property
    def wall(self) -> datetime:
        return self.utc.astimezone(self.tz)

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.utc += timedelta(seconds=seconds)

    def jump_wall(self, seconds: float) -> None:
        """Set the wall clock (NTP step) without moving the monotonic clock."""
        self.utc += timedelta(seconds=seconds)


def finite(value: Any) -> bool:
    """Return whether a published value is not NaN or infinite."""
    if isinstance(value, float):
        return math.isfinite(value)
    return True


def random_snapshot(rng: random.Random, zone: str | None = "z1") -> Snapshot:
    """Return a random but self-consistent-ish snapshot (None allowed anywhere)."""

    def pick(options: list[Any]) -> Any:
        return rng.choice(options)

    power = pick([True, True, True, False, None])
    direction = pick(["exhaust", "intake", "stopped", None])
    coupling = pick(["opposite", "same", "idle", None])
    mode = pick(
        [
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
            None,
            "Weird",
        ]
    )
    temperature = pick(
        [rng.uniform(-30, 45), rng.uniform(15, 28), None, 99.0, float("nan")]
    )
    humidity = pick([rng.uniform(5, 100), rng.uniform(30, 70), None, 140.0, 0.0, -5.0])
    return Snapshot(
        power=power,
        running=pick([True, False, None]),
        physical_stage=pick(["night", "low", "medium", "high", "turbo", None, "x"]),
        direction=direction,
        coupling=coupling,
        operating_mode=mode,
        fan_speed=pick(["Night", "Low", "Medium", "High", "Turbo", None, "?"]),
        humidity_level=pick(["Dry", "Normal", "Moist", None]),
        temperature=temperature,
        humidity=humidity,
        air_quality=pick(["VeryGood", "Good", "Medium", "Poor", "Bad", None, "q"]),
        filter_status=pick(["Good", "Good", "Medium", "Bad", None]),
        night_alarm=pick([True, False, None]),
        humidity_alarm=pick([True, False, None]),
        reversals=pick([None, None, rng.randint(0, 50)]),
        zone=zone,
        readings_held=pick([False, False, True]),
    )


def sticky_snapshot(
    rng: random.Random, previous: Snapshot | None, zone: str
) -> Snapshot:
    """Return a snapshot that mostly keeps the previous state (realistic runs)."""
    fresh = random_snapshot(rng, zone)
    if previous is None or rng.random() < 0.15:
        return fresh
    return replace(
        previous,
        temperature=fresh.temperature if rng.random() < 0.5 else previous.temperature,
        humidity=fresh.humidity if rng.random() < 0.5 else previous.humidity,
        direction=fresh.direction if rng.random() < 0.3 else previous.direction,
        reversals=(previous.reversals or 0) + rng.randint(0, 3)
        if previous.reversals is not None and rng.random() < 0.9
        else None,
    )


def random_outdoor(rng: random.Random) -> OutdoorConditions | None:
    if rng.random() < 0.4:
        return None
    return OutdoorConditions(
        rng.uniform(-30, 40), rng.choice([None, rng.uniform(0, 100)])
    )


def collect_numbers(values: dict[str, Any]) -> list[tuple[str, float]]:
    """Return (key, number) of all numeric published values."""
    return [
        (k, float(v))
        for k, v in values.items()
        if isinstance(v, int | float) and not isinstance(v, bool)
    ]


def check_derived(derived: Derived) -> None:
    """Assert the invariants every published value set must satisfy."""
    for key, value in derived.values.items():
        assert finite(value), f"{key} is {value!r}"
    for key, value in derived.changed.items():
        assert finite(value), f"changed {key} is {value!r}"


def engine_pair(engine: AnalyticsEngine) -> AnalyticsEngine:
    """Return a fresh engine restored from the JSON round trip of ``engine``."""
    other = AnalyticsEngine(engine.config)
    other.import_state(json.loads(json.dumps(engine.export_state())))
    return other


# Stores written by the released engines (beta.1: version 1, beta.2: version 2) after
# 30 minutes of two fake units in one zone. Version 0.9.3 had no analytics store.
STORE_BETA1 = json.loads(
    '{"devices": {"AA0000000001": {"commands": {"confirmed": 1, "rejected": 0, "sent": 1, "unconfirmed": 0}, "direction_s": {"exhaust": 1740.0}, "energy_kwh": 0.002238333333333333, "filter_bad_s": null, "filter_medium_s": null, "filter_reset": null, "filter_s": 1740.0, "filter_status": "Good", "held": {"at": "2026-11-10T12:29:00+00:00", "humidity": 50, "temperature": 21}, "humidity_alarm_s": 480.0, "humidity_today_s": 480.0, "loss_kwh": 0.004370186666666666, "mode_s": {"ManualHeatRecovery": 1740.0}, "night_alarm_s": 0.0, "night_today_s": 0.0, "on_s": 1740.0, "operating_s": 1740.0, "recovered_kwh": 0.02421648000000001, "reversals": 0, "stage_s": {"high": 300.0, "low": 1440.0}, "timed_started": null, "today": "2026-11-10", "today_op_s": 1740.0, "tracking_since": "2026-11-10T12:00:00+00:00", "usage": {"2026-11-10": 1740.0}, "volume_m3": 13.000000000000002}, "AA0000000002": {"commands": {"confirmed": 0, "rejected": 0, "sent": 0, "unconfirmed": 0}, "direction_s": {"exhaust": 1740.0}, "energy_kwh": 0.002238333333333333, "filter_bad_s": null, "filter_medium_s": null, "filter_reset": null, "filter_s": 1740.0, "filter_status": "Good", "held": {"at": "2026-11-10T12:29:00+00:00", "humidity": 50, "temperature": 21}, "humidity_alarm_s": 0.0, "humidity_today_s": 0.0, "loss_kwh": 0.004370186666666666, "mode_s": {"ManualHeatRecovery": 1740.0}, "night_alarm_s": 0.0, "night_today_s": 0.0, "on_s": 1740.0, "operating_s": 1740.0, "recovered_kwh": 0.02421648000000001, "reversals": 0, "stage_s": {"high": 300.0, "low": 1440.0}, "timed_started": null, "today": "2026-11-10", "today_op_s": 1740.0, "tracking_since": "2026-11-10T12:00:00+00:00", "usage": {"2026-11-10": 1740.0}, "volume_m3": 13.000000000000002}}, "version": 1}'  # noqa: E501
)
STORE_BETA2 = json.loads(
    '{"devices": {"AA0000000001": {"commands": {"confirmed": 1, "rejected": 0, "sent": 1, "unconfirmed": 0}, "direction_s": {"exhaust": 1740.0}, "energy_kwh": 0.002238333333333333, "filter_bad_s": null, "filter_medium_s": null, "filter_reset": null, "filter_s": 1740.0, "filter_status": "Good", "held": {"at": "2026-11-10T12:29:00+00:00", "humidity": 50, "temperature": 21}, "humidity_alarm_s": 480.0, "humidity_today_s": 480.0, "loss_kwh": 0.004370186666666666, "mode_s": {"ManualHeatRecovery": 1740.0}, "night_alarm_s": 0.0, "night_today_s": 0.0, "on_s": 1740.0, "operating_s": 1740.0, "recovered_kwh": 0.02421648000000001, "reversals": 0, "stage_s": {"high": 300.0, "low": 1440.0}, "timed_started": null, "today": "2026-11-10", "today_op_s": 1740.0, "tracking_since": "2026-11-10T12:00:00+00:00", "usage": {"2026-11-10": 1740.0}, "volume_m3": 13.000000000000002}, "AA0000000002": {"commands": {"confirmed": 0, "rejected": 0, "sent": 0, "unconfirmed": 0}, "direction_s": {"exhaust": 1740.0}, "energy_kwh": 0.002238333333333333, "filter_bad_s": null, "filter_medium_s": null, "filter_reset": null, "filter_s": 1740.0, "filter_status": "Good", "held": {"at": "2026-11-10T12:29:00+00:00", "humidity": 50, "temperature": 21}, "humidity_alarm_s": 0.0, "humidity_today_s": 0.0, "loss_kwh": 0.004370186666666666, "mode_s": {"ManualHeatRecovery": 1740.0}, "night_alarm_s": 0.0, "night_today_s": 0.0, "on_s": 1740.0, "operating_s": 1740.0, "recovered_kwh": 0.02421648000000001, "reversals": 0, "stage_s": {"high": 300.0, "low": 1440.0}, "timed_started": null, "today": "2026-11-10", "today_op_s": 1740.0, "tracking_since": "2026-11-10T12:00:00+00:00", "usage": {"2026-11-10": 1740.0}, "volume_m3": 13.000000000000002}}, "scopes": {"house": {"members": {"AA0000000001": {"away": false, "base": {"energy_kwh": 0.002238333333333333, "recovered_kwh": 0.02421648000000001, "volume_m3": 13.000000000000002}, "gone": false, "seen": null}, "AA0000000002": {"away": false, "base": {"energy_kwh": 0.002238333333333333, "recovered_kwh": 0.02421648000000001, "volume_m3": 13.000000000000002}, "gone": false, "seen": null}}, "seen": "2026-11-10T12:29:00+00:00", "totals": {"energy_kwh": 0.004476666666666662, "recovered_kwh": 0.048432960000000025, "volume_m3": 26.000000000000014}}, "zone:z1": {"members": {"AA0000000001": {"away": false, "base": {"energy_kwh": 0.002238333333333333, "recovered_kwh": 0.02421648000000001, "volume_m3": 13.000000000000002}, "gone": false, "seen": null}, "AA0000000002": {"away": false, "base": {"energy_kwh": 0.002238333333333333, "recovered_kwh": 0.02421648000000001, "volume_m3": 13.000000000000002}, "gone": false, "seen": null}}, "seen": "2026-11-10T12:29:00+00:00", "totals": {"energy_kwh": 0.004476666666666662, "recovered_kwh": 0.048432960000000025, "volume_m3": 26.000000000000014}}}, "version": 2}'  # noqa: E501
)
