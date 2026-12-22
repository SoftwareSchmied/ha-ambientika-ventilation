"""NeuraCell-X inputs: source entity states, option values and the outdoor input."""

from __future__ import annotations

import math
import random
from typing import Any

import pytest
from custom_components.ambientika_ventilation.const import PROTECTION_FANS
from custom_components.ambientika_ventilation.neuracell import (
    LOST_ACTIONS,
    SOURCE_BLOCK,
    SOURCE_COMPUTED,
    SOURCE_CONTROLLER,
)
from custom_components.ambientika_ventilation.neuracell_ha import (
    config_from_options,
    read_bool,
    read_humidity,
    read_radon,
    read_temperature,
)
from custom_components.ambientika_ventilation.psychrometrics import (
    absolute_humidity,
    dew_point,
)
from custom_components.ambientika_ventilation.weather_input import (
    OutdoorConditions,
    WeatherInput,
    drying_potential,
    parse_number,
    to_celsius,
    would_humidify,
)
from homeassistant.core import State

from .battery_neuracell_helpers import fuzz_iterations

TEXTS = (
    "",
    " ",
    "unknown",
    "unavailable",
    "UNAVAILABLE",
    "none",
    "None",
    "nan",
    "NaN",
    "inf",
    "-inf",
    "Infinity",
    "1e999",
    "-1e999",
    "abc",
    "12abc",
    "on",
    "off",
    "true",
    "0",
    "-0",
    "-5",
    "7",
    " 7 ",
    "12,5",
    "12.5",
    "1e3",
    "300",
    "301.0",
    "1,000.5",
    "\u0663",  # arabic digit
    "\u00bd",
    "1_000",
    "0x10",
    "\x00",
    "9" * 400,
)
UNITS: tuple[Any, ...] = (
    None,
    "",
    5,
    [],
    {},
    "pCi/L",
    "PCI/L",
    " pci/l ",
    "Bq/m\u00b3",
    "Bq/m3",
    "\u00b0C",
    "\u00b0F",
    "F",
    "K",
    "%",
    "\u00b5g/m\u00b3",
)


def random_state(rng: random.Random) -> State | None:
    if rng.random() < 0.05:
        return None
    attributes: dict[str, Any] = {}
    if rng.random() < 0.8:
        attributes["unit_of_measurement"] = rng.choice(UNITS)
    return State("sensor.x", rng.choice(TEXTS), attributes)


@pytest.mark.parametrize("seed", range(fuzz_iterations(8)))
def test_state_readers_never_raise_and_never_return_non_finite_numbers(
    seed: int,
) -> None:
    rng = random.Random(7000 + seed)
    for _ in range(400):
        state = random_state(rng)
        for reader in (read_radon, read_temperature, read_humidity):
            value = reader(state)
            assert value is None or (
                isinstance(value, float) and math.isfinite(value)
            ), (reader.__name__, state, value)
        radon = read_radon(state)
        assert radon is None or radon >= 0.0, state
        assert read_bool(state) in (True, False, None)
        if state is not None and state.state == "on":
            assert read_bool(state) is True
        if state is not None and state.state == "off":
            assert read_bool(state) is False


@pytest.mark.parametrize(
    "text", ["unknown", "unavailable", "", "nan", "inf", "abc", "on", "-1", "-0.5"]
)
def test_radon_readings_that_are_not_a_usable_value_count_as_unavailable(
    text: str,
) -> None:
    assert read_radon(State("sensor.r", text, {"unit_of_measurement": "Bq/m3"})) is None


@pytest.mark.parametrize(
    ("text", "unit", "expected"),
    [
        ("100", "Bq/m\u00b3", 100.0),
        ("100", "Bq/m3", 100.0),
        ("100", None, 100.0),
        ("12,5", "Bq/m\u00b3", 12.5),
        ("0", "Bq/m\u00b3", 0.0),
        ("2", "pCi/L", 74.0),
        ("2", "pci/l", 74.0),
        ("2", "PCI/L", 74.0),
        ("8.1", "pCi/L", 299.7),
        ("0", "pCi/L", 0.0),
    ],
)
def test_radon_units(text: str, unit: str | None, expected: float) -> None:
    attributes = {} if unit is None else {"unit_of_measurement": unit}
    assert read_radon(State("sensor.r", text, attributes)) == pytest.approx(expected)


