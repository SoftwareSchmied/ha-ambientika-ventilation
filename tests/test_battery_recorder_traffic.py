"""Rows per entity in a real recorder over hours of simulated traffic.

Two masters in two zones: one runs heat recovery with a reversal every 70 s
(local frames at every change and every 30 s), the other runs steadily. The
cloud is polled every minute; room readings drift. Every entity is enabled.
``AMB_RECORDER_HOURS`` scales the simulated time (default 1 hour, 24 for a day).
"""

from __future__ import annotations

import itertools
import math
from collections import Counter, defaultdict
from typing import Any

import pytest
from custom_components.ambientika_ventilation.analytics_descriptions import (
    DESCRIPTIONS,
)
from custom_components.ambientika_ventilation.const import RETIRED_UNIQUE_ID_SUFFIXES
from homeassistant.helpers.entity import Entity
from homeassistant.util import dt as dt_util

from .battery_recorder_helpers import (
    Sim,
    fetch_rows,
    hours,
    recorder_db_url,  # noqa: F401
    rows_between,
)
from .wiring_helpers import fake_listeners, mock_api, patch_session

START = "2026-12-20 12:00:00+00:00"
WARM_UP_S = 1200.0
CONNECTION_SUFFIXES = ("_cloud_connection", "_local_connection", "_cloud_reachable")
# A heat recovery unit changes its physical state at every reversal. Documented
# in docs/RELIABILITY.md ("Database load"): direction and running.
PHYSICAL = (
    "_direction",
    "_physical_stage",
    "_running",
    "_running_local",
    "_measurement_context",
)
RAW_READINGS = ("_humidity", "_humidity_raw", "_temperature", "_temperature_raw")
BY_LENGTH = sorted(DESCRIPTIONS, key=lambda d: -len(d.key))
SLACK = 3


@pytest.fixture
def everything_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        Entity, "entity_registry_enabled_default", property(lambda self: True)
    )


class Day:
    """Result of a simulated run."""

    sim: Sim
    rows: list[tuple[str, float, str | None, int | None]]
    mark: float
    window_s: float
    ids: dict[str, str]

    def window(self) -> Counter[str]:
        return rows_between(self.rows, self.mark)

    def description(self, entity_id: str) -> Any:
        unique = self.ids[entity_id]
        return next((d for d in BY_LENGTH if unique.endswith(f"_{d.key}")), None)


async def run_day(
    hass: Any, freezer: Any, houses_payload: Any, status_payload: Any, seed: int = 1
) -> Day:
    freezer.move_to(START)
    api = mock_api(houses_payload, status_payload)
    day = Day()
    with patch_session(api), fake_listeners():
        day.sim = Sim(hass, freezer, api, houses_payload, status_payload, seed)
        await day.sim.setup()
        await day.sim.advance(WARM_UP_S)
        day.mark = dt_util.utcnow().timestamp()
        day.window_s = hours(1.0) * 3600 - WARM_UP_S
        await day.sim.advance(day.window_s)
        day.rows = await fetch_rows(hass)
        day.ids = {eid: item.unique_id for eid, item in day.sim.registry().items()}
    return day


def per_hour(count: float, day: Day) -> float:
    return count * 3600 / day.window_s


def check_the_rows_per_hour_are_reported(day: Day) -> None:
    window = day.window()
    total = per_hour(sum(window.values()), day)
    physical = per_hour(
        sum(c for e, c in window.items() if day.ids[e].endswith(PHYSICAL)), day
    )
    print(f"ROWS per hour: total {total:.0f}, reversal states {physical:.0f}")
    print(f"ROWS entities with a row: {len(window)} of {len(day.ids)}")
    assert total > 0


def check_connection_sensors_never_write_a_row_without_an_outage(day: Day) -> None:
    connected = [e for e, u in day.ids.items() if u.endswith(CONNECTION_SUFFIXES)]
    assert len(connected) == 5
    window = day.window()
    assert {e: window[e] for e in connected if window[e]} == {}
    # They are on and carry no `last_contact`; last_reported keeps moving.
    states = day.sim.hass.states
    for entity_id in connected:
        state = states.get(entity_id)
        assert state is not None
        if state.state == "on":
            assert "last_contact" not in state.attributes
            age = dt_util.utcnow() - state.last_reported
            assert age.total_seconds() <= 130, entity_id


