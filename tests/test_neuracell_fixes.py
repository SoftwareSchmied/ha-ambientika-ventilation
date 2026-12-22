"""Source readers drop implausible values."""

from __future__ import annotations

from custom_components.ambientika_ventilation.neuracell_ha import read_humidity
from homeassistant.core import State


def test_humidity_outside_zero_to_hundred_is_not_a_reading() -> None:
    assert read_humidity(State("sensor.h", "45.5")) == 45.5
    assert read_humidity(State("sensor.h", "0")) == 0
    assert read_humidity(State("sensor.h", "100")) == 100
    assert read_humidity(State("sensor.h", "100.4")) is None
    assert read_humidity(State("sensor.h", "-1")) is None
