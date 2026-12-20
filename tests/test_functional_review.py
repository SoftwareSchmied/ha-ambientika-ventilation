"""Regression tests of the functional review of the entities and their states."""

from __future__ import annotations

from dataclasses import replace

import pytest
from custom_components.ambientika_ventilation.fan import AmbientikaFan

from .test_entities import SERIAL, coordinator_with_status


@pytest.mark.parametrize("turbo", [False, True])
def test_fan_percentage_and_speed_round_trip(turbo: bool) -> None:
    """The reported percentage of each speed writes the same speed back."""
    coordinator = coordinator_with_status()
    if not turbo:
        coordinator.data.feature_flags["turboMode"] = False
    device_data = coordinator.data.devices[SERIAL]
    fan = AmbientikaFan(coordinator, SERIAL)
    for speed in fan._writable_speeds:
        coordinator.data.devices[SERIAL] = replace(
            device_data, status=replace(device_data.status, fan_speed=speed)
        )
        percentage = fan.percentage
        assert percentage is not None
        assert fan._speed_for_percentage(percentage) == speed, (speed, percentage)
        # Frontends round the slider steps, so a neighbouring integer must work.
        assert fan._speed_for_percentage(percentage - 1) == speed, (speed, percentage)