@pytest.mark.xfail(
    strict=True,
    reason="BUG-NEURACELL-03: a huge pCi/L reading overflows to inf in the "
    "conversion and reaches the level sensor (neuracell_ha.py:231)",
)
def test_a_huge_picocurie_reading_never_becomes_infinite() -> None:
    value = read_radon(State("sensor.r", "1e308", {"unit_of_measurement": "pCi/L"}))
    assert value is None or math.isfinite(value)


@pytest.mark.parametrize(
    ("text", "unit", "celsius"),
    [
        ("20", "\u00b0C", 20.0),
        ("20", None, 20.0),
        ("68", "\u00b0F", 20.0),
        ("68", "F", 20.0),
        ("293.15", "K", 20.0),
        ("-40", "\u00b0F", -40.0),
        ("-40", "\u00b0C", -40.0),
        ("20,5", "\u00b0C", 20.5),
    ],
)
def test_temperature_units(text: str, unit: str | None, celsius: float) -> None:
    attributes = {} if unit is None else {"unit_of_measurement": unit}
    assert read_temperature(State("sensor.t", text, attributes)) == pytest.approx(
        celsius
    )


# --- options -------------------------------------------------------------------


def random_option(rng: random.Random) -> Any:
    return rng.choice(
        (
            None,
            "",
            "abc",
            "300",
            300,
            300.5,
            0,
            0.0,
            -5,
            True,
            False,
            float("nan"),
            float("inf"),
            [],
            ["sensor.a", "", 5, None, "sensor.b"],
            "sensor.single",
            {"a": 1},
            "low",
            "HIGH",
            "medium",
            "keep",
            "release",
            "block",
            "bogus",
        )
    )


KEYS = (
    "radon_entities",
    "radon_alarm_entity",
    "radon_threshold",
    "radon_hysteresis",
    "radon_protection_fan",
    "radon_meter_timeout",
    "dewpoint_block_entity",
    "dewpoint_controller_entity",
    "dewpoint_indoor_temp_entity",
    "dewpoint_indoor_humidity_entity",
    "dewpoint_outdoor_temp_entity",
    "dewpoint_outdoor_humidity_entity",
    "dewpoint_block_devices",
    "dewpoint_margin",
    "dewpoint_hysteresis",
    "dewpoint_source_timeout",
    "dewpoint_lost_action",
    "dewpoint_fallback_timeout",
    "dewpoint_fallback_fan",
)


@pytest.mark.parametrize("seed", range(fuzz_iterations(8)))
def test_junk_options_give_a_sane_configuration(seed: int) -> None:
    rng = random.Random(8000 + seed)
    for _ in range(300):
        options = {k: random_option(rng) for k in KEYS if rng.random() < 0.6}
        cfg = config_from_options(options)
        for number in (
            cfg.radon_threshold,
            cfg.radon_hysteresis,
            cfg.radon_timeout_min,
            cfg.dew_margin,
            cfg.dew_hysteresis,
            cfg.dew_timeout_min,
            cfg.dew_fallback_timeout_min,
        ):
            assert isinstance(number, int | float) and math.isfinite(number), options
        assert cfg.radon_fan.lower() in PROTECTION_FANS
        assert cfg.dew_fallback_fan.lower() in PROTECTION_FANS
        assert cfg.dew_lost_action in LOST_ACTIONS
        assert all(isinstance(s, str) and s for s in cfg.radon_sources)
        assert isinstance(cfg.dew_block_serials, frozenset)
        if options.get("dewpoint_block_entity"):
            assert cfg.dew_source == SOURCE_BLOCK
        elif options.get("dewpoint_controller_entity"):
            assert cfg.dew_source == SOURCE_CONTROLLER