def check_no_retired_or_ticking_entity_exists(day: Day) -> None:
    assert not [u for u in day.ids.values() if u.endswith(RETIRED_UNIQUE_ID_SUFFIXES)]
    ticking = []
    for entity_id in day.ids:
        state = day.sim.hass.states.get(entity_id)
        if state is not None and state.attributes.get("device_class") == "timestamp":
            ticking.append(entity_id)
    window = day.window()
    # Timestamps are allowed (alarm start, filter dates) but must not tick.
    noisy = {}
    for entity_id in ticking:
        description = day.description(entity_id)
        interval = description.min_interval_s if description else 3600.0
        if window[entity_id] > math.ceil(day.window_s / max(interval, 3600)) + SLACK:
            noisy[entity_id] = window[entity_id]
    assert not noisy, noisy


def check_derived_values_and_counters_follow_their_interval(day: Day) -> None:
    """Every derived value writes at most once per interval, plus the edges."""
    window = day.window()
    by_entity: dict[str, list[float]] = defaultdict(list)
    for entity_id, stamp, state, _attrs in day.rows:
        if stamp >= day.mark and state is not None:
            by_entity[entity_id].append(stamp)
    too_many: dict[str, tuple[int, float]] = {}
    too_close: dict[str, int] = {}
    for entity_id, count in window.items():
        description = day.description(entity_id)
        if description is None or description.min_interval_s < 300:
            continue
        interval = description.min_interval_s
        allowed = math.ceil(day.window_s / interval) + SLACK
        if count > allowed:
            too_many[day.ids[entity_id]] = (count, allowed)
        stamps = by_entity[entity_id]
        close = sum(1 for a, b in itertools.pairwise(stamps) if b - a < interval - 20)
        if close > 2:  # the midnight flush and an availability change
            too_close[day.ids[entity_id]] = close
    assert not too_many, too_many
    assert not too_close, too_close


def check_every_entity_is_explained(day: Day) -> None:
    """An entity that writes rows is a reading, a reversal state or throttled."""
    window = day.window()
    unexplained = {}
    for entity_id, count in window.items():
        unique = day.ids[entity_id]
        if unique.endswith(PHYSICAL) and True:
            continue
        description = day.description(entity_id)
        if description is not None:
            if description.min_interval_s >= 60:
                continue
        elif unique.endswith(RAW_READINGS) or entity_id.startswith("climate."):
            continue
        unexplained[unique] = count
    assert not unexplained, unexplained


def check_only_the_reversing_unit_writes_reversal_states(day: Day) -> None:
    """The steady unit writes none of the reversal rows; the other one is bounded."""
    window = day.window()
    cycles = day.window_s / 140.0
    for entity_id, count in window.items():
        unique = day.ids[entity_id]
        if not unique.endswith(PHYSICAL):
            continue
        if unique.startswith("AABBCCDDEEFF_"):
            assert count <= 4 * cycles + SLACK, (unique, count)
        elif unique.startswith("AABBCCDDEE02_"):
            assert count <= SLACK, (unique, count)


def check_a_row_always_differs_from_the_previous_one(day: Day) -> None:
    """Attribute changes that leave the state alone are rows too: find them."""
    by_entity: dict[str, list[tuple[str | None, int | None]]] = defaultdict(list)
    for entity_id, stamp, state, attrs in day.rows:
        if stamp >= day.mark:
            by_entity[entity_id].append((state, attrs))
    churn = {}
    for entity_id, items in by_entity.items():
        if entity_id.startswith("climate."):
            continue  # its attributes (room readings) change; the state is the mode
        same_state = sum(1 for a, b in itertools.pairwise(items) if a[0] == b[0])
        if same_state > 3:
            churn[entity_id] = same_state
    assert not churn, churn


CHECKS = (
    check_the_rows_per_hour_are_reported,
    check_connection_sensors_never_write_a_row_without_an_outage,
    check_no_retired_or_ticking_entity_exists,
    check_derived_values_and_counters_follow_their_interval,
    check_every_entity_is_explained,
    check_only_the_reversing_unit_writes_reversal_states,
    check_a_row_always_differs_from_the_previous_one,
)


async def test_the_traffic_of_a_day_keeps_to_the_documented_budget(
    recorder_mock, hass, houses_payload, status_payload, freezer, everything_enabled
) -> None:
    """One simulation, every check: a failure names the checks that broke."""
    day = await run_day(hass, freezer, houses_payload, status_payload)
    failures = []
    for check in CHECKS:
        try:
            check(day)
        except AssertionError as err:
            failures.append(f"{check.__name__}: {str(err)[:600]}")
    assert not failures, "\n".join(failures)
