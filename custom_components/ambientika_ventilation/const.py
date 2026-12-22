"""Constants for the Ambientika integration."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

from homeassistant.const import Platform

DOMAIN: Final = "ambientika_ventilation"
INTEGRATION_TITLE: Final = "Ambientika Integration"
LEGACY_INTEGRATION_TITLES: Final = frozenset({"Ambientika Ventilation"})
INTEGRATION_VERSION: Final = "1.0.0"
DEFAULT_BASE_URL: Final = "https://app.ambientika.eu:4521"
DEFAULT_SCAN_INTERVAL: Final = timedelta(seconds=60)
DISCOVERY_INTERVAL: Final = timedelta(hours=6)
# Devices missing from this many consecutive successful discoveries (every six
# hours) and for at least the minimum age are removed from the registry.
STALE_DEVICE_DISCOVERIES: Final = 4
STALE_DEVICE_MIN_AGE: Final = timedelta(hours=24)
REQUEST_TIMEOUT: Final = 10
CONNECT_TIMEOUT: Final = 5
MAX_RESPONSE_BYTES: Final = 4 * 1024 * 1024
"""Largest cloud response body that is read (the real ones are a few kB)."""
LOGIN_REJECTED_PAUSE: Final = 30.0
"""Seconds a refused login blocks further logins (requests rejected together)."""
# Idle connections are kept slightly shorter than the cloud's ~130 s so that
# the next poll reuses the TLS connection instead of opening a new one.
KEEPALIVE_TIMEOUT: Final = 120
MAX_CONCURRENT_REQUESTS: Final = 3
MAX_CONCURRENT_COMMANDS: Final = 2

CONF_SCAN_INTERVAL: Final = "scan_interval"
MIN_SCAN_INTERVAL: Final = 30
MAX_SCAN_INTERVAL: Final = 600
# After a command or a change the cloud is polled at the minimum interval for a
# while, because the device uploads a status packet about every 30 s.
FAST_POLL_DURATION: Final = timedelta(minutes=3)
# Consecutive failed polls stretch the interval up to this limit.
MAX_BACKOFF_INTERVAL: Final = timedelta(minutes=10)
TOKEN_RENEW_BEFORE: Final = timedelta(days=30)
TOKEN_CHECK_INTERVAL: Final = timedelta(days=1)
EVENT_DEVICE_CHANGED: Final = f"{DOMAIN}_device_changed"

CONF_BASE_URL: Final = "base_url"
CONF_EXPIRES_AT: Final = "expires_at"
CONF_TOKEN: Final = "token"
CONF_TOKEN_ONLY: Final = "token_only"
CONF_USER_ID: Final = "user_id"

PLATFORMS: Final = (
    Platform.FAN,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SELECT,
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.CALENDAR,
    Platform.CLIMATE,
)

OPERATING_MODES: Final = (
    "Smart",
    "Auto",
    "ManualHeatRecovery",
    "Night",
    "AwayHome",
    "Surveillance",
    "TimedExpulsion",
    "Expulsion",
    "Intake",
    "MasterSlaveFlow",
    "SlaveMasterFlow",
    "Off",
)
NON_GEMINI_OPERATING_MODES: Final = OPERATING_MODES
GEMINI_OPERATING_MODES: Final = (
    "Smart",
    "Auto",
    "ManualHeatRecovery",
    "Night",
    "Surveillance",
    "TimedExpulsion",
    "Expulsion",
    "Intake",
    "Off",
)
# Legacy firmware may still report the retired "Turbo" mode (numeric 12). It is
# shown read-only and never written.
REPORTED_OPERATING_MODES: Final = (*OPERATING_MODES, "Turbo")
USER_OPERATING_MODES: Final = OPERATING_MODES[:-1]
FAN_SPEEDS: Final = ("Low", "Medium", "High", "Night", "Turbo")
WRITABLE_FAN_SPEEDS: Final = ("Low", "Medium", "High", "Turbo")
HUMIDITY_LEVELS: Final = ("Dry", "Normal", "Moist")
LIGHT_SENSOR_LEVELS: Final = ("NotAvailable", "Off", "Low", "Medium")
AIR_QUALITY_LEVELS: Final = ("VeryGood", "Good", "Medium", "Poor", "Bad")
FILTER_STATUSES: Final = ("Good", "Medium", "Bad")
SCHEDULE_STATES: Final = ("NotAvailable", "Off", "On")

MODE_WRITABLE_FIELDS: Final = {
    "Smart": frozenset({"light_sensor_level"}),
    "Auto": frozenset({"humidity_level", "light_sensor_level"}),
    "ManualHeatRecovery": frozenset({"fan_speed"}),
    "Night": frozenset(),
    "AwayHome": frozenset(),
    "Surveillance": frozenset({"humidity_level"}),
    "TimedExpulsion": frozenset(),
    "Expulsion": frozenset({"fan_speed"}),
    "Intake": frozenset({"fan_speed"}),
    "MasterSlaveFlow": frozenset({"fan_speed"}),
    "SlaveMasterFlow": frozenset({"fan_speed"}),
    "Off": frozenset(),
}

API_TO_HA: Final = {
    "Smart": "smart",
    "Auto": "auto",
    "ManualHeatRecovery": "heat_recovery",
    "Night": "night",
    "AwayHome": "away",
    "Surveillance": "surveillance",
    "TimedExpulsion": "timed_extraction",
    "Expulsion": "extraction",
    "Intake": "intake",
    "MasterSlaveFlow": "master_slave_flow",
    "SlaveMasterFlow": "slave_master_flow",
    "Off": "off",
    "Low": "low",
    "Medium": "medium",
    "High": "high",
    "Turbo": "turbo",
    "Dry": "dry",
    "Normal": "normal",
    "Moist": "moist",
    "NotAvailable": "not_available",
    "VeryGood": "very_good",
    "Good": "good",
    "Poor": "poor",
    "Bad": "bad",
    "On": "on",
    "Master": "master",
    "SlaveEqualMaster": "slave_equal_master",
    "SlaveOppositeMaster": "slave_opposite_master",
    "NotConfigured": "not_configured",
}


def operating_modes_for_device(device_type: str | None) -> tuple[str, ...]:
    """Return operating modes exposed by the official app for a device type."""
    if device_type == "Gemini":
        return GEMINI_OPERATING_MODES
    return NON_GEMINI_OPERATING_MODES


def turn_on_mode(
    current_mode: str | None,
    last_mode: str | None,
    device_type: str | None,
    *,
    with_speed: bool = False,
) -> str | None:
    """Return the mode a "turn on" request writes (None keeps the current mode).

    From Off (or the retired, report-only Turbo mode) the last user operating
    mode comes back when the device type offers it. A speed request in a mode
    that takes no speed needs heat recovery.
    """
    if current_mode not in ("Off", "Turbo"):  # Turbo: the retired mode, no target
        mode = current_mode
    elif last_mode in USER_OPERATING_MODES and last_mode in operating_modes_for_device(
        device_type
    ):
        mode = last_mode
    else:
        mode = "ManualHeatRecovery"
    if with_speed and not mode_allows_setting(mode, "fan_speed"):
        return "ManualHeatRecovery"
    return mode


def mode_allows_setting(mode: str | None, field: str) -> bool:
    """Return whether the official app enables a setting in a mode."""
    return field in MODE_WRITABLE_FIELDS.get(mode or "", frozenset())


# --- Hybrid cloud + local data model ---------------------------------------

CONF_LOCAL_UDP: Final = "local_udp"
CONF_RAW_VARIANTS: Final = "raw_variants"
LOCAL_UDP_AUTO: Final = "auto"
LOCAL_UDP_ON: Final = "on"
LOCAL_UDP_OFF: Final = "off"
LOCAL_UDP_MODES: Final = (LOCAL_UDP_AUTO, LOCAL_UDP_ON, LOCAL_UDP_OFF)
DEFAULT_LOCAL_UDP: Final = LOCAL_UDP_AUTO
DEFAULT_RAW_VARIANTS: Final = False

# The cloud value stays usable for 2.5 scan intervals, at least 150 s.
CLOUD_TTL_FACTOR: Final = 2.5
MIN_CLOUD_TTL: Final = 150.0
# The auto mode listens this long for the account's own broadcasts.
PROBE_DURATION: Final = 60.0
# A listener that hears nothing for this long raises a repair issue ("on").
NO_FRAMES_AFTER: Final = 300.0
# A UDP-driven change asks the cloud for confirmation at most this often.
UDP_REFRESH_MIN_INTERVAL: Final = 30.0

STORE_VERSION: Final = 1
STORE_KEY_PREFIX: Final = f"{DOMAIN}"
ISSUE_LOCAL_UDP_BIND: Final = "local_udp_bind_failed"
ISSUE_LOCAL_UDP_NO_FRAMES: Final = "local_udp_no_frames"

# Identifier prefix of the account-level cloud device (not a unit serial).
CLOUD_DEVICE_PREFIX: Final = "cloud_"

# --- Derived data -----------------------------------------------------------

CONF_OUTDOOR_WEATHER: Final = "outdoor_weather"
CONF_OUTDOOR_TEMPERATURE: Final = "outdoor_temperature"
CONF_OUTDOOR_HUMIDITY: Final = "outdoor_humidity"
CONF_ROOM_VOLUMES: Final = "room_volumes"
CONF_FILTER_BASIS: Final = "filter_basis"
FILTER_BASIS_OPERATING: Final = "operating"
FILTER_BASIS_ON_TIME: Final = "on_time"
FILTER_BASES: Final = (FILTER_BASIS_OPERATING, FILTER_BASIS_ON_TIME)
DEFAULT_FILTER_BASIS: Final = FILTER_BASIS_OPERATING
# Filter maintenance of slave units: the cloud cannot clear a slave's own
# counter, so the maintenance can be recorded here instead.
CONF_SLAVE_FILTER_SOFT_RESET: Final = "slave_filter_soft_reset"
DEFAULT_SLAVE_FILTER_SOFT_RESET: Final = False
CONF_FILTER_ACK_TTL_DAYS: Final = "filter_ack_ttl_days"
DEFAULT_FILTER_ACK_TTL_DAYS: Final = 90
MIN_FILTER_ACK_TTL_DAYS: Final = 1
MAX_FILTER_ACK_TTL_DAYS: Final = 3650
FILTER_ACK_STORE_VERSION: Final = 1
CONF_AVERAGE_WINDOW_MIN: Final = "average_window_min"
CONF_HUMIDITY_AVG_HYSTERESIS: Final = "humidity_avg_hysteresis"
CONF_TEMPERATURE_AVG_HYSTERESIS: Final = "temperature_avg_hysteresis"
MIN_AVERAGE_WINDOW_MIN: Final = 1
MAX_AVERAGE_WINDOW_MIN: Final = 240
DEFAULT_AVERAGE_WINDOW_MIN: Final = 30
MAX_HUMIDITY_AVG_HYSTERESIS: Final = 10.0
MAX_TEMPERATURE_AVG_HYSTERESIS: Final = 5.0
DEFAULT_AVG_HYSTERESIS: Final = 0.0
CONF_AVERAGING_OVERRIDES: Final = "averaging_overrides"
"""Serial -> {window_min, humidity_hysteresis, temperature_hysteresis}."""
CONF_UNIT_WINDOW_MIN: Final = "window_min"
CONF_UNIT_HUMIDITY_HYSTERESIS: Final = "humidity_hysteresis"
CONF_UNIT_TEMPERATURE_HYSTERESIS: Final = "temperature_hysteresis"
MAX_ROOM_VOLUME: Final = 1000.0
"""Upper bound (m3) accepted for the room volume of one unit."""

ANALYTICS_STORE_KEY_PREFIX: Final = f"{DOMAIN}.analytics"
ANALYTICS_STORE_VERSION: Final = 1
ANALYTICS_SAVE_DELAY: Final = 300.0
"""Seconds between two writes of the counters while the entry runs."""
ANALYTICS_TICK: Final = timedelta(seconds=60)
"""Period of the derived-data timer while any unit runs."""

# Identifier prefix of the house devices (derived data of one installation).
HOUSE_DEVICE_PREFIX: Final = "house_"

# --- Robustness options and timers (1.0.0-beta.2) ---------------------------

CONF_AVAILABILITY_FAILURE_THRESHOLD: Final = "availability_failure_threshold"
DEFAULT_AVAILABILITY_FAILURE_THRESHOLD: Final = 3
MIN_AVAILABILITY_FAILURE_THRESHOLD: Final = 1
MAX_AVAILABILITY_FAILURE_THRESHOLD: Final = 10
"""Failed full polls in a row before the entities become unavailable."""

CONF_COMMAND_COALESCE_MS: Final = "command_coalesce_ms"
DEFAULT_COMMAND_COALESCE_MS: Final = 400
MIN_COMMAND_COALESCE_MS: Final = 0
MAX_COMMAND_COALESCE_MS: Final = 10000
"""Commands for one unit within this window are merged into one request."""

RETIRED_UNIQUE_ID_SUFFIXES: Final = (
    "_last_local_frame",
    "_last_seen",
    "_last_seen_cloud",
    "_last_seen_local",
    "_heartbeat_age",
    "_cloud_last_success",
    "_measurement_last_valid",
    "_operating_mode_raw_num",
)
"""Entities that no later version provides any more.