def test_option_values_of_zero_are_kept_and_not_replaced_by_the_default() -> None:
    cfg = config_from_options(
        {
            "radon_meter_timeout": 0,
            "dewpoint_source_timeout": 0,
            "dewpoint_fallback_timeout": 0,
            "radon_hysteresis": 0,
            "dewpoint_margin": 0,
            "dewpoint_hysteresis": 0,
        }
    )
    assert cfg.radon_timeout_min == 0.0
    assert cfg.dew_timeout_min == 0.0
    assert cfg.dew_fallback_timeout_min == 0.0
    assert cfg.radon_hysteresis == 0.0
    assert cfg.dew_margin == 0.0
    assert cfg.dew_hysteresis == 0.0


def test_defaults_are_the_documented_ones() -> None:
    cfg = config_from_options({})
    assert (cfg.radon_threshold, cfg.radon_hysteresis) == (300.0, 50.0)
    assert (cfg.dew_margin, cfg.dew_hysteresis) == (1.0, 0.5)
    assert cfg.radon_timeout_min == cfg.dew_timeout_min == 30.0
    assert cfg.dew_fallback_timeout_min == 30.0
    assert cfg.radon_fan == cfg.dew_fallback_fan == "Low"
    assert cfg.dew_lost_action == "keep"
    assert not cfg.configured
    assert cfg.dew_block_serials == frozenset()


@pytest.mark.parametrize("fan", PROTECTION_FANS)
def test_every_chosen_fan_speed_is_used(fan: str) -> None:
    cfg = config_from_options(
        {"radon_protection_fan": fan, "dewpoint_fallback_fan": fan}
    )
    assert cfg.radon_fan == cfg.dew_fallback_fan == fan.capitalize()


@pytest.mark.parametrize("seed", range(fuzz_iterations(8)))
def test_the_dew_source_is_the_first_one_that_is_set(seed: int) -> None:
    rng = random.Random(9000 + seed)
    sensors = (
        "dewpoint_indoor_temp_entity",
        "dewpoint_indoor_humidity_entity",
        "dewpoint_outdoor_temp_entity",
        "dewpoint_outdoor_humidity_entity",
    )
    for _ in range(100):
        options: dict[str, Any] = {}
        if rng.random() < 0.4:
            options["dewpoint_block_entity"] = "binary_sensor.b"
        if rng.random() < 0.4:
            options["dewpoint_controller_entity"] = "binary_sensor.c"
        for key in sensors:
            if rng.random() < 0.7:
                options[key] = "sensor.s"
        expected = (
            SOURCE_BLOCK
            if "dewpoint_block_entity" in options
            else SOURCE_CONTROLLER
            if "dewpoint_controller_entity" in options
            else SOURCE_COMPUTED
            if all(key in options for key in sensors)
            else None
        )
        assert config_from_options(options).dew_source == expected


# --- outdoor input (weather_input.py) ----------------------------------------------


@pytest.mark.parametrize("seed", range(fuzz_iterations(8)))
def test_parse_number_is_total_and_finite(seed: int) -> None:
    rng = random.Random(10_000 + seed)
    pool: list[Any] = [*TEXTS, None, True, False, 0, 1, -1.5, 1e300, [], {}, object()]
    for _ in range(500):
        raw = rng.choice(pool)
        value = parse_number(raw)
        assert value is None or (isinstance(value, float) and math.isfinite(value))
        if isinstance(raw, bool) or raw is None:
            assert value is None
    for unit in (None, "", "C", "\u00b0C", "f", "\u00b0F", "K", "kelvin", 5):
        for raw in pool:
            try:
                celsius = to_celsius(raw, unit)  # type: ignore[arg-type]
            except AttributeError:
                assert not isinstance(unit, str | type(None)), unit
                continue
            assert celsius is None or math.isfinite(celsius)


def test_numbers_with_a_decimal_comma_and_spaces() -> None:
    assert parse_number("12,5") == 12.5
    assert parse_number(" 7 ") == 7.0
    assert parse_number("-0,5") == -0.5
    assert parse_number("1e3") == 1000.0
    for text in ("", "unknown", "UNAVAILABLE", "None", "nan", "inf", "-inf", "1e999"):
        assert parse_number(text) is None, text
    assert parse_number(True) is None
    assert parse_number(False) is None


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        (20, "C", 20.0),
        (20, "\u00b0C", 20.0),
        (20, None, 20.0),
        (68, "F", 20.0),
        (68, "\u00b0f", 20.0),
        (32, "\u00b0F", 0.0),
        (273.15, "K", 0.0),
        (0, "k", -273.15),
        ("20,5", "C", 20.5),
    ],
)
def test_to_celsius(value: Any, unit: str | None, expected: float) -> None:
    assert to_celsius(value, unit) == pytest.approx(expected)


