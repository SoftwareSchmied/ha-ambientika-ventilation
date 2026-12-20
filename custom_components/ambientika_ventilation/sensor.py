"""Sensor platform for Ambientika."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import AmbientikaRuntimeData
from .analytics_descriptions import DerivedDescription
from .analytics_manager import AmbientikaAnalytics, DerivedTarget
from .const import (
    AIR_QUALITY_LEVELS,
    API_TO_HA,
    FAN_SPEED_INDEX,
    FAN_SPEEDS,
    FILTER_STATUS_INDEX,
    FILTER_STATUSES,
    HUMIDITY_LEVEL_INDEX,
    HUMIDITY_LEVELS,
    LIGHT_SENSOR_LEVELS,
    LOCAL_UDP_OFF,
    OPERATING_MODE_INDEX,
    REPORTED_OPERATING_MODES,
    SIGNAL_RAW_OFFSET,
    SLAVE_ROLES,
)
from .coordinator import AmbientikaCoordinator
from .derived_entity import AmbientikaDerivedEntity
from .entity import (
    AmbientikaCloudEntity,
    AmbientikaEntity,
    AmbientikaHubEntity,
    HubFields,
    house_device_info,
    hub_device_serials,
    hub_entity_wanted,
    with_variants,
)
from .hub import (
    DATA_SOURCE_CLOUD,
    DATA_SOURCE_DEGRADED,
    DATA_SOURCE_LOCAL,
    DATA_SOURCE_OFFLINE,
    AmbientikaHub,
)
from .local.models import Coupling, Direction, LocalSpeed
from .models import AmbientikaDevice, AmbientikaDeviceData, AmbientikaStatus
from .neuracell_ha import neuracell_sensors
from .unit_sensors import new_unit_health_sensors

PARALLEL_UPDATES = 0

ValueFn = Callable[[AmbientikaStatus], Any]
DeviceValueFn = Callable[[AmbientikaDevice], Any]
DeviceAttributesFn = Callable[[AmbientikaDevice], dict[str, Any]]


@dataclass(frozen=True, kw_only=True)
class AmbientikaSensorDescription(SensorEntityDescription):
    """Describe an Ambientika sensor."""

    value_fn: ValueFn
    enum_values: tuple[str, ...] = ()
    effective: bool = False
    """Show the status with a recorded filter maintenance of a slave."""


@dataclass(frozen=True, kw_only=True)
class AmbientikaDeviceSensorDescription(SensorEntityDescription):
    """Describe a static or slowly changing diagnostic value."""

    value_fn: DeviceValueFn
    enum_values: tuple[str, ...] = ()
    attributes_fn: DeviceAttributesFn | None = None


@dataclass(frozen=True, kw_only=True)
class AmbientikaHubSensorDescription(SensorEntityDescription, HubFields):
    """Describe a sensor whose value comes from the hub."""


@dataclass(frozen=True, kw_only=True)
class AmbientikaCloudSensorDescription(SensorEntityDescription):
    """Describe a cloud-health diagnostic of the account."""

    value_fn: Callable[[AmbientikaHub], Any]


@dataclass(frozen=True, kw_only=True)
class AmbientikaHouseSensorDescription(SensorEntityDescription):
    """Describe a diagnostic value of the house (location and time)."""

    value_fn: DeviceValueFn


def signal_dbm(raw: int | None) -> int | None:
    """Return the signal in dBm: the raw byte is a signed 8-bit value.

    The cloud sends it unsigned (``dBm + 256``); only 128..255 (-128..-1 dBm)
    are plausible, anything else is a bad packet and stays unknown.
    """
    if raw is None or not 128 <= raw <= 255:
        return None
    return raw - SIGNAL_RAW_OFFSET


def _index_value(field: str, index: dict[str, int]) -> ValueFn:
    """Return the reader of the numeric twin of one status field."""
    return lambda status: index.get(getattr(status, field))


# (key prefix, status field, index of the value) of the numeric twins. The twins
# let long-term statistics follow an enum; the indexes are in ``const``.
NUMERIC_TWINS: tuple[tuple[str, str, dict[str, int]], ...] = (
    ("operating_mode", "operating_mode", OPERATING_MODE_INDEX),
    ("fan_speed", "fan_speed", FAN_SPEED_INDEX),
    ("humidity_level", "humidity_level", HUMIDITY_LEVEL_INDEX),
    ("filter_status", "filter_status", FILTER_STATUS_INDEX),
)

SENSORS = (
    AmbientikaSensorDescription(
        key="temperature",
        translation_key="temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda status: status.temperature,
    ),
    AmbientikaSensorDescription(
        key="humidity",
        translation_key="humidity",
        device_class=SensorDeviceClass.HUMIDITY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda status: status.humidity,
    ),
    AmbientikaSensorDescription(
        key="air_quality",
        translation_key="air_quality",
        device_class=SensorDeviceClass.ENUM,
        value_fn=lambda status: status.air_quality,
        enum_values=AIR_QUALITY_LEVELS,
    ),
    AmbientikaSensorDescription(
        key="filter_status",
        translation_key="filter_status",
        device_class=SensorDeviceClass.ENUM,
        value_fn=lambda status: status.filter_status,
        enum_values=FILTER_STATUSES,
        effective=True,
    ),
    AmbientikaSensorDescription(
        key="filter_status_raw",
        translation_key="filter_status_raw",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda status: status.filter_status,
        enum_values=FILTER_STATUSES,
    ),
    AmbientikaSensorDescription(
        key="packet_type",
        translation_key="packet_type",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda status: status.packet_type,
    ),
    AmbientikaSensorDescription(
        key="last_operating_mode",
        translation_key="last_operating_mode",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda status: status.last_operating_mode,
        enum_values=REPORTED_OPERATING_MODES,
    ),
    AmbientikaSensorDescription(
        key="operating_mode_reported",
        translation_key="operating_mode_reported",
        device_class=SensorDeviceClass.ENUM,
        entity_registry_enabled_default=False,
        value_fn=lambda status: status.operating_mode,
        enum_values=REPORTED_OPERATING_MODES,
    ),
    AmbientikaSensorDescription(
        key="humidity_level_reported",
        translation_key="humidity_level_reported",
        device_class=SensorDeviceClass.ENUM,
        entity_registry_enabled_default=False,
        value_fn=lambda status: status.humidity_level,
        enum_values=HUMIDITY_LEVELS,
    ),
    AmbientikaSensorDescription(
        key="light_sensor_level_reported",
        translation_key="light_sensor_level_reported",
        device_class=SensorDeviceClass.ENUM,
        entity_registry_enabled_default=False,
        value_fn=lambda status: status.light_sensor_level,
        enum_values=LIGHT_SENSOR_LEVELS,
    ),
    AmbientikaSensorDescription(
        key="signal_strength",
        translation_key="signal_strength",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda status: status.signal_strength,
    ),
    AmbientikaSensorDescription(
        key="humidity_raw",
        translation_key="humidity_raw",
        device_class=SensorDeviceClass.HUMIDITY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda status: status.humidity_raw,
    ),
    AmbientikaSensorDescription(
        key="signal_strength_dbm",
        translation_key="signal_strength_dbm",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda status: signal_dbm(status.signal_strength),
    ),
    AmbientikaSensorDescription(
        key="fan_speed",
        translation_key="fan_speed",
        device_class=SensorDeviceClass.ENUM,
        value_fn=lambda status: status.fan_speed,
        enum_values=FAN_SPEEDS,
    ),
    *(
        AmbientikaSensorDescription(
            key=f"{key}_num",
            translation_key=f"{key}_num",
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            value_fn=_index_value(field, index),
        )
        for key, field, index in NUMERIC_TWINS
    ),
)

DEVICE_SENSORS = (
    AmbientikaDeviceSensorDescription(
        key="device_type",
        translation_key="device_type",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.device_type,
    ),
    AmbientikaDeviceSensorDescription(
        key="device_subtype",
        translation_key="device_subtype",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.device_subtype,
    ),
    AmbientikaDeviceSensorDescription(
        key="device_role",
        translation_key="device_role",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.role,
        enum_values=(
            "Master",
            "SlaveEqualMaster",
            "SlaveOppositeMaster",
            "NotConfigured",
        ),
    ),
    AmbientikaDeviceSensorDescription(
        key="installation",
        translation_key="installation",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.installation,
    ),
    AmbientikaDeviceSensorDescription(
        key="micro_firmware",
        translation_key="micro_firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.micro_firmware,
    ),
    AmbientikaDeviceSensorDescription(
        key="radio_firmware",
        translation_key="radio_firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.radio_firmware,
    ),
    AmbientikaDeviceSensorDescription(
        key="radio_at_firmware",
        translation_key="radio_at_firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.radio_at_firmware,
    ),
    AmbientikaDeviceSensorDescription(
        key="house",
        translation_key="house",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.house_name,
        attributes_fn=lambda device: _without_none(
            {
                "timezone": device.house_timezone,
                "iana_timezone": device.house_iana_timezone,
                "zones_count": device.house_zones_count,
                "devices_count": device.house_devices_count,
            }
        ),
    ),
    AmbientikaDeviceSensorDescription(
        key="zone",
        translation_key="zone",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.zone_name,
        attributes_fn=lambda device: _without_none(
            {"zone_id": device.zone_id, "zone_index": device.zone_index}
        ),
    ),
    AmbientikaDeviceSensorDescription(
        key="room",
        translation_key="room",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.room_name,
        attributes_fn=lambda device: _without_none(
            {
                "room_id": device.room_id,
                "devices_count": device.room_devices_count,
            }
        ),
    ),
    AmbientikaDeviceSensorDescription(
        key="device_id",
        translation_key="device_id",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.device_id,
    ),
    AmbientikaDeviceSensorDescription(
        key="house_id",
        translation_key="house_id",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.house_id,
    ),
    AmbientikaDeviceSensorDescription(
        key="room_id",
        translation_key="room_id",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.room_id,
    ),
    AmbientikaDeviceSensorDescription(
        key="zone_id",
        translation_key="zone_id",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.zone_id,
    ),
    AmbientikaDeviceSensorDescription(
        key="zone_index",
        translation_key="zone_index",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.zone_index,
    ),
)


def _options(enum: type[Direction] | type[Coupling] | type[LocalSpeed]) -> list[str]:
    return [item.value for item in enum if item.value != "unknown"]


_LAST_SEEN, _LAST_SEEN_CLOUD, _LAST_SEEN_LOCAL = with_variants(
    AmbientikaHubSensorDescription(
        key="last_seen",
        translation_key="last_seen",
        datapoint="last_seen",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        throttled=True,
    )
)

HUB_SENSORS: tuple[AmbientikaHubSensorDescription, ...] = (
    AmbientikaHubSensorDescription(
        key="direction",
        translation_key="direction",
        datapoint="direction",
        local_only=True,
        device_class=SensorDeviceClass.ENUM,
        options=_options(Direction),
    ),
    AmbientikaHubSensorDescription(
        key="physical_stage",
        translation_key="physical_stage",
        datapoint="physical_stage",
        local_only=True,
        device_class=SensorDeviceClass.ENUM,
        options=_options(LocalSpeed),
    ),
    AmbientikaHubSensorDescription(
        key="coupling",
        translation_key="coupling",
        datapoint="coupling",
        local_only=True,
        device_class=SensorDeviceClass.ENUM,
        options=_options(Coupling),
    ),
    AmbientikaHubSensorDescription(
        key="data_source",
        translation_key="data_source",
        datapoint="data_source",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
        options=[
            DATA_SOURCE_LOCAL,
            DATA_SOURCE_CLOUD,
            DATA_SOURCE_DEGRADED,
            DATA_SOURCE_OFFLINE,
        ],
    ),
    AmbientikaHubSensorDescription(
        key="heartbeat_age",
        translation_key="heartbeat_age",
        datapoint="heartbeat_age",
        local_only=True,
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_display_precision=0,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        throttled=True,
    ),
    _LAST_SEEN,
    _LAST_SEEN_CLOUD,
    replace(_LAST_SEEN_LOCAL, entity_registry_enabled_default=True),
)

CLOUD_SENSORS: tuple[AmbientikaCloudSensorDescription, ...] = (
    AmbientikaCloudSensorDescription(
        key="cloud_consecutive_failures",
        translation_key="cloud_consecutive_failures",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda hub: hub.cloud_health.consecutive_failures,
    ),
    AmbientikaCloudSensorDescription(
        key="cloud_success_rate",
        translation_key="cloud_success_rate",
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda hub: (
            None
            if hub.cloud_health.success_rate is None
            else hub.cloud_health.success_rate * 100
        ),
    ),
    AmbientikaCloudSensorDescription(
        key="cloud_last_latency",
        translation_key="cloud_last_latency",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda hub: hub.cloud_health.last_latency_s,
    ),
    AmbientikaCloudSensorDescription(
        key="cloud_last_success",
        translation_key="cloud_last_success",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda hub: hub.cloud_health.last_success_at,
    ),
    AmbientikaCloudSensorDescription(
        key="cloud_last_failure_kind",
        translation_key="cloud_last_failure_kind",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda hub: hub.cloud_health.last_failure_kind,
    ),
)


def derived_sensor_description(derived: DerivedDescription) -> SensorEntityDescription:
    """Return the Home Assistant description of a derived sensor."""
    return SensorEntityDescription(
        key=derived.key,
        translation_key=derived.key,
        device_class=(
            SensorDeviceClass(derived.device_class) if derived.device_class else None
        ),
        native_unit_of_measurement=derived.unit,
        state_class=(
            SensorStateClass(derived.state_class) if derived.state_class else None
        ),
        entity_category=(
            EntityCategory(derived.entity_category) if derived.entity_category else None
        ),
        entity_registry_enabled_default=derived.enabled_default,
        suggested_display_precision=derived.precision,
        options=list(derived.options) or None,
    )


def _house_time(device: AmbientikaDevice) -> datetime | None:
    """Return the house time reported at the last discovery as an aware time."""
    if device.house_current_time is None:
        return None
    parsed = dt_util.parse_datetime(device.house_current_time)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        zone = (
            dt_util.get_time_zone(device.house_iana_timezone)
            if device.house_iana_timezone
            else None
        )
        parsed = parsed.replace(tzinfo=zone or dt_util.get_default_time_zone())
    return parsed


def _house_time_zone(device: AmbientikaDevice) -> str | None:
    if device.house_iana_timezone:
        return device.house_iana_timezone
    if device.house_timezone is not None:
        return f"UTC{device.house_timezone:+d}"
    return None


HOUSE_SENSORS = (
    AmbientikaHouseSensorDescription(
        key="address",
        translation_key="house_address",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.house_address,
    ),
    AmbientikaHouseSensorDescription(
        key="latitude",
        translation_key="house_latitude",
        native_unit_of_measurement="°",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.house_latitude,
    ),
    AmbientikaHouseSensorDescription(
        key="longitude",
        translation_key="house_longitude",
        native_unit_of_measurement="°",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda device: device.house_longitude,
    ),
    AmbientikaHouseSensorDescription(
        key="time_zone",
        translation_key="house_time_zone",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=_house_time_zone,
    ),
    AmbientikaHouseSensorDescription(
        key="time",
        translation_key="house_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=_house_time,
    ),
)


def _house_device(
    coordinator: AmbientikaCoordinator, house_id: int
) -> AmbientikaDevice:
    """Return a device of the house; its house fields are the same for all."""
    return next(
        item.device
        for item in coordinator.data.devices.values()
        if item.device.house_id == house_id
    )


def _house_value(
    coordinator: AmbientikaCoordinator,
    house_id: int,
    description: AmbientikaHouseSensorDescription,
) -> Any:
    """Return the value of a house sensor, None if the house or value is gone."""
    device = next(
        (
            item.device
            for item in coordinator.data.devices.values()
            if item.device.house_id == house_id
        ),
        None,
    )
    return None if device is None else description.value_fn(device)


def _enum_state(value: object, known: tuple[str, ...]) -> str | None:
    """Return the translated state of a known enum value, else unknown."""
    return API_TO_HA.get(value) if isinstance(value, str) and value in known else None


def _without_none(values: dict[str, Any]) -> dict[str, Any]:
    """Remove absent optional metadata from entity attributes."""
    return {key: value for key, value in values.items() if value is not None}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[AmbientikaRuntimeData],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up sensors and add sensors for devices discovered later."""
    coordinator = entry.runtime_data.coordinator
    known_devices: set[str] = set()
    known_diagnostics: set[tuple[str, str]] = set()
    known_schedules: set[str] = set()
    known_zone_mode: set[str] = set()
    known_hub: set[str] = set()
    known_derived: set[str] = set()
    known_house: set[tuple[int, str]] = set()
    known_health: set[str] = set()
    runtime = entry.runtime_data
    hub = runtime.hub
    local_off = runtime.local.mode == LOCAL_UDP_OFF

    @callback
    def add_new_entities() -> None:
        serials = {
            serial
            for serial, device_data in coordinator.data.devices.items()
            if device_data.status is not None
        } - known_devices
        entities: list[SensorEntity] = [
            AmbientikaSensor(coordinator, serial, description)
            for serial in serials
            for description in SENSORS
        ]
        for serial, device_data in coordinator.data.devices.items():
            for description in DEVICE_SENSORS:
                key = (serial, description.key)
                if (
                    key not in known_diagnostics
                    and description.value_fn(device_data.device) is not None
                ):
                    entities.append(
                        AmbientikaDeviceSensor(coordinator, serial, description)
                    )
                    known_diagnostics.add(key)
            if device_data.schedule is not None and serial not in known_schedules:
                entities.append(AmbientikaScheduleSensor(coordinator, serial))
                known_schedules.add(serial)
            if serial not in known_zone_mode and is_slave(device_data):
                entities.append(AmbientikaZoneModeSensor(coordinator, serial))
                known_zone_mode.add(serial)
        hub_serials = hub_device_serials(coordinator) - known_hub
        entities.extend(
            AmbientikaHubSensor(
                coordinator, hub, serial, description, runtime.raw_variants
            )
            for serial in sorted(hub_serials)
            for description in HUB_SENSORS
            if hub_entity_wanted(description, local_off)
        )
        houses = {
            house_id
            for device_data in coordinator.data.devices.values()
            if (house_id := device_data.device.house_id) is not None
        }
        entities.extend(
            AmbientikaHouseSensor(coordinator, house_id, description)
            for house_id in sorted(houses)
            for description in HOUSE_SENSORS
            if (house_id, description.key) not in known_house
            and _house_value(coordinator, house_id, description) is not None
        )
        entities.extend(new_unit_health_sensors(coordinator, known_health))
        derived = [
            target
            for target in runtime.analytics.targets("sensor")
            if target.unique_id not in known_derived
        ]
        entities.extend(AmbientikaDerivedSensor(runtime.analytics, t) for t in derived)
        if entities:
            async_add_entities(entities)
            known_devices.update(serials)
            known_hub.update(hub_serials)
            known_derived.update(target.unique_id for target in derived)
            known_house.update(
                (house_id, description.key)
                for house_id in houses
                for description in HOUSE_SENSORS
                if _house_value(coordinator, house_id, description) is not None
            )

    async_add_entities(
        AmbientikaCloudSensor(entry.entry_id, hub, description)
        for description in CLOUD_SENSORS
    )
    if protection := neuracell_sensors(runtime.neuracell, entry.entry_id):
        async_add_entities(protection)
    add_new_entities()
    entry.async_on_unload(coordinator.async_add_topology_listener(add_new_entities))


