"""Battery T4: psychrometrics, comfort bands and the sliding mean as properties."""

from __future__ import annotations

import math
import random

import pytest
from custom_components.ambientika_ventilation import psychrometrics as psy
from custom_components.ambientika_ventilation.analytics import comfort_class
from custom_components.ambientika_ventilation.smoothing import MAX_AGE_S, WindowMean

from .battery_analytics_helpers import iterations

TEMPERATURES = [
    -60.0,
    -40.0,
    -20.0,
    -5.0,
    -0.5,
    0.0,
    0.5,
    5.0,
    12.0,
    20.0,
    21.0,
    25.0,
    30.0,
    40.0,
    50.0,
    60.0,
    80.0,
]
HUMIDITIES = [0.001, 0.5, 1.0, 5.0, 20.0, 33.3, 50.0, 70.0, 99.0, 100.0]


def _es(temperature: float) -> float:
    """Reference saturation pressure (Sonntag 1990 over water, hPa), written anew."""
    return 6.112 * math.exp(17.62 * temperature / (243.12 + temperature))


# ----------------------------------------------------------------- dew point


def test_dew_point_never_exceeds_the_temperature_and_is_the_saturation_point() -> None:
    for temperature in TEMPERATURES:
        for humidity in HUMIDITIES:
            dew = psy.dew_point(temperature, humidity)
            assert dew is not None
            assert math.isfinite(dew)
            assert dew <= temperature + 1e-9
            if humidity == 100.0:
                assert dew == pytest.approx(temperature, abs=1e-6)
            # vapour pressure of the air = saturation pressure at the dew point
            assert _es(dew) == pytest.approx(
                humidity / 100 * _es(temperature), rel=1e-9
            )


def test_dew_point_and_absolute_humidity_are_monotonic() -> None:
    for temperature in TEMPERATURES:
        dews = [psy.dew_point(temperature, h) for h in HUMIDITIES]
        ahs = [psy.absolute_humidity(temperature, h) for h in HUMIDITIES]
        assert dews == sorted(dews)  # type: ignore[type-var]
        assert ahs == sorted(ahs)  # type: ignore[type-var]
        assert all(a is not None and a > 0 for a in ahs)
    for humidity in HUMIDITIES:
        dews = [psy.dew_point(t, humidity) for t in TEMPERATURES]
        ahs = [psy.absolute_humidity(t, humidity) for t in TEMPERATURES]
        assert dews == sorted(dews)  # type: ignore[type-var]
        assert ahs == sorted(ahs)  # type: ignore[type-var]


@pytest.mark.parametrize(
    ("temperature", "humidity", "dew", "ah"),
    [
        (20.0, 50.0, 9.3, 8.65),
        (20.0, 100.0, 20.0, 17.3),
        (0.0, 100.0, 0.0, 4.85),
        (30.0, 100.0, 30.0, 30.4),
        (-10.0, 80.0, -12.8, 1.89),
        (35.0, 40.0, 19.4, 15.8),
    ],
)
def test_values_against_published_tables(
    temperature: float, humidity: float, dew: float, ah: float
) -> None:
    assert psy.dew_point(temperature, humidity) == pytest.approx(dew, abs=0.15)
    assert psy.absolute_humidity(temperature, humidity) == pytest.approx(ah, rel=0.015)


@pytest.mark.parametrize(
    ("temperature", "humidity"),
    [
        (None, 50.0),
        (20.0, None),
        (None, None),
        (float("nan"), 50.0),
        (20.0, float("nan")),
        (float("inf"), 50.0),
        (float("-inf"), 50.0),
        (20.0, float("inf")),
        (80.01, 50.0),
        (-60.01, 50.0),
        (20.0, 100.01),
        (20.0, -0.01),
        (1e308, 50.0),
        (-1e308, 50.0),
    ],
)
def test_unusable_input_gives_none_not_nan(
    temperature: float | None, humidity: float | None
) -> None:
    assert psy.dew_point(temperature, humidity) is None
    assert psy.absolute_humidity(temperature, humidity) is None
    assert not psy.plausible(temperature, humidity)


def test_zero_humidity_has_no_dew_point_but_no_water() -> None:
    assert psy.dew_point(20.0, 0.0) is None
    assert psy.absolute_humidity(20.0, 0.0) == 0.0


def test_random_inputs_never_give_nan_or_inf() -> None:
    rng = random.Random(1)
    for _ in range(iterations(20000)):
        t = rng.choice([rng.uniform(-100, 120), rng.uniform(-40, 60), -60.0, 80.0])
        h = rng.choice([rng.uniform(-10, 110), rng.uniform(0, 100), 0.0, 100.0])
        for value in (psy.dew_point(t, h), psy.absolute_humidity(t, h)):
            assert value is None or math.isfinite(value)
        dew = psy.dew_point(t, h)
        if dew is not None:
            assert dew <= t + 1e-9


