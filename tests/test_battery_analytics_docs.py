"""Battery T4: the description table against docs/DERIVED_DATA.md and Home Assistant."""

from __future__ import annotations

from pathlib import Path

import pytest
from custom_components.ambientika_ventilation.analytics import AnalyticsEngine
from custom_components.ambientika_ventilation.analytics_descriptions import (
    BY_KEY,
    DESCRIPTIONS,
    DerivedDescription,
)
from homeassistant.components.sensor import (
    DEVICE_CLASS_STATE_CLASSES,
    DEVICE_CLASS_UNITS,
    SensorDeviceClass,
    SensorStateClass,
)

from .analytics_helpers import snap
from .battery_analytics_helpers import WallClock

DOC = Path(__file__).parents[1] / "docs" / "DERIVED_DATA.md"


def _table() -> dict[str, list[str]]:
    rows: dict[str, list[str]] = {}
    start = False
    for line in DOC.read_text(encoding="utf-8").splitlines():
        if line.startswith("| Key | Scope"):
            start = True
            continue
        if not start or not line.startswith("|"):
            if start and rows:
                break
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if cells[0].startswith("---"):
            continue
        rows[cells[0].strip("`")] = cells
    return rows


ROWS = _table()


def test_the_document_lists_every_value_and_nothing_else() -> None:
    assert set(ROWS) == {d.key for d in DESCRIPTIONS}


def _check_row(description: DerivedDescription) -> None:
    (
        _key,
        scope,
        unit,
        device_class,
        state_class,
        enabled,
        recorded,
        precision,
        min_change,
        interval,
        name_en,
        name_de,
        needs,
    ) = ROWS[description.key]
    assert scope == description.scope
    assert unit == (description.unit or "")
    assert device_class == (description.device_class or "")
    assert state_class == (description.state_class or "")
    assert enabled == ("yes" if description.enabled_default else "no")
    assert recorded == ("yes" if description.recorded else "no")
    assert precision == (
        "" if description.precision is None else str(description.precision)
    )
    if description.precision is not None:
        assert float(min_change) == pytest.approx(description.min_change)
    assert interval == f"{description.min_interval_s:.0f} s"
    assert name_en == description.name_en + (
        " (estimate)" if description.estimate else ""
    )
    assert name_de == description.name_de
    assert set(filter(None, needs.split(", "))) == set(description.requires)


def _check_home_assistant(description: DerivedDescription) -> None:
    device_class = SensorDeviceClass(description.device_class)
    if description.unit is not None and device_class in DEVICE_CLASS_UNITS:
        assert description.unit in {
            getattr(u, "value", u) for u in DEVICE_CLASS_UNITS[device_class]
        }
    if description.device_class == "timestamp":
        assert description.unit is None and description.state_class is None
    if description.state_class is not None:
        allowed = DEVICE_CLASS_STATE_CLASSES.get(device_class)
        if allowed is not None:
            assert SensorStateClass(description.state_class) in allowed
    if description.device_class == "enum":
        assert description.unit is None and description.state_class is None


def test_every_description_matches_its_row_and_home_assistant_conventions() -> None:
    problems: list[str] = []
    for description in DESCRIPTIONS:
        checks = [_check_row]
        if description.platform == "sensor" and description.device_class:
            checks.append(_check_home_assistant)
        for check in checks:
            try:
                check(description)
            except AssertionError as err:
                problems.append(f"{description.key}: {check.__name__}: {err}")
    assert problems == []


def test_every_attribute_and_partial_key_exists_in_the_engine_output() -> None:
    clock = WallClock()
    engine = AnalyticsEngine()
    values = engine.update("S1", snap(), clock.mono, clock.wall).values
    zone = engine.zone_values("z1", clock.mono).values
    house = engine.house_values(clock.mono).values
    for description in DESCRIPTIONS:
        scope_values = {"device": values, "zone": zone, "house": house}[
            description.scope
        ]
        for attribute in description.attributes:
            assert attribute in scope_values, (description.key, attribute)
        if description.partial:
            assert f"{description.key}_partial" in scope_values, description.key
    assert BY_KEY  # table is not empty


def test_counters_have_a_unit_state_class_and_no_decimals_in_the_wrong_place() -> None:
    for description in DESCRIPTIONS:
        if description.state_class == "total_increasing":
            assert description.recorded and description.enabled_default is not None
            assert description.precision is not None
            assert description.min_change == pytest.approx(10**-description.precision)
