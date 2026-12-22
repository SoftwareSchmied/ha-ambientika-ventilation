"""Battery T4: the recorder gate (leading edge, throttle window, exact final value)."""

from __future__ import annotations

import random
from datetime import datetime
from typing import Any

import pytest
from custom_components.ambientika_ventilation.analytics import AnalyticsEngine
from custom_components.ambientika_ventilation.analytics_descriptions import BY_KEY

from .analytics_helpers import snap
from .battery_analytics_helpers import (
    WallClock,
    iterations,
    random_outdoor,
    sticky_snapshot,
)

SERIALS = ("AA0000000001", "AA0000000002")
# keys whose "partial"/"held" mark may force a write inside the window
MARKED = {
    "temperature_avg",
    "humidity_avg",
    "zone_airflow",
    "zone_power",
    "zone_heat_recovered_power",
    "house_airflow",
    "house_power",
    "house_heat_recovered_power",
}


def _delta(key: str, new: Any, old: Any) -> float | None:
    if isinstance(new, bool) or isinstance(old, bool):
        return None if new == old else float("inf")
    if isinstance(new, datetime) and isinstance(old, datetime):
        return abs((new - old).total_seconds())
    if isinstance(new, int | float) and isinstance(old, int | float):
        return abs(new - old)
    return None if new == old else float("inf")


class Recorder:
    """What the recorder sees: the replay of every reported change."""

    def __init__(self) -> None:
        self.last: dict[tuple[str, str], tuple[Any, float]] = {}
        self.violations: list[str] = []
        self.rows = 0

    def feed(
        self, scope_id: str, changed: dict[str, Any], now: float, *, forced: bool
    ) -> None:
        for key, value in changed.items():
            desc = BY_KEY.get(key)
            if desc is None:
                continue
            slot = (scope_id, key)
            previous = self.last.get(slot)
            self.rows += 1
            if previous is not None and not forced:
                old, at = previous
                if value is not None and old is not None and key not in MARKED:
                    delta = _delta(key, value, old)
                    if delta is not None and delta < desc.min_change - 1e-9:
                        self.violations.append(
                            f"{scope_id}.{key}: {old!r}->{value!r} below min_change"
                        )
                    if delta is None:
                        self.violations.append(
                            f"{scope_id}.{key}: unchanged row {value!r}"
                        )
                    if now - at < desc.min_interval_s - 1e-9:
                        self.violations.append(
                            f"{scope_id}.{key}: rows {now - at:.0f}s apart "
                            f"(min {desc.min_interval_s})"
                        )
            self.last[slot] = (value, now)

    def check_exact(self, scope_id: str, values: dict[str, Any]) -> list[str]:
        problems = []
        for key, value in values.items():
            desc = BY_KEY.get(key)
            if desc is None:
                continue
            slot = (scope_id, key)
            if slot not in self.last:
                problems.append(f"{scope_id}.{key}: never written (value {value!r})")
                continue
            shown = self.last[slot][0]
            if value is None or shown is None:
                if value is not shown:
                    problems.append(f"{scope_id}.{key}: shows {shown!r}, is {value!r}")
                continue
            delta = _delta(key, value, shown)
            if delta is None:
                continue
            limit = desc.min_change if desc.min_change > 0 else 0.0
            if delta > limit + 1e-9 or (limit == 0 and delta != 0):
                problems.append(f"{scope_id}.{key}: shows {shown!r}, is {value!r}")
        return problems


@pytest.mark.parametrize("seed", range(iterations(6)))
def test_gate_rows_respect_budget_and_end_value_is_exact(seed: int) -> None:
    rng = random.Random(seed)
    clock = WallClock()
    engine = AnalyticsEngine()
    recorder = Recorder()
    previous: dict[str, Any] = {s: None for s in SERIALS}
    latest: dict[str, dict[str, Any]] = {}
    for _ in range(400):
        clock.advance(rng.choice([1.0, 20.0, 60.0, 60.0, 90.0]))
        outdoor = random_outdoor(rng)
        for serial in SERIALS:
            previous[serial] = sticky_snapshot(rng, previous[serial], "z1")
            derived = engine.update(
                serial, previous[serial], clock.mono, clock.wall, outdoor
            )
            recorder.feed(serial, derived.changed, clock.mono, forced=False)
            latest[serial] = derived.values
        for scope_id, derived in (
            ("zone:z1", engine.zone_values("z1", clock.mono)),
            ("house", engine.house_values(clock.mono, outdoor)),
        ):
            recorder.feed(scope_id, derived.changed, clock.mono, forced=False)
            latest[scope_id] = derived.values
        for scope_id, changed in engine.flush(clock.mono).items():
            recorder.feed(scope_id, changed, clock.mono, forced=False)
    assert recorder.violations == [], f"seed={seed}: {recorder.violations[:5]}"
    # unit stops / midnight / unload: a forced flush makes the shown values exact
    for scope_id, changed in engine.flush(clock.mono, force=True).items():
        recorder.feed(scope_id, changed, clock.mono, forced=True)
    problems: list[str] = []
    for scope_id, values in latest.items():
        problems += recorder.check_exact(scope_id, values)
    assert problems == [], f"seed={seed}: {problems[:8]}"


