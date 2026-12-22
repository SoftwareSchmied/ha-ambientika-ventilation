"""Battery T4: datapoint extractors, slave direction and the plausibility filter."""

from __future__ import annotations

import itertools
import random

import pytest
from custom_components.ambientika_ventilation.analytics import SNAPSHOT_KEYS
from custom_components.ambientika_ventilation.datapoints import (
    DATAPOINTS,
    DatapointInputs,
    LocalView,
    Source,
    derive_direction,
)
from custom_components.ambientika_ventilation.local.models import (
    Coupling,
    Direction,
    Freshness,
    LocalSpeed,
)
from custom_components.ambientika_ventilation.plausibility import (
    HOLD_MAX_S,
    HUMIDITY_RANGE,
    TEMPERATURE_RANGE,
    QuantityFilter,
    ReadingFilter,
)

from .battery_analytics_helpers import iterations

# ---------------------------------------------------------------- directions


@pytest.mark.parametrize(
    "role", ["Master", "SlaveEqualMaster", "SlaveOppositeMaster", "NotConfigured", None]
)
@pytest.mark.parametrize("coupling", list(Coupling))
@pytest.mark.parametrize("direction", list(Direction))
def test_slave_direction_follows_the_coupling(
    role: str | None, coupling: Coupling, direction: Direction
) -> None:
    result = derive_direction(role, coupling, direction)
    if role not in ("SlaveEqualMaster", "SlaveOppositeMaster"):
        assert result is direction  # only the master transmits its own direction
        return
    if coupling is Coupling.IDLE:
        assert result is Direction.STOPPED
    elif coupling is Coupling.SAME:
        assert result is direction
    elif coupling is Coupling.OPPOSITE:
        flipped = {
            Direction.EXHAUST: Direction.INTAKE,
            Direction.INTAKE: Direction.EXHAUST,
        }
        assert result is flipped.get(direction, direction)
    else:
        assert result is Direction.UNKNOWN


def test_two_slaves_in_opposite_coupling_never_move_the_same_way_as_the_master() -> (
    None
):
    for direction in (Direction.EXHAUST, Direction.INTAKE):
        slave = derive_direction("SlaveOppositeMaster", Coupling.OPPOSITE, direction)
        assert slave is not direction
        assert (
            derive_direction("SlaveOppositeMaster", Coupling.OPPOSITE, slave)
            is direction
        )


# --------------------------------------------------------- datapoint table


def test_every_snapshot_key_of_the_engine_is_a_datapoint() -> None:
    assert set(SNAPSHOT_KEYS) <= set(DATAPOINTS)


def _view(
    freshness: Freshness,
    coupling: Coupling,
    direction: Direction,
    speed: LocalSpeed,
    running_speed: LocalSpeed | None,
) -> LocalView:
    return LocalView(
        freshness, 3.0, None, coupling, direction, speed, False, running_speed
    )


def test_local_power_and_stage_never_invent_a_running_unit() -> None:
    power = DATAPOINTS["power"].extractors[Source.LOCAL_UDP]
    stage = DATAPOINTS["physical_stage"].extractors[Source.LOCAL_UDP]
    running = DATAPOINTS["running"].extractors[Source.LOCAL_UDP]
    for freshness, coupling, direction, speed, remembered in itertools.product(
        list(Freshness),
        list(Coupling),
        list(Direction),
        list(LocalSpeed),
        [None, LocalSpeed.HIGH],
    ):
        local = _view(freshness, coupling, direction, speed, remembered)
        inp = DatapointInputs("X", 0.0, None, None, local=local)
        moving = direction in (Direction.EXHAUST, Direction.INTAKE)
        label = (freshness, coupling, direction, speed, remembered)
        if power(inp) is True:
            assert moving or coupling in (Coupling.OPPOSITE, Coupling.SAME), label
        if moving:
            assert power(inp) is True, label
            assert stage(inp) is speed, label
            assert running(inp) is True, label
        elif coupling is Coupling.IDLE:
            assert stage(inp) is None, label  # the leftover stage of an off unit
        else:
            assert stage(inp) in (None, remembered), label
        if direction is Direction.UNKNOWN:
            assert running(inp) is None, label
        # no local view: nothing is claimed
    none = DatapointInputs("X", 0.0, None, None, local=None)
    assert power(none) is None and stage(none) is None and running(none) is None


# ------------------------------------------------------------ plausibility


def _random_value(rng: random.Random, quantity: str) -> float | None:
    if rng.random() < 0.05:
        return None
    if quantity == "humidity":
        return rng.choice(
            [
                rng.uniform(-5, 110),
                rng.uniform(10, 35),
                rng.uniform(30, 90),
                0.0,
                1.0,
                100.0,
                19.99,
                20.0,
                24.9,
                25.0,
                float("nan"),
            ]
        )
    return rng.choice(
        [
            rng.uniform(-60, 100),
            rng.uniform(15, 30),
            -40.0,
            85.0,
            85.1,
            -40.1,
            float("nan"),
        ]
    )


@pytest.mark.parametrize("quantity", ["temperature", "humidity"])
@pytest.mark.parametrize("seed", range(iterations(10)))
def test_filter_output_is_always_a_real_recent_plausible_reading(
    quantity: str, seed: int
) -> None:
    rng = random.Random(seed)
    flt = QuantityFilter(quantity)  # type: ignore[arg-type]
    low, high = HUMIDITY_RANGE if quantity == "humidity" else TEMPERATURE_RANGE
    history: list[tuple[float, float]] = []  # (time, value) of readings shown as-is
    now = 0.0
    previous_count = 0
    for _ in range(400):
        now += rng.choice([1.0, 30.0, 60.0, 60.0, 150.0, 700.0])
        value = _random_value(rng, quantity)
        fresh = rng.random() < 0.7
        shown = flt.update(value, now, fresh=fresh)
        if value is None:
            assert shown is None
            continue
        if shown is not None:
            assert (
                shown == shown and low <= shown <= high
            )  # never NaN, never out of range
            if shown != value:
                # a stand-in: it was a plausible reading, at most 600 s ago
                candidates = [
                    t for t, v in history if v == shown and now - t <= HOLD_MAX_S
                ]
                assert candidates, (seed, now, value, shown)
            else:
                history.append((now, shown))
        else:
            assert not (low <= value <= high) or quantity == "humidity"
        assert flt.held_back >= previous_count
        previous_count = flt.held_back
        if not (low <= value <= high):
            assert flt.held  # out of range is always flagged as held back
        if low <= value <= high and quantity == "temperature":
            assert (
                shown == value and not flt.held
            )  # a temperature in range always passes


def test_a_reading_in_range_and_not_dry_is_never_swallowed() -> None:
    rng = random.Random(9)
    flt = QuantityFilter("humidity")
    now = 0.0
    for _ in range(3000):
        now += rng.choice([30.0, 60.0])
        value = rng.uniform(25.0, 100.0)
        assert flt.update(value, now) == value
    assert flt.held_back == 0


def test_the_whole_filter_set_is_per_unit_and_forgets() -> None:
    flt = ReadingFilter()
    assert flt.apply("A", "s1", 21.0, 50.0, 0.0) == (21.0, 50.0)
    assert flt.apply("B", "s1", 300.0, 150.0, 0.0) == (None, None)
    assert flt.is_held("B") and not flt.is_held("A")
    assert flt.held_back_counts()["B"] == {"temperature": 1, "humidity": 1}
    assert flt.total_held_back() == 2
    flt.forget("B")
    assert "B" not in flt.held_back_counts()
    assert not flt.is_held("B")
    flt.forget("never-seen")
