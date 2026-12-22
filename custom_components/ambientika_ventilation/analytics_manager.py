"""Home Assistant side of the derived-data engine.

One :class:`AmbientikaAnalytics` per config entry owns the
:class:`~.analytics.AnalyticsEngine`, loads and saves its counters, feeds it and
publishes the values to the derived entities.

When the engine is updated (see ``docs/DERIVED_DATA.md``):

* after every coordinator update (a listener, no second poll),
* on every local *change* reported by :class:`~.local_manager.AmbientikaLocal`
  (heartbeats do not call back),
* from a 60 s timer while any unit is on or running.

Every pass updates all units of the account, then the zone and house totals,
and notifies the subscribed entities with ``Derived.changed`` only. Command
statistics hook into the coordinator's command path (see
:class:`~.coordinator.CommandObserver`) and into the local frames that confirm a
command.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from itertools import count
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .analytics import (
    SNAPSHOT_KEYS,
    AnalyticsConfig,
    AnalyticsEngine,
    Snapshot,
    UnitAveraging,
    snapshot_from_values,
)
from .analytics_descriptions import (
    DESCRIPTIONS,
    REQ_OUTDOOR,
    REQ_ROOM_VOLUME,
    REQ_UDP,
    DerivedDescription,
    Platform,
)
from .const import (
    ANALYTICS_SAVE_DELAY,
    ANALYTICS_STORE_KEY_PREFIX,
    ANALYTICS_STORE_VERSION,
    ANALYTICS_TICK,
    CONF_AVERAGE_WINDOW_MIN,
    CONF_AVERAGING_OVERRIDES,
    CONF_FILTER_BASIS,
    CONF_HUMIDITY_AVG_HYSTERESIS,
    CONF_OUTDOOR_HUMIDITY,
    CONF_OUTDOOR_TEMPERATURE,
    CONF_OUTDOOR_WEATHER,
    CONF_ROOM_VOLUMES,
    CONF_SCAN_INTERVAL,
    CONF_TEMPERATURE_AVG_HYSTERESIS,
    CONF_UNIT_HUMIDITY_HYSTERESIS,
    CONF_UNIT_TEMPERATURE_HYSTERESIS,
    CONF_UNIT_WINDOW_MIN,
    DEFAULT_AVERAGE_WINDOW_MIN,
    DEFAULT_AVG_HYSTERESIS,
    DEFAULT_FILTER_BASIS,
    DEFAULT_SCAN_INTERVAL,
    FILTER_BASES,
    LOCAL_UDP_OFF,
    MAX_AVERAGE_WINDOW_MIN,
    MAX_HUMIDITY_AVG_HYSTERESIS,
    MAX_ROOM_VOLUME,
    MAX_SCAN_INTERVAL,
    MAX_TEMPERATURE_AVG_HYSTERESIS,
    MIN_AVERAGE_WINDOW_MIN,
    MIN_SCAN_INTERVAL,
)
from .coordinator import AmbientikaCoordinator
from .datapoints import Source
from .entity import house_device_info, hub_device_serials, unit_device_info
from .hub import DATA_SOURCE_LOCAL, AmbientikaHub
from .local.models import Coupling
from .local_manager import AmbientikaLocal
from .models import AmbientikaDevice
from .stale import device_serials
from .store_util import async_load_store
from .weather_input import WeatherInput

_LOGGER = logging.getLogger(__name__)

Listener = Callable[[Mapping[str, Any]], None]

# The 60 s tick skips its full refresh when one ran this recently (the poll).
TICK_SKIP_AFTER_REFRESH: Final = 30.0

AVAILABILITY_KEY: Final = "__available__"
"""Key of the change a scope reports when its availability changes."""

_UNAVAILABLE: Final = frozenset({STATE_UNAVAILABLE, STATE_UNKNOWN, "", "none"})

_COUPLING_BY_MODE: Final[Mapping[str, Coupling]] = {
    "ManualHeatRecovery": Coupling.OPPOSITE,
    "Night": Coupling.OPPOSITE,
    "MasterSlaveFlow": Coupling.OPPOSITE,
    "SlaveMasterFlow": Coupling.OPPOSITE,
    "Expulsion": Coupling.SAME,
    "Intake": Coupling.SAME,
    "TimedExpulsion": Coupling.SAME,
}
"""Zone coupling a mode produces. Smart, Auto, Surveillance and Away alternate
or idle depending on the situation, so only the power state confirms them."""


def make_analytics_store(
    hass: HomeAssistant, entry: ConfigEntry[Any]
) -> Store[dict[str, Any]]:
    """Return the persistent store of the engine counters of one entry."""
    return Store(
        hass, ANALYTICS_STORE_VERSION, f"{ANALYTICS_STORE_KEY_PREFIX}.{entry.entry_id}"
    )


def room_volumes(entry: ConfigEntry[Any]) -> dict[str, float]:
    """Return the configured room volumes by serial (valid values only)."""
    stored = entry.options.get(CONF_ROOM_VOLUMES)
    volumes: dict[str, float] = {}
    if isinstance(stored, Mapping):
        for serial, raw in stored.items():
            try:
                volume = float(raw)
            except (TypeError, ValueError, OverflowError):
                continue
            if 0 < volume <= MAX_ROOM_VOLUME:
                volumes[str(serial)] = volume
    return volumes


def averaging_overrides(entry: ConfigEntry[Any]) -> dict[str, UnitAveraging]:
    """Return the per-unit averaging overrides by serial (valid values only)."""
    stored = entry.options.get(CONF_AVERAGING_OVERRIDES)
    result: dict[str, UnitAveraging] = {}
    if not isinstance(stored, Mapping):
        return result
    for serial, raw in stored.items():
        if not isinstance(raw, Mapping):
            continue
        window = _optional_bounded(
            raw.get(CONF_UNIT_WINDOW_MIN),
            MIN_AVERAGE_WINDOW_MIN,
            MAX_AVERAGE_WINDOW_MIN,
        )
        humidity = _optional_bounded(
            raw.get(CONF_UNIT_HUMIDITY_HYSTERESIS), 0.0, MAX_HUMIDITY_AVG_HYSTERESIS
        )
        temperature = _optional_bounded(
            raw.get(CONF_UNIT_TEMPERATURE_HYSTERESIS),
            0.0,
            MAX_TEMPERATURE_AVG_HYSTERESIS,
        )
        if window is None and humidity is None and temperature is None:
            continue
        result[str(serial)] = UnitAveraging(
            window_s=None if window is None else 60.0 * window,
            humidity_hysteresis=humidity,
            temperature_hysteresis=temperature,
        )
    return result


def _optional_bounded(raw: object, low: float, high: float) -> float | None:
    """Return an option number inside its range, or ``None`` if unusable."""
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return value if low <= value <= high else None


def analytics_config(entry: ConfigEntry[Any]) -> AnalyticsConfig:
    """Build the engine parameters from the options of an entry."""
    basis = entry.options.get(CONF_FILTER_BASIS, DEFAULT_FILTER_BASIS)
    options = entry.options
    return AnalyticsConfig(
        room_volumes=room_volumes(entry),
        averaging=averaging_overrides(entry),
        filter_basis=basis if basis in FILTER_BASES else DEFAULT_FILTER_BASIS,
        average_window_s=60.0
        * _bounded(
            options.get(CONF_AVERAGE_WINDOW_MIN),
            MIN_AVERAGE_WINDOW_MIN,
            MAX_AVERAGE_WINDOW_MIN,
            DEFAULT_AVERAGE_WINDOW_MIN,
        ),
        humidity_avg_hysteresis=_bounded(
            options.get(CONF_HUMIDITY_AVG_HYSTERESIS),
            0.0,
            MAX_HUMIDITY_AVG_HYSTERESIS,
            DEFAULT_AVG_HYSTERESIS,
        ),
        temperature_avg_hysteresis=_bounded(
            options.get(CONF_TEMPERATURE_AVG_HYSTERESIS),
            0.0,
            MAX_TEMPERATURE_AVG_HYSTERESIS,
            DEFAULT_AVG_HYSTERESIS,
        ),
        poll_interval_s=_bounded(
            options.get(CONF_SCAN_INTERVAL),
            MIN_SCAN_INTERVAL,
            MAX_SCAN_INTERVAL,
            DEFAULT_SCAN_INTERVAL.total_seconds(),
        ),
    )


def _bounded(raw: object, low: float, high: float, default: float) -> float:
    """Return an option number clamped to its range (default if unusable)."""
    try:
        number = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return float(default)
    if number != number:
        return float(default)
    return min(max(number, float(low)), float(high))


@dataclass(frozen=True, slots=True)
class DerivedTarget:
    """One entity to create: description, where its values live, ids and device."""

    description: DerivedDescription
    scope_id: str
    unique_id: str
    device_info: DeviceInfo


@dataclass(frozen=True, slots=True)
class _Unit:
    serial: str
    device: AmbientikaDevice
    house: str | None
    zone: str | None


@dataclass(slots=True)
class _Pending:
    expected: Mapping[str, str]
    sent_at: float
    local_done: bool = False


class AmbientikaAnalytics:
    """Feed the derived-data engine and publish its values to entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry[Any],
        coordinator: AmbientikaCoordinator,
        hub: AmbientikaHub,
        local: AmbientikaLocal,
        store: Store[dict[str, Any]],
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = dt_util.now,
    ) -> None:
        """Create the runtime (then load, attach and refresh it)."""
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._hub = hub
        self._local = local
        self._store = store
        self._clock = clock
        self._wall_clock = wall_clock
        self.config = analytics_config(entry)
        self.engine = AnalyticsEngine(self.config)
        self.weather = WeatherInput()
        self._values: dict[str, Mapping[str, Any]] = {}
        self._listeners: dict[str, dict[int, Listener]] = {}
        self._tokens = count(1)
        self._availability: dict[str, bool] = {}
        self._pending: dict[str, dict[int, _Pending]] = {}
        self._active = False
        self._unit_running: dict[str, bool] = {}
        self._unit_failing: set[str] = set()
        self._tick_day: date | None = None
        self._save_pending = False
        self._poll_refreshed = False
        self._full_refresh_at: float | None = None
        self._refresh_failing = False
        self.updates = 0

    # ------------------------------------------------------------------ setup

    async def async_load(self) -> None:
        """Restore the counters saved by the previous run."""
        self.engine.import_state(await async_load_store(self._store))

    def attach(self) -> Callable[[], None]:
        """Follow coordinator, local changes, the timer and the outdoor entities."""
        unsubscribers = [
            self._coordinator.async_add_poll_listener(self._on_poll),
            self._coordinator.async_add_listener(self._on_coordinator),
            self._local.add_change_listener(self._on_local_change),
            async_track_time_interval(self._hass, self._on_tick, ANALYTICS_TICK),
        ]
        outdoor_ids = self.outdoor_entity_ids
        if outdoor_ids:
            unsubscribers.append(
                async_track_state_change_event(
                    self._hass, outdoor_ids, self._on_outdoor_event
                )
            )
        self._read_outdoor()

        @callback
        def detach() -> None:
            for unsubscribe in unsubscribers:
                unsubscribe()

        return detach

    async def async_stop(self) -> None:
        """Write the held back values and the counters one last time."""
        self._flush(self._clock(), force=True)
        self._save_pending = False
        await self._store.async_save(self.engine.export_state())

    def _schedule_save(self) -> None:
        """Write the counters in a few minutes; a pending write is kept.

        ``async_delay_save`` restarts its delay on every call, so a pending
        write is not rescheduled or it would never happen.
        """
        if self._save_pending:
            return
        self._save_pending = True
        self._store.async_delay_save(self._export, ANALYTICS_SAVE_DELAY)

    def _export(self) -> dict[str, Any]:
        self._save_pending = False
        return self.engine.export_state()

    # ---------------------------------------------------------------- options

    @property
    def outdoor_entity_ids(self) -> list[str]:
        """Return the configured outdoor source entities."""
        options = self._entry.options
        return [
            entity_id
            for key in (
                CONF_OUTDOOR_WEATHER,
                CONF_OUTDOOR_TEMPERATURE,
                CONF_OUTDOOR_HUMIDITY,
            )
            if (entity_id := options.get(key))
        ]

    @property
    def outdoor_configured(self) -> bool:
        """Return whether an outdoor temperature source is configured."""
        options = self._entry.options
        return bool(
            options.get(CONF_OUTDOOR_WEATHER) or options.get(CONF_OUTDOOR_TEMPERATURE)
        )

    def requirement_met(self, requirement: str, serial: str | None = None) -> bool:
        """Return whether one ``requires`` entry of a description holds."""
        if requirement == REQ_OUTDOOR:
            return self.outdoor_configured
        if requirement == REQ_ROOM_VOLUME:
            return serial in self.config.room_volumes
        if requirement == REQ_UDP:
            return self._local.mode != LOCAL_UDP_OFF
        return False

    # ----------------------------------------------------------------- scopes

    def units(self) -> dict[str, _Unit]:
        """Return the units that take part (zone members), by serial."""
        units: dict[str, _Unit] = {}
        for serial in sorted(hub_device_serials(self._coordinator)):
            device = self._coordinator.data.devices[serial].device
            house = None if device.house_id is None else str(device.house_id)
            zone = (
                None
                if house is None or device.zone_index is None
                else f"{house}_{device.zone_index}"
            )
            units[serial] = _Unit(serial, device, house, zone)
        return units

    def targets(self, platform: Platform) -> list[DerivedTarget]:
        """Return every derived entity of a platform that should exist now."""
        units = self.units()
        zones: dict[str, list[_Unit]] = {}
        houses: dict[str, list[_Unit]] = {}
        for unit in units.values():
            if unit.zone is not None:
                zones.setdefault(unit.zone, []).append(unit)
            if unit.house is not None:
                houses.setdefault(unit.house, []).append(unit)
        targets: list[DerivedTarget] = []
        for description in DESCRIPTIONS:
            if description.platform != platform:
                continue
            if description.scope == "device":
                targets.extend(
                    DerivedTarget(
                        description,
                        unit.serial,
                        f"{unit.serial}_{description.key}",
                        unit_device_info(unit.serial, unit.device),
                    )
                    for unit in units.values()
                    if self._requires(description, unit.serial)
                )
            elif description.scope == "zone" and self._requires(description):
                for zone, members in zones.items():
                    master = next(
                        (m for m in members if m.device.role == "Master"), members[0]
                    )
                    targets.append(
                        DerivedTarget(
                            description,
                            f"zone:{zone}",
                            f"{zone}_{description.key}",
                            unit_device_info(master.serial, master.device),
                        )
                    )
            elif description.scope == "house" and self._requires(description):
                for house, members in houses.items():
                    targets.append(
                        DerivedTarget(
                            description,
                            f"house:{house}",
                            f"{house}_{description.key}",
                            house_device_info(int(house), members[0].device.house_name),
                        )
                    )
        return targets

    def _requires(
        self, description: DerivedDescription, serial: str | None = None
    ) -> bool:
        return all(self.requirement_met(req, serial) for req in description.requires)

    # ---------------------------------------------------------- entity access

    def values(self, scope_id: str) -> Mapping[str, Any]:
        """Return the latest values of a scope (empty before the first pass)."""
        return self._values.get(scope_id, {})

    def subscribe(self, scope_id: str, listener: Listener) -> Callable[[], None]:
        """Call ``listener(changed)`` with the reportable changes of a scope."""
        token = next(self._tokens)
        self._listeners.setdefault(scope_id, {})[token] = listener
        self._availability.setdefault(scope_id, self.scope_available(scope_id))

        def unsubscribe() -> None:
            callbacks = self._listeners.get(scope_id)
            if callbacks is not None:
                callbacks.pop(token, None)

        return unsubscribe

    def _unit_available(self, serial: str) -> bool:
        """Return whether a unit delivers data (the rule of its own entities).

        The cloud status must be current and the unit not failed or offline; a
        fresh local frame keeps the unit available during a cloud outage.
        """
        coordinator = self._coordinator
        data = coordinator.data
        device_data = data.devices.get(serial)
        if device_data is None:
            return False
        if (
            coordinator.last_update_success
            and device_data.status is not None
            and serial not in data.failed_devices
        ):
            return True
        return self._hub.data_source(serial) == DATA_SOURCE_LOCAL

    def scope_available(self, scope_id: str) -> bool:
        """Return whether a scope has data: a unit, or any member of a zone/house."""
        kind, _, key = scope_id.partition(":")
        if not key:
            return self._unit_available(scope_id)
        for serial, device_data in self._coordinator.data.devices.items():
            device = device_data.device
            if device.role == "NotConfigured" or device.house_id is None:
                continue
            if kind == "house":
                member = str(device.house_id) == key
            else:
                member = (
                    device.zone_index is not None
                    and f"{device.house_id}_{device.zone_index}" == key
                )
            if member and self._unit_available(serial):
                return True
        return False

    def _publish_availability(self) -> None:
        """Tell the entities of every scope whose availability changed."""
        for scope_id in list(self._listeners):
            available = self.scope_available(scope_id)
            if self._availability.get(scope_id) == available:
                continue
            self._availability[scope_id] = available
            self._notify(scope_id, {AVAILABILITY_KEY: available})

    def _publish(
        self, scope_id: str, values: Mapping[str, Any], changed: Mapping[str, Any]
    ) -> None:
        self._values[scope_id] = values
        if not changed:
            return
        self._notify(scope_id, changed)

    def _notify(self, scope_id: str, changed: Mapping[str, Any]) -> None:
        for listener in list(self._listeners.get(scope_id, {}).values()):
            try:
                listener(changed)
            except Exception:
                _LOGGER.exception("Derived value listener failed")

    # ---------------------------------------------------------------- updates

    def _snapshot(self, unit: _Unit) -> Snapshot:
        values = {
            key: self._hub.resolve(unit.serial, key).value for key in SNAPSHOT_KEYS
        }
        raw = values.get("filter_status")
        if isinstance(raw, str):
            values["filter_status"] = self._coordinator.filter_acks.effective(
                unit.serial, raw
            )
        device = unit.device
        local = (
            self._hub.local_state(device.house_id, device.zone_index)
            if device.house_id is not None and device.zone_index is not None
            else None
        )
        return snapshot_from_values(
            values,
            zone=unit.zone,
            house=unit.house,
            reversals=None if local is None else local.reversals,
            readings_held=self._coordinator.reading_filter.is_held(unit.serial),
        )

    def refresh(self, serials: Iterable[str] | None = None) -> None:
        """Update the units, then their zone and house totals; notify changes.

        Without ``serials`` every unit is updated. A local change touches one
        zone only, so it passes the serials of that zone and the other units
        keep their values until the next poll or tick.

        Called from coordinator listeners and timers, so a failure is logged
        (once until the next success) and never reaches them.
        """
        try:
            self._refresh(serials)
        except Exception:
            if self._refresh_failing:
                _LOGGER.debug("Derived data update failed again", exc_info=True)
            else:
                self._refresh_failing = True
                _LOGGER.exception("Derived data update failed")
        else:
            self._refresh_failing = False

    def _refresh(self, serials: Iterable[str] | None = None) -> None:
        now = self._clock()
        wall = self._wall_clock()
        if serials is None:
            self._full_refresh_at = now
        if serials is None:
            self._read_outdoor()
        outdoor = self.weather.current(now)
        units = self.units()
        if serials is not None:
            wanted = set(serials)
            units = {s: u for s, u in units.items() if s in wanted}
        else:
            self._forget_gone_units(units.keys())
            self._active = False
        stopped = False
        for unit in units.values():
            try:
                just_stopped = self._update_unit(unit, now, wall, outdoor)
            except Exception:
                # One unit must never stop the others or the zone and house sums.
                if unit.serial in self._unit_failing:
                    _LOGGER.debug("Derived data of a unit failed again", exc_info=True)
                else:
                    self._unit_failing.add(unit.serial)
                    _LOGGER.exception("Derived data update of a unit failed")
                continue
            self._unit_failing.discard(unit.serial)
            stopped = stopped or just_stopped
        self._publish_totals(units, now)
        self._publish_availability()
        if stopped:
            self._flush(now, force=True)  # the shown counters are exact at a stop
        self.updates += 1
        self._schedule_save()

    def _forget_gone_units(self, present: Iterable[str]) -> None:
        """Drop the counters of a unit only when its device is gone from the registry.

        One discovery answer without a unit, or an empty one at the start, is no
        reason to lose its lifetime counters. The stale-device rules (several
        successful, non-empty discoveries and a day) or the user remove the
        device; only then the counters go as well.
        """
        present = set(present)
        gone = set(self.engine.serials) - present
        if not gone:
            return
        registry = dr.async_get(self._hass)
        known: set[str] = set()
        for entry in dr.async_entries_for_config_entry(
            registry, self._entry.entry_id
        ):
            known |= device_serials(entry)
        for serial in gone - known:
            self.engine.forget(serial)
            self._values.pop(serial, None)

    def _update_unit(
        self, unit: _Unit, now: float, wall: datetime, outdoor: Any
    ) -> bool:
        """Update one unit and return whether it was just seen stopping."""
        snapshot = self._snapshot(unit)
        running = bool(snapshot.power or snapshot.running)
        stopped = False
        if snapshot.power is None and snapshot.running is None:
            # No statement at all (status lost): the unit has not been seen
            # stopping, so this is no reason to write the held back values
            # around the 5 minute throttle.
            self._unit_running.setdefault(unit.serial, False)
        else:
            stopped = self._unit_running.get(unit.serial, False) and not running
            self._unit_running[unit.serial] = running
        self._active = self._active or running
        derived = self.engine.update(unit.serial, snapshot, now, wall, outdoor)
        self._publish(unit.serial, derived.values, derived.changed)
        return stopped

    def _publish_totals(self, units: Mapping[str, _Unit], now: float) -> None:
        outdoor = self.weather.current(now)
        for zone in sorted({u.zone for u in units.values() if u.zone}):
            derived = self.engine.zone_values(zone, now)
            self._publish(f"zone:{zone}", derived.values, derived.changed)
        for house in sorted({u.house for u in units.values() if u.house}):
            derived = self.engine.house_values(now, outdoor, house)
            self._publish(f"house:{house}", derived.values, derived.changed)

    @callback
    def _on_poll(self) -> None:
        """Update after a poll, changed or not."""
        self.refresh()
        self._poll_refreshed = True
        self._hass.loop.call_soon(self._end_poll)

    @callback
    def _end_poll(self) -> None:
        self._poll_refreshed = False

    @callback
    def _on_coordinator(self) -> None:
        """Update after a change of the coordinator data (poll or command)."""
        if not self._poll_refreshed:
            self.refresh()

    @callback
    def _on_local_change(self, serials: tuple[str, ...]) -> None:
        """Confirm commands with the changed local state and update."""
        now = self._clock()
        for serial in serials:
            for token, pending in list(self._pending.get(serial, {}).items()):
                if not pending.local_done and self._local_matches(
                    serial, pending.expected
                ):
                    pending.local_done = True
                    self.engine.command_confirmed(serial, token, now, source="local")
        self.refresh(serials)

    @callback
    def _on_tick(self, _now: datetime) -> None:
        """Expire commands; update while any unit runs."""
        now = self._clock()
        for serial in set(self.engine.serials) | self._pending.keys():
            self.engine.expire_commands(serial, now)
            self._prune(serial, now)
        # A poll just ran a full refresh: a second one would only repeat it.
        recent = (
            self._full_refresh_at is not None
            and now - self._full_refresh_at < TICK_SKIP_AFTER_REFRESH
        )
        day = self._wall_clock().date()
        midnight = self._tick_day is not None and day != self._tick_day
        self._tick_day = day
        if midnight:
            self._flush(now, force=True)  # the last values of the old day
        if self._active and not recent:
            self.refresh()
        # Trailing edge of the recorder throttle: values held back during the
        # last window are written now, even when nothing else triggers an update.
        self._flush(now, force=midnight)

    def _flush(self, now: float, *, force: bool = False) -> None:
        """Write the values the recorder throttle holds back (all with ``force``)."""
        for scope_id, changed in self.engine.flush(now, force=force).items():
            self._publish(scope_id, self._values.get(scope_id, {}), changed)

    @callback
    def _on_outdoor_event(self, _event: Event[EventStateChangedData]) -> None:
        self._read_outdoor()
        self._publish_totals(self.units(), self._clock())

    # ---------------------------------------------------------------- outdoor

    def _read(
        self, entity_id: str | None, attribute: str | None
    ) -> tuple[Any, str | None, float] | None:
        """Return (value, unit, age in s) of an entity, None when unusable."""
        if not entity_id:
            return None
        state = self._hass.states.get(entity_id)
        if state is None or state.state.lower() in _UNAVAILABLE:
            return None
        value: Any
        unit: str | None
        if attribute is None:
            value = state.state
            unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        else:
            value = state.attributes.get(attribute)
            unit = state.attributes.get("temperature_unit")
        age = max((dt_util.utcnow() - state.last_reported).total_seconds(), 0.0)
        return value, unit, age

    def _read_outdoor(self) -> None:
        """Feed the weather input from the configured entities.

        A temperature sensor wins over the weather entity; the same holds for
        the humidity. Unavailable entities clear the input.
        """
        options = self._entry.options
        weather_id = options.get(CONF_OUTDOOR_WEATHER)
        temperature_id = options.get(CONF_OUTDOOR_TEMPERATURE)
        humidity_id = options.get(CONF_OUTDOOR_HUMIDITY)
        if temperature_id:
            temperature = self._read(temperature_id, None)
        else:
            temperature = self._read(weather_id, "temperature")
        if temperature is None:
            self.weather.clear()
            return
        humidity = (
            self._read(humidity_id, None)
            if humidity_id
            else self._read(weather_id, "humidity")
        )
        value, unit, age = temperature
        self.weather.set(
            value,
            None if humidity is None else humidity[0],
            self._clock() - age,
            temperature_unit=unit,
        )

    # ------------------------------------------------------ command statistics

    def command_sent(self, serial: str, expected: Mapping[str, str]) -> int:
        """Record a command about to be sent; return its token."""
        now = self._clock()
        token = next(self._tokens)
        self._pending.setdefault(serial, {})[token] = _Pending(expected, now)
        self.engine.command_sent(serial, token, now)
        return token

    def command_confirmed(self, serial: str, token: int) -> None:
        """Record that the cloud read-back shows the command."""
        self.engine.command_confirmed(serial, token, self._clock(), source="cloud")

    def command_rejected(self, serial: str, token: int) -> None:
        """Record a failed command (cloud error, offline unit, authentication)."""
        self._pending.get(serial, {}).pop(token, None)
        self.engine.command_rejected(serial, token, self._clock())
        self.refresh()

    def filter_reset(self, serial: str) -> None:
        """Restart the filter counters after the cloud accepted a reset."""
        self.engine.reset_filter(serial, self._wall_clock())
        self.refresh()

    def _prune(self, serial: str, now: float) -> None:
        pending = self._pending.get(serial)
        if pending is None:
            return
        timeout = self.config.command_timeout_s
        for token in [t for t, p in pending.items() if now - p.sent_at >= timeout]:
            del pending[token]
        if not pending:
            del self._pending[serial]

    def _local_matches(self, serial: str, expected: Mapping[str, str]) -> bool:
        """Return whether the fresh local frame shows the expected power/coupling.

        Local ``power`` claims "on" only for moving air or a coupled zone, so an
        idle frame confirms only "Off".
        """
        mode = expected.get("operating_mode")
        if mode is None:
            return False
        coupling = self._hub.resolve(serial, "coupling").value
        if mode == "Off":
            return bool(coupling == Coupling.IDLE)
        power = self._hub.resolve(serial, "power").variants.get(Source.LOCAL_UDP)
        if power is not True:
            return False
        wanted = _COUPLING_BY_MODE.get(mode)
        return wanted is None or coupling == wanted

    # ------------------------------------------------------------ diagnostics

    def diagnostics(self) -> dict[str, Any]:
        """Return counts and settings without values, names or identifiers."""
        return {
            "units": len(self.engine.serials),
            "updates": self.updates,
            "outdoor_configured": self.outdoor_configured,
            "outdoor_reading": self.weather.current(self._clock()) is not None,
            "room_volumes_configured": len(self.config.room_volumes),
            "filter_basis": self.config.filter_basis,
            "average_window_min": self.config.average_window_s / 60.0,
            "pending_commands": sum(len(p) for p in self._pending.values()),
            "last_valid_measurements": self.engine.last_valid_measurements(),
        }
