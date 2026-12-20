"""Tests for the pure plausibility filter of temperature and humidity."""

from __future__ import annotations

import pytest
from custom_components.ambientika_ventilation.plausibility import (
    DUPLICATE_AFTER_S,
    HOLD_MAX_S,
    QuantityFilter,
    ReadingFilter,
)


def humidity() -> QuantityFilter:
    return QuantityFilter("humidity")


def test_plausible_values_pass_and_none_is_ignored() -> None:
    flt = humidity()
    assert flt.update(55, 0.0) == 55
    assert flt.update(None, 60.0) is None
    assert flt.held_back == 0 and not flt.held


@pytest.mark.parametrize("value", [-40.5, 85.5, 120.0])
def test_temperature_outside_the_hard_range_is_held_back(value: float) -> None:
    flt = QuantityFilter("temperature")
    assert flt.update(21, 0.0) == 21
    assert flt.update(value, 60.0) == 21
    assert flt.held and flt.held_back == 1
    assert flt.update(22, 120.0) == 22
    assert not flt.held


@pytest.mark.parametrize("value", [-40, 85])
def test_temperature_range_limits_are_inclusive(value: float) -> None:
    assert QuantityFilter("temperature").update(value, 0.0) == value


def test_humidity_hard_range() -> None:
    flt = humidity()
    assert flt.update(60, 0.0) == 60
    assert flt.update(0, 60.0) == 60  # 0 is outside 1..100
    assert flt.update(100, 120.0) == 100
    assert flt.update(101, 180.0) == 100  # beyond the range: stand-in
    assert flt.held_back == 2


def test_lone_dry_reading_is_held_back_then_confirmed() -> None:
    flt = humidity()
    assert flt.update(60, 0.0) == 60
    assert flt.update(6, 60.0) == 60  # a glitch between 60 and 60
    assert flt.held_back == 1
    assert flt.update(61, 120.0) == 61

    # real dry air: first low reading is held, the second one confirms
    flt = humidity()
    assert flt.update(60, 0.0) == 60
    assert flt.update(18, 60.0) == 60
    assert flt.held and flt.held_back == 1
    assert flt.update(17, 120.0) == 17
    assert not flt.held
    # dry air was shown: further low readings pass for an hour
    assert flt.update(15, 180.0) == 15
    assert flt.update(60, 240.0) == 60
    assert flt.update(14, 300.0) == 14


def test_dry_air_below_25_in_last_readings_confirms() -> None:
    flt = humidity()
    flt.update(24, 0.0)  # accepted: 24 is not below 20 ... and dry
    assert flt.update(19, 60.0) == 19


def test_dry_memory_expires_after_an_hour() -> None:
    flt = humidity()
    assert flt.update(22, 0.0) == 22  # dry but not suspect
    for index in range(1, 9):
        assert flt.update(50, index * 500.0) == 50
    # the last three readings were not dry, the last dry value is 4000 s old
    assert flt.update(12, 4500.0) == 50
    assert flt.held


def test_held_value_expires_after_600_seconds() -> None:
    flt = QuantityFilter("temperature")
    assert flt.update(20, 0.0) == 20
    assert flt.update(200, 300.0) == 20
    assert flt.update(200.5, HOLD_MAX_S) == 20
    assert flt.update(201, HOLD_MAX_S + 1) is None


def test_no_value_before_a_first_plausible_reading() -> None:
    flt = QuantityFilter("temperature")
    assert flt.update(300, 0.0) is None
    assert flt.held_back == 1


def test_repeated_packet_repeats_the_decision_without_confirming() -> None:
    flt = humidity()
    assert flt.update(60, 0.0) == 60
    assert flt.update(8, 60.0) == 60
    # the same packet again must not confirm the dry reading
    assert flt.update(8, 120.0, fresh=False) == 60
    assert flt.held_back == 1
    # a genuine second reading does
    assert flt.update(8, 180.0) == 8


def test_repeated_packet_of_a_held_value_expires() -> None:
    flt = QuantityFilter("temperature")
    flt.update(20, 0.0)
    flt.update(150, 10.0)
    assert flt.update(150, 300.0, fresh=False) == 20
    assert flt.update(150, 700.0, fresh=False) is None


def test_repeated_plausible_packet_repeats_the_shown_value() -> None:
    flt = humidity()
    assert flt.update(55, 0.0) == 55
    assert flt.update(55, 60.0, fresh=False) == 55


def test_repeat_with_a_changed_value_is_judged_again() -> None:
    flt = humidity()
    flt.update(55, 0.0)
    assert flt.update(56, 60.0, fresh=False) == 56


def test_status_signature_detects_duplicates_and_ages_them() -> None:
    flt = ReadingFilter()
    status = ("same",)
    assert flt.apply("S", status, 21, 60, 0.0) == (21, 60)
    # A different status with a lone dry reading is held back.
    assert flt.apply("S", ("other",), 21, 5, 20.0) == (21, 60)
    # The same status again: duplicate, no confirmation.
    assert flt.apply("S", ("other",), 21, 5, 80.0) == (21, 60)
    assert flt.held_back_counts()["S"]["humidity"] == 1
    # After more than 120 s of identical status it is fresh again.
    assert flt.apply("S", ("other",), 21, 5, 20.0 + DUPLICATE_AFTER_S + 1) == (21, 5)


def test_counters_and_held_flag_per_unit() -> None:
    flt = ReadingFilter()
    assert not flt.is_held("A")
    flt.apply("A", 1, 20, 50, 0.0)
    flt.apply("A", 2, 200, 50, 60.0)
    flt.apply("B", 3, 20, 50, 60.0)
    assert flt.is_held("A") and not flt.is_held("B")
    assert flt.total_held_back() == 1
    assert flt.held_back_counts() == {
        "A": {"temperature": 1, "humidity": 0},
        "B": {"temperature": 0, "humidity": 0},
    }
    flt.forget("A")
    flt.forget("A")
    assert set(flt.held_back_counts()) == {"B"}


def test_shower_curve_is_never_swallowed() -> None:
    """Humidity rising 20 points in 5 minutes and falling back is genuine."""
    readings = ReadingFilter()
    curve = [48, 50, 54, 58, 63, 68, 72, 75, 77, 76, 72, 66, 60, 55, 52, 50]
    for minute, value in enumerate(curve):
        shown = readings.apply(
            "S1", ("status", minute), 21.0, float(value), 60.0 * minute
        )
        assert shown == (21.0, float(value))
    assert readings.total_held_back() == 0
    # a steamed-up sensor saturates at 100 and stays genuine
    assert readings.apply("S1", ("status", 99), 21.0, 100.0, 1000.0)[1] == 100.0
