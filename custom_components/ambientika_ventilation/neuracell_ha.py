"""Home Assistant side of NeuraCell-X: sources, writes, storage and entities.

The decisions are made by :mod:`neuracell`. This module reads the configured
entities, asks the controller what to send, sends it through the coordinator's
forced write path and publishes the state as entities on one "NeuraCell-X"
device. Nothing here runs, and no entity exists, unless a source is configured
(or an earlier protection still holds a unit and has to be released).
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Final

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store

from .const import (
    CONF_DEW_BLOCK_DEVICES,
    CONF_DEW_BLOCK_ENTITY,
    CONF_DEW_CONTROLLER_ENTITY,
    CONF_DEW_FALLBACK_FAN,
    CONF_DEW_FALLBACK_TIMEOUT,
    CONF_DEW_HYSTERESIS,
    CONF_DEW_INDOOR_HUMIDITY,
    CONF_DEW_INDOOR_TEMP,
    CONF_DEW_LOST_ACTION,
    CONF_DEW_MARGIN,
    CONF_DEW_OUTDOOR_HUMIDITY,
    CONF_DEW_OUTDOOR_TEMP,
    CONF_DEW_TIMEOUT,
    CONF_RADON_ALARM_ENTITY,
    CONF_RADON_ENTITIES,
    CONF_RADON_FAN,
    CONF_RADON_HYSTERESIS,
    CONF_RADON_THRESHOLD,
    CONF_RADON_TIMEOUT,
    DEFAULT_DEW_FALLBACK_TIMEOUT,
    DEFAULT_DEW_HYSTERESIS,
    DEFAULT_DEW_MARGIN,
    DEFAULT_DEW_TIMEOUT,
    DEFAULT_RADON_HYSTERESIS,
    DEFAULT_RADON_THRESHOLD,
    DEFAULT_RADON_TIMEOUT,
    DOMAIN,
    HUMIDITY_LEVELS,
    NEURACELL_DEVICE_PREFIX,
    NEURACELL_STORE_KEY_PREFIX,
    NEURACELL_STORE_VERSION,
    PROTECTION_FANS,
    WRITABLE_FAN_SPEEDS,
)
from .coordinator import AmbientikaCoordinator, mask_serial
from .models import is_controllable_device, turbo_usable
from .neuracell import (
    COMPUTED_KEYS,
    LOST_ACTIONS,
    LOST_KEEP,
    SOURCE_BLOCK,
    SOURCE_COMPUTED,
    SOURCE_CONTROLLER,
    STORE_REFRESH_S,
    Command,
    NeuraCellConfig,
    NeuraCellController,
    UnitState,
)
from .store_util import async_load_store
from .weather_input import parse_number, to_celsius

LOGGER = logging.getLogger(__name__)

TICK_INTERVAL: Final = timedelta(seconds=30)
PICOCURIE_PER_LITER_IN_BQ: Final = 37.0
RADON_UNIT: Final = "Bq/m\u00b3"

KEY_RADON_PROTECTION: Final = "radon_protection"
KEY_RADON_LEVEL: Final = "radon_level"
KEY_RADON_CONNECTED: Final = "radon_meter_connected"
KEY_DEW_BLOCK: Final = "dewpoint_block"
KEY_DEW_CONNECTED: Final = "dewpoint_controller_connected"
KEY_FALLBACK: Final = "dewpoint_fallback"
KEY_DEW_INDOOR: Final = "dewpoint_indoor"
KEY_DEW_OUTDOOR: Final = "dewpoint_outdoor"

_COMPUTED_OPTIONS: Final = {
    "indoor_t": CONF_DEW_INDOOR_TEMP,
    "indoor_h": CONF_DEW_INDOOR_HUMIDITY,
    "outdoor_t": CONF_DEW_OUTDOOR_TEMP,
    "outdoor_h": CONF_DEW_OUTDOOR_HUMIDITY,
}


def monotonic() -> float:
    """Return the monotonic clock (replaced by the tests)."""
    return time.monotonic()


def wall_clock() -> float:
    """Return the wall clock in seconds (replaced by the tests)."""
    return time.time()


def make_neuracell_store(
    hass: HomeAssistant, entry: ConfigEntry[Any]
) -> Store[dict[str, Any]]:
    """Return the store of the baselines of one entry."""
    return Store(
        hass, NEURACELL_STORE_VERSION, f"{NEURACELL_STORE_KEY_PREFIX}.{entry.entry_id}"
    )


def _number(value: Any, default: float) -> float:
    number = parse_number(value)
    return default if number is None else float(number)


def _entities(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list | tuple):
        return ()
    return tuple(item for item in value if isinstance(item, str) and item)


def _fan(value: Any) -> str:
    return value.capitalize() if value in PROTECTION_FANS else "Low"


def config_from_options(options: Mapping[str, Any]) -> NeuraCellConfig:
    """Build the controller settings from the entry options.

    The dew-point source is the first one that is set: block entity, controller
    entity, then the four sensors (all four are needed).
    """
    alarm = options.get(CONF_RADON_ALARM_ENTITY)
    source: str | None = None
    if options.get(CONF_DEW_BLOCK_ENTITY):
        source = SOURCE_BLOCK
    elif options.get(CONF_DEW_CONTROLLER_ENTITY):
        source = SOURCE_CONTROLLER
    elif all(options.get(opt) for opt in _COMPUTED_OPTIONS.values()):
        source = SOURCE_COMPUTED
    lost = options.get(CONF_DEW_LOST_ACTION)
    return NeuraCellConfig(
        radon_sources=_entities(options.get(CONF_RADON_ENTITIES)),
        radon_alarm_source=alarm if isinstance(alarm, str) and alarm else None,
        radon_threshold=_number(
            options.get(CONF_RADON_THRESHOLD), DEFAULT_RADON_THRESHOLD
        ),
        radon_hysteresis=_number(
            options.get(CONF_RADON_HYSTERESIS), DEFAULT_RADON_HYSTERESIS
        ),
        radon_fan=_fan(options.get(CONF_RADON_FAN)),
        radon_timeout_min=_number(
            options.get(CONF_RADON_TIMEOUT), DEFAULT_RADON_TIMEOUT
        ),
        dew_source=source,
        dew_margin=_number(options.get(CONF_DEW_MARGIN), DEFAULT_DEW_MARGIN),
        dew_hysteresis=_number(
            options.get(CONF_DEW_HYSTERESIS), DEFAULT_DEW_HYSTERESIS
        ),
        dew_timeout_min=_number(options.get(CONF_DEW_TIMEOUT), DEFAULT_DEW_TIMEOUT),
        dew_lost_action=lost if lost in LOST_ACTIONS else LOST_KEEP,
        dew_fallback_timeout_min=_number(
            options.get(CONF_DEW_FALLBACK_TIMEOUT), DEFAULT_DEW_FALLBACK_TIMEOUT
        ),
        dew_fallback_fan=_fan(options.get(CONF_DEW_FALLBACK_FAN)),
        dew_block_serials=frozenset(_entities(options.get(CONF_DEW_BLOCK_DEVICES))),
    )


def _state_value(state: State | None) -> str | None:
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN, ""):
        return None
    return state.state


def read_bool(state: State | None) -> bool | None:
    """Return an on/off state as bool; unavailable or other values give None."""
    value = _state_value(state)
    if value is None:
        return None
    if value == STATE_ON:
        return True
    if value == STATE_OFF:
        return False
    return None


def read_radon(state: State | None) -> float | None:
    """Return a radon value in Bq/m3 (pCi/L is converted), or None."""
    value = _state_value(state)
    number = parse_number(value)
    if number is None or number < 0 or state is None:
        return None
    unit = str(state.attributes.get("unit_of_measurement") or "").lower()
    result = number * PICOCURIE_PER_LITER_IN_BQ if unit == "pci/l" else number
    return result if math.isfinite(result) else None


def read_temperature(state: State | None) -> float | None:
    """Return a temperature in deg C, or None."""
    value = _state_value(state)
    if value is None or state is None:
        return None
    return to_celsius(value, str(state.attributes.get("unit_of_measurement") or "C"))


def read_humidity(state: State | None) -> float | None:
    """Return a relative humidity in percent, or None outside 0 to 100."""
    value = parse_number(_state_value(state))
    return value if value is not None and 0 <= value <= 100 else None


class NeuraCellManager:
    """Run one entry's NeuraCell-X protection."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry[Any],
        coordinator: AmbientikaCoordinator,
        store: Store[dict[str, Any]],
    ) -> None:
        """Create the manager from the entry options."""
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._store = store
        self.config = config_from_options(entry.options)
        self.controller = NeuraCellController(self.config, monotonic())
        self._inputs: dict[str, list[tuple[str, str]]] = {}
        self._listeners: dict[int, CALLBACK_TYPE] = {}
        self._listener_id = 0
        self._running = False
        self._rerun = False
        self._fresh = False
        self._stopped = False
        self._store_removed = False
        self._saved_at = monotonic()
        self._build_inputs()

    # -- setup -----------------------------------------------------------

    def _build_inputs(self) -> None:
        cfg = self.config
        options = self._entry.options
        for source in cfg.radon_sources:
            self._inputs.setdefault(source, []).append(("radon", source))
        if cfg.radon_alarm_source:
            self._inputs.setdefault(cfg.radon_alarm_source, []).append(("alarm", ""))
        if cfg.dew_source == SOURCE_BLOCK:
            entity = options[CONF_DEW_BLOCK_ENTITY]
            self._inputs.setdefault(entity, []).append(("dew_bool", SOURCE_BLOCK))
        elif cfg.dew_source == SOURCE_CONTROLLER:
            entity = options[CONF_DEW_CONTROLLER_ENTITY]
            self._inputs.setdefault(entity, []).append(("dew_bool", SOURCE_CONTROLLER))
        elif cfg.dew_source == SOURCE_COMPUTED:
            for key in COMPUTED_KEYS:
                entity = options[_COMPUTED_OPTIONS[key]]
                kind = "dew_temp" if key.endswith("_t") else "dew_hum"
                self._inputs.setdefault(entity, []).append((kind, key))

    @property
    def active(self) -> bool:
        """Return whether anything is configured or still held."""
        return self.config.configured or bool(self.controller.holds)

    async def async_load(self) -> None:
        """Load the stored baselines."""
        data = await async_load_store(self._store)
        loaded = self.controller.load(data, wall_clock())
        if loaded:
            LOGGER.info("NeuraCell-X: %d stored baseline(s) loaded", loaded)

    def attach(self) -> CALLBACK_TYPE:
        """Start following the sources and the units; return the stop function."""
        for entity_id in self._inputs:
            self._feed(entity_id, self._hass.states.get(entity_id))
        entity_ids = list(self._inputs)
        unsubscribers: list[CALLBACK_TYPE] = []
        if entity_ids:
            unsubscribers.append(
                async_track_state_change_event(
                    self._hass, entity_ids, self._on_state_change
                )
            )
            unsubscribers.append(
                async_track_state_report_event(
                    self._hass, entity_ids, self._on_state_change
                )
            )
        unsubscribers.append(
            async_track_time_interval(self._hass, self._on_tick, TICK_INTERVAL)
        )
        unsubscribers.append(self._coordinator.async_add_listener(self._schedule))
        unsubscribers.append(self._coordinator.async_add_poll_listener(self._on_poll))
        self._stopped = False
        self._schedule()

        def stop() -> None:
            self._stopped = True
            for unsubscribe in unsubscribers:
                unsubscribe()

        return stop

    async def async_stop(self) -> None:
        """Save the baselines when the entry unloads."""
        self._stopped = True
        if self.controller.holds:
            await self._store.async_save(self.controller.snapshot(wall_clock()))

    # -- inputs ----------------------------------------------------------

    @callback
    def _on_state_change(self, event: Event[Any]) -> None:
        entity_id = event.data["entity_id"]
        self._feed(entity_id, event.data.get("new_state"))
        self._schedule()

    @callback
    def _on_poll(self) -> None:
        """Mark the statuses as real after a poll: they may confirm a command."""
        self._fresh = True
        self._schedule()

    @callback
    def _on_tick(self, _now: datetime) -> None:
        self._schedule()

    def _feed(self, entity_id: str, state: State | None) -> None:
        now = monotonic()
        controller = self.controller
        for kind, key in self._inputs.get(entity_id, ()):
            if kind == "radon":
                controller.update_radon_value(key, read_radon(state), now)
            elif kind == "alarm":
                controller.update_radon_alarm(read_bool(state), now)
            elif kind == "dew_bool":
                controller.update_dew_input(key, read_bool(state), now)
            elif kind == "dew_temp":
                controller.update_dew_input(key, read_temperature(state), now)
            else:
                controller.update_dew_input(key, read_humidity(state), now)

    # -- the write hook ----------------------------------------------------

    def held_baseline(self, serial: str) -> Mapping[str, str | None] | None:
        """Return the state a protected unit returns to (hook)."""
        return self.controller.held_baseline(serial)

    def defer_write(self, serial: str, fields: Mapping[str, Any]) -> bool:
        """Keep a user's change while protection holds the unit (hook)."""
        hold = self.controller.holds.get(serial)
        first = hold is not None and not hold.deferred
        deferred = self.controller.defer_write(serial, fields)
        if deferred:
            if first:
                LOGGER.info(
                    "NeuraCell-X: changes for %s are held until protection ends",
                    mask_serial(serial),
                )
            self._schedule()  # the next pass stores the changed baseline
        return deferred

    # -- the control loop --------------------------------------------------

    @callback
    def _schedule(self) -> None:
        if self._stopped:
            return
        if self._running:
            self._rerun = True
            return
        self._running = True
        self._entry.async_create_background_task(
            self._hass, self._run(), f"{DOMAIN}_neuracell"
        )

    async def _run(self) -> None:
        try:
            while True:
                self._rerun = False
                await self._reconcile()
                if self._stopped or not self._rerun:
                    break
        finally:
            self._running = False

    def _units(self) -> dict[str, UnitState]:
        """Return the units protection may write: masters and Gemini units."""
        data = self._coordinator.data
        units: dict[str, UnitState] = {}
        for serial, device_data in data.devices.items():
            status = device_data.status
            if (
                status is None
                or status.operating_mode is None
                or serial in data.failed_devices
                or serial in data.offline_devices
                or not is_controllable_device(device_data.device, status)
            ):
                continue
            units[serial] = UnitState(
                serial,
                status.operating_mode,
                status.fan_speed,
                status.humidity_level,
                status.last_operating_mode,
                turbo_usable(status, data.feature_flags),
            )
        return units

    async def _reconcile(self) -> None:
        controller = self.controller
        fresh, self._fresh = self._fresh, False
        commands = controller.plan(monotonic(), self._units(), fresh=fresh)
        if commands:
            results = await asyncio.gather(*(self._send(c) for c in commands))
            now = monotonic()
            for command, (ok, confirmed) in zip(commands, results, strict=True):
                controller.command_done(command, now, ok=ok, confirmed=confirmed)
        for serial in sorted(controller.gave_up):
            LOGGER.warning(
                "NeuraCell-X: %s did not confirm its restored state; check its mode",
                mask_serial(serial),
            )
        controller.gave_up.clear()
        await self._housekeeping()
        self._notify()

    async def _send(self, command: Command) -> tuple[bool, bool]:
        """Send one command; return (accepted, confirmed by the read-back)."""
        fan = command.fan_speed if command.fan_speed in WRITABLE_FAN_SPEEDS else None
        humidity = (
            command.humidity_level
            if command.humidity_level in HUMIDITY_LEVELS
            else None
        )
        try:
            confirmed = await self._coordinator.async_write_state(
                command.serial,
                operating_mode=command.mode,
                fan_speed=fan,
                humidity_level=humidity,
                force=True,
            )
        except HomeAssistantError as err:
            LOGGER.warning(
                "NeuraCell-X: %s for %s failed: %s",
                command.kind,
                mask_serial(command.serial),
                err,
            )
            return False, False
        except Exception:
            LOGGER.exception(
                "NeuraCell-X: %s for %s failed unexpectedly",
                command.kind,
                mask_serial(command.serial),
            )
            return False, False
        return True, confirmed is True

    async def _housekeeping(self) -> None:
        """Save changed baselines; drop the store once nothing is left to do."""
        controller = self.controller
        if not controller.holds and not self.config.configured:
            if not self._store_removed:
                self._store_removed = True
                await self._store.async_remove()
            return
        stale = monotonic() - self._saved_at >= STORE_REFRESH_S
        if controller.dirty or (controller.holds and stale):
            self._saved_at = monotonic()
            await self._store.async_save(controller.snapshot(wall_clock()))

    # -- entity support ----------------------------------------------------

    @callback
    def async_add_listener(self, update: CALLBACK_TYPE) -> CALLBACK_TYPE:
        """Call ``update`` whenever the published state may have changed."""
        self._listener_id += 1
        listener_id = self._listener_id
        self._listeners[listener_id] = update

        @callback
        def remove() -> None:
            self._listeners.pop(listener_id, None)

        return remove

    @callback
    def _notify(self) -> None:
        for update in list(self._listeners.values()):
            update()

    @property
    def wanted_keys(self) -> frozenset[str]:
        """Return the entity keys the configured sources call for."""
        cfg = self.config
        keys: set[str] = set()
        if cfg.radon_configured:
            keys |= {KEY_RADON_PROTECTION, KEY_RADON_CONNECTED}
        if cfg.radon_sources:
            keys.add(KEY_RADON_LEVEL)
        if cfg.dew_configured:
            keys |= {KEY_DEW_BLOCK, KEY_DEW_CONNECTED, KEY_FALLBACK}
        if cfg.dew_source == SOURCE_COMPUTED:
            keys |= {KEY_DEW_INDOOR, KEY_DEW_OUTDOOR}
        return frozenset(keys)

    def value(self, key: str) -> Any:
        """Return the current value of one entity key."""
        controller = self.controller
        now = monotonic()
        match key:
            case "radon_protection":
                return controller.radon_active
            case "radon_level":
                return controller.radon_level
            case "radon_meter_connected":
                return controller.radon_connected(now)
            case "dewpoint_block":
                return controller.dew_block
            case "dewpoint_controller_connected":
                return controller.dew_connected(now)
            case "dewpoint_fallback":
                return controller.fallback
            case "dewpoint_indoor":
                return controller.indoor_dew_point
            case "dewpoint_outdoor":
                return controller.outdoor_dew_point
        return None

    def attributes(self, key: str) -> dict[str, Any] | None:
        """Return the extra attributes of one entity key."""
        if key != KEY_RADON_PROTECTION:
            return None
        return {
            "radon_threshold": self.config.radon_threshold,
            "radon_value_alarm": self.controller.radon_value_alarm,
            "radon_signal_alarm": self.controller.radon_signal_alarm,
        }

    def cleanup_registry(self) -> None:
        """Remove entities (and the device) the options no longer call for."""
        registry = er.async_get(self._hass)
        prefix = f"{self._entry.entry_id}_neuracell_"
        wanted = {f"{prefix}{key}" for key in self.wanted_keys}
        for item in er.async_entries_for_config_entry(registry, self._entry.entry_id):
            if item.unique_id.startswith(prefix) and item.unique_id not in wanted:
                registry.async_remove(item.entity_id)
        if not wanted:
            devices = dr.async_get(self._hass)
            identifier = (DOMAIN, neuracell_device_id(self._entry.entry_id))
            for device in dr.async_entries_for_config_entry(
                devices, self._entry.entry_id
            ):
                if identifier in device.identifiers:
                    devices.async_remove_device(device.id)


