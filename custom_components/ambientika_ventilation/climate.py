"""Climate platform: one card per controllable Ambientika unit.

The entity mirrors the fan and the selects for users who want a single card
(the vendor integration has one too). It is a ventilation unit, not a
thermostat: there is no target temperature and no ``hvac_action``. Every command
goes through the coordinator's write path (merging, locks, read-back).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import AmbientikaRuntimeData
from .analytics_manager import AmbientikaAnalytics
from .const import (
    API_TO_HA,
    CLIMATE_HUMIDITY_STEP,
    CLIMATE_MAX_HUMIDITY,
    CLIMATE_MIN_HUMIDITY,
    HUMIDITY_LEVEL_PERCENT,
    HUMIDITY_LEVELS,
    WRITABLE_FAN_SPEEDS,
    mode_allows_setting,
    operating_modes_for_device,
    turn_on_mode,
)
from .coordinator import AmbientikaCoordinator
from .entity import AmbientikaEntity
from .errors import validation_error
from .models import is_controllable_device, turbo_usable

PARALLEL_UPDATES = 1

# Home Assistant 2026.11 introduced ``native_current_temperature`` and
# ``native_temperature_unit`` and deprecates the classic names (a warning is
# logged at import for entities that still provide them). Older versions only
# know the classic names, so the class body picks one set when it is created.
NATIVE_TEMPERATURE_API = hasattr(ClimateEntity, "native_current_temperature")

# Fan speeds the user can choose, in the order they are offered.
_SETTABLE_SPEEDS = WRITABLE_FAN_SPEEDS[:3]


def humidity_level_for_percent(percent: float) -> str:
    """Return the API humidity level whose percentage is closest to ``percent``.

    A tie between two levels goes to the drier one.
    """
    return min(
        HUMIDITY_LEVELS,
        key=lambda level: (
            abs(HUMIDITY_LEVEL_PERCENT[level] - percent),
            level != "Dry",
        ),
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[AmbientikaRuntimeData],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up climate entities and add the ones of units discovered later."""
    coordinator = entry.runtime_data.coordinator
    analytics = entry.runtime_data.analytics
    known: set[str] = set()

    @callback
    def add_new_entities() -> None:
        serials = {
            serial
            for serial, device_data in coordinator.data.devices.items()
            if device_data.status is not None
            and is_controllable_device(device_data.device, device_data.status)
        } - known
        if serials:
            async_add_entities(
                AmbientikaClimate(coordinator, analytics, serial)
                for serial in sorted(serials)
            )
            known.update(serials)

    add_new_entities()
    entry.async_on_unload(coordinator.async_add_topology_listener(add_new_entities))