class AmbientikaSensor(AmbientikaEntity, SensorEntity):
    """Represent a measurement or diagnostic value."""

    entity_description: AmbientikaSensorDescription

    def __init__(
        self,
        coordinator: AmbientikaCoordinator,
        serial: str,
        description: AmbientikaSensorDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, serial, description.key)
        self.entity_description = description
        if description.enum_values:
            self._attr_options = [API_TO_HA[value] for value in description.enum_values]

    @property
    def native_value(self) -> Any:
        """Return the parsed and normalized sensor value."""
        status = self._shown_status
        if status is None:
            return None
        value = self.entity_description.value_fn(status)
        if self.entity_description.enum_values:
            return _enum_state(value, self.entity_description.enum_values)
        return value

    @property
    def _shown_status(self) -> AmbientikaStatus | None:
        """Return the status this sensor reads: the effective one if described."""
        if self.entity_description.effective:
            return self.effective_status
        return self.status

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Keep the raw value when the cloud sends something not yet known."""
        description = self.entity_description
        status = self._shown_status
        if status is None or not description.enum_values:
            return None
        value = description.value_fn(status)
        if value is not None and _enum_state(value, description.enum_values) is None:
            return {"raw_value": str(value)}
        return None


class AmbientikaDeviceSensor(AmbientikaEntity, SensorEntity):
    """Represent static device metadata as an optional diagnostic entity."""

    entity_description: AmbientikaDeviceSensorDescription

    def __init__(
        self,
        coordinator: AmbientikaCoordinator,
        serial: str,
        description: AmbientikaDeviceSensorDescription,
    ) -> None:
        """Initialize the metadata sensor."""
        super().__init__(coordinator, serial, description.key)
        self.entity_description = description
        if description.enum_values:
            self._attr_options = [API_TO_HA[value] for value in description.enum_values]

    @property
    def available(self) -> bool:
        """Keep metadata available independently of a status packet."""
        return (
            self.coordinator.last_update_success
            and self._serial in self.coordinator.data.devices
            and self.native_value is not None
        )

    @property
    def native_value(self) -> Any:
        """Return the parsed device metadata value."""
        value = self.entity_description.value_fn(self.device_data.device)
        if self.entity_description.enum_values:
            return _enum_state(value, self.entity_description.enum_values)
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose related topology metadata without creating entity clutter."""
        attributes_fn = self.entity_description.attributes_fn
        return attributes_fn(self.device_data.device) if attributes_fn else None


