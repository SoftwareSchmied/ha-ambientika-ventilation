"""Battery T2: no time slot payload leaves the integration invalid."""

from __future__ import annotations

import random
from datetime import time
from typing import Any

from custom_components.ambientika_ventilation.schedule import (
    ScheduleValidationError,
    parse_clock,
    parse_day,
    validate_slot,
)

from .battery_write_helpers import (
    ALL_MODES,
    GEMINI_MODES,
    fuzz_iterations,
    fuzz_seed,
)

JUNK: tuple[Any, ...] = (
    None,
    "",
    " ",
    "x",
    -1,
    7,
    99,
    1.5,
    True,
    False,
    [],
    {},
    b"1",
    "\u0663",
    "\u0663:\u0660\u0660",
    "24:00",
    "23:60",
    "07:30:15",
    "7:5",
    "07:30:00.5",
    time(7, 30, 1),
    "Night",
    "Turbo",
)
CLOCKS = ("00:00", "07:30", "07:30:00", "23:59", "12:00:00", " 08:15 ")
DAYS = (0, 6, "0", "sunday", "Monday", " tuesday ", "6")


def pick(rng: random.Random, good: tuple[Any, ...]) -> Any:
    return rng.choice(JUNK) if rng.random() < 0.25 else rng.choice(good)


def test_slot_validation_only_lets_valid_payloads_through() -> None:
    rng = random.Random(fuzz_seed(77))
    accepted = refused = 0
    for _ in range(fuzz_iterations(6000)):
        family = rng.choice((ALL_MODES, GEMINI_MODES))
        allow_turbo = rng.random() < 0.5
        args = {
            "day_of_week": pick(rng, DAYS),
            "start_time": pick(rng, CLOCKS),
            "end_time": pick(rng, CLOCKS),
            "operating_mode": pick(rng, ALL_MODES),
            "fan_speed": pick(rng, ("Low", "Medium", "High", "Turbo", "Night")),
            "humidity_level": pick(rng, ("Dry", "Normal", "Moist")),
            "light_sensor_level": pick(rng, ("Off", "Low", "Medium", "NotAvailable")),
        }
        try:
            spec = validate_slot(
                **args, allowed_modes=tuple(family), allow_turbo=allow_turbo
            )
        except ScheduleValidationError as err:
            assert err.code.startswith(("schedule_", "time_"))
            refused += 1
            continue
        accepted += 1
        payload = spec.to_payload(0, None)
        assert 0 <= payload["dayOfWeek"] <= 6
        assert payload["startTime"].endswith(":00")
        assert payload["endTime"].endswith(":00")
        assert payload["startTime"] < payload["endTime"]
        assert payload["operatingMode"] in family
        assert payload["operatingMode"] not in ("Turbo",)
        assert payload["fanSpeed"] in ("Low", "Medium", "High") or (
            payload["fanSpeed"] == "Turbo" and allow_turbo
        )
        assert payload["humidityLevel"] in ("Dry", "Normal", "Moist")
        assert payload["lightSensorLevel"] in ("NotAvailable", "Off", "Low", "Medium")
        assert payload["scheduleId"] == -1
    assert accepted and refused


def test_clock_and_day_parsers_never_raise() -> None:
    rng = random.Random(fuzz_seed(78))
    alphabet = "0123456789:. \u0663-+aT"
    for _ in range(fuzz_iterations(5000)):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 9)))
        for value in (text, rng.choice(JUNK)):
            clock = parse_clock(value)
            assert clock is None or isinstance(clock, time)
            day = parse_day(value)
            assert day is None or 0 <= day <= 6
