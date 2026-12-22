"""Long-term statistics of a simulated day compile and validate cleanly."""

from __future__ import annotations

import itertools
import logging
from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.helpers.entity import Entity
from homeassistant.util import dt as dt_util

from .battery_recorder_helpers import (
    Sim,
    compile_statistics_until,
    fetch_rows,
    hours,
    recorder_db_url,  # noqa: F401
    statistics_issues,
    statistics_metadata,
    statistics_series,
)
from .wiring_helpers import fake_listeners, mock_api, patch_session

START = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


@pytest.fixture
def everything_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        Entity, "entity_registry_enabled_default", property(lambda self: True)
    )


async def test_statistics_of_a_day_compile_and_validate(
    recorder_mock,
    hass,
    houses_payload,
    status_payload,
    freezer,
    everything_enabled,
    caplog,
) -> None:
    freezer.move_to(START)
    api = mock_api(houses_payload, status_payload)
    caplog.set_level(logging.WARNING)
    with patch_session(api), fake_listeners():
        sim = Sim(hass, freezer, api, houses_payload, status_payload)
        await sim.setup()
        await sim.advance(hours(1.0) * 3600)
        end = dt_util.utcnow().replace(second=0, microsecond=0)
        end -= timedelta(minutes=end.minute % 5)
        await compile_statistics_until(hass, START, end)

        registry = sim.registry()
        issues = await statistics_issues(hass)
        ours = {k: v for k, v in issues.items() if k in registry}
        assert not ours, ours

        metadata = await statistics_metadata(hass)
        problems: list[str] = []
        for entity_id, item in registry.items():
            if not entity_id.startswith("sensor."):
                continue
            state = hass.states.get(entity_id)
            assert state is not None, entity_id
            state_class = state.attributes.get("state_class")
            unit = state.attributes.get("unit_of_measurement")
            meta = metadata.get(entity_id)
            if state_class is None:
                if meta is not None:
                    problems.append(f"{item.unique_id}: statistics without state class")
                continue
            if meta is None:
                if state.state not in ("unknown", "unavailable"):
                    problems.append(
                        f"{item.unique_id}: no statistics for {state.state}"
                    )
                continue
            if meta["unit_of_measurement"] != unit:
                problems.append(
                    f"{item.unique_id}: unit {meta['unit_of_measurement']} vs {unit}"
                )
            if state_class == "total_increasing" and not meta["has_sum"]:
                problems.append(f"{item.unique_id}: no sum")
            if state_class == "measurement" and not meta["has_mean"]:
                problems.append(f"{item.unique_id}: no mean")
        assert not problems, problems
        recorded = set(metadata) & set(registry)
        print("ROWS statistics ids", len(recorded), "of", len(metadata))
        assert len(recorded) >= 30

        # Counters: the sum never falls and ends at the counter's growth.
        series = await statistics_series(
            hass, START, end, set(metadata) & set(registry)
        )
        broken = []
        for statistic_id, rows in series.items():
            if metadata[statistic_id]["has_sum"]:
                sums = [row["sum"] for row in rows if row.get("sum") is not None]
                if any(b < a - 1e-9 for a, b in itertools.pairwise(sums)):
                    broken.append(statistic_id)
        assert not broken, broken
        checked = 0
        for statistic_id, rows in series.items():
            if not metadata[statistic_id]["has_sum"] or len(rows) < 5:
                continue
            checked += 1
            # 5-minute rows cover [start, end): there is one per compiled period
            assert len(rows) >= (end - START).total_seconds() / 300 - 3, statistic_id
            current = float(hass.states.get(statistic_id).state)
            last = rows[-1]["state"]
            # the shown counter lags the real one by at most five minutes of growth
            assert 0 <= current - last <= max(0.5, 0.25 * current), (
                statistic_id,
                current,
                last,
            )
        print("ROWS counters checked", checked)
        assert checked >= 5

    # The frozen clock gives the two writes of one instant (the window value and
    # the exact value at local midnight) the same time stamp; Home Assistant
    # then orders them arbitrarily. Real writes differ by microseconds.
    rows = await fetch_rows(hass)
    seen: set[tuple[str, float]] = set()
    tied: set[str] = set()
    for entity_id, stamp, _state, _attrs in rows:
        if (entity_id, stamp) in seen:
            tied.add(entity_id)
        seen.add((entity_id, stamp))
    errors = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING
        and r.name.startswith(
            ("homeassistant.components.sensor", "homeassistant.components.recorder")
        )
        and not any(f"Entity {entity_id} " in r.getMessage() for entity_id in tied)
    ]
    assert not errors, errors