def neuracell_device_id(entry_id: str) -> str:
    """Return the identifier of the NeuraCell-X device."""
    return f"{NEURACELL_DEVICE_PREFIX}{entry_id}"


BINARY_DESCRIPTIONS: Final = (
    BinarySensorEntityDescription(
        key=KEY_RADON_PROTECTION,
        translation_key=KEY_RADON_PROTECTION,
        device_class=BinarySensorDeviceClass.SAFETY,
    ),
    BinarySensorEntityDescription(
        key=KEY_RADON_CONNECTED,
        translation_key=KEY_RADON_CONNECTED,
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
    ),
    BinarySensorEntityDescription(
        key=KEY_DEW_BLOCK,
        translation_key=KEY_DEW_BLOCK,
    ),
    BinarySensorEntityDescription(
        key=KEY_DEW_CONNECTED,
        translation_key=KEY_DEW_CONNECTED,
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
    ),
    BinarySensorEntityDescription(
        key=KEY_FALLBACK,
        translation_key=KEY_FALLBACK,
        device_class=BinarySensorDeviceClass.PROBLEM,
    ),
)
SENSOR_DESCRIPTIONS: Final = (
    SensorEntityDescription(
        key=KEY_RADON_LEVEL,
        translation_key=KEY_RADON_LEVEL,
        native_unit_of_measurement=RADON_UNIT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(
        key=KEY_DEW_INDOOR,
        translation_key=KEY_DEW_INDOOR,
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key=KEY_DEW_OUTDOOR,
        translation_key=KEY_DEW_OUTDOOR,
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
)


class _NeuraCellEntity(Entity):
    """Shared behaviour: no polling, always available, one device."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, manager: NeuraCellManager, entry_id: str, key: str) -> None:
        """Initialize the entity with its stable identifiers."""
        self._manager = manager
        self._key = key
        self._attr_unique_id = f"{entry_id}_neuracell_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, neuracell_device_id(entry_id))},
            name="NeuraCell-X",
            model="NeuraCell-X protection",
        )

    async def async_added_to_hass(self) -> None:
        """Follow the manager."""
        self.async_on_remove(
            self._manager.async_add_listener(self.async_write_ha_state)
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the extra attributes of the key."""
        return self._manager.attributes(self._key)


class NeuraCellBinarySensor(_NeuraCellEntity, BinarySensorEntity):
    """A protection state or connection of NeuraCell-X."""

    def __init__(
        self,
        manager: NeuraCellManager,
        entry_id: str,
        description: BinarySensorEntityDescription,
    ) -> None:
        """Initialize the binary sensor."""
        super().__init__(manager, entry_id, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        """Return the state."""
        value = self._manager.value(self._key)
        return value if isinstance(value, bool) else None


class NeuraCellSensor(_NeuraCellEntity, SensorEntity):
    """A measured or computed value of NeuraCell-X."""

    def __init__(
        self,
        manager: NeuraCellManager,
        entry_id: str,
        description: SensorEntityDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(manager, entry_id, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float | None:
        """Return the value."""
        value = self._manager.value(self._key)
        if value is None:
            return None
        return round(float(value), 1)


def neuracell_binary_sensors(
    manager: NeuraCellManager | None, entry_id: str
) -> list[NeuraCellBinarySensor]:
    """Return the binary sensors the configured sources call for."""
    if manager is None:
        return []
    wanted = manager.wanted_keys
    return [
        NeuraCellBinarySensor(manager, entry_id, description)
        for description in BINARY_DESCRIPTIONS
        if description.key in wanted
    ]


def neuracell_sensors(
    manager: NeuraCellManager | None, entry_id: str
) -> list[NeuraCellSensor]:
    """Return the sensors the configured sources call for."""
    if manager is None:
        return []
    wanted = manager.wanted_keys
    return [
        NeuraCellSensor(manager, entry_id, description)
        for description in SENSOR_DESCRIPTIONS
        if description.key in wanted
    ]


__all__ = [
    "NeuraCellManager",
    "config_from_options",
    "make_neuracell_store",
    "neuracell_binary_sensors",
    "neuracell_sensors",
]