def is_slave(device_data: AmbientikaDeviceData) -> bool:
    """Return whether the unit follows a zone master (by discovery or status)."""
    status = device_data.status
    return device_data.device.role in SLAVE_ROLES or (
        status is not None and status.device_role in SLAVE_ROLES
    )


class AmbientikaZoneModeSensor(AmbientikaEntity, SensorEntity):
    """Operating mode of the zone master, shown on a slave unit.

    A slave has no mode of its own; it runs along with the master of its zone
    (same house and zone). The state is unavailable while no master is known or
    the master has no status.
    """

    _attr_translation_key = "zone_operating_mode"
    _attr_device_class = SensorDeviceClass.ENUM

    def __init__(self, coordinator: AmbientikaCoordinator, serial: str) -> None:
        """Initialize the zone master mode sensor of one slave."""
        super().__init__(coordinator, serial, "zone_operating_mode")
        self._attr_options = [API_TO_HA[mode] for mode in REPORTED_OPERATING_MODES]

    @property
    def _master_status(self) -> AmbientikaStatus | None:
        """Return the status of the master of this unit's zone, if it has one."""
        device = self.device_data.device
        if device.house_id is None or device.zone_index is None:
            return None
        for serial, item in self.coordinator.data.devices.items():
            if (
                item.device.role == "Master"
                and item.device.house_id == device.house_id
                and item.device.zone_index == device.zone_index
                and serial not in self.coordinator.data.failed_devices
            ):
                return item.status
        return None

    @property
    def available(self) -> bool:
        """Follow the master's status instead of this unit's own."""
        return (
            self.coordinator.last_update_success
            and self._serial in self.coordinator.data.devices
            and self._master_status is not None
        )

    @property
    def native_value(self) -> str | None:
        """Return the master's operating mode (unknown values stay unknown)."""
        status = self._master_status
        if status is None:
            return None
        return _enum_state(status.operating_mode, REPORTED_OPERATING_MODES)

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        """Keep the raw mode when the cloud reports one that is not known."""
        status = self._master_status
        mode = None if status is None else status.operating_mode
        if mode is not None and self.native_value is None:
            return {"raw_value": str(mode)}
        return None