@pytest.mark.parametrize("seed", range(fuzz_iterations(8)))
def test_outdoor_conditions_are_consistent_over_the_whole_range(seed: int) -> None:
    rng = random.Random(11_000 + seed)
    for _ in range(2000):
        temp = rng.uniform(-80, 90) if rng.random() < 0.9 else rng.choice((-60.0, 80.0))
        hum = rng.choice((None, 0.0, 100.0, rng.uniform(-5, 105)))
        weather = WeatherInput(max_age_s=3600)
        result = weather.set(temp, hum, 100.0)
        if not -60.0 <= temp <= 80.0:
            assert result is None
            assert weather.current(100.0) is None
            continue
        assert result is not None and result.temperature == pytest.approx(temp)
        valid_hum = hum is not None and 0.0 <= hum <= 100.0
        assert (result.humidity is not None) == valid_hum
        dp = result.dew_point
        ah = result.absolute_humidity
        if not valid_hum or hum == 0.0:
            assert dp is None
        else:
            assert dp is not None and math.isfinite(dp)
            assert dp <= temp + 1e-6, (temp, hum, dp)
        if valid_hum:
            assert ah is not None and math.isfinite(ah) and ah >= 0.0
        else:
            assert ah is None
        potential = drying_potential(rng.choice((None, 5.0, 12.0)), result)
        assert potential is None or math.isfinite(potential)
        assert would_humidify(potential) in (None, True, False)


def test_dew_point_never_exceeds_the_temperature_and_rises_with_humidity() -> None:
    for temp in range(-40, 61, 5):
        previous = -math.inf
        for hum in range(1, 101, 3):
            dp = dew_point(float(temp), float(hum))
            assert dp is not None and dp <= temp + 1e-6
            assert dp > previous
            previous = dp
        assert dew_point(float(temp), 100.0) == pytest.approx(temp, abs=1e-6)
        ah = [absolute_humidity(float(temp), float(h)) for h in range(0, 101, 10)]
        assert all(a is not None and a >= 0 for a in ah)
        assert ah == sorted(ah)  # type: ignore[type-var]


def test_weather_input_forgets_old_readings_and_garbage() -> None:
    weather = WeatherInput(max_age_s=1000)
    weather.set("12", "80", 0.0)
    assert weather.current(1000.0) is not None
    assert weather.current(1000.1) is None
    weather.set(12, 80, 5000.0)
    weather.set("unavailable", 80, 5001.0)
    assert weather.current(5001.0) is None
    weather.set(12, "unknown", 5002.0)
    reading = weather.current(5002.0)
    assert reading == OutdoorConditions(12.0, None)
    assert reading is not None and reading.dew_point is None
    weather.set(12, 80, 5003.0)
    weather.clear()
    assert weather.current(5003.0) is None
    weather.set(float("nan"), 50, 5004.0)
    assert weather.current(5004.0) is None
    weather.set(21, 150, 5005.0)  # impossible humidity keeps the temperature
    reading = weather.current(5005.0)
    assert reading is not None and reading.humidity is None


def test_fahrenheit_and_kelvin_readings_give_the_same_dew_point() -> None:
    celsius = WeatherInput()
    fahrenheit = WeatherInput()
    kelvin = WeatherInput()
    a = celsius.set(20, 50, 0.0, temperature_unit="\u00b0C")
    b = fahrenheit.set(68, 50, 0.0, temperature_unit="\u00b0F")
    c = kelvin.set(293.15, 50, 0.0, temperature_unit="K")
    assert a and b and c
    assert a.dew_point == pytest.approx(b.dew_point)  # type: ignore[arg-type]
    assert a.dew_point == pytest.approx(c.dew_point)  # type: ignore[arg-type]
