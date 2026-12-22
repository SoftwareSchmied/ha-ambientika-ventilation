"""DataUpdateCoordinator for the Ambientika integration."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from collections.abc import (
    AsyncIterator,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from datetime import time as clock_time
from typing import Any, Protocol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.translation import async_get_cached_translations
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    TRANSIENT_ERRORS,
    AmbientikaApiClient,
    AmbientikaApiError,
    AmbientikaAuthError,
    AmbientikaConnectionError,
    AmbientikaDeviceNotFoundError,
    AmbientikaDeviceOfflineError,
    AmbientikaForbiddenError,
    AmbientikaHouseNotFoundError,
    AmbientikaNotFoundError,
    AmbientikaResponseError,
    AmbientikaScheduleOverlapError,
    AmbientikaStatusUnavailableError,
    AmbientikaTimeSlotNotFoundError,
    describe_error,
)
from .const import (
    API_TO_HA,
    CLOUD_HOLD_MARGIN_S,
    CONF_AVAILABILITY_FAILURE_THRESHOLD,
    CONF_COMMAND_COALESCE_MS,
    CONF_FILTER_ACK_TTL_DAYS,
    CONF_SCAN_INTERVAL,
    CONF_SLAVE_FILTER_SOFT_RESET,
    DEFAULT_AVAILABILITY_FAILURE_THRESHOLD,
    DEFAULT_COMMAND_COALESCE_MS,
    DEFAULT_FILTER_ACK_TTL_DAYS,
    DEFAULT_SCAN_INTERVAL,
    DISCOVERY_INTERVAL,
    DOMAIN,
    EVENT_DEVICE_CHANGED,
    FAST_POLL_DURATION,
    FILTER_RESET_VERIFY_ATTEMPTS,
    FILTER_RESET_VERIFY_DELAY,
    HOUSE_DEVICE_PREFIX,
    HUMIDITY_LEVELS,
    LIGHT_SENSOR_LEVELS,
    MAX_AVAILABILITY_FAILURE_THRESHOLD,
    MAX_BACKOFF_EXPONENT,
    MAX_BACKOFF_INTERVAL,
    MAX_COMMAND_COALESCE_MS,
    MAX_FILTER_ACK_TTL_DAYS,
    MIN_AVAILABILITY_FAILURE_THRESHOLD,
    MIN_COMMAND_COALESCE_MS,
    MIN_FILTER_ACK_TTL_DAYS,
    MIN_SCAN_INTERVAL,
    OPERATING_MODES,
    SCHEDULE_READ_BUDGET,
    SCHEDULE_READS_PER_POLL,
    SCHEDULE_REFRESH_INTERVAL,
    USER_OPERATING_MODES,
    WRITABLE_FAN_SPEEDS,
    mode_allows_setting,
    operating_modes_for_device,
)
from .datapoints import Source
from .errors import (
    action_error,
    auth_failed_error,
    update_failed,
    validation_error,
)
from .filter_ack import FilterAcknowledgements, make_filter_ack_store
from .hub import AmbientikaHub, CloudHealth
from .models import (
    DAYS_OF_WEEK,
    AmbientikaData,
    AmbientikaDevice,
    AmbientikaDeviceData,
    AmbientikaDeviceMetadata,
    AmbientikaSchedule,
    AmbientikaStatus,
    AmbientikaTimeSlot,
    is_controllable_device,
    is_slave_device,
    parse_house_status_metadata,
    parse_house_statuses,
    parse_houses,
    parse_schedule,
    parse_status,
    turbo_usable,
)
from .naming import InvalidNameError, clean_name
from .plausibility import ReadingFilter
from .schedule import (
    DEFAULT_FAN_SPEED,
    DEFAULT_HUMIDITY_LEVEL,
    DEFAULT_LIGHT_SENSOR_LEVEL,
    ScheduleValidationError,
    SlotSpec,
    find_overlap,
    format_clock,
    parse_clock,
    parse_day,
    slot_interval,
    validate_slot,
)
from .stale import StaleDeviceTracker
from .store_util import async_load_store
from .unit_health import FailedReadingTracker

LOGGER = logging.getLogger(__name__)

# Discovery retries after a failure: 5, 10, 30 min, then doubling up to 6 h.
DISCOVERY_RETRY_DELAYS = (
    timedelta(minutes=5),
    timedelta(minutes=10),
    timedelta(minutes=30),
)
MAX_FAILURE_CAUSES = 10
MAX_POLL_INTERVAL_S = 86400
"""Longest polling interval a hand-edited option can set (the dialog stops at 600 s)."""

# A device whose status endpoint answers 403/404 is probed again after 1, 2 and
# 5 minutes and only reported as unsupported after this many consecutive
# failures, so that a short outage does not disable it until the next discovery.
DEVICE_RETRY_DELAYS = (60.0, 120.0, 300.0)
UNSUPPORTED_AFTER_FAILURES = 4

# The cloud reflects an accepted command after about 0.2-3.1 s (median 2.1 s);
# an immediate read-back usually still returns the previous state.
READBACK_DELAY = 3.0
READBACK_ATTEMPTS = 2
# A poll started this soon after a command may still carry the old state.
STATUS_SETTLE_TIME = 3.0

# A command's expected value wins over the cloud until the cloud confirms it:
# the cloud reflects it after a few seconds and the next poll follows within the
# fast poll interval.
EXPECTED_COMMAND_TTL = 60.0

# Creating a time slot is not idempotent: after an uncertain failure the schedule
# is read again before the request is repeated.
SLOT_CREATE_ATTEMPTS = 3
SLOT_CREATE_RETRY_DELAY = 1.0

MAX_CYCLE_HISTORY = 20
MAX_FIRMWARE_HISTORY = 10
# How long a name that was just sent stays in place while the cloud still
# reports the old one.
PENDING_NAME_SECONDS = 600.0
_RENAME_ID_FIELD = {"device": "device_id", "zone": "zone_id", "house": "house_id"}

DEVICE_METADATA_FIELDS = (
    "name",
    "role",
    "micro_firmware",
    "radio_firmware",
    "radio_at_firmware",
    "zone_index",
)

# Writable values the official app may report but never accepts back (for
# example the automatic "Night" fan speed) are replaced by the last value seen
# for the device, then by these defaults. Missing values are never guessed.
WRITE_FALLBACKS: dict[str, str] = {
    "fan_speed": "Low",
    "humidity_level": "Normal",
}
HELD_FIELDS: frozenset[str] = frozenset(
    {"operating_mode", "fan_speed", "humidity_level"}
)
WRITABLE_CHOICES: dict[str, tuple[str, ...]] = {
    "fan_speed": WRITABLE_FAN_SPEEDS,
    "humidity_level": HUMIDITY_LEVELS,
    "light_sensor_level": LIGHT_SENSOR_LEVELS,
}
# Turbo is only remembered while it is reported; it is never used as fallback.
CACHEABLE_CHOICES: dict[str, tuple[str, ...]] = {
    **WRITABLE_CHOICES,
    "fan_speed": WRITABLE_FAN_SPEEDS[:3],
}


def _int_option(
    entry: ConfigEntry, key: str, default: int, minimum: int, maximum: int
) -> int:
    """Return an integer option limited to its range, else the default."""
    try:
        value = int(entry.options.get(key, default))
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


def mask_serial(serial: str) -> str:
    """Return a serial number reduced to the suffix shown in diagnostics."""
    return f"…{serial[-4:]}" if len(serial) >= 4 else "…"


def firmware_text(device: AmbientikaDevice) -> str | None:
    """Return the combined firmware versions shown in the device registry."""
    parts = (device.micro_firmware, device.radio_firmware, device.radio_at_firmware)
    return " / ".join(part for part in parts if part) or None


class CommandObserver(Protocol):
    """Receives the outcome of commands (statistics of the derived data)."""

    def command_sent(self, serial: str, expected: Mapping[str, str]) -> int:
        """Record a command about to be sent; return a token for the outcome."""

    def command_confirmed(self, serial: str, token: int) -> None:
        """Record that the read-back shows the written values."""

    def command_rejected(self, serial: str, token: int) -> None:
        """Record a failed command."""

    def filter_reset(self, serial: str) -> None:
        """Record an accepted filter reset."""


class WriteProtection(Protocol):
    """NeuraCell-X hook: holds a user's write back while protection holds a unit."""

    def held_baseline(self, serial: str) -> Mapping[str, str | None] | None:
        """Return the mode, speed and humidity a held unit returns to, or None."""

    def defer_write(self, serial: str, fields: Mapping[str, Any]) -> bool:
        """Return True when the write was deferred and must not be sent now."""


@dataclass(slots=True)
class _PendingWrite:
    """Commands for one device that are collected before they are sent."""

    fields: dict[str, Any]
    future: asyncio.Future[None]


@dataclass(frozen=True, slots=True)
class _WritePlan:
    """A validated command: the complete state to send and what to expect."""

    values: dict[str, str]
    expected: dict[str, str]
    schedule_mode: bool
    status: AmbientikaStatus


def make_feature_flags_store(
    hass: HomeAssistant, entry: ConfigEntry[Any]
) -> Store[dict[str, Any]]:
    """Return the store of the last successfully read server feature flags."""
    return Store(hass, 1, f"{DOMAIN}.feature_flags.{entry.entry_id}")


