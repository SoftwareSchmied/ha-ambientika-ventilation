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


def test_cloud_entity_writes_when_only_the_attributes_change(monkeypatch) -> None:
    """The failure counts by kind move without the last failure kind changing."""
    from unittest.mock import MagicMock

    from custom_components.ambientika_ventilation.hub import CloudHealth
    from custom_components.ambientika_ventilation.sensor import (
        CLOUD_SENSORS,
        AmbientikaCloudSensor,
    )

    hub = MagicMock()
    hub.cloud_health = CloudHealth(
        last_failure_kind="timeout", failures_by_kind={"timeout": 1}
    )
    description = next(d for d in CLOUD_SENSORS if d.key == "cloud_last_failure_kind")
    sensor = AmbientikaCloudSensor("entry", hub, description)
    monkeypatch.setattr(
        AmbientikaCloudSensor, "state", property(lambda self: self.native_value)
    )
    sensor.async_write_ha_state = MagicMock()
    sensor._last_written = sensor._signature()

    sensor._on_hub(True, hub.cloud_health)
    sensor.async_write_ha_state.assert_not_called()

    hub.cloud_health = CloudHealth(
        last_failure_kind="timeout", failures_by_kind={"timeout": 2}
    )
    sensor._on_hub(True, hub.cloud_health)
    sensor.async_write_ha_state.assert_called_once()