def test_leading_edge_is_written_at_once_after_a_quiet_window() -> None:
    clock = WallClock()
    engine = AnalyticsEngine()
    steady = snap(temperature=21, humidity=50)
    for _ in range(12):
        derived = engine.update("S1", steady, clock.mono, clock.wall)
        clock.advance(60)
    # after more than the 300 s window a real change goes out immediately
    clock.advance(600)
    derived = engine.update(
        "S1",
        snap(temperature=21, humidity=50, physical_stage="high"),
        clock.mono,
        clock.wall,
    )
    assert derived.changed["power_estimate"] == pytest.approx(6.7)
    assert derived.changed["airflow"] == 60


def test_change_inside_the_window_is_kept_and_written_at_its_end() -> None:
    clock = WallClock()
    engine = AnalyticsEngine()
    engine.update("S1", snap(physical_stage="low"), clock.mono, clock.wall)
    clock.advance(10)
    derived = engine.update("S1", snap(physical_stage="high"), clock.mono, clock.wall)
    assert "airflow" not in derived.changed  # airflow window is 60 s
    clock.advance(30)
    assert "S1" not in engine.flush(clock.mono)
    clock.advance(31)
    written = engine.flush(clock.mono)
    assert written["S1"]["airflow"] == 60
    assert written["S1"]["power_estimate"] == pytest.approx(6.7)


def test_value_that_flaps_back_is_not_written() -> None:
    clock = WallClock()
    engine = AnalyticsEngine()
    engine.update("S1", snap(physical_stage="low"), clock.mono, clock.wall)
    clock.advance(10)
    engine.update("S1", snap(physical_stage="high"), clock.mono, clock.wall)
    clock.advance(10)
    engine.update("S1", snap(physical_stage="low"), clock.mono, clock.wall)
    clock.advance(120)
    assert "airflow" not in engine.flush(clock.mono).get("S1", {})


def test_counter_end_value_after_a_stop_is_exact() -> None:
    """300 s counter gate: the stop flush writes the exact hours (no 5 min lag)."""
    clock = WallClock()
    engine = AnalyticsEngine()
    shown = 0.0
    for _ in range(31):  # 30 min of 1-minute updates
        derived = engine.update("S1", snap(), clock.mono, clock.wall)
        shown = derived.changed.get("operating_hours", shown)
        clock.advance(60)
    derived = engine.update(
        "S1",
        snap(power=False, running=False, direction="stopped", coupling="idle"),
        clock.mono,
        clock.wall,
    )
    shown = derived.changed.get("operating_hours", shown)
    written = engine.flush(clock.mono, force=True)
    shown = written.get("S1", {}).get("operating_hours", shown)
    assert shown == derived.values["operating_hours"]
    assert shown == pytest.approx(31 / 60, abs=0.006)  # 31 credited minutes


def test_availability_transitions_are_written_at_once() -> None:
    clock = WallClock()
    engine = AnalyticsEngine()
    engine.update("S1", snap(temperature=None, humidity=None), clock.mono, clock.wall)
    clock.advance(1)
    seen = []
    for index in range(9):
        derived = engine.update(
            "S1",
            snap(air_quality="Good" if index % 2 else None),
            clock.mono,
            clock.wall,
        )
        seen.append(derived.changed.get("air_quality_index", "-"))
        clock.advance(1)
    # None <-> value flips inside the 60 s window are all reported (not throttled)
    assert seen[0] is None
    assert seen[1] == 2
    assert seen[2] is None
    assert seen[3] == 2