class AmbientikaClimate(AmbientikaEntity, ClimateEntity):
    """Power, operating mode, fan speed and humidity target of one unit."""

    _attr_name = None
    _attr_translation_key = "ventilation"
    if NATIVE_TEMPERATURE_API:
        _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    else:
        _attr_temperature_unit = UnitOfTemperature.CELSIUS  # type: ignore[misc,unused-ignore]
    _attr_min_humidity = CLIMATE_MIN_HUMIDITY
    _attr_max_humidity = CLIMATE_MAX_HUMIDITY
    _attr_target_humidity_step = CLIMATE_HUMIDITY_STEP

    def __init__(
        self,
        coordinator: AmbientikaCoordinator,
        analytics: AmbientikaAnalytics,
        serial: str,
    ) -> None:
        """Initialize the climate entity of one unit."""
        super().__init__(coordinator, serial, "climate")
        self._analytics = analytics
        self._attr_hvac_modes = [HVACMode.OFF, HVACMode.FAN_ONLY]

    async def async_added_to_hass(self) -> None:
        """Follow the derived room values besides the coordinator."""
        await super().async_added_to_hass()
        self.async_on_remove(self._analytics.subscribe(self._serial, self._on_derived))

    @callback
    def _on_derived(self, changed: Mapping[str, Any]) -> None:
        if "room_temperature" in changed or "room_humidity" in changed:
            self.async_write_ha_state()

    # --- state -------------------------------------------------------------

    @property
    def supported_features(self) -> ClimateEntityFeature:
        """Offer what the unit's mode allows.

        A filter or schedule lock does not remove the features: the write path
        then refuses with a translated error that names the lock.
        """
        status = self.status
        if status is None:
            return ClimateEntityFeature(0)
        features = (
            ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
            | ClimateEntityFeature.PRESET_MODE
        )
        # An automatic Night or Turbo speed (reported in Auto and Smart) is shown
        # read-only; writing stays limited to the settable speeds.
        if mode_allows_setting(
            status.operating_mode, "fan_speed"
        ) or status.fan_speed in ("Night", "Turbo"):
            features |= ClimateEntityFeature.FAN_MODE
        if mode_allows_setting(status.operating_mode, "humidity_level"):
            features |= ClimateEntityFeature.TARGET_HUMIDITY
        return features

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Return off while the unit is off, else fan only."""
        if self.status is None or self.status.operating_mode is None:
            return None
        if self.status.operating_mode == "Off":
            return HVACMode.OFF
        return HVACMode.FAN_ONLY

    @property
    def preset_modes(self) -> list[str]:
        """Return the writable operating modes of this device type, except Off."""
        return [API_TO_HA[mode] for mode in self._modes_for_device if mode != "Off"]

    @property
    def preset_mode(self) -> str | None:
        """Return the operating mode (unknown while off or for a retired mode)."""
        mode = self.status.operating_mode if self.status else None
        if mode is None or mode == "Off" or mode not in self._modes_for_device:
            return None
        return API_TO_HA[mode]

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        """Name the active lock and keep the raw mode of an unknown preset."""
        attributes: dict[str, str] = {}
        if (lock := self.controls_lock) is not None:
            attributes["controls_locked_by"] = lock
        mode = self.status.operating_mode if self.status else None
        if mode is not None and mode != "Off" and self.preset_mode is None:
            attributes["raw_value"] = str(mode)
        return attributes or None

    @property
    def fan_modes(self) -> list[str]:
        """Return the settable speeds plus Night/Turbo while they are reported."""
        modes = [API_TO_HA[speed] for speed in self._settable_speeds]
        reported = self.status.fan_speed if self.status else None
        for read_only in ("Night", "Turbo"):
            if reported == read_only and read_only not in self._settable_speeds:
                modes.append(API_TO_HA[read_only])
        return modes

    @property
    def fan_mode(self) -> str | None:
        """Return the reported fan speed (Night and Turbo are shown, not set)."""
        speed = self.status.fan_speed if self.status else None
        return API_TO_HA.get(speed) if speed is not None else None

    def _room_temperature(self) -> float | None:
        """Return the last valid room temperature, else the unit's reading."""
        valid = self._analytics.values(self._serial).get("room_temperature")
        if valid is not None:
            return float(valid)
        return None if self.status is None else self.status.temperature

    if NATIVE_TEMPERATURE_API:

        @property
        def native_current_temperature(self) -> float | None:
            """Return the room temperature in the unit's native unit (Celsius)."""
            return self._room_temperature()

    else:

        @property  # type: ignore[misc,unused-ignore]
        def current_temperature(self) -> float | None:
            """Return the room temperature (Home Assistant before 2026.11)."""
            return self._room_temperature()

    @property
    def current_humidity(self) -> float | None:
        """Return the last valid room humidity, else the unit's reading."""
        valid = self._analytics.values(self._serial).get("room_humidity")
        if valid is not None:
            return float(valid)
        return None if self.status is None else self.status.humidity

    @property
    def target_humidity(self) -> float | None:
        """Return the humidity (%) of the unit's target level."""
        level = self.status.humidity_level if self.status else None
        return HUMIDITY_LEVEL_PERCENT.get(level) if level is not None else None

    # --- helpers -----------------------------------------------------------

    @property
    def _modes_for_device(self) -> tuple[str, ...]:
        status = self.status
        device_type = self.device_data.device.device_type or (
            status.device_type if status else None
        )
        return operating_modes_for_device(device_type)

    @property
    def _settable_speeds(self) -> tuple[str, ...]:
        speeds: tuple[str, ...] = _SETTABLE_SPEEDS
        if turbo_usable(self.status, self.coordinator.data.feature_flags):
            speeds += ("Turbo",)
        return speeds

    # --- commands ----------------------------------------------------------

    async def async_turn_on(self) -> None:
        """Turn on, restoring the last safe user operating mode."""
        status = self.status
        if status is None:
            return
        device_type = self.device_data.device.device_type or status.device_type
        mode = turn_on_mode(
            status.operating_mode, status.last_operating_mode, device_type
        )
        await self.coordinator.async_write_state(self._serial, operating_mode=mode)

    async def async_turn_off(self) -> None:
        """Turn the unit off."""
        await self.coordinator.async_write_state(self._serial, operating_mode="Off")

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Switch between off and the last operating mode."""
        if hvac_mode == HVACMode.OFF:
            await self.async_turn_off()
        else:
            await self.async_turn_on()

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Select one of the writable operating modes."""
        by_option = {API_TO_HA[mode]: mode for mode in self._modes_for_device}
        if preset_mode not in by_option or preset_mode == "off":
            raise validation_error(
                "unsupported_select_option", placeholders={"option": preset_mode}
            )
        await self.coordinator.async_write_state(
            self._serial, operating_mode=by_option[preset_mode]
        )

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Set a fan speed; Night and an unavailable Turbo cannot be written."""
        by_option = {API_TO_HA[speed]: speed for speed in self._settable_speeds}
        if fan_mode not in by_option:
            raise validation_error(
                "unsupported_select_option", placeholders={"option": fan_mode}
            )
        await self.coordinator.async_write_state(
            self._serial, fan_speed=by_option[fan_mode]
        )

    async def async_set_humidity(self, humidity: int) -> None:
        """Set the humidity level closest to the requested percentage."""
        await self.coordinator.async_write_state(
            self._serial, humidity_level=humidity_level_for_percent(humidity)
        )