def test_sensible_power_is_linear_and_signed() -> None:
    assert psy.sensible_power(0.0, 10.0) == 0.0
    assert psy.sensible_power(60.0, 0.0) == 0.0
    assert psy.sensible_power(60.0, 10.0) == pytest.approx(201.0)
    assert psy.sensible_power(60.0, -10.0) == pytest.approx(-201.0)
    assert psy.sensible_power(30.0, 10.0) * 2 == pytest.approx(
        psy.sensible_power(60.0, 10.0)
    )


# ------------------------------------------------------------------- comfort


@pytest.mark.parametrize(
    ("humidity", "band"),
    [
        (0.0, "too_dry"),
        (29.99, "too_dry"),
        (30.0, "dry"),
        (39.99, "dry"),
        (40.0, "comfortable"),
        (50.0, "comfortable"),
        (60.0, "comfortable"),
        (60.01, "humid"),
        (70.0, "humid"),
        (70.01, "too_humid"),
        (100.0, "too_humid"),
    ],
)
def test_comfort_bands_follow_the_documentation(humidity: float, band: str) -> None:
    assert comfort_class(humidity) == band


def test_comfort_is_monotonic_over_the_range() -> None:
    order = ["too_dry", "dry", "comfortable", "humid", "too_humid"]
    last = 0
    for tenth in range(0, 1001):
        rank = order.index(comfort_class(tenth / 10))
        assert rank >= last
        last = rank


# ------------------------------------------------------------- sliding mean


def reference(
    records: list[tuple[float, float | None]],
    now: float,
    *,
    window_s: float,
    max_gap_s: float,
    max_age_s: float,
) -> float | None:
    """The documented definition, computed from scratch (written independently)."""
    start = now - window_s
    weights: list[tuple[float, float]] = []
    newest = None
    for index, (at, value) in enumerate(records):
        if value is None:
            continue
        newest = at
        end = records[index + 1][0] if index + 1 < len(records) else now
        held_from, held_to = max(at, start), min(end, at + max_gap_s)
        if held_to > held_from:
            weights.append((held_to - held_from, value))
    total = sum(w for w, _ in weights)
    if (
        newest is None
        or len(weights) < 2
        or total < min(120.0, window_s)
        or now - newest > max_age_s
    ):
        return None
    return sum(w * v for w, v in weights) / total


@pytest.mark.parametrize("seed", range(iterations(10)))
def test_mean_matches_the_definition_with_changing_settings(seed: int) -> None:
    rng = random.Random(seed)
    mean = WindowMean()
    records: list[tuple[float, float | None]] = []
    now = 0.0
    window_s = rng.choice([60.0, 300.0, 1800.0, 14400.0])
    max_gap_s = rng.choice([60.0, 120.0, 600.0])
    max_age = rng.choice([MAX_AGE_S, 120.0, 3600.0])
    lo, hi = 100.0, -100.0
    for _ in range(1200):
        now += rng.choice([0.0, 1.0, 30.0, 60.0, 60.0, 119.0, 121.0, 500.0, 7200.0])
        if rng.random() < 0.01:
            window_s = rng.choice([60.0, 300.0, 1800.0, 14400.0])
            max_gap_s = rng.choice([60.0, 120.0, 600.0])
        value = None if rng.random() < 0.3 else round(rng.uniform(-5, 40), 1)
        if records and records[-1][0] >= now:
            records.pop()
        records.append((now, value))
        while len(records) > 1 and records[1][0] <= now - window_s:
            records.pop(0)
        got = mean.update(
            now, value, window_s=window_s, max_gap_s=max_gap_s, max_age_s=max_age
        )
        expected = reference(
            records, now, window_s=window_s, max_gap_s=max_gap_s, max_age_s=max_age
        )
        if expected is None:
            assert got is None, f"seed={seed} now={now}"
        else:
            assert got is not None, f"seed={seed} now={now}"
            assert got == pytest.approx(expected, abs=0.06), f"seed={seed} now={now}"
            readings = [v for _, v in records if v is not None]
            assert min(readings) - 0.06 <= got <= max(readings) + 0.06
        lo, hi = min(lo, now), max(hi, now)


@pytest.mark.parametrize("seed", range(iterations(4)))
def test_hysteresis_never_shows_a_value_that_was_not_a_mean(seed: int) -> None:
    rng = random.Random(seed)
    plain, held = WindowMean(), WindowMean()
    now = 0.0
    shown_before: float | None = None
    for _ in range(600):
        now += 60.0
        value = round(rng.uniform(40, 60), 1) if rng.random() < 0.9 else None
        a = plain.update(now, value, window_s=1800.0, max_gap_s=120.0)
        b = held.update(now, value, window_s=1800.0, max_gap_s=120.0, hysteresis=2.0)
        if a is None:
            assert b is None  # a hysteresis never keeps a value that expired
        else:
            assert b is not None
            if shown_before is not None and b != a:
                assert abs(a - shown_before) < 2.0 + 1e-6  # held only inside the band
            shown_before = b
        if a is None:
            shown_before = None
