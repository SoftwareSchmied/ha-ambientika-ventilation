"""Battery T4: option parsing of the analytics runtime survives any stored value."""

from __future__ import annotations

import math
import random
from types import SimpleNamespace
from typing import Any

import pytest
from custom_components.ambientika_ventilation.analytics_manager import (
    analytics_config,
    averaging_overrides,
    room_volumes,
)
from custom_components.ambientika_ventilation.const import (
    CONF_AVERAGE_WINDOW_MIN,
    CONF_AVERAGING_OVERRIDES,
    CONF_FILTER_BASIS,
    CONF_HUMIDITY_AVG_HYSTERESIS,
    CONF_ROOM_VOLUMES,
    CONF_SCAN_INTERVAL,
    CONF_TEMPERATURE_AVG_HYSTERESIS,
    CONF_UNIT_HUMIDITY_HYSTERESIS,
    CONF_UNIT_TEMPERATURE_HYSTERESIS,
    CONF_UNIT_WINDOW_MIN,
    FILTER_BASES,
    MAX_AVERAGE_WINDOW_MIN,
    MAX_HUMIDITY_AVG_HYSTERESIS,
    MAX_ROOM_VOLUME,
    MAX_SCAN_INTERVAL,
    MAX_TEMPERATURE_AVG_HYSTERESIS,
    MIN_AVERAGE_WINDOW_MIN,
    MIN_SCAN_INTERVAL,
)

from .battery_analytics_helpers import iterations

JUNK: list[Any] = [
    None,
    "",
    "abc",
    "12",
    " 3 ",
    [],
    {},
    [1],
    {"a": 1},
    True,
    False,
    0,
    -1,
    1,
    7,
    1e308,
    -1e308,
    float("nan"),
    float("inf"),
    float("-inf"),
    0.0001,
    "nan",
    "inf",
    b"x",
    object(),
]


def _entry(options: dict[str, Any]) -> Any:
    return SimpleNamespace(options=options)


@pytest.mark.parametrize("seed", range(iterations(8)))
def test_any_stored_option_gives_a_valid_engine_configuration(seed: int) -> None:
    rng = random.Random(seed)
    keys = [
        CONF_AVERAGE_WINDOW_MIN,
        CONF_HUMIDITY_AVG_HYSTERESIS,
        CONF_TEMPERATURE_AVG_HYSTERESIS,
        CONF_SCAN_INTERVAL,
        CONF_FILTER_BASIS,
        CONF_ROOM_VOLUMES,
        CONF_AVERAGING_OVERRIDES,
    ]
    for _ in range(200):
        options = {key: rng.choice(JUNK) for key in keys if rng.random() < 0.8}
        if rng.random() < 0.5:
            options[CONF_ROOM_VOLUMES] = {
                rng.choice(["AA0000000001", "x", 5]): rng.choice(JUNK) for _ in range(3)
            }
        if rng.random() < 0.5:
            options[CONF_AVERAGING_OVERRIDES] = {
                "AA0000000001": {
                    CONF_UNIT_WINDOW_MIN: rng.choice(JUNK),
                    CONF_UNIT_HUMIDITY_HYSTERESIS: rng.choice(JUNK),
                    CONF_UNIT_TEMPERATURE_HYSTERESIS: rng.choice(JUNK),
                },
                "AA0000000002": rng.choice(JUNK),
            }
        entry = _entry(options)
        config = analytics_config(entry)
        window = config.average_window_s / 60
        assert MIN_AVERAGE_WINDOW_MIN <= window <= MAX_AVERAGE_WINDOW_MIN
        assert 0 <= config.humidity_avg_hysteresis <= MAX_HUMIDITY_AVG_HYSTERESIS
        assert 0 <= config.temperature_avg_hysteresis <= MAX_TEMPERATURE_AVG_HYSTERESIS
        assert MIN_SCAN_INTERVAL <= config.poll_interval_s <= MAX_SCAN_INTERVAL
        assert config.filter_basis in FILTER_BASES
        for volume in config.room_volumes.values():
            assert 0 < volume <= MAX_ROOM_VOLUME and math.isfinite(volume)
        for unit in config.averaging.values():
            if unit.window_s is not None:
                assert (
                    MIN_AVERAGE_WINDOW_MIN * 60
                    <= unit.window_s
                    <= MAX_AVERAGE_WINDOW_MIN * 60
                )
            for hysteresis in (unit.humidity_hysteresis, unit.temperature_hysteresis):
                assert hysteresis is None or math.isfinite(hysteresis)
        assert room_volumes(entry) == config.room_volumes
        assert averaging_overrides(entry) == config.averaging


@pytest.mark.xfail(
    strict=True,
    reason="BUG-ANALYTICS-02: an integer too large for a float in the stored "
    "options raises OverflowError (analytics_manager.py _bounded, room_volumes)",
)
@pytest.mark.parametrize(
    "key", [CONF_AVERAGE_WINDOW_MIN, CONF_SCAN_INTERVAL, CONF_ROOM_VOLUMES]
)
def test_a_huge_integer_in_the_options_is_ignored(key: str) -> None:
    value: Any = {"AA0000000001": 10**400} if key == CONF_ROOM_VOLUMES else 10**400
    analytics_config(_entry({key: value}))
