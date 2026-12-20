"""Tests for the time-weighted sliding mean."""

from __future__ import annotations

from custom_components.ambientika_ventilation.smoothing import MAX_AGE_S, WindowMean

KW = {"window_s": 1800.0, "max_gap_s": 120.0}


def feed(mean: WindowMean, values: list[float | None], step: float = 60.0, **kw):
    result = None
    for index, value in enumerate(values):
        result = mean.update(index * step, value, **{**KW, **kw})
    return result


def test_unknown_until_coverage_and_two_readings() -> None:
    mean = WindowMean()
    assert mean.update(0.0, 20.0, **KW) is None
    assert mean.update(60.0, 20.0, **KW) is None  # 60 s covered
    assert mean.update(120.0, 20.0, **KW) == 20.0  # 120 s covered


def test_time_weighted_mean() -> None:
    mean = WindowMean()
    # 20 for 60 s, 22 for 180 s -> but the hold is capped at 120 s
    mean.update(0.0, 20.0, **KW)
    mean.update(60.0, 22.0, **KW)
    result = mean.update(240.0, 24.0, **KW)
    # weights: 20 -> 60 s, 22 -> 120 s (capped), 24 -> 0
    assert result == round((20 * 60 + 22 * 120) / 180, 1)


def test_invalid_samples_never_enter_the_mean() -> None:
    mean = WindowMean()
    result = feed(mean, [20.0, 20.0, 20.0, None, None, None])
    assert result == 20.0
    # duct readings are fed as None by the caller; the mean stays at 20
    assert mean.update(360.0, None, **KW) == 20.0


def test_a_gap_bridges_at_most_two_polls() -> None:
    mean = WindowMean()
    mean.update(0.0, 10.0, **KW)
    mean.update(60.0, 10.0, **KW)
    mean.update(120.0, 10.0, **KW)
    # silence for 10 minutes, then a different value
    mean.update(720.0, 30.0, **KW)
    result = mean.update(780.0, 30.0, **KW)
    # 10 held 60+60+120 s, 30 held 60 s; the long silence has no weight
    assert result == round((10 * 240 + 30 * 60) / 300, 1)


def test_unknown_when_the_last_valid_reading_is_stale() -> None:
    mean = WindowMean()
    feed(mean, [20.0] * 5)
    assert mean.update(240.0 + MAX_AGE_S - 1, None, **KW) == 20.0
    assert mean.update(240.0 + MAX_AGE_S + 1, None, **KW) is None


def test_window_slides_and_old_values_drop_out() -> None:
    mean = WindowMean()
    kw = {"window_s": 300.0, "max_gap_s": 120.0}
    for index in range(10):
        mean.update(index * 60.0, 10.0, **kw)
    for index in range(10, 20):
        result = mean.update(index * 60.0, 20.0, **kw)
    assert result == 20.0


def test_short_window_needs_only_its_own_length() -> None:
    mean = WindowMean()
    kw = {"window_s": 60.0, "max_gap_s": 120.0}
    mean.update(0.0, 5.0, **kw)
    assert mean.update(30.0, 5.0, **kw) is None  # one reading with weight
    mean.update(60.0, 5.0, **kw)
    assert mean.update(90.0, 5.0, **kw) == 5.0


def test_same_instant_replaces_the_record() -> None:
    mean = WindowMean()
    mean.update(0.0, 1.0, **KW)
    mean.update(0.0, 20.0, **KW)
    mean.update(60.0, 20.0, **KW)
    assert mean.update(120.0, 20.0, **KW) == 20.0


def test_hysteresis_keeps_the_shown_value_until_it_moved_enough() -> None:
    mean = WindowMean()
    kw = {"window_s": 240.0, "max_gap_s": 120.0, "hysteresis": 1.0}
    shown = [mean.update(i * 60.0, 20.0, **kw) for i in range(5)]
    assert shown[-1] == 20.0
    # the mean drifts to 20.2, then 20.6: still inside the hysteresis
    assert mean.update(300.0, 21.0, **kw) == 20.0
    assert mean.update(360.0, 21.0, **kw) == 20.0
    # the mean reaches 21.0 after the window is full of the new level
    for i in range(7, 12):
        result = mean.update(i * 60.0, 21.0, **kw)
    assert result == 21.0
    # an unknown mean resets the held value
    assert mean.update(11 * 60.0 + MAX_AGE_S + 100, None, **kw) is None
    assert mean.update(11 * 60.0 + MAX_AGE_S + 160, 25.0, **kw) is None