class AmbientikaCoordinator(DataUpdateCoordinator[AmbientikaData]):
    """Coordinate discovery, polling, partial failures, and verified writes."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api: AmbientikaApiClient,
    ) -> None:
        """Initialize the account coordinator."""
        configured = entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL.total_seconds()
        )
        try:
            seconds = min(MAX_POLL_INTERVAL_S, max(MIN_SCAN_INTERVAL, int(configured)))
        except (TypeError, ValueError, OverflowError):
            seconds = int(DEFAULT_SCAN_INTERVAL.total_seconds())
        self.base_interval = timedelta(seconds=seconds)
        super().__init__(
            hass,
            LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=self.base_interval,
            # Polls without a change do not wake any entity.
            always_update=False,
        )
        self.api = api
        self.availability_failure_threshold = _int_option(
            entry,
            CONF_AVAILABILITY_FAILURE_THRESHOLD,
            DEFAULT_AVAILABILITY_FAILURE_THRESHOLD,
            MIN_AVAILABILITY_FAILURE_THRESHOLD,
            MAX_AVAILABILITY_FAILURE_THRESHOLD,
        )
        self.command_coalesce_delay = (
            _int_option(
                entry,
                CONF_COMMAND_COALESCE_MS,
                DEFAULT_COMMAND_COALESCE_MS,
                MIN_COMMAND_COALESCE_MS,
                MAX_COMMAND_COALESCE_MS,
            )
            / 1000
        )
        self._known_devices: dict[str, AmbientikaDevice] = {}
        self._unsupported_status: set[str] = set()
        self._status_errors: dict[str, int] = {}
        self._status_retry_at: dict[str, float] = {}
        self._feature_flags: dict[str, bool] = {}
        self._flags_store = make_feature_flags_store(hass, entry)
        self._schedules: dict[str, AmbientikaSchedule] = {}
        self._schedule_due: set[str] = set()
        self._schedule_states: dict[str, str] = {}
        self._schedule_read_at: dict[str, float] = {}
        self._last_discovery: datetime | None = None
        self._failed_devices: set[str] = set()
        self._last_writable: dict[str, dict[str, str]] = {}
        self._cycle_causes: list[str] = []
        self._cycle_offline: set[str] = set()
        self._cycle_metadata: dict[str, AmbientikaDeviceMetadata] = {}
        self._cycle_failure_kinds: dict[str, str] = {}
        self._cycle_recorded = False
        self._unexpected_logged = False
        self._readings_changed = False
        self._health_listeners: dict[int, CALLBACK_TYPE] = {}
        self._health_listener_id = 0
        self._cycle_outage = True
        self._unknown_batch_serials: set[str] = set()
        self._pending_writes: dict[str, _PendingWrite] = {}
        self._write_locks: dict[str, asyncio.Lock] = {}
        self._schedule_locks: dict[str, asyncio.Lock] = {}
        self._rename_locks: dict[tuple[str, int], asyncio.Lock] = {}
        self._schedule_generation: dict[str, int] = {}
        self._write_failed_at: dict[str, float] = {}
        # The user mode a unit was in when it was last seen going to Off. The
        # cloud updates its own "last operating mode" only after a delay.
        self._mode_before_off: dict[str, str] = {}
        self._generation: dict[str, int] = {}
        self._command_time: dict[str, float] = {}
        self._fast_until = 0.0
        self._topology: object = None
        self._topology_listeners: dict[int, CALLBACK_TYPE] = {}
        self._topology_listener_id = 0
        self._poll_listeners: dict[int, CALLBACK_TYPE] = {}
        self._poll_listener_id = 0
        self.hub: AmbientikaHub | None = None
        """Hybrid data hub, set by the setup before the first refresh."""
        self.command_observer: CommandObserver | None = None
        """Derived-data statistics of commands, set by the setup."""
        self.protection: WriteProtection | None = None
        """NeuraCell-X protection hook (see ``async_write_state``), set by the setup."""
        self._last_success_mono: float | None = None
        self._last_failure_mono: float | None = None
        self._last_change_mono: float | None = None
        self.consecutive_failures = 0
        self.offline_devices: set[str] = set()
        self.offline_transitions = 0
        self.discovery_failures = 0
        self.next_discovery_attempt: datetime | None = None
        self._rediscovery_requested = False
        # Names just sent by a rename, kept until the cloud reports them.
        self._pending_names: dict[tuple[str, int], tuple[str, float]] = {}
        self.stale_devices = StaleDeviceTracker(hass, entry)
        self.reading_filter = ReadingFilter()
        """Plausibility filter of temperature and humidity."""
        self.last_successful_update: datetime | None = None
        self.last_update_duration_ms: int | None = None
        self.cycle_durations_ms: deque[int] = deque(maxlen=MAX_CYCLE_HISTORY)
        self.firmware_history: dict[str, list[dict[str, Any]]] = {}
        self.device_changes = 0
        self.discarded_polls = 0
        self.last_partial_failures = 0
        self.last_failure_causes: tuple[str, ...] = ()
        self.tolerated_failures = 0
        self._poll_tolerated = False
        self.failed_readings = FailedReadingTracker()
        self.unconfirmed_modes = 0
        self.unconfirmed_modes_by_serial: dict[str, int] = {}
        self._filter_reset_status: dict[str, str] = {}
        self._filter_reset_tasks: dict[str, asyncio.Task[None]] = {}
        self.filter_acks = FilterAcknowledgements(
            hass,
            make_filter_ack_store(hass, entry.entry_id),
            enabled=bool(entry.options.get(CONF_SLAVE_FILTER_SOFT_RESET, False)),
            ttl_days=_int_option(
                entry,
                CONF_FILTER_ACK_TTL_DAYS,
                DEFAULT_FILTER_ACK_TTL_DAYS,
                MIN_FILTER_ACK_TTL_DAYS,
                MAX_FILTER_ACK_TTL_DAYS,
            ),
            on_change=self.async_update_listeners,
        )
        """Maintenance records of the filter of slave units (option)."""

    # ------------------------------------------------------------------
    # Topology signal
    # ------------------------------------------------------------------

    @callback
    def async_add_topology_listener(
        self, update_callback: CALLBACK_TYPE
    ) -> CALLBACK_TYPE:
        """Call back when devices or capabilities that create entities change.

        Platforms use this instead of the generic update listener so that
        ordinary value updates do not run their discovery code.
        """
        self._topology_listener_id += 1
        listener_id = self._topology_listener_id
        self._topology_listeners[listener_id] = update_callback

        @callback
        def remove() -> None:
            self._topology_listeners.pop(listener_id, None)

        return remove

    @callback
    def async_add_poll_listener(self, poll_callback: CALLBACK_TYPE) -> CALLBACK_TYPE:
        """Call back after every successful poll, also when nothing changed.

        The regular listeners only run when the data changed
        (``always_update=False``); the derived data needs every poll.
        """
        self._poll_listener_id += 1
        listener_id = self._poll_listener_id
        self._poll_listeners[listener_id] = poll_callback

        @callback
        def remove() -> None:
            self._poll_listeners.pop(listener_id, None)

        return remove

    @callback
    def _async_refresh_finished(self) -> None:
        """Notify the poll listeners; runs just before the regular listeners."""
        if not self.last_update_success or self._poll_tolerated:
            return
        for poll_callback in list(self._poll_listeners.values()):
            try:
                poll_callback()
            except Exception:
                LOGGER.exception("Poll listener failed")

    @callback
    def async_update_listeners(self) -> None:
        """Notify entities and, if the device topology changed, platforms."""
        super().async_update_listeners()
        topology = self._topology_signature()
        if topology == self._topology:
            return
        self._topology = topology
        for listener in list(self._topology_listeners.values()):
            try:
                listener()
            except Exception:
                LOGGER.exception("Topology listener failed")

    def _topology_signature(self) -> object:
        """Summarize everything that decides which entities exist."""
        if self.data is None:
            return None
        entries = []
        for serial, device_data in self.data.devices.items():
            status = device_data.status
            entries.append(
                (
                    serial,
                    device_data.device,
                    status is not None,
                    status.device_role if status else None,
                    status.schedule_state not in (None, "NotAvailable")
                    if status
                    else None,
                    status.light_sensor_level not in (None, "NotAvailable")
                    if status
                    else None,
                    device_data.schedule is not None,
                )
            )
        return tuple(sorted(entries, key=lambda entry: entry[0]))

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> AmbientikaData:
        """Poll the cloud and adapt the interval to success or failure."""
        try:
            return await self._async_update_cycle()
        finally:
            self._notify_health()

    async def _async_update_cycle(self) -> AmbientikaData:
        """Run one poll cycle and decide whether its failure is tolerated."""
        self._cycle_outage = True
        self._poll_tolerated = False
        try:
            try:
                data = await self._async_poll()
            except (UpdateFailed, ConfigEntryAuthFailed, ConfigEntryNotReady):
                raise
            except Exception as err:
                raise self._unexpected_poll_failure(err) from err
        except UpdateFailed as err:
            if self._cycle_outage:
                self.consecutive_failures += 1
            self._last_failure_mono = time.monotonic()
            self._apply_interval()
            self._publish_health()
            if self._tolerated():
                # The counters and the hub see the real failure; the entities
                # keep their last values until the threshold is reached.
                self.tolerated_failures += 1
                self._poll_tolerated = True
                self._hold_hub_cloud()
                LOGGER.debug(
                    "Ambientika poll failed (%d of %d tolerated): %s",
                    self.consecutive_failures,
                    self.availability_failure_threshold,
                    err,
                )
                assert self.data is not None
                return self.data
            self._hold_hub_cloud(release=True)
            raise
        self.consecutive_failures = 0
        self._unexpected_logged = False
        self._apply_interval()
        self._publish_poll(data)
        return data

    def _hold_hub_cloud(self, release: bool = False) -> None:
        """Keep hub values as long as a tolerated failure keeps the entities.

        The hub's cloud freshness knows neither the backoff nor the failure
        threshold, so it would turn unavailable earlier than the other entities.
        The hold lasts until the next poll is due plus its time budget; the
        next failure beyond the threshold releases it.
        """
        if self.hub is None:
            return
        if release:
            self.hub.hold_cloud(None)
            return
        interval = (self.update_interval or self.base_interval).total_seconds()
        self.hub.hold_cloud(time.monotonic() + interval + CLOUD_HOLD_MARGIN_S)

    def _tolerated(self) -> bool:
        """Return whether a failed poll keeps the previous data available.

        Only real cloud outages are tolerated, and only while fewer failed polls
        than the threshold happened in a row. Units that report themselves
        offline (all of them) are shown unavailable at once, and the first
        refresh has no previous data to keep.
        """
        return (
            self.data is not None
            and self._cycle_outage
            and self.consecutive_failures < self.availability_failure_threshold
        )

    def cloud_health(self) -> CloudHealth:
        """Summarize the polling health for the hub (monotonic timestamps)."""
        metrics = self.api.metrics
        last_error = metrics.last_error
        duration = metrics.last_request_duration_ms
        return CloudHealth(
            last_success_at=self._last_success_mono,
            last_failure_at=self._last_failure_mono,
            consecutive_failures=self.consecutive_failures,
            last_failure_kind=last_error["kind"] if last_error else None,
            failures_by_kind=dict(metrics.error_kinds),
            requests_total=metrics.successful_requests + metrics.failed_requests,
            failures_total=metrics.failed_requests,
            last_latency_s=None if duration is None else duration / 1000,
            last_change_at=self._last_change_mono,
        )

    def _publish_health(self) -> None:
        if self.hub is not None:
            self.hub.update_cloud_health(self.cloud_health())

    def _publish_poll(self, data: AmbientikaData) -> None:
        """Feed the hub after every successful poll, also an unchanged one.

        Offline devices count as failed for the hub: their kept status is old
        and must not keep the cloud value fresh.
        """
        now = time.monotonic()
        self._last_success_mono = now
        if data != self.data:
            self._last_change_mono = now
        hub = self.hub
        if hub is None:
            return
        hub.hold_cloud(None, at=now)
        hub.update_cloud_health(self.cloud_health(), at=now)
        hub.update_cloud(
            replace(data, failed_devices=data.failed_devices | data.offline_devices),
            at=now,
        )

    def _apply_interval(self) -> None:
        """Choose the next poll interval.

        Failures stretch the interval up to ten minutes. After a command the
        cloud is polled at the minimum interval for a few minutes because the
        unit uploads a status packet about every 30 s.
        """
        base = self.base_interval
        if self.consecutive_failures:
            exponent = min(self.consecutive_failures, MAX_BACKOFF_EXPONENT)
            self.update_interval = max(
                base,
                min(base * 2**exponent, MAX_BACKOFF_INTERVAL),
            )
        elif time.monotonic() < self._fast_until:
            self.update_interval = min(base, timedelta(seconds=MIN_SCAN_INTERVAL))
        else:
            self.update_interval = base

    @property
    def cycle_budget(self) -> float:
        """Return the time one status fetch may take, always below the interval."""
        interval = (self.update_interval or self.base_interval).total_seconds()
        return max(10.0, interval - 5.0)

    async def _async_poll(self) -> AmbientikaData:
        """Refresh metadata when due and poll every supported device."""
        started = time.monotonic()
        generations = dict(self._generation)
        self._cycle_causes = []
        self._cycle_offline = set()
        self._cycle_metadata = {}
        self._cycle_failure_kinds = {}
        self._cycle_recorded = False
        try:
            if self._discovery_due:
                try:
                    await self._async_discover()
                except AmbientikaAuthError:
                    raise
                except AmbientikaApiError as err:
                    if not self._known_devices:
                        self.last_failure_causes = (
                            f"discovery: {describe_error(err)}",
                        )
                        raise update_failed(f"{err} ({describe_error(err)})") from err
                    self._discovery_failed(err)
            old_data = self.data or AmbientikaData()
            try:
                async with asyncio.timeout(self.cycle_budget):
                    statuses, failed_devices = await self._async_fetch_statuses(
                        old_data
                    )
                    self._record_readings(failed_devices)
            except TimeoutError as err:
                if not self._cycle_recorded:
                    self._record_readings(
                        self._readable_serials(), kind="cycle_timeout"
                    )
                self._cycle_causes.append("cycle: timeout")
                self.last_failure_causes = tuple(self._cycle_causes)
                raise update_failed(
                    "The Ambientika update exceeded its time budget"
                ) from err
            # Schedules follow outside the status budget: a slow read of one
            # can never fail a poll whose statuses were read.
            await self._async_refresh_schedules(statuses)
        except AmbientikaAuthError as err:
            raise auth_failed_error() from err
        except AmbientikaApiError as err:
            self.last_failure_causes = (describe_error(err),)
            raise update_failed(f"{err} ({describe_error(err)})") from err
        finally:
            self.last_update_duration_ms = round((time.monotonic() - started) * 1000)
            self.cycle_durations_ms.append(self.last_update_duration_ms)

        self.last_failure_causes = tuple(self._cycle_causes)
        back_online = self._track_offline(failed_devices)
        if failed_devices and not set(statuses).difference(failed_devices):
            causes = "; ".join(self._cycle_causes) or "no usable status packets"
            # A unit without power is not a cloud outage: keep the normal pace.
            self._cycle_outage = not failed_devices <= self._cycle_offline
            if not self._cycle_outage and self.hub is not None:
                # The cloud answered; only the units are off.
                self.hub.cloud_answered()
            raise update_failed(f"No Ambientika device status could be read ({causes})")

        # Offline devices are logged separately on their own transitions.
        newly_failed = failed_devices - self._failed_devices - self.offline_devices
        recovered = self._failed_devices - failed_devices - back_online
        if newly_failed:
            LOGGER.warning(
                "Unable to update %d Ambientika device(s) (%s); affected entities "
                "are temporarily unavailable",
                len(newly_failed),
                "; ".join(self._cycle_causes) or "no usable status packets",
            )
        if recovered:
            LOGGER.info("Recovered updates for %d Ambientika device(s)", len(recovered))
        self._failed_devices = failed_devices

        self._apply_metadata(self._cycle_metadata)

        # Filter the readings of freshly fetched statuses before AmbientikaData
        # is built, so sensors, hub and analytics see the filtered values.
        statuses = self._filter_readings(statuses)

        # Results fetched before or right after a command may still carry the
        # old state; the commanded state stays until a later poll confirms it.
        current = self.data or AmbientikaData()
        merged: dict[str, AmbientikaDeviceData] = {}
        for serial, device in self._known_devices.items():
            current_device = current.devices.get(serial)
            superseded = self._poll_superseded(serial, generations, started)
            if superseded:
                self.discarded_polls += 1
            status = (
                (
                    current_device.status
                    if superseded and current_device is not None
                    else statuses.get(serial)
                )
                or (current_device.status if current_device is not None else None)
                if device.role != "NotConfigured"
                else None
            )
            status = self._track_mode_before_off(
                serial, current_device.status if current_device else None, status
            )
            self._remember_writable(serial, status)
            if status is not None:
                self.filter_acks.observe(serial, status.filter_status)
            merged[serial] = AmbientikaDeviceData(
                device=device,
                status=status,
                schedule=self._schedules.get(serial),
            )

        self.last_partial_failures = len(failed_devices)
        self.last_successful_update = datetime.now(UTC)
        return AmbientikaData(
            devices=merged,
            feature_flags=dict(self._feature_flags),
            failed_devices=frozenset(failed_devices),
            offline_devices=frozenset(self.offline_devices),
        )

    def _unexpected_poll_failure(self, err: Exception) -> UpdateFailed:
        """Turn a bug-like exception of a poll into a counted, regular failure.

        The first one is logged with its stack trace, repeats only at debug
        level until a poll succeeds again, so a persistent defect does not fill
        the log. It counts as the failure kind ``unexpected``.
        """
        kind = type(err).__name__
        if self._unexpected_logged:
            LOGGER.debug("Ambientika poll failed unexpectedly", exc_info=err)
        else:
            self._unexpected_logged = True
            LOGGER.error(
                "Ambientika poll failed unexpectedly (%s); further occurrences are "
                "logged at debug level until a poll succeeds",
                kind,
                exc_info=err,
            )
        self.api.metrics.failed_requests += 1
        self.api.metrics.record_error("unexpected", endpoint="poll")
        self.last_failure_causes = (f"unexpected: {kind}",)
        return update_failed(f"Unexpected error ({kind})")

    def _readable_serials(self) -> set[str]:
        """Return the devices whose status is read (configured units)."""
        return {
            serial
            for serial, device in self._known_devices.items()
            if device.role != "NotConfigured"
        }

    def _record_readings(self, failed: set[str], kind: str = "unknown") -> None:
        """Count the status readings of this cycle per unit."""
        self._cycle_recorded = True
        now = datetime.now(UTC)
        for serial in self._readable_serials():
            if self.failed_readings.record(
                serial,
                failed=serial in failed,
                kind=self._cycle_failure_kinds.get(serial, kind),
                at=now,
            ):
                self._readings_changed = True

    @callback
    def async_add_health_listener(
        self, health_callback: CALLBACK_TYPE
    ) -> CALLBACK_TYPE:
        """Call back after a poll that changed a unit's failed-reading counters."""
        self._health_listener_id += 1
        listener_id = self._health_listener_id
        self._health_listeners[listener_id] = health_callback

        @callback
        def remove() -> None:
            self._health_listeners.pop(listener_id, None)

        return remove

    @callback
    def _notify_health(self) -> None:
        if self._readings_changed:
            self._readings_changed = False
            self._notify_health_listeners()

    @callback
    def _notify_health_listeners(self) -> None:
        for health_callback in list(self._health_listeners.values()):
            try:
                health_callback()
            except Exception:
                LOGGER.exception("Health listener failed")

    def _filter_status(self, serial: str, status: AmbientikaStatus) -> AmbientikaStatus:
        """Return a status whose temperature and humidity passed the filter."""
        temperature, humidity = self.reading_filter.apply(
            serial, status, status.temperature, status.humidity, time.monotonic()
        )
        return replace(
            status,
            temperature=temperature,
            humidity=humidity,
            plausibility_checked=True,
        )

    def _filter_readings(
        self, statuses: dict[str, AmbientikaStatus]
    ) -> dict[str, AmbientikaStatus]:
        """Apply the plausibility filter to statuses read in this cycle.

        A status that already carries the ``plausibility_checked`` marker (kept
        from the previous cycle or read back after a command) is not judged a
        second time; every other status is raw and is always filtered.
        """
        return {
            serial: (
                status
                if status.plausibility_checked
                else self._filter_status(serial, status)
            )
            for serial, status in statuses.items()
        }

    def _poll_superseded(
        self, serial: str, generations: dict[str, int], started: float
    ) -> bool:
        """Return whether a command made this poll's result for a device stale."""
        if self._generation.get(serial, 0) != generations.get(serial, 0):
            return True
        command_time = self._command_time.get(serial)
        return command_time is not None and started - command_time < STATUS_SETTLE_TIME

    def _track_offline(self, failed_devices: set[str]) -> set[str]:
        """Log offline transitions once and return devices back online."""
        for serial in sorted(self._cycle_offline - self.offline_devices):
            self.offline_transitions += 1
            LOGGER.warning(
                "Ambientika device %s is offline: the cloud has no current status "
                "packet; its entities are unavailable until it reconnects",
                mask_serial(serial),
            )
        back_online = {
            serial
            for serial in self.offline_devices - self._cycle_offline
            if serial not in failed_devices
        }
        for serial in sorted(back_online):
            LOGGER.info("Ambientika device %s is back online", mask_serial(serial))
        self.offline_devices = (
            (self.offline_devices | self._cycle_offline) - back_online
        ) & set(self._known_devices)
        return back_online

    @property
    def _discovery_due(self) -> bool:
        """Return whether static metadata should be refreshed."""
        if self._last_discovery is None:
            # Never discovered: setup retries are paced by Home Assistant.
            return True
        now = datetime.now(UTC)
        next_attempt = self.next_discovery_attempt
        if next_attempt is not None and now < next_attempt:
            return False
        if self._rediscovery_requested:
            return True
        return now - self._last_discovery >= DISCOVERY_INTERVAL

    def _discovery_failed(self, err: AmbientikaApiError) -> None:
        """Back off discovery retries while keeping the previous device list."""
        self.discovery_failures += 1
        if self.discovery_failures <= len(DISCOVERY_RETRY_DELAYS):
            delay = DISCOVERY_RETRY_DELAYS[self.discovery_failures - 1]
        else:
            delay = min(
                DISCOVERY_RETRY_DELAYS[-1]
                * 2 ** (self.discovery_failures - len(DISCOVERY_RETRY_DELAYS)),
                DISCOVERY_INTERVAL,
            )
        self.next_discovery_attempt = datetime.now(UTC) + delay
        self._note_failure("discovery", err)
        log = LOGGER.warning if self.discovery_failures == 1 else LOGGER.debug
        log(
            "Unable to refresh Ambientika device discovery (%s); using the previous "
            "device list and retrying in %d min",
            describe_error(err),
            int(delay.total_seconds() // 60),
        )

    def _note_failure(self, source: str, err: BaseException) -> None:
        """Record a non-sensitive failure cause for logs and diagnostics."""
        cause = f"{source}: {describe_error(err)}"
        LOGGER.debug("Ambientika update failure: %s", cause)
        if len(self._cycle_causes) < MAX_FAILURE_CAUSES:
            self._cycle_causes.append(cause)

    def _remember_writable(self, serial: str, status: AmbientikaStatus | None) -> None:
        """Remember the last writable settings reported by a device."""
        if status is None:
            return
        cache = self._last_writable.setdefault(serial, {})
        for field, choices in CACHEABLE_CHOICES.items():
            value = getattr(status, field)
            if value in choices:
                cache[field] = value

    def _writable_value(
        self, serial: str, field: str, reported: str | None
    ) -> str | None:
        """Return a value that may be written back for an unchanged setting."""
        if reported in WRITABLE_CHOICES[field]:
            return reported
        cached = self._last_writable.get(serial, {}).get(field)
        if cached is not None:
            return cached
        if reported is None:
            return None
        return WRITE_FALLBACKS.get(field)

    # ------------------------------------------------------------------
    # Discovery, metadata and schedules
    # ------------------------------------------------------------------

    async def _async_discover(self) -> None:
        """Discover all current devices and optional server capabilities."""
        houses = await self.api.async_houses_info()
        house_metadata: object = None
        try:
            house_metadata = await self.api.async_houses()
        except AmbientikaAuthError:
            raise
        except AmbientikaApiError:
            LOGGER.debug("Optional Ambientika house metadata is unavailable")
        devices = self._with_pending_names(parse_houses(houses, house_metadata))
        if not devices and self._known_devices:
            # An empty answer for an account that had devices is a cloud
            # problem, not a reason to remove every device.
            raise AmbientikaResponseError("Discovery returned no devices")
        changes = self._diff_devices(self._known_devices, devices)
        removed = set(self._known_devices) - set(devices)
        self._known_devices = devices
        # A unit that is known again may go missing a second time and must then
        # trigger another early discovery.
        self._unknown_batch_serials -= set(devices)
        self._forget_units(removed)
        for serial, device in devices.items():
            self.firmware_history.setdefault(serial, [self._firmware_entry(device)])
        self._publish_device_changes(changes)
        # Retry unsupported endpoints after discovery (normally every six hours),
        # including devices whose firmware or role changed since the last probe.
        self._unsupported_status.clear()
        self._status_errors.clear()
        self._status_retry_at.clear()
        self._last_discovery = datetime.now(UTC)
        self._rediscovery_requested = False
        if self.discovery_failures:
            LOGGER.info("Ambientika device discovery recovered")
        self.discovery_failures = 0
        self.next_discovery_attempt = None
        self.stale_devices.async_discovered(devices)
        feature_flags: dict[str, bool] = {}
        try:
            feature_flags = await self.api.async_feature_flags()
        except AmbientikaAuthError:
            raise
        except AmbientikaApiError:
            LOGGER.debug("Optional Ambientika feature flags are unavailable")
        if feature_flags:
            if feature_flags != self._feature_flags:
                self._feature_flags = feature_flags
                await self._async_save_feature_flags()
        elif not self._feature_flags:
            # One failed call must not hide Turbo: use the last flags that were
            # read successfully (the app itself has no such fallback).
            await self._async_load_feature_flags()
        # Schedules are fetched with the next status update, once it is known
        # which devices report a schedule at all.
        self._schedule_due = {
            serial
            for serial, device in devices.items()
            if device.device_id is not None and is_controllable_device(device)
        }

    async def _async_save_feature_flags(self) -> None:
        """Persist the last successfully read feature flags."""
        try:
            await self._flags_store.async_save(dict(self._feature_flags))
        except OSError:
            LOGGER.debug("Ambientika feature flags could not be stored")

    async def _async_load_feature_flags(self) -> None:
        """Use the stored feature flags when the server call failed."""
        stored = await async_load_store(self._flags_store)
        if isinstance(stored, dict):
            self._feature_flags = {
                key: value for key, value in stored.items() if isinstance(value, bool)
            }

    async def _async_refresh_schedules(
        self, statuses: dict[str, AmbientikaStatus]
    ) -> None:
        """Fetch weekly schedules only for devices that report one.

        A schedule is requested after discovery, whenever a device starts
        reporting a schedule state and then every
        :data:`SCHEDULE_REFRESH_INTERVAL`, so that changes made in the app show
        up. Devices that report ``NotAvailable`` have none and are not asked. A
        failed request is repeated with the next poll.
        """
        if self._feature_flags.get("weeklyScheduler") is False:
            self._schedules = {}
            self._schedule_due.clear()
            return

        candidates: list[tuple[str, int]] = []
        now = time.monotonic()
        refresh_after = SCHEDULE_REFRESH_INTERVAL.total_seconds()
        for serial, device in self._known_devices.items():
            status = statuses.get(serial)
            state = status.schedule_state if status is not None else None
            previous = self._schedule_states.get(serial)
            if state is None:
                continue
            self._schedule_states[serial] = state
            if state == "NotAvailable":
                self._schedules.pop(serial, None)
                self._schedule_due.discard(serial)
            elif (
                device.device_id is not None
                and is_controllable_device(device)
                and (
                    serial in self._schedule_due
                    or (
                        previous in (None, "NotAvailable")
                        and serial not in self._schedules
                    )
                    or now - self._schedule_read_at.get(serial, 0.0) >= refresh_after
                )
            ):
                candidates.append((serial, device.device_id))
        if not candidates:
            return

        # The longest unread schedules first; the rest stays due for later polls.
        candidates.sort(key=lambda item: self._schedule_read_at.get(item[0], 0.0))
        for serial, _device_id in candidates[SCHEDULE_READS_PER_POLL:]:
            self._schedule_due.add(serial)
        candidates = candidates[:SCHEDULE_READS_PER_POLL]

        generations = dict(self._schedule_generation)
        tasks = {
            serial: asyncio.ensure_future(self.api.async_schedule(device_id))
            for serial, device_id in candidates
        }
        try:
            await asyncio.wait(tasks.values(), timeout=SCHEDULE_READ_BUDGET)
        finally:
            for task in tasks.values():
                task.cancel()
        # Reads that finished in time are kept, the others are asked again.
        for serial, task in tasks.items():
            if not task.done() or task.cancelled():
                self._schedule_due.add(serial)
                LOGGER.debug(
                    "Ambientika schedule read for %s did not finish in time; "
                    "retrying with the next poll",
                    mask_serial(serial),
                )
                continue
            error = task.exception()
            if self._schedule_generation.get(serial, 0) != generations.get(serial, 0):
                # A schedule write ran meanwhile: this read may predate it and
                # the write published the schedule it read afterwards.
                continue
            if error is None:
                self._schedules[serial] = parse_schedule(task.result())
                self._schedule_read_at[serial] = now
                self._schedule_due.discard(serial)
            elif isinstance(error, AmbientikaAuthError):
                raise error
            elif isinstance(error, AmbientikaNotFoundError):
                self._schedules.pop(serial, None)
                self._schedule_read_at[serial] = now
                self._schedule_due.discard(serial)
            else:
                # Timeout, 5xx or 429: ask again with the next poll.
                self._schedule_due.add(serial)
                LOGGER.debug(
                    "Ambientika schedule read for %s failed; retrying with the "
                    "next poll",
                    mask_serial(serial),
                )

    @staticmethod
    def _firmware_entry(device: AmbientikaDevice) -> dict[str, Any]:
        """Return one firmware history entry (no personal data)."""
        return {
            "at": datetime.now(UTC).isoformat(),
            "micro": device.micro_firmware,
            "radio": device.radio_firmware,
            "radio_at": device.radio_at_firmware,
        }

    @staticmethod
    def _diff_devices(
        old: dict[str, AmbientikaDevice], new: dict[str, AmbientikaDevice]
    ) -> dict[str, dict[str, tuple[Any, Any]]]:
        """Return changed name, role, firmware and zone index of known devices."""
        changes: dict[str, dict[str, tuple[Any, Any]]] = {}
        for serial, device in new.items():
            previous = old.get(serial)
            if previous is None:
                continue
            changed = {
                field: (getattr(previous, field), getattr(device, field))
                for field in DEVICE_METADATA_FIELDS
                if getattr(previous, field) != getattr(device, field)
            }
            if changed:
                changes[serial] = changed
        return changes

    def _forget_units(self, serials: set[str]) -> None:
        """Drop all per-unit state of units that left the account."""
        for serial in sorted(serials):
            self.reading_filter.forget(serial)
            self.filter_acks.discard(serial, "the unit left the account")
            self.failed_readings.forget(serial)
            self.unconfirmed_modes_by_serial.pop(serial, None)
            self.firmware_history.pop(serial, None)
            for tracked in (
                self._status_errors,
                self._status_retry_at,
                self._schedules,
                self._schedule_states,
                self._schedule_read_at,
                self._last_writable,
                self._generation,
                self._command_time,
                self._write_locks,
                self._schedule_locks,
                self._schedule_generation,
                self._write_failed_at,
                self._filter_reset_status,
                self._mode_before_off,
            ):
                tracked.pop(serial, None)
            for tracked_set in (
                self._unsupported_status,
                self._schedule_due,
                self._failed_devices,
                self.offline_devices,
            ):
                tracked_set.discard(serial)
            task = self._filter_reset_tasks.pop(serial, None)
            if task is not None:
                task.cancel()
        self._prune_rename_locks()

    def _prune_rename_locks(self) -> None:
        """Drop the idle rename locks of devices, zones and houses that are gone."""
        targets = {
            (kind, target)
            for device in self._known_devices.values()
            for kind, target in (
                ("device", device.device_id),
                ("zone", device.zone_id),
                ("house", device.house_id),
            )
        }
        for key in [
            key
            for key, lock in self._rename_locks.items()
            if key not in targets and not lock.locked()
        ]:
            del self._rename_locks[key]

    def _apply_metadata(self, metadata: dict[str, AmbientikaDeviceMetadata]) -> None:
        """Merge metadata from the house status tree into the known devices.

        Every poll carries names, roles and firmware versions, so changes show up
        within one poll instead of at the next discovery. Devices that appear in
        the tree but are unknown trigger an early discovery.
        """
        updated = dict(self._known_devices)
        for serial, meta in metadata.items():
            device = updated.get(serial)
            if device is None:
                if serial not in self._unknown_batch_serials:
                    self._unknown_batch_serials.add(serial)
                    self._rediscovery_requested = True
                continue
            values = {
                field: getattr(meta, field)
                for field in DEVICE_METADATA_FIELDS
                if getattr(meta, field) is not None
                and getattr(meta, field) != getattr(device, field)
            }
            if values:
                updated[serial] = replace(device, **values)
        changes = self._diff_devices(self._known_devices, updated)
        if not changes:
            return
        self._known_devices = updated
        if any("role" in fields for fields in changes.values()):
            self._rediscovery_requested = True
        self._publish_device_changes(changes)

    def _publish_device_changes(
        self, changes: dict[str, dict[str, tuple[Any, Any]]]
    ) -> None:
        """Update the device registry, record history and fire change events."""
        if not changes:
            return
        registry = dr.async_get(self.hass)
        for serial, fields in changes.items():
            device = self._known_devices[serial]
            self.device_changes += 1
            if any(field.endswith("firmware") for field in fields):
                history = self.firmware_history.setdefault(serial, [])
                history.append(self._firmware_entry(device))
                del history[:-MAX_FIRMWARE_HISTORY]
            entry = registry.async_get_device_by_identifier(
                (DOMAIN, serial), self.config_entry.entry_id
            )
            if entry is not None:
                registry.async_update_device(
                    entry.id, name=device.name, sw_version=firmware_text(device)
                )
            LOGGER.info(
                "Ambientika device %s changed: %s",
                mask_serial(serial),
                ", ".join(sorted(fields)),
            )
            self.hass.bus.async_fire(
                EVENT_DEVICE_CHANGED,
                {
                    "device_id": entry.id if entry is not None else None,
                    "changes": {
                        field: {"old": old, "new": new}
                        for field, (old, new) in fields.items()
                    },
                },
            )

    # ------------------------------------------------------------------
    # Status fetching
    # ------------------------------------------------------------------

    async def _async_fetch_statuses(
        self, old_data: AmbientikaData
    ) -> tuple[dict[str, AmbientikaStatus], set[str]]:
        """Fetch batched house statuses and fall back to individual devices.

        Individual requests are only used for devices whose house batch was
        readable but did not contain a usable packet. When the batch failed
        with a temporary error (timeout, transport error, HTTP 5xx or 429),
        one device per house probes whether individual reads still work
        before the remaining devices are requested; otherwise their last
        values are kept.
        """
        readable_serials = {
            serial
            for serial, device in self._known_devices.items()
            if device.role != "NotConfigured"
        }
        house_ids = sorted(
            {
                device.house_id
                for device in self._known_devices.values()
                if device.house_id is not None
            }
        )
        batch_results = await asyncio.gather(
            *(self.api.async_house_devices_status(house_id) for house_id in house_ids),
            return_exceptions=True,
        )
        statuses: dict[str, AmbientikaStatus] = {}
        transient_houses: set[int] = set()
        for house_id, batch_result in zip(house_ids, batch_results, strict=True):
            if isinstance(batch_result, dict):
                self._cycle_metadata.update(parse_house_status_metadata(batch_result))
                statuses.update(
                    (serial, status)
                    for serial, status in parse_house_statuses(batch_result).items()
                    if serial in readable_serials and status.has_values
                )
            elif isinstance(batch_result, AmbientikaAuthError):
                raise batch_result
            elif isinstance(batch_result, Exception):
                self._note_failure("house status", batch_result)
                if isinstance(batch_result, AmbientikaHouseNotFoundError):
                    self._rediscovery_requested = True
                if isinstance(batch_result, TRANSIENT_ERRORS):
                    transient_houses.add(house_id)

        for serial in statuses:
            self._status_errors.pop(serial, None)
            self._status_retry_at.pop(serial, None)
        self._unsupported_status.difference_update(statuses)
        now = time.monotonic()
        pending: list[str] = []
        backed_off: list[str] = []
        for serial in sorted(
            readable_serials - self._unsupported_status - statuses.keys()
        ):
            if self._status_retry_at.get(serial, 0.0) > now:
                backed_off.append(serial)
            else:
                pending.append(serial)
        direct: list[str] = []
        deferred: dict[int, list[str]] = {}
        for serial in pending:
            device_house = self._known_devices[serial].house_id
            if device_house is not None and device_house in transient_houses:
                deferred.setdefault(device_house, []).append(serial)
            else:
                direct.append(serial)

        results = await self._async_fetch_many(
            direct + [serials[0] for serials in deferred.values()]
        )
        skipped: set[str] = set()
        for serials in deferred.values():
            if isinstance(results.get(serials[0]), AmbientikaStatus):
                results.update(await self._async_fetch_many(serials[1:]))
            else:
                skipped.update(serials[1:])

        failed_devices = self._unsupported_status & readable_serials
        for serial in failed_devices:
            self._cycle_failure_kinds[serial] = "unsupported"

        def keep_last_status(serial: str) -> None:
            old_device_data = old_data.devices.get(serial)
            if old_device_data is not None and old_device_data.status is not None:
                statuses[serial] = old_device_data.status

        for serial in pending:
            device_result = results.get(serial)
            if isinstance(device_result, AmbientikaStatus):
                statuses[serial] = device_result
                self._status_errors.pop(serial, None)
                self._status_retry_at.pop(serial, None)
                continue
            if isinstance(device_result, AmbientikaAuthError):
                raise device_result
            if isinstance(device_result, BaseException):
                self._note_failure(f"device {mask_serial(serial)}", device_result)
            if isinstance(device_result, AmbientikaStatusUnavailableError):
                # Offline, not unsupported: keep polling it every cycle.
                self._cycle_offline.add(serial)
            if isinstance(
                device_result, AmbientikaNotFoundError | AmbientikaForbiddenError
            ):
                self._note_status_rejected(serial)
                if isinstance(device_result, AmbientikaDeviceNotFoundError):
                    self._rediscovery_requested = True
            failed_devices.add(serial)
            self._cycle_failure_kinds[serial] = _failure_kind(device_result)
            keep_last_status(serial)
        for serial in backed_off:
            failed_devices.add(serial)
            self._cycle_failure_kinds[serial] = "backoff"
            keep_last_status(serial)
        if skipped:
            LOGGER.debug(
                "Skipped %d individual Ambientika status request(s) during a "
                "house status outage",
                len(skipped),
            )
        return statuses, failed_devices

    def _note_status_rejected(self, serial: str) -> None:
        """Back off a device whose status request was rejected with 403/404.

        Only repeated rejections mark the endpoint as unsupported until the next
        discovery; a unit that was briefly unreachable recovers on its own.
        """
        streak = self._status_errors.get(serial, 0) + 1
        self._status_errors[serial] = streak
        if streak >= UNSUPPORTED_AFTER_FAILURES:
            self._unsupported_status.add(serial)
            self._status_retry_at.pop(serial, None)
            return
        delay = DEVICE_RETRY_DELAYS[min(streak, len(DEVICE_RETRY_DELAYS)) - 1]
        self._status_retry_at[serial] = time.monotonic() + delay

    async def _async_fetch_many(
        self, serials: list[str]
    ) -> dict[str, AmbientikaStatus | BaseException]:
        """Fetch several individual device statuses concurrently."""
        results = await asyncio.gather(
            *(self._async_fetch_one(serial) for serial in serials),
            return_exceptions=True,
        )
        return dict(zip(serials, results, strict=True))

    async def _async_fetch_one(self, serial: str) -> AmbientikaStatus:
        """Fetch and parse one device status."""
        payload = await self.api.async_device_status(serial)
        status = parse_status(payload, serial)
        if status.serial_number != serial or not status.has_values:
            raise AmbientikaResponseError("Device status is missing or mismatched")
        return status

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    def _write_lock(self, serial: str) -> asyncio.Lock:
        """Return the lock that serializes the requests of one device."""
        return self._write_locks.setdefault(serial, asyncio.Lock())

    @asynccontextmanager
    async def _schedule_write(self, serial: str) -> AsyncIterator[None]:
        """Serialize the schedule writes of one unit and fence them against polls.

        Schedule requests have a lock of their own: a long copy of a day must not
        hold back a fan command, and the two do not touch the same data. The
        generation tells a poll that its schedule read may predate this write.
        """
        async with self._schedule_locks.setdefault(serial, asyncio.Lock()):
            self._schedule_generation[serial] = (
                self._schedule_generation.get(serial, 0) + 1
            )
            try:
                yield
            finally:
                self._schedule_generation[serial] = (
                    self._schedule_generation.get(serial, 0) + 1
                )

    def _mark_command(self, serial: str) -> int:
        """Record a command: invalidate older polls and poll faster for a while."""
        generation = self._generation.get(serial, 0) + 1
        self._generation[serial] = generation
        self._command_time[serial] = time.monotonic()
        self._fast_until = time.monotonic() + FAST_POLL_DURATION.total_seconds()
        self._apply_interval()
        return generation

    async def async_write_state(
        self,
        serial: str,
        *,
        operating_mode: str | None = None,
        fan_speed: str | None = None,
        humidity_level: str | None = None,
        light_sensor_level: str | None = None,
        schedule_mode: bool | None = None,
        force: bool = False,
    ) -> bool | None:
        """Write a validated state, merging commands that arrive together.

        Commands for the same device within a short window are combined into
        one request, based on the last known state plus unconfirmed commands.
        The call returns once the cloud confirmed the result or after the
        read-back attempts.

        ``force`` is reserved for the NeuraCell-X protection (radon protection,
        dew-point block and their restore). A forced write is sent at once,
        under the unit's write lock, and skips the filter-Bad lock, the
        schedule lock and the per-mode setting check. It is never merged with
        other commands. Slaves stay read-only. A forced write returns whether
        the read-back confirmed the result; other writes return None.
        """
        requested = {
            field: value
            for field, value in (
                ("operating_mode", operating_mode),
                ("fan_speed", fan_speed),
                ("humidity_level", humidity_level),
                ("light_sensor_level", light_sensor_level),
                ("schedule_mode", schedule_mode),
            )
            if value is not None
        }
        if force:
            return await self._async_execute_write(serial, requested, force=True)
        # --- NeuraCell-X protection hook: while protection holds the unit, a
        # change of mode, fan speed or humidity is kept and applied on release.
        held_back = self._hold_back(serial, requested)
        if requested and not held_back:
            return None
        requested = held_back
        # --- end of the protection hook
        pending = self._pending_writes.get(serial)
        if pending is not None:
            merged = {**pending.fields, **requested}
            try:
                self._plan_write(serial, merged)
            except ServiceValidationError:
                # Not valid together (for example a speed and then "off"):
                # the collected commands go out first, this one follows.
                del self._pending_writes[serial]
                pending = None
            else:
                pending.fields = merged
        if pending is None:
            self._plan_write(serial, requested)
            pending = _PendingWrite(
                fields=requested, future=self.hass.loop.create_future()
            )
            self._pending_writes[serial] = pending
            pending.future.add_done_callback(_consume_exception)
            self.config_entry.async_create_background_task(
                self.hass,
                self._async_flush_write(serial, pending),
                f"{DOMAIN}_write_{mask_serial(serial)}",
            )
        await asyncio.shield(pending.future)
        return None

    def _hold_back(self, serial: str, fields: dict[str, Any]) -> dict[str, Any]:
        """Keep the part of a write that protection holds back; return the rest.

        While NeuraCell-X protection holds the unit, a change of mode, fan speed
        or humidity is validated like any other and then stored as the new
        baseline of the protection. It never reaches the unit, so it cannot
        overwrite the protective mode. Invalid requests raise the same error as
        without protection.
        """
        protection = self.protection
        held = {key: value for key, value in fields.items() if key in HELD_FIELDS}
        if protection is None or not held:
            return fields
        baseline = protection.held_baseline(serial)
        if baseline is None:
            return fields
        self._plan_write(serial, held, ignore_locks=True, baseline=baseline)
        rest = {key: value for key, value in fields.items() if key not in HELD_FIELDS}
        if rest:
            # Nothing is held back when the rest is not valid on its own.
            self._plan_write(serial, rest)
        if not protection.defer_write(serial, held):
            return fields  # pragma: no cover - the hold ended in the meantime
        LOGGER.debug(
            "Ambientika change for %s deferred: protection holds the unit",
            mask_serial(serial),
        )
        return rest

    async def _async_flush_write(self, serial: str, pending: _PendingWrite) -> None:
        """Send the collected commands and report the outcome to every caller."""
        try:
            await asyncio.sleep(self.command_coalesce_delay)
            if self._pending_writes.get(serial) is pending:
                del self._pending_writes[serial]
            await self._async_execute_write(serial, pending.fields)
        except asyncio.CancelledError:
            # The task is cancelled when the entry unloads. The callers get a
            # translated error instead of a cancellation they did not ask for;
            # a caller that is cancelled itself still gets its own
            # CancelledError from the shield in async_write_state.
            if not pending.future.done():
                pending.future.set_exception(action_error("write_cancelled"))
            raise
        except Exception as err:
            pending.future.set_exception(err)
        else:
            pending.future.set_result(None)

    def _plan_write(
        self,
        serial: str,
        fields: dict[str, Any],
        *,
        force: bool = False,
        ignore_locks: bool = False,
        baseline: Mapping[str, str | None] | None = None,
    ) -> _WritePlan:
        """Validate commands against the current state and build the full state.

        ``force`` skips the locks and the per-mode setting check (protection).
        ``ignore_locks`` skips only the locks; ``baseline`` validates against the
        state a protected unit returns to instead of its protective state.
        """
        device_data = self.data.devices.get(serial) if self.data else None
        status = device_data.status if device_data else None
        if device_data is None or status is None:
            raise validation_error("device_unavailable")
        if baseline is not None:
            status = replace(
                status,
                operating_mode=baseline.get("operating_mode") or status.operating_mode,
                fan_speed=baseline.get("fan_speed") or status.fan_speed,
                humidity_level=baseline.get("humidity_level") or status.humidity_level,
            )
        skip_locks = force or ignore_locks

        if not is_controllable_device(device_data.device, status):
            raise validation_error("device_not_controllable")

        operating_mode: str | None = fields.get("operating_mode")
        fan_speed: str | None = fields.get("fan_speed")
        humidity_level: str | None = fields.get("humidity_level")
        light_sensor_level: str | None = fields.get("light_sensor_level")
        schedule_mode: bool | None = fields.get("schedule_mode")
        requested_settings = {
            "operating_mode": operating_mode,
            "fan_speed": fan_speed,
            "humidity_level": humidity_level,
            "light_sensor_level": light_sensor_level,
        }
        explicitly_changed = {
            field for field, value in requested_settings.items() if value is not None
        }

        if explicitly_changed and status.filter_status == "Bad" and not skip_locks:
            raise validation_error("controls_locked_filter")
        if (
            explicitly_changed
            and not skip_locks
            and status.schedule_state == "On"
            and schedule_mode is not False
        ):
            raise validation_error("controls_locked_schedule")

        target_mode = operating_mode or status.operating_mode
        device_type = device_data.device.device_type or status.device_type
        allowed_modes = operating_modes_for_device(device_type)
        if operating_mode is not None and operating_mode not in allowed_modes:
            raise validation_error(
                "unsupported_operating_mode",
                placeholders={"mode": _readable(self.hass, operating_mode)},
            )
        for field in explicitly_changed - {"operating_mode"}:
            if not force and not mode_allows_setting(target_mode, field):
                # One key per setting: the setting name is part of the
                # translated message, the mode is the translated option name.
                raise validation_error(
                    f"setting_unavailable_{field}",
                    placeholders={"mode": _readable(self.hass, target_mode)},
                )

        if schedule_mode is not None and status.schedule_state in (
            None,
            "NotAvailable",
        ):
            raise validation_error("schedule_unsupported")

        values = {
            "operating_mode": target_mode,
            "fan_speed": fan_speed
            or self._writable_value(serial, "fan_speed", status.fan_speed),
            "humidity_level": (
                "Normal"
                if operating_mode == "AwayHome" and humidity_level is None
                else humidity_level
                or self._writable_value(serial, "humidity_level", status.humidity_level)
            ),
            "light_sensor_level": light_sensor_level
            or self._writable_value(
                serial, "light_sensor_level", status.light_sensor_level
            ),
        }
        if (
            fan_speed is None
            and values["fan_speed"] == "Turbo"
            and not turbo_usable(status, self.data.feature_flags)
        ):
            # A reported Turbo is only written back with the unit's permission;
            # without it High is written, as in the schedule path.
            values["fan_speed"] = "High"
        if not all(isinstance(value, str) for value in values.values()) or (
            target_mode not in OPERATING_MODES
        ):
            raise validation_error("incomplete_writable_state")

        expected: dict[str, str] = {
            field: value
            for field, value in requested_settings.items()
            if value is not None
            and (field == "operating_mode" or mode_allows_setting(target_mode, field))
        }
        expected["operating_mode"] = str(target_mode)
        if schedule_mode is not None:
            expected["schedule_state"] = "On" if schedule_mode else "Off"
        return _WritePlan(
            values={key: str(value) for key, value in values.items()},
            expected=expected,
            schedule_mode=(
                schedule_mode
                if schedule_mode is not None
                else status.schedule_state == "On"
            ),
            status=status,
        )

    async def _async_execute_write(
        self, serial: str, fields: dict[str, Any], *, force: bool = False
    ) -> bool:
        """Send one validated command and confirm it with a delayed read-back.

        Returns whether the read-back showed the written values.
        """
        queued = time.monotonic()
        async with self._write_lock(serial):
            self._fail_fast_after_outage(serial, queued)
            if not force:
                # Protection may have engaged while this write was queued.
                held_back = self._hold_back(serial, fields)
                if fields and not held_back:
                    return False
                fields = held_back
            plan = self._plan_write(serial, fields, force=force)
            if self.hub is not None:
                self.hub.set_expected(serial, plan.expected, ttl=EXPECTED_COMMAND_TTL)
            observer = self.command_observer
            token = (
                None
                if observer is None
                else observer.command_sent(serial, plan.expected)
            )
            try:
                await self.api.async_change_mode(
                    serial,
                    **plan.values,
                    schedule_mode=plan.schedule_mode,
                )
            except asyncio.CancelledError:
                self._command_rejected(serial, token)
                self._clear_expected(serial, plan.expected)
                raise
            except AmbientikaAuthError as err:
                self._command_rejected(serial, token)
                self._clear_expected(serial, plan.expected)
                self.config_entry.async_start_reauth(self.hass)
                raise action_error("auth_failed") from err
            except AmbientikaDeviceOfflineError as err:
                self._command_rejected(serial, token)
                self._clear_expected(serial, plan.expected)
                LOGGER.debug(
                    "Ambientika device %s did not respond: %s",
                    mask_serial(serial),
                    describe_error(err),
                )
                raise action_error("device_offline") from err
            except (AmbientikaApiError, ValueError) as err:
                self._command_rejected(serial, token)
                self._clear_expected(serial, plan.expected)
                LOGGER.debug(
                    "Ambientika command for %s failed: %s",
                    mask_serial(serial),
                    describe_error(err),
                )
                raise self._command_failure(serial, err) from err
            self._write_failed_at.pop(serial, None)

            # Accepted is not delivered: the cloud also accepts commands for
            # units that are offline. Show the written values at once; the
            # state read back below, or the next poll, corrects them.
            generation = self._mark_command(serial)
            self._apply_status(serial, _with_expected(plan.status, plan.expected))

        def matches(candidate: AmbientikaStatus) -> bool:
            return all(
                getattr(candidate, field) == value
                for field, value in plan.expected.items()
            )

        latest, matched = await self._async_read_back(serial, matches)
        if matched and token is not None and self.command_observer is not None:
            self.command_observer.command_confirmed(serial, token)
        if self._generation.get(serial, 0) != generation:
            LOGGER.debug(
                "Ambientika read-back for %s dropped: a newer command was sent",
                mask_serial(serial),
            )
            return matched
        if matched and latest is not None:
            refreshed = latest
        else:
            LOGGER.debug(
                "Ambientika command for %s is not reflected yet; showing the "
                "written values until the next poll",
                mask_serial(serial),
            )
            refreshed = _with_expected(latest or plan.status, plan.expected)
        self._remember_writable(serial, refreshed)
        self._apply_status(serial, refreshed, confirmed=matched and latest is not None)
        return matched

    def note_unconfirmed_command(self, serial: str, key: str, value: object) -> None:
        """Log and count a commanded mode that the cloud never confirmed.

        The hub calls this once for every pending value that expired. Only the
        operating mode is reported: it is the setting that decides whether a
        command reached the unit at all.
        """
        if key != "operating_mode":
            return
        self.unconfirmed_modes += 1
        self.unconfirmed_modes_by_serial[serial] = (
            self.unconfirmed_modes_by_serial.get(serial, 0) + 1
        )
        LOGGER.warning(
            "Ambientika device %s did not confirm the commanded operating mode "
            "%s within %d s; the unit may not have received the command",
            mask_serial(serial),
            value,
            int(EXPECTED_COMMAND_TTL),
        )

    def _fail_fast_after_outage(self, serial: str, queued: float) -> None:
        """Fail a write that waited for the lock while the cloud was unreachable.

        The write in front of it used up all its attempts without an answer, so
        this one would only wait as long again; failing now also means that no
        command waits through an outage and is replayed when it ends.
        """
        failed_at = self._write_failed_at.get(serial)
        if failed_at is not None and failed_at >= queued:
            LOGGER.debug(
                "Ambientika command for %s not sent: the cloud did not answer "
                "the command before it",
                mask_serial(serial),
            )
            raise action_error("cloud_unreachable")

    def _command_failure(self, serial: str, err: Exception) -> HomeAssistantError:
        """Return the translated error of a command the cloud did not accept."""
        if isinstance(err, TRANSIENT_ERRORS):
            self._write_failed_at[serial] = time.monotonic()
        if isinstance(err, AmbientikaConnectionError):
            return action_error("cloud_unreachable")
        return action_error("cloud_command_failed")

    def _command_rejected(self, serial: str, token: int | None) -> None:
        """Tell the command statistics that a command failed."""
        if token is not None and self.command_observer is not None:
            self.command_observer.command_rejected(serial, token)

    def _clear_expected(self, serial: str, expected: dict[str, str]) -> None:
        """Forget the pending values of a command that was not accepted."""
        if self.hub is not None:
            self.hub.clear_expected(serial, expected)

    async def _async_read_back(
        self,
        serial: str,
        matches: Callable[[AmbientikaStatus], bool],
        *,
        attempts: int | None = None,
        delay: float | None = None,
    ) -> tuple[AmbientikaStatus | None, bool]:
        """Read a device back after a command, retrying if not reflected."""
        latest: AmbientikaStatus | None = None
        for _attempt in range(READBACK_ATTEMPTS if attempts is None else attempts):
            await asyncio.sleep(READBACK_DELAY if delay is None else delay)
            try:
                latest = await self._async_fetch_one(serial)
            except AmbientikaAuthError:
                self.config_entry.async_start_reauth(self.hass)
                break
            except AmbientikaApiError as err:
                LOGGER.debug(
                    "Ambientika read-back for %s failed: %s",
                    mask_serial(serial),
                    describe_error(err),
                )
                continue
            latest = self._filter_status(serial, latest)
            if matches(latest):
                return latest, True
        return latest, False

    def _apply_status(
        self, serial: str, status: AmbientikaStatus, *, confirmed: bool = False
    ) -> None:
        """Publish a status read back or written by an action.

        ``confirmed`` marks a status actually read from the cloud; only those
        are passed to the hub as cloud data and only those clear a failed
        reading. Optimistic values stay with the hub's expected source, so a
        command accepted for an offline unit does not make it look available.
        """
        if self.data is None or serial not in self.data.devices:
            return
        if confirmed and self.hub is not None:
            self.hub.update_cloud_status(serial, status, at=time.monotonic())
        if confirmed:
            self.filter_acks.observe(serial, status.filter_status)
        status = (
            self._track_mode_before_off(
                serial, self.data.devices[serial].status, status
            )
            or status
        )
        devices = dict(self.data.devices)
        devices[serial] = replace(devices[serial], status=status)
        self.async_set_updated_data(
            replace(
                self.data,
                devices=devices,
                failed_devices=(
                    self.data.failed_devices - {serial}
                    if confirmed
                    else self.data.failed_devices
                ),
            )
        )

    def _track_mode_before_off(
        self,
        serial: str,
        previous: AmbientikaStatus | None,
        status: AmbientikaStatus | None,
    ) -> AmbientikaStatus | None:
        """Show the mode a unit was in before it went off as its last mode.

        The cloud updates ``lastOperatingMode`` late (live test), so a turn-on
        right after a turn-off would restore an older mode. While the unit is
        off, the mode seen before it went off replaces a different cloud value.
        """
        if status is None or status.operating_mode != "Off":
            return status
        if previous is not None and previous.operating_mode in USER_OPERATING_MODES:
            self._mode_before_off[serial] = previous.operating_mode
        remembered = self._mode_before_off.get(serial)
        if remembered is None or remembered == status.last_operating_mode:
            return status
        return replace(status, last_operating_mode=remembered)

    @callback
    def note_local_activity(self, serials: Iterable[str]) -> None:
        """Remember the mode of units a fresh local frame shows running.

        A frame that moves air proves the unit is on in the mode the cloud
        status holds, so that mode is the one to restore after an off, also when
        the cloud never shows the unit in it (hook of the local manager).
        """
        hub = self.hub
        if hub is None or self.data is None:
            return
        for serial in serials:
            device_data = self.data.devices.get(serial)
            status = None if device_data is None else device_data.status
            if (
                status is None
                or status.operating_mode not in USER_OPERATING_MODES
                or hub.resolve(serial, "power").variants.get(Source.LOCAL_UDP)
                is not True
            ):
                continue
            self._mode_before_off[serial] = status.operating_mode

    def zone_master_serial(self, serial: str) -> str | None:
        """Return the serial of the master of the zone a unit belongs to."""
        own = self.data.devices.get(serial) if self.data else None
        if own is None or self.data is None:
            return None
        device = own.device
        for other_serial, other in self.data.devices.items():
            candidate = other.device
            if (
                other_serial != serial
                and candidate.role == "Master"
                and device.house_id is not None
                and candidate.house_id == device.house_id
                and (
                    (
                        device.zone_index is not None
                        and candidate.zone_index == device.zone_index
                    )
                    or (
                        device.zone_id is not None
                        and candidate.zone_id == device.zone_id
                    )
                )
            ):
                return other_serial
        return None

    def effective_status(self, serial: str) -> AmbientikaStatus | None:
        """Return the status with the filter status of a recorded maintenance.

        Only the filter status differs from the reported status: a slave whose
        filter maintenance is recorded reads Good until the record ends.
        """
        device_data = self.data.devices.get(serial) if self.data else None
        status = device_data.status if device_data is not None else None
        if status is None:
            return None
        shown = self.filter_acks.effective(serial, status.filter_status)
        return (
            status
            if shown == status.filter_status
            else replace(status, filter_status=shown)
        )

    async def async_reset_filter(self, serial: str) -> None:
        """Send the filter reset and verify the outcome in the background.

        A slave gets the reset alone: the zone master is never reset on its
        behalf, because clearing the master's counter without cleaning the
        master's filter would hide a due cleaning. The cloud cannot clear the
        filter counter of a slave, so the verification either records the
        maintenance (option) or reports the reset as unconfirmed.
        """
        device_data = self.data.devices.get(serial) if self.data else None
        slave = device_data is not None and is_slave_device(
            device_data.device, device_data.status
        )
        if device_data is None or not (
            (slave and device_data.status is not None)
            or is_controllable_device(device_data.device, device_data.status)
        ):
            raise validation_error("device_not_controllable")
        if self._filter_reset_status.get(serial) == "running":
            LOGGER.debug(
                "Ambientika filter reset for %s is already being verified",
                mask_serial(serial),
            )
            return
        queued = time.monotonic()
        reported = device_data.status.filter_status if device_data.status else None
        async with self._write_lock(serial):
            if self._filter_reset_status.get(serial) == "running":
                return  # a concurrent press was accepted while this one waited
            self._fail_fast_after_outage(serial, queued)
            try:
                await self.api.async_reset_filter(serial)
            except AmbientikaAuthError as err:
                self.config_entry.async_start_reauth(self.hass)
                raise action_error("auth_failed") from err
            except AmbientikaDeviceOfflineError as err:
                raise action_error("device_offline") from err
            except AmbientikaApiError as err:
                LOGGER.debug(
                    "Ambientika filter reset for %s failed: %s",
                    mask_serial(serial),
                    describe_error(err),
                )
                if isinstance(err, TRANSIENT_ERRORS):
                    self._write_failed_at[serial] = time.monotonic()
                if isinstance(err, AmbientikaConnectionError):
                    raise action_error("cloud_unreachable") from err
                raise action_error("filter_reset_failed") from err
            self._write_failed_at.pop(serial, None)
            generation = self._mark_command(serial)
            self._set_filter_reset_status(serial, "running")

        self._filter_reset_tasks[serial] = (
            self.config_entry.async_create_background_task(
                self.hass,
                self._async_verify_filter_reset(
                    serial,
                    generation,
                    slave=slave,
                    reported=reported,
                ),
                f"{DOMAIN}_filter_reset_{mask_serial(serial)}",
            )
        )

    async def _async_verify_filter_reset(
        self,
        serial: str,
        generation: int,
        *,
        slave: bool = False,
        reported: str | None = None,
    ) -> None:
        """Read the unit back after a reset and publish the outcome."""
        try:
            await self._async_verify_filter_reset_inner(
                serial, generation, slave=slave, reported=reported
            )
        except asyncio.CancelledError:
            if serial in self._filter_reset_status:  # not for a removed unit
                self._set_filter_reset_status(serial, "idle")
            raise
        except Exception:
            LOGGER.exception(
                "Ambientika filter reset verification of %s failed unexpectedly",
                mask_serial(serial),
            )
            if serial in self._filter_reset_status:
                self._set_filter_reset_status(serial, "unconfirmed")
        finally:
            self._filter_reset_tasks.pop(serial, None)

    async def _async_verify_filter_reset_inner(
        self,
        serial: str,
        generation: int,
        *,
        slave: bool = False,
        reported: str | None = None,
    ) -> None:
        """Run the read-backs of a filter reset."""
        latest, matched = await self._async_read_back(
            serial,
            lambda candidate: candidate.filter_status == "Good",
            attempts=FILTER_RESET_VERIFY_ATTEMPTS,
            delay=FILTER_RESET_VERIFY_DELAY,
        )
        if matched and latest is not None:
            self.filter_acks.discard(serial, "the unit's own counter cleared")
            self._set_filter_reset_status(serial, "confirmed")
            if self.command_observer is not None and not slave:
                # The derived filter counters restart with the confirmation, not
                # with the accepted request: an unconfirmed reset keeps them.
                self.command_observer.filter_reset(serial)
        elif slave:
            self._record_slave_maintenance(
                serial, latest.filter_status if latest is not None else reported
            )
        else:
            self._set_filter_reset_status(serial, "unconfirmed")
            LOGGER.warning(
                "Ambientika filter reset for %s was accepted but the unit still "
                "reports the filter as %s; the reported status is kept",
                mask_serial(serial),
                latest.filter_status if latest is not None else "unknown",
            )
        if self._generation.get(serial, 0) != generation:
            return
        if latest is not None:
            self._apply_status(serial, latest, confirmed=True)

    def _record_slave_maintenance(self, serial: str, raw: str | None) -> None:
        """Record the maintenance of a slave, or say why it cannot be cleared."""
        if self.filter_acks.enabled and raw is not None:
            self.filter_acks.write(serial, raw)
            self._set_filter_reset_status(serial, "acknowledged")
            if self.command_observer is not None:
                self.command_observer.filter_reset(serial)
            self.async_update_listeners()
            LOGGER.info(
                "Ambientika filter maintenance of the slave %s was recorded: its "
                "filter status reads Good while the unit reports %s",
                mask_serial(serial),
                raw,
            )
            return
        self._set_filter_reset_status(serial, "unconfirmed")
        LOGGER.warning(
            "Ambientika filter reset for the slave %s: the unit keeps its own "
            "filter counter, which the cloud cannot clear; only a factory reset "
            "of the unit does. %s",
            mask_serial(serial),
            "No filter value was read to record."
            if self.filter_acks.enabled
            else "Switch on the option to record the filter maintenance of slaves.",
        )

    def filter_reset_status(self, serial: str) -> str:
        """Return ``idle``, ``running``, ``confirmed`` or ``unconfirmed``."""
        return self._filter_reset_status.get(serial, "idle")

    def _set_filter_reset_status(self, serial: str, status: str) -> None:
        """Store the outcome of the last filter reset and tell the listeners."""
        self._filter_reset_status[serial] = status
        self._notify_health_listeners()

    # ------------------------------------------------------------------
    # Schedule editing
    # ------------------------------------------------------------------

    def schedule_writable(self, serial: str) -> bool:
        """Return whether time slots of a device may be changed.

        As in the official app, the account needs the ``weeklyScheduler``
        feature flag and the device must report a schedule state.
        """
        device_data = self.data.devices.get(serial) if self.data else None
        if device_data is None or device_data.device.device_id is None:
            return False
        status = device_data.status
        return (
            is_controllable_device(device_data.device, status)
            and self._feature_flags.get("weeklyScheduler") is True
            and status is not None
            and status.schedule_state not in (None, "NotAvailable")
        )

    def _schedule_target(self, serial: str) -> tuple[AmbientikaDeviceData, int]:
        """Return the device data and cloud id of a device that may be edited."""
        device_data = self.data.devices.get(serial) if self.data else None
        if device_data is None or not is_controllable_device(
            device_data.device, device_data.status
        ):
            raise validation_error("device_not_controllable")
        device_id = device_data.device.device_id
        if device_id is None or not self.schedule_writable(serial):
            raise validation_error("schedule_read_only")
        return device_data, device_id

    def _slot_arguments(
        self, device_data: AmbientikaDeviceData, fields: dict[str, Any]
    ) -> dict[str, Any]:
        """Return the validation context and defaults for a slot."""
        status = device_data.status
        light_default = (
            "NotAvailable"
            if status is not None and status.light_sensor_level == "NotAvailable"
            else DEFAULT_LIGHT_SENSOR_LEVEL
        )
        return {
            "day_of_week": None,
            "start_time": None,
            "end_time": None,
            "operating_mode": None,
            "allowed_modes": operating_modes_for_device(device_data.device.device_type),
            "allow_turbo": turbo_usable(status, self._feature_flags),
            "fan_speed": DEFAULT_FAN_SPEED,
            "humidity_level": DEFAULT_HUMIDITY_LEVEL,
            "light_sensor_level": light_default,
            **{key: value for key, value in fields.items() if value is not None},
        }

    async def async_create_time_slot(self, serial: str, **fields: Any) -> None:
        """Add a weekly time slot and re-read the schedule.

        ``fields`` are ``day_of_week``, ``start_time``, ``end_time``,
        ``operating_mode`` and optionally the fan speed, humidity target and
        light sensor level (defaults apply otherwise).
        """
        device_data, device_id = self._schedule_target(serial)
        arguments = self._slot_arguments(device_data, fields)
        async with self._schedule_write(serial):
            schedule = await self._async_current_schedule(
                serial, device_id, device_data.schedule
            )
            try:
                verified = await self._async_post_slot(
                    serial,
                    device_id,
                    {slot.slot_id for slot in schedule.time_slots} if schedule else (),
                    schedule_id=schedule.schedule_id if schedule else None,
                    existing_slots=schedule.time_slots if schedule else (),
                    **arguments,
                )
            except (AmbientikaApiError, ScheduleValidationError) as err:
                raise self._schedule_error(serial, err) from err
            if not verified:
                await self._async_reload_schedule(serial, device_id)

    async def async_update_time_slot(
        self, serial: str, slot_id: int, **fields: Any
    ) -> None:
        """Change a time slot; values that are not given are kept."""
        device_data, device_id = self._schedule_target(serial)
        async with self._schedule_write(serial):
            schedule = await self._async_current_schedule(
                serial, device_id, device_data.schedule
            )
            existing = next(
                (
                    slot
                    for slot in (schedule.time_slots if schedule else ())
                    if slot.slot_id == slot_id
                ),
                None,
            )
            if existing is None:
                raise validation_error("time_slot_not_found")
            interval = slot_interval(existing)
            allow_turbo = turbo_usable(device_data.status, self._feature_flags)
            kept: dict[str, Any] = {
                "day_of_week": interval[0] if interval else None,
                "start_time": interval[1] if interval else None,
                "end_time": interval[2] if interval else None,
                "operating_mode": existing.operating_mode,
                "fan_speed": _kept_fan_speed(existing.fan_speed, allow_turbo),
                "humidity_level": existing.humidity_level,
                "light_sensor_level": existing.light_sensor_level,
            }
            arguments = self._slot_arguments(
                device_data,
                {
                    **kept,
                    **{
                        key: value for key, value in fields.items() if value is not None
                    },
                },
            )
            try:
                await self.api.async_update_time_slot(
                    device_id,
                    slot_id,
                    schedule_id=schedule.schedule_id if schedule else None,
                    existing_slots=schedule.time_slots if schedule else (),
                    **arguments,
                )
            except (AmbientikaScheduleOverlapError, *TRANSIENT_ERRORS) as err:
                # The slots we know may be outdated, or the request may have
                # been applied without an answer: show what the cloud has.
                await self._async_reload_schedule(serial, device_id)
                raise self._schedule_error(serial, err) from err
            except (AmbientikaApiError, ScheduleValidationError) as err:
                raise self._schedule_error(serial, err) from err
            await self._async_reload_schedule(serial, device_id)

    async def async_delete_time_slot(self, serial: str, slot_id: int) -> None:
        """Delete a time slot; a slot the cloud no longer has counts as deleted."""
        _device_data, device_id = self._schedule_target(serial)
        async with self._schedule_write(serial):
            try:
                await self.api.async_delete_time_slot(device_id, slot_id)
            except AmbientikaTimeSlotNotFoundError:
                LOGGER.debug("Time slot already deleted for %s", mask_serial(serial))
            except TRANSIENT_ERRORS as err:
                # The delete may have been applied without an answer.
                await self._async_reload_schedule(serial, device_id)
                raise self._schedule_error(serial, err) from err
            except (AmbientikaApiError, ScheduleValidationError) as err:
                raise self._schedule_error(serial, err) from err
            await self._async_reload_schedule(serial, device_id)

    async def async_clear_schedule(self, serial: str) -> int:
        """Delete every time slot and return how many were deleted."""
        device_data, device_id = self._schedule_target(serial)
        deleted = 0
        async with self._schedule_write(serial):
            schedule = await self._async_current_schedule(
                serial, device_id, device_data.schedule
            )
            slot_ids = [
                slot.slot_id
                for slot in (schedule.time_slots if schedule else ())
                if slot.slot_id is not None
            ]
            try:
                for slot_id in slot_ids:
                    try:
                        await self.api.async_delete_time_slot(device_id, slot_id)
                    except AmbientikaTimeSlotNotFoundError:
                        continue
                    deleted += 1
            except (AmbientikaApiError, ScheduleValidationError) as err:
                raise self._schedule_error(serial, err) from err
            finally:
                await self._async_reload_schedule(serial, device_id)
        return deleted

    async def async_copy_schedule_day(
        self, serial: str, source_day: object, target_days: Sequence[object]
    ) -> int:
        """Replace the slots of the target days with copies of the source day.

        Safer than the app: everything is validated first (including overlaps
        inside each target day after the copy), then the slots of the target
        days are deleted and the copies created one after the other. When a
        request fails, the target days are restored from the snapshot taken
        before. The schedule is read again at the end. Returns the number of
        slots created.
        """
        device_data, device_id = self._schedule_target(serial)
        source = parse_day(source_day)
        targets = [parse_day(day) for day in target_days]
        if source is None:
            raise validation_error(
                "schedule_invalid_day", placeholders={"value": str(source_day)}
            )
        for given, parsed in zip(target_days, targets, strict=True):
            if parsed is None:
                raise validation_error(
                    "schedule_invalid_day", placeholders={"value": str(given)}
                )
        days = sorted({day for day in targets if day is not None})
        if not days:
            raise validation_error("copy_day_no_target")
        if source in days:
            raise validation_error("copy_day_same_day")

        async with self._schedule_write(serial):
            schedule = await self._async_current_schedule(
                serial, device_id, device_data.schedule
            )
            slots = schedule.time_slots if schedule else ()
            copies = self._copy_specs(device_data, slots, source, days)
            schedule_id = schedule.schedule_id if schedule else None
            arguments = self._slot_arguments(device_data, {})
            snapshot = [
                (slot, interval)
                for slot in slots
                if (interval := slot_interval(slot)) is not None and interval[0] in days
            ]
            try:
                try:
                    await self._async_replace_days(
                        serial, device_id, schedule_id, snapshot, copies, arguments
                    )
                except (AmbientikaApiError, ScheduleValidationError) as err:
                    await self._async_restore_days(
                        serial, device_id, schedule_id, days, snapshot
                    )
                    raise self._schedule_error(serial, err) from err
                except asyncio.CancelledError:
                    # Home Assistant is stopping or the caller was cancelled
                    # halfway: put the days back before giving up, and do not
                    # let a second cancellation interrupt the restore.
                    restore = asyncio.ensure_future(
                        self._async_restore_days(
                            serial, device_id, schedule_id, days, snapshot
                        )
                    )
                    restore.add_done_callback(_consume_exception)
                    with contextlib.suppress(HomeAssistantError):
                        await asyncio.shield(restore)
                    raise
            finally:
                await self._async_reload_schedule(serial, device_id)
        return len(copies)

    def _copy_specs(
        self,
        device_data: AmbientikaDeviceData,
        slots: tuple[AmbientikaTimeSlot, ...],
        source: int,
        days: list[int],
    ) -> list[SlotSpec]:
        """Return the validated copies of the source day (nothing is sent)."""
        status = device_data.status
        allowed = operating_modes_for_device(device_data.device.device_type)
        allow_turbo = turbo_usable(status, self._feature_flags)
        sources: list[tuple[clock_time, clock_time, AmbientikaTimeSlot]] = []
        for slot in slots:
            interval = slot_interval(slot)
            if interval is not None and interval[0] == source:
                sources.append((interval[1], interval[2], slot))
        if not sources:
            raise validation_error("copy_day_no_slots")
        specs: list[SlotSpec] = []
        for day in days:
            day_specs: list[SlotSpec] = []
            for start, end, slot in sources:
                try:
                    spec = validate_slot(
                        day_of_week=day,
                        start_time=start,
                        end_time=end,
                        operating_mode=slot.operating_mode,
                        fan_speed=_kept_fan_speed(slot.fan_speed, allow_turbo),
                        humidity_level=slot.humidity_level,
                        light_sensor_level=slot.light_sensor_level,
                        allowed_modes=allowed,
                        allow_turbo=allow_turbo,
                    )
                except ScheduleValidationError as err:
                    raise validation_error(
                        err.code, placeholders=err.placeholders
                    ) from err
                if find_overlap(spec, _as_slots(day_specs)) is not None:
                    raise validation_error("time_slot_overlap")
                day_specs.append(spec)
            specs.extend(day_specs)
        return specs

    async def _async_replace_days(
        self,
        serial: str,
        device_id: int,
        schedule_id: int | None,
        old: list[tuple[AmbientikaTimeSlot, _Interval]],
        copies: list[SlotSpec],
        arguments: dict[str, Any],
    ) -> None:
        """Delete the old slots, then create the copies (sequentially)."""
        for slot, _interval in old:
            if slot.slot_id is None:
                continue
            try:
                await self.api.async_delete_time_slot(device_id, slot.slot_id)
            except AmbientikaTimeSlotNotFoundError:
                continue
        # The target days were just emptied: a slot with the values of a copy
        # that exists on that day afterwards is the copy itself.
        known = {slot.slot_id for slot, _interval in old}
        for spec in copies:
            await self._async_post_slot(
                serial,
                device_id,
                known,
                schedule_id=schedule_id,
                day_of_week=spec.day_of_week,
                start_time=spec.start,
                end_time=spec.end,
                operating_mode=spec.operating_mode,
                fan_speed=spec.fan_speed,
                humidity_level=spec.humidity_level,
                light_sensor_level=spec.light_sensor_level,
                allowed_modes=arguments["allowed_modes"],
                allow_turbo=arguments["allow_turbo"],
            )

    async def _async_restore_days(
        self,
        serial: str,
        device_id: int,
        schedule_id: int | None,
        days: list[int],
        snapshot: list[tuple[AmbientikaTimeSlot, _Interval]],
    ) -> None:
        """Bring the target days back to the snapshot after a failed copy."""
        try:
            current = await self.api.async_schedule(device_id)
            for slot in parse_schedule(current).time_slots:
                interval = slot_interval(slot)
                if slot.slot_id is None or interval is None or interval[0] not in days:
                    continue
                try:
                    await self.api.async_delete_time_slot(device_id, slot.slot_id)
                except AmbientikaTimeSlotNotFoundError:
                    continue
            for slot, interval in snapshot:
                await self._async_post_slot(
                    serial,
                    device_id,
                    set(),
                    schedule_id=schedule_id,
                    day_of_week=interval[0],
                    start_time=interval[1],
                    end_time=interval[2],
                    operating_mode=slot.operating_mode,
                    fan_speed=_kept_fan_speed(slot.fan_speed, True) or "Low",
                    humidity_level=slot.humidity_level,
                    light_sensor_level=slot.light_sensor_level,
                    allow_turbo=True,
                )
        except (AmbientikaApiError, ScheduleValidationError) as err:
            LOGGER.warning(
                "Restoring the schedule of %s after a failed copy did not succeed: %s",
                mask_serial(serial),
                describe_error(err),
            )
            raise action_error("schedule_copy_restore_failed") from err

    async def async_rename(self, serial: str, kind: str, new_name: object) -> str:
        """Rename the device, its zone or its house in the Ambientika cloud.

        The endpoints and the checks (name not empty, at most 50 characters,
        trimmed) are those of the official app. Afterwards the Home Assistant
        device name follows unless the user chose their own, and an early
        discovery brings in the names the cloud now reports. Returns the name
        that was sent.
        """
        device_data = self.data.devices.get(serial) if self.data else None
        if device_data is None:
            raise validation_error("device_unavailable")
        device = device_data.device
        try:
            name = clean_name(new_name)
        except InvalidNameError as err:
            raise validation_error(err.code) from err
        target = {
            "device": device.device_id,
            "zone": device.zone_id,
            "house": device.house_id,
        }[kind]
        if target is None:
            raise validation_error("rename_target_unknown", placeholders={"kind": kind})
        send = {
            "device": self.api.async_rename_device,
            "zone": self.api.async_rename_zone,
            "house": self.api.async_rename_house,
        }[kind]
        # Renames of one object are sent one after the other, so the name the
        # cloud ends up with is that of the last call (and the registry follows).
        async with self._rename_locks.setdefault((kind, target), asyncio.Lock()):
            try:
                await send(target, name)
            except AmbientikaAuthError as err:
                self.config_entry.async_start_reauth(self.hass)
                raise action_error("auth_failed") from err
            except (AmbientikaForbiddenError, AmbientikaNotFoundError) as err:
                raise action_error("rename_rejected") from err
            except AmbientikaResponseError as err:
                if err.status is not None and 400 <= err.status < 500:
                    raise action_error("rename_rejected") from err
                raise action_error("rename_failed") from err
            except AmbientikaApiError as err:
                raise action_error("rename_failed") from err
            self._rename_registry_device(kind, serial, device.house_id, name)
            self._apply_local_name(kind, target, name)
        self._rediscovery_requested = True
        self.next_discovery_attempt = None
        await self.async_request_refresh()
        return name

    def _apply_local_name(self, kind: str, target: int, name: str) -> None:
        """Show a name the cloud just accepted at once, before it is read back.

        The name also survives discoveries until the cloud reports it (or
        ``PENDING_NAME_SECONDS`` have passed), so a slow cloud read does not
        bring the old name back for a moment.
        """
        self._pending_names[(kind, target)] = (
            name,
            time.monotonic() + PENDING_NAME_SECONDS,
        )
        self._known_devices = self._with_pending_names(self._known_devices, prune=False)
        if self.data is None:
            return
        shown = {serial: item.device for serial, item in self.data.devices.items()}
        updated = self._with_pending_names(shown, prune=False)
        if updated == shown:
            return
        devices = {
            serial: replace(item, device=updated[serial])
            for serial, item in self.data.devices.items()
        }
        self.async_set_updated_data(replace(self.data, devices=devices))

    def _with_pending_names(
        self, devices: dict[str, AmbientikaDevice], *, prune: bool = True
    ) -> dict[str, AmbientikaDevice]:
        """Return the devices with the names of recent renames applied.

        A rename ends (``prune``) once the devices carry its name or it is old.
        """
        if not self._pending_names:
            return devices
        now = time.monotonic()
        fields = {"device": "name", "zone": "zone_name", "house": "house_name"}
        result = dict(devices)
        for (kind, target), (name, expires) in list(self._pending_names.items()):
            field = fields[kind]
            matching = [
                serial
                for serial, item in devices.items()
                if getattr(item, _RENAME_ID_FIELD[kind]) == target
            ]
            if prune and (
                now >= expires
                or all(getattr(devices[serial], field) == name for serial in matching)
            ):
                del self._pending_names[(kind, target)]
                continue
            for serial in matching:
                values: dict[str, Any] = {field: name}
                result[serial] = replace(result[serial], **values)
        return result

    def _rename_registry_device(
        self, kind: str, serial: str, house_id: int | None, name: str
    ) -> None:
        """Follow a rename in the device registry unless the user named it."""
        if kind == "device":
            identifier = serial
        elif kind == "house" and house_id is not None:
            identifier = f"{HOUSE_DEVICE_PREFIX}{house_id}"
        else:
            return
        registry = dr.async_get(self.hass)
        item = registry.async_get_device_by_identifier(
            (DOMAIN, identifier), self.config_entry.entry_id
        )
        if item is not None and item.name_by_user is None:
            registry.async_update_device(item.id, name=name)

    def _schedule_error(self, serial: str, err: Exception) -> Exception:
        """Translate a failed schedule request into a Home Assistant error."""
        if isinstance(err, ScheduleValidationError):
            return validation_error(err.code, placeholders=err.placeholders)
        if isinstance(err, AmbientikaScheduleOverlapError):
            return validation_error("time_slot_overlap")
        if isinstance(err, AmbientikaTimeSlotNotFoundError):
            return validation_error("time_slot_not_found")
        if isinstance(err, AmbientikaAuthError):
            self.config_entry.async_start_reauth(self.hass)
            return action_error("auth_failed")
        if isinstance(err, AmbientikaDeviceOfflineError):
            return action_error("device_offline")
        if isinstance(err, AmbientikaConnectionError):
            return action_error("schedule_cloud_unreachable")
        LOGGER.debug(
            "Ambientika schedule change for %s failed: %s",
            mask_serial(serial),
            describe_error(err),
        )
        return action_error("schedule_write_failed")

    async def _async_fetch_schedule(
        self, serial: str, device_id: int
    ) -> AmbientikaSchedule | None:
        """Read one schedule; a failure only marks it for the next poll."""
        try:
            return parse_schedule(await self.api.async_schedule(device_id))
        except AmbientikaApiError as err:
            LOGGER.debug(
                "Ambientika schedule read-back for %s failed: %s",
                mask_serial(serial),
                describe_error(err),
            )
            self._schedule_due.add(serial)
            return None

    async def _async_reload_schedule(
        self, serial: str, device_id: int
    ) -> AmbientikaSchedule | None:
        """Re-read the schedule, publish it and return it (None if unreadable)."""
        schedule = await self._async_fetch_schedule(serial, device_id)
        if schedule is None:
            return None
        self._schedules[serial] = schedule
        self._schedule_read_at[serial] = time.monotonic()
        self._schedule_due.discard(serial)
        if self.data is not None and serial in self.data.devices:
            devices = dict(self.data.devices)
            devices[serial] = replace(devices[serial], schedule=schedule)
            self.async_set_updated_data(replace(self.data, devices=devices))
        return schedule

    async def _async_current_schedule(
        self, serial: str, device_id: int, known: AmbientikaSchedule | None
    ) -> AmbientikaSchedule | None:
        """Read the schedule right before a write so its checks use fresh slots.

        The slots known from an earlier poll may be outdated (edited in the app
        meanwhile); if the cloud cannot be read the known ones are used.
        """
        return await self._async_reload_schedule(serial, device_id) or known

    async def _async_slot_exists(
        self,
        serial: str,
        device_id: int,
        fields: dict[str, Any],
        known_ids: Collection[int | None],
    ) -> bool | None:
        """Return whether the cloud holds a slot with these values that is new.

        A slot counts as new when its id is not in ``known_ids``. ``None`` means
        the schedule could not be read, so nothing is known.
        """
        schedule = await self._async_reload_schedule(serial, device_id)
        if schedule is None:
            return None
        return any(
            slot.slot_id not in known_ids and _slot_matches(slot, fields)
            for slot in schedule.time_slots
        )

    async def _async_post_slot(
        self,
        serial: str,
        device_id: int,
        known_ids: Collection[int | None],
        **kwargs: Any,
    ) -> bool:
        """Create a slot without ever creating it twice.

        Creating is not idempotent. After an overlap answer or a failure whose
        outcome is unknown (timeout, 5xx, 429) the schedule is read again: a new
        slot with the requested values means the request already succeeded, an
        unreadable schedule ends the attempt, and only a schedule without the
        slot allows another try. Returns whether the schedule was read (and
        published) to verify the outcome.
        """
        fields = {
            key: kwargs[key]
            for key in (
                "day_of_week",
                "start_time",
                "end_time",
                "operating_mode",
                "fan_speed",
                "humidity_level",
                "light_sensor_level",
            )
        }
        for attempt in range(1, SLOT_CREATE_ATTEMPTS + 1):
            try:
                await self.api.async_create_time_slot(device_id, **kwargs)
                return False
            except AmbientikaScheduleOverlapError:
                # A repeated request may meet the slot its lost first attempt
                # created; an identical new slot then means success.
                if not await self._async_slot_exists(
                    serial, device_id, fields, known_ids
                ):
                    raise
                return True
            except TRANSIENT_ERRORS:
                exists = await self._async_slot_exists(
                    serial, device_id, fields, known_ids
                )
                if exists:
                    return True
                if exists is None or attempt == SLOT_CREATE_ATTEMPTS:
                    raise
                await asyncio.sleep(SLOT_CREATE_RETRY_DELAY * attempt)
        raise AssertionError("unreachable")  # pragma: no cover


def _failure_kind(result: object) -> str:
    """Return a short non-sensitive kind for a failed status read."""
    if isinstance(result, AmbientikaApiError):
        return result.kind
    if isinstance(result, BaseException):
        return type(result).__name__
    return "house_status_outage"


def _readable(hass: HomeAssistant, mode: str | None) -> str:
    """Return a mode as the entity options name it, in the language of the system.

    Falls back to English words (``heat recovery``) while the translations are
    not loaded or for a mode without an option (the retired Turbo mode).
    """
    slug = API_TO_HA.get(mode or "", "unknown")
    translations = async_get_cached_translations(
        hass, hass.config.language, "entity", DOMAIN
    )
    name = translations.get(
        f"component.{DOMAIN}.entity.select.operating_mode.state.{slug}",
        slug.replace("_", " "),
    )
    # English reads "in heat recovery mode"; other languages keep their spelling.
    return name.lower() if hass.config.language.split("-")[0] == "en" else name


def _with_expected(
    base: AmbientikaStatus, expected: dict[str, str]
) -> AmbientikaStatus:
    """Return a status with the written values applied."""
    return replace(
        base,
        operating_mode=expected["operating_mode"],
        fan_speed=expected.get("fan_speed", base.fan_speed),
        humidity_level=expected.get("humidity_level", base.humidity_level),
        light_sensor_level=expected.get("light_sensor_level", base.light_sensor_level),
        schedule_state=expected.get("schedule_state", base.schedule_state),
    )


def _consume_exception(future: asyncio.Future[None]) -> None:
    """Mark a command outcome as retrieved when every caller went away."""
    if not future.cancelled():
        future.exception()


_Interval = tuple[int, clock_time, clock_time]
"""Weekday, start and end of a slot, as ``slot_interval`` returns them."""


def _as_slots(specs: list[SlotSpec]) -> list[AmbientikaTimeSlot]:
    """Return slot-shaped views of validated specs (for the overlap check)."""
    return [
        AmbientikaTimeSlot(
            day_of_week=DAYS_OF_WEEK[spec.day_of_week],
            start_time=format_clock(spec.start),
            end_time=format_clock(spec.end),
        )
        for spec in specs
    ]


def _slot_matches(slot: AmbientikaTimeSlot, fields: dict[str, Any]) -> bool:
    """Return whether a stored slot has exactly the requested values."""
    interval = slot_interval(slot)
    return (
        interval is not None
        and interval[0] == parse_day(fields["day_of_week"])
        and interval[1] == parse_clock(fields["start_time"])
        and interval[2] == parse_clock(fields["end_time"])
        and slot.operating_mode == fields["operating_mode"]
        and slot.fan_speed == fields["fan_speed"]
        and slot.humidity_level == fields["humidity_level"]
        and slot.light_sensor_level == fields["light_sensor_level"]
    )


def _kept_fan_speed(value: str | None, allow_turbo: bool) -> str | None:
    """Return a stored fan speed that may be written back, else ``None``.

    The cloud never takes ``Night``. Turbo without the unit's permission is
    written as High, as the official app shows it.
    """
    if value == "Turbo" and not allow_turbo:
        return "High"
    return value if value in WRITABLE_FAN_SPEEDS else None