class AmbientikaScheduleSensor(AmbientikaEntity, SensorEntity):
    """Expose the number and content of configured weekly time slots."""

    _attr_translation_key = "schedule_entries"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _unrecorded_attributes = frozenset({"time_slots"})
    """The slot list can exceed the recorder's attribute size limit."""

    def __init__(self, coordinator: AmbientikaCoordinator, serial: str) -> None:
        """Initialize the schedule summary sensor."""
        super().__init__(coordinator, serial, "schedule_entries")

    @property
    def native_value(self) -> int | None:
        """Return the number of configured weekly time slots."""
        schedule = self.device_data.schedule
        return len(schedule.time_slots) if schedule is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return normalized read-only schedule details."""
        schedule = self.device_data.schedule
        if schedule is None:
            return {}
        return {
            "schedule_id": schedule.schedule_id,
            "zone_id": schedule.zone_id,
            "device_id": schedule.device_id,
            "time_slots": [
                {
                    "id": slot.slot_id,
                    "day_of_week": slot.day_of_week,
                    "start_time": slot.start_time,
                    "end_time": slot.end_time,
                    "operating_mode": slot.operating_mode,
                    "fan_speed": slot.fan_speed,
                    "humidity_level": slot.humidity_level,
                    "light_sensor_level": slot.light_sensor_level,
                    "schedule_id": slot.schedule_id,
                }
                for slot in schedule.time_slots
            ],
        }


class AmbientikaHubSensor(AmbientikaHubEntity, SensorEntity):
    """Sensor whose value is resolved by the hub from cloud and local data."""

    entity_description: AmbientikaHubSensorDescription

    def __init__(
        self,
        coordinator: AmbientikaCoordinator,
        hub: AmbientikaHub,
        serial: str,
        description: AmbientikaHubSensorDescription,
        raw_variants: bool = False,
    ) -> None:
        """Initialize the hub-backed sensor."""
        super().__init__(coordinator, hub, serial, description, raw_variants)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        """Return the resolved value; enum values outside the options are unknown."""
        value = self.hub_value
        options = self.entity_description.options
        if options is not None and value not in options:
            return None
        return value


class AmbientikaCloudSensor(AmbientikaCloudEntity, SensorEntity):
    """Cloud-health diagnostic of the account."""

    entity_description: AmbientikaCloudSensorDescription

    def __init__(
        self,
        entry_id: str,
        hub: AmbientikaHub,
        description: AmbientikaCloudSensorDescription,
    ) -> None:
        """Initialize the cloud-health sensor."""
        super().__init__(entry_id, hub, description.key)
        self.entity_description = description
        self._wall: tuple[float, datetime] | None = None

    @property
    def native_value(self) -> Any:
        """Return the health value; monotonic stamps become wall clock times."""
        value = self.entity_description.value_fn(self._hub)
        if self.entity_description.device_class is not SensorDeviceClass.TIMESTAMP:
            return value
        if value is None:
            return None
        if self._wall is None or self._wall[0] != value:
            age = timedelta(seconds=max(time.monotonic() - value, 0.0))
            self._wall = (value, (dt_util.utcnow() - age).replace(microsecond=0))
        return self._wall[1]

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Show the failure counts by kind next to the last failure kind."""
        if self.entity_description.key != "cloud_last_failure_kind":
            return None
        return dict(self._hub.cloud_health.failures_by_kind) or None


