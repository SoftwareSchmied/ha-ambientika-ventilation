"""Diagnostic sensors about the reliability of one unit's readings."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import callback

from .const import FILTER_RESET_STATES
from .coordinator import AmbientikaCoordinator
from .entity import AmbientikaEntity

FILTER_RESET_STATUS = SensorEntityDescription(
    key="filter_reset_status",
    translation_key="filter_reset_status",
    device_class=SensorDeviceClass.ENUM,
    options=list(FILTER_RESET_STATES),
    entity_category=EntityCategory.DIAGNOSTIC,
    entity_registry_enabled_default=False,
)
FAILED_READINGS = SensorEntityDescription(
    key="failed_readings",
    translation_key="failed_readings",
    state_class=SensorStateClass.TOTAL_INCREASING,
    entity_category=EntityCategory.DIAGNOSTIC,
    entity_registry_enabled_default=False,
)


class _UnitHealthSensor(AmbientikaEntity, SensorEntity):
    """Base of the sensors that follow the coordinator's health listeners."""

    def __init__(
        self,
        coordinator: AmbientikaCoordinator,
        serial: str,
        description: SensorEntityDescription,
    ) -> None:
        """Initialize the sensor of one unit."""
        super().__init__(coordinator, serial, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        """Report a state while the unit belongs to the account, even offline."""
        return self._serial in self.coordinator.data.devices

    async def async_added_to_hass(self) -> None:
        """Follow the counters, which change without new coordinator data."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.async_add_health_listener(self._on_health)
        )

    @callback
    def _on_health(self) -> None:
        self.async_write_ha_state()


class AmbientikaFilterResetStatusSensor(_UnitHealthSensor):
    """Outcome of the last filter reset: idle, running, confirmed, unconfirmed."""

    def __init__(self, coordinator: AmbientikaCoordinator, serial: str) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, serial, FILTER_RESET_STATUS)

    @property
    def native_value(self) -> str:
        """Return the state of the last filter reset."""
        return self.coordinator.filter_reset_status(self._serial)


class AmbientikaFailedReadingsSensor(_UnitHealthSensor):
    """Number of failed status readings; the attributes describe the last outage."""

    _unrecorded_attributes = frozenset(
        {"current_streak", "last_failure_at", "outage_running", "outage_start"}
    )

    def __init__(self, coordinator: AmbientikaCoordinator, serial: str) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, serial, FAILED_READINGS)

    @property
    def native_value(self) -> int:
        """Return the failed readings since the integration started."""
        return self.coordinator.failed_readings.stats(self._serial).total

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the running streak and the last outage."""
        return self.coordinator.failed_readings.stats(self._serial).attributes()


def new_unit_health_sensors(
    coordinator: AmbientikaCoordinator, known: set[str]
) -> list[SensorEntity]:
    """Return the health sensors of units that do not have them yet."""
    entities: list[SensorEntity] = []
    for serial, device_data in coordinator.data.devices.items():
        if serial in known or device_data.device.role == "NotConfigured":
            continue
        known.add(serial)
        entities.append(AmbientikaFilterResetStatusSensor(coordinator, serial))
        entities.append(AmbientikaFailedReadingsSensor(coordinator, serial))
    return entities