``operating_mode_raw_num`` repeated ``operating_mode_num`` and was removed again.

The "last seen" timestamps, the heartbeat age and the last cloud success wrote a
new recorder row every minute; the connection sensors replace them (their
``last_reported`` and ``last_contact``)."""

CONF_VARIANTS_ENABLED: Final = "variants_enabled_by_integration"
"""Entry data: unique ids of raw variant entities that the integration enabled."""

# A schedule that is not touched is read again this often while the unit
# reports a schedule state, so changes made in the app show up.
SCHEDULE_REFRESH_INTERVAL: Final = timedelta(minutes=30)
# Schedules are read after the status fetch, outside its time budget: at most
# this many per poll and for at most this many seconds. What is not read stays
# due for the next poll, so many units spread over several polls.
SCHEDULE_READS_PER_POLL: Final = 10
SCHEDULE_READ_BUDGET: Final = 30.0

# The backoff exponent stops here: 2**16 times the base interval is far above
# the ten minute limit and a larger exponent only risks an overflow.
MAX_BACKOFF_EXPONENT: Final = 16
CLOUD_HOLD_MARGIN_S: Final = 60.0
"""Extra seconds a tolerated cloud failure keeps hub values past the next poll."""

# A filter reset is verified by reading the unit back this often.
FILTER_RESET_VERIFY_ATTEMPTS: Final = 3
FILTER_RESET_VERIFY_DELAY: Final = 12.0
FILTER_RESET_STATES: Final = (
    "idle",
    "running",
    "confirmed",
    "unconfirmed",
    "acknowledged",
)

# --- Climate, numeric twins and labels ----------------------------------------

HUMIDITY_LEVEL_PERCENT: Final = {"Dry": 40, "Normal": 60, "Moist": 75}
"""Relative humidity (%) each target level stands for (also the select labels)."""
CLIMATE_MIN_HUMIDITY: Final = 40
CLIMATE_MAX_HUMIDITY: Final = 75
CLIMATE_HUMIDITY_STEP: Final = 5

# Stable index of each reported value for the numeric twin sensors (long-term
# statistics). The positions are part of the entity contract: never reorder,
# only append. Operating modes are the cloud's numeric codes (Turbo is the
# retired mode 12); fan speeds, humidity levels and filter states count from 0.
OPERATING_MODE_INDEX: Final = {
    mode: index for index, mode in enumerate(REPORTED_OPERATING_MODES)
}
FAN_SPEED_INDEX: Final = {speed: index for index, speed in enumerate(FAN_SPEEDS)}
HUMIDITY_LEVEL_INDEX: Final = {
    level: index for index, level in enumerate(HUMIDITY_LEVELS)
}
FILTER_STATUS_INDEX: Final = {
    status: index for index, status in enumerate(FILTER_STATUSES)
}
LIGHT_SENSOR_LEVEL_INDEX: Final = {
    level: index for index, level in enumerate(LIGHT_SENSOR_LEVELS)
}

SLAVE_ROLES: Final = ("SlaveEqualMaster", "SlaveOppositeMaster")

SIGNAL_RAW_OFFSET: Final = 256

# --- NeuraCell-X protection (radon and dew point) ---------------------------

CONF_RADON_ENTITIES: Final = "radon_entities"
CONF_RADON_ALARM_ENTITY: Final = "radon_alarm_entity"
CONF_RADON_THRESHOLD: Final = "radon_threshold"
CONF_RADON_HYSTERESIS: Final = "radon_hysteresis"
CONF_RADON_FAN: Final = "radon_protection_fan"
CONF_RADON_TIMEOUT: Final = "radon_meter_timeout"
CONF_DEW_BLOCK_ENTITY: Final = "dewpoint_block_entity"
CONF_DEW_CONTROLLER_ENTITY: Final = "dewpoint_controller_entity"
CONF_DEW_INDOOR_TEMP: Final = "dewpoint_indoor_temp_entity"
CONF_DEW_INDOOR_HUMIDITY: Final = "dewpoint_indoor_humidity_entity"
CONF_DEW_OUTDOOR_TEMP: Final = "dewpoint_outdoor_temp_entity"
CONF_DEW_OUTDOOR_HUMIDITY: Final = "dewpoint_outdoor_humidity_entity"
CONF_DEW_BLOCK_DEVICES: Final = "dewpoint_block_devices"
CONF_DEW_MARGIN: Final = "dewpoint_margin"
CONF_DEW_HYSTERESIS: Final = "dewpoint_hysteresis"
CONF_DEW_TIMEOUT: Final = "dewpoint_source_timeout"
CONF_DEW_LOST_ACTION: Final = "dewpoint_lost_action"
CONF_DEW_FALLBACK_TIMEOUT: Final = "dewpoint_fallback_timeout"
CONF_DEW_FALLBACK_FAN: Final = "dewpoint_fallback_fan"

RADON_OPTION_KEYS: Final = (
    CONF_RADON_ENTITIES,
    CONF_RADON_ALARM_ENTITY,
    CONF_RADON_THRESHOLD,
    CONF_RADON_HYSTERESIS,
    CONF_RADON_FAN,
    CONF_RADON_TIMEOUT,
)
DEW_OPTION_KEYS: Final = (
    CONF_DEW_BLOCK_ENTITY,
    CONF_DEW_CONTROLLER_ENTITY,
    CONF_DEW_INDOOR_TEMP,
    CONF_DEW_INDOOR_HUMIDITY,
    CONF_DEW_OUTDOOR_TEMP,
    CONF_DEW_OUTDOOR_HUMIDITY,
    CONF_DEW_BLOCK_DEVICES,
    CONF_DEW_MARGIN,
    CONF_DEW_HYSTERESIS,
    CONF_DEW_TIMEOUT,
    CONF_DEW_LOST_ACTION,
    CONF_DEW_FALLBACK_TIMEOUT,
    CONF_DEW_FALLBACK_FAN,
)
NEURACELL_OPTION_KEYS: Final = RADON_OPTION_KEYS + DEW_OPTION_KEYS
PROTECTION_FANS: Final = ("low", "medium", "high")
DEFAULT_RADON_THRESHOLD: Final = 300
DEFAULT_RADON_HYSTERESIS: Final = 50
DEFAULT_RADON_TIMEOUT: Final = 30
DEFAULT_DEW_MARGIN: Final = 1.0
DEFAULT_DEW_HYSTERESIS: Final = 0.5
DEFAULT_DEW_TIMEOUT: Final = 30
DEFAULT_DEW_FALLBACK_TIMEOUT: Final = 30
NEURACELL_STORE_KEY_PREFIX: Final = f"{DOMAIN}.neuracell"
NEURACELL_STORE_VERSION: Final = 1
NEURACELL_DEVICE_PREFIX: Final = "neuracell_x_"