class AmbientikaDerivedSensor(AmbientikaDerivedEntity, SensorEntity):
    """Sensor of one derived value (see ``analytics_descriptions``)."""

    def __init__(self, analytics: AmbientikaAnalytics, target: DerivedTarget) -> None:
        """Initialize the sensor from its derived description."""
        super().__init__(analytics, target)
        self.entity_description = derived_sensor_description(target.description)

    @property
    def native_value(self) -> Any:
        """Return the last reported value (enum values must be known options)."""
        options = self._derived.options
        if options and self._value not in options:
            return None
        return self._value


class AmbientikaHouseSensor(CoordinatorEntity[AmbientikaCoordinator], SensorEntity):
    """Diagnostic value of the house, shown on the house device.

    Address, coordinates and the house time are identifying data: they are
    separate entities that are disabled by default, never attributes of other
    entities and never part of the diagnostics.
    """

    _attr_has_entity_name = True
    entity_description: AmbientikaHouseSensorDescription

    def __init__(
        self,
        coordinator: AmbientikaCoordinator,
        house_id: int,
        description: AmbientikaHouseSensorDescription,
    ) -> None:
        """Initialize the sensor of one house."""
        super().__init__(coordinator)
        self.entity_description = description
        self._house_id = house_id
        self._attr_unique_id = f"{house_id}_{description.key}"
        self._attr_device_info = house_device_info(
            house_id, _house_device(coordinator, house_id).house_name
        )

    @property
    def native_value(self) -> Any:
        """Return the value reported for the house."""
        return _house_value(self.coordinator, self._house_id, self.entity_description)

    @property
    def available(self) -> bool:
        """Report a state while the cloud reports the house value."""
        return super().available and self.native_value is not None
