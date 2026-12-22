"""Config flow for Ambientika."""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .api import (
    AmbientikaApiClient,
    AmbientikaApiError,
    AmbientikaAuthError,
    AmbientikaResponseError,
)
from .const import (
    CONF_AVAILABILITY_FAILURE_THRESHOLD,
    CONF_AVERAGE_WINDOW_MIN,
    CONF_AVERAGING_OVERRIDES,
    CONF_BASE_URL,
    CONF_COMMAND_COALESCE_MS,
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
    CONF_EXPIRES_AT,
    CONF_FILTER_ACK_TTL_DAYS,
    CONF_FILTER_BASIS,
    CONF_HUMIDITY_AVG_HYSTERESIS,
    CONF_LOCAL_UDP,
    CONF_OUTDOOR_HUMIDITY,
    CONF_OUTDOOR_TEMPERATURE,
    CONF_OUTDOOR_WEATHER,
    CONF_RADON_ALARM_ENTITY,
    CONF_RADON_ENTITIES,
    CONF_RADON_FAN,
    CONF_RADON_HYSTERESIS,
    CONF_RADON_THRESHOLD,
    CONF_RADON_TIMEOUT,
    CONF_RAW_VARIANTS,
    CONF_ROOM_VOLUMES,
    CONF_SCAN_INTERVAL,
    CONF_SLAVE_FILTER_SOFT_RESET,
    CONF_TEMPERATURE_AVG_HYSTERESIS,
    CONF_TOKEN,
    CONF_TOKEN_ONLY,
    CONF_UNIT_HUMIDITY_HYSTERESIS,
    CONF_UNIT_TEMPERATURE_HYSTERESIS,
    CONF_UNIT_WINDOW_MIN,
    CONF_USER_ID,
    CONF_VARIANTS_ENABLED,
    DEFAULT_AVAILABILITY_FAILURE_THRESHOLD,
    DEFAULT_AVERAGE_WINDOW_MIN,
    DEFAULT_AVG_HYSTERESIS,
    DEFAULT_BASE_URL,
    DEFAULT_COMMAND_COALESCE_MS,
    DEFAULT_DEW_FALLBACK_TIMEOUT,
    DEFAULT_DEW_HYSTERESIS,
    DEFAULT_DEW_MARGIN,
    DEFAULT_DEW_TIMEOUT,
    DEFAULT_FILTER_ACK_TTL_DAYS,
    DEFAULT_FILTER_BASIS,
    DEFAULT_LOCAL_UDP,
    DEFAULT_RADON_HYSTERESIS,
    DEFAULT_RADON_THRESHOLD,
    DEFAULT_RADON_TIMEOUT,
    DEFAULT_RAW_VARIANTS,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SLAVE_FILTER_SOFT_RESET,
    DEW_OPTION_KEYS,
    DOMAIN,
    FILTER_BASES,
    INTEGRATION_TITLE,
    LOCAL_UDP_MODES,
    MAX_AVAILABILITY_FAILURE_THRESHOLD,
    MAX_AVERAGE_WINDOW_MIN,
    MAX_COMMAND_COALESCE_MS,
    MAX_FILTER_ACK_TTL_DAYS,
    MAX_HUMIDITY_AVG_HYSTERESIS,
    MAX_ROOM_VOLUME,
    MAX_SCAN_INTERVAL,
    MAX_TEMPERATURE_AVG_HYSTERESIS,
    MIN_AVAILABILITY_FAILURE_THRESHOLD,
    MIN_AVERAGE_WINDOW_MIN,
    MIN_COMMAND_COALESCE_MS,
    MIN_FILTER_ACK_TTL_DAYS,
    MIN_SCAN_INTERVAL,
    NEURACELL_OPTION_KEYS,
    PROTECTION_FANS,
    RADON_OPTION_KEYS,
)
from .entity import hub_device_serials
from .models import parse_houses
from .neuracell import LOST_ACTIONS, LOST_KEEP

LOGGER = logging.getLogger(__name__)

USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Optional(CONF_TOKEN_ONLY, default=False): bool,
    }
)


async def _validate_input(
    hass: HomeAssistant, user_input: dict[str, Any]
) -> dict[str, Any]:
    """Authenticate and verify that the account contains devices."""
    client = AmbientikaApiClient(
        async_get_clientsession(hass),
        DEFAULT_BASE_URL,
        user_input[CONF_USERNAME],
        user_input[CONF_PASSWORD],
    )
    token = await client.async_authenticate()
    houses = await client.async_houses_info()
    if not parse_houses(houses):
        raise NoDevicesError
    token_only = bool(user_input.get(CONF_TOKEN_ONLY, False))
    data: dict[str, Any] = {
        CONF_USERNAME: user_input[CONF_USERNAME],
        CONF_BASE_URL: DEFAULT_BASE_URL,
        CONF_USER_ID: token.user_id,
        CONF_TOKEN: token.token,
        CONF_EXPIRES_AT: token.expires_at,
        CONF_TOKEN_ONLY: token_only,
    }
    if not token_only:
        # With the option enabled only the renewable token is stored.
        data[CONF_PASSWORD] = user_input[CONF_PASSWORD]
    return data


class NoDevicesError(AmbientikaApiError):
    """The Ambientika account contains no usable devices."""


async def _async_try_validate(
    hass: HomeAssistant, user_input: dict[str, Any], errors: dict[str, str]
) -> dict[str, Any] | None:
    """Validate credentials and map every failure to a frontend error key."""
    try:
        return await _validate_input(hass, user_input)
    except AmbientikaAuthError:
        errors["base"] = "invalid_auth"
    except NoDevicesError:
        errors["base"] = "no_devices"
    except AmbientikaResponseError:
        errors["base"] = "invalid_response"
    except AmbientikaApiError:
        errors["base"] = "cannot_connect"
    except Exception:
        LOGGER.exception("Unexpected error validating Ambientika credentials")
        errors["base"] = "unknown"
    return None


def _with_remembered(stored: Mapping[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """Return new credentials plus the entity variants the integration enabled."""
    if CONF_VARIANTS_ENABLED in stored:
        return {**data, CONF_VARIANTS_ENABLED: stored[CONF_VARIANTS_ENABLED]}
    return data


def _credentials_schema(username: str, token_only: bool) -> vol.Schema:
    """Return the credential form prefilled with the stored settings."""
    return vol.Schema(
        {
            vol.Required(CONF_USERNAME, default=username): str,
            vol.Required(CONF_PASSWORD): str,
            vol.Optional(CONF_TOKEN_ONLY, default=token_only): bool,
        }
    )


class AmbientikaConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle an Ambientika config flow."""

    VERSION = 1
    MINOR_VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> AmbientikaOptionsFlow:
        """Return the options flow of an entry."""
        return AmbientikaOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle initial account setup."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = await _async_try_validate(self.hass, user_input, errors)
            if data is not None:
                await self.async_set_unique_id(f"{DOMAIN}_{data[CONF_USER_ID]}")
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=INTEGRATION_TITLE, data=data)

        return self.async_show_form(
            step_id="user",
            data_schema=USER_SCHEMA,
            errors=errors,
        )

    async def async_step_dhcp(
        self, discovery_info: DhcpServiceInfo
    ) -> ConfigFlowResult:
        """Offer setup when an Ambientika unit announces itself on the network.

        The units use the DHCP host names ``VMC_<MAC>`` and ``GMN_<MAC>``. A
        unit says nothing about the cloud account, so the credential form
        follows. Nothing is offered when the account is already configured.
        """
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        await self.async_set_unique_id(f"{DOMAIN}_dhcp")
        return await self.async_step_user()

    async def async_step_reauth(self, _entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Start reauthentication for an existing entry."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate replacement account credentials."""
        errors: dict[str, str] = {}
        reauth_entry = self._get_reauth_entry()
        if user_input is not None:
            data = await _async_try_validate(self.hass, user_input, errors)
            if data is not None:
                if data[CONF_USER_ID] != reauth_entry.data.get(CONF_USER_ID):
                    errors["base"] = "wrong_account"
                else:
                    return self.async_update_reload_and_abort(
                        reauth_entry,
                        data=_with_remembered(reauth_entry.data, data),
                    )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_credentials_schema(
                reauth_entry.data.get(CONF_USERNAME, ""),
                bool(reauth_entry.data.get(CONF_TOKEN_ONLY, False)),
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Replace the stored credentials of the same Ambientika account."""
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            data = await _async_try_validate(self.hass, user_input, errors)
            if data is not None:
                if data[CONF_USER_ID] != entry.data.get(CONF_USER_ID):
                    errors["base"] = "wrong_account"
                else:
                    return self.async_update_reload_and_abort(
                        entry, data=_with_remembered(entry.data, data)
                    )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_credentials_schema(
                entry.data.get(CONF_USERNAME, ""),
                bool(entry.data.get(CONF_TOKEN_ONLY, False)),
            ),
            errors=errors,
        )


class AmbientikaOptionsFlow(OptionsFlowWithReload):
    """Let the user choose polling, local data and the derived-data inputs."""

    def __init__(self) -> None:
        """Initialize the flow."""
        self._options: dict[str, Any] = {}
        self._units: dict[str, str] = {}
        self._avg_queue: list[tuple[str, str]] = []
        self._avg_result: dict[str, dict[str, float]] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer the option pages: general, radon protection, dew-point control."""
        return self.async_show_menu(
            step_id="init", menu_options=["general", "averaging", "radon", "dewpoint"]
        )

    def _neuracell_options(self) -> dict[str, Any]:
        """Return the stored NeuraCell-X options (kept by the general page)."""
        stored = self.config_entry.options
        keys = (*NEURACELL_OPTION_KEYS, CONF_AVERAGING_OVERRIDES)
        return {key: stored[key] for key in keys if key in stored}

    async def async_step_general(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and store the general options; the entry reloads afterwards."""
        if user_input is not None:
            self._options = {
                **self._neuracell_options(),
                CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
                CONF_LOCAL_UDP: user_input[CONF_LOCAL_UDP],
                CONF_RAW_VARIANTS: bool(user_input[CONF_RAW_VARIANTS]),
                CONF_FILTER_BASIS: user_input[CONF_FILTER_BASIS],
                CONF_SLAVE_FILTER_SOFT_RESET: bool(
                    user_input.get(
                        CONF_SLAVE_FILTER_SOFT_RESET, DEFAULT_SLAVE_FILTER_SOFT_RESET
                    )
                ),
                CONF_FILTER_ACK_TTL_DAYS: int(
                    user_input.get(
                        CONF_FILTER_ACK_TTL_DAYS, DEFAULT_FILTER_ACK_TTL_DAYS
                    )
                ),
                CONF_AVAILABILITY_FAILURE_THRESHOLD: int(
                    user_input.get(
                        CONF_AVAILABILITY_FAILURE_THRESHOLD,
                        DEFAULT_AVAILABILITY_FAILURE_THRESHOLD,
                    )
                ),
                CONF_COMMAND_COALESCE_MS: int(
                    user_input.get(
                        CONF_COMMAND_COALESCE_MS, DEFAULT_COMMAND_COALESCE_MS
                    )
                ),
                # averaged temperature and humidity
                CONF_AVERAGE_WINDOW_MIN: int(user_input[CONF_AVERAGE_WINDOW_MIN]),
                CONF_HUMIDITY_AVG_HYSTERESIS: float(
                    user_input[CONF_HUMIDITY_AVG_HYSTERESIS]
                ),
                CONF_TEMPERATURE_AVG_HYSTERESIS: float(
                    user_input[CONF_TEMPERATURE_AVG_HYSTERESIS]
                ),
                **{
                    key: user_input[key]
                    for key in (
                        CONF_OUTDOOR_WEATHER,
                        CONF_OUTDOOR_TEMPERATURE,
                        CONF_OUTDOOR_HUMIDITY,
                    )
                    if user_input.get(key)
                },
            }
            self._units = self._unit_labels()
            if self._units:
                return await self.async_step_volumes()
            return self._finish(self.config_entry.options.get(CONF_ROOM_VOLUMES))

        options = self.config_entry.options
        return self.async_show_form(
            step_id="general",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SCAN_INTERVAL,
                        default=options.get(
                            CONF_SCAN_INTERVAL,
                            int(DEFAULT_SCAN_INTERVAL.total_seconds()),
                        ),
                    ): FiniteNumberSelector(
                        NumberSelectorConfig(
                            min=MIN_SCAN_INTERVAL,
                            max=MAX_SCAN_INTERVAL,
                            step=5,
                            unit_of_measurement="s",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_LOCAL_UDP,
                        default=options.get(CONF_LOCAL_UDP, DEFAULT_LOCAL_UDP),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=list(LOCAL_UDP_MODES),
                            mode=SelectSelectorMode.DROPDOWN,
                            translation_key=CONF_LOCAL_UDP,
                        )
                    ),
                    vol.Required(
                        CONF_RAW_VARIANTS,
                        default=options.get(CONF_RAW_VARIANTS, DEFAULT_RAW_VARIANTS),
                    ): BooleanSelector(),
                    vol.Optional(
                        CONF_OUTDOOR_WEATHER,
                        description={
                            "suggested_value": options.get(CONF_OUTDOOR_WEATHER)
                        },
                    ): EntitySelector(EntitySelectorConfig(domain="weather")),
                    vol.Optional(
                        CONF_OUTDOOR_TEMPERATURE,
                        description={
                            "suggested_value": options.get(CONF_OUTDOOR_TEMPERATURE)
                        },
                    ): EntitySelector(
                        EntitySelectorConfig(
                            domain="sensor", device_class="temperature"
                        )
                    ),
                    vol.Optional(
                        CONF_OUTDOOR_HUMIDITY,
                        description={
                            "suggested_value": options.get(CONF_OUTDOOR_HUMIDITY)
                        },
                    ): EntitySelector(
                        EntitySelectorConfig(domain="sensor", device_class="humidity")
                    ),
                    vol.Required(
                        CONF_AVAILABILITY_FAILURE_THRESHOLD,
                        default=options.get(
                            CONF_AVAILABILITY_FAILURE_THRESHOLD,
                            DEFAULT_AVAILABILITY_FAILURE_THRESHOLD,
                        ),
                    ): FiniteNumberSelector(
                        NumberSelectorConfig(
                            min=MIN_AVAILABILITY_FAILURE_THRESHOLD,
                            max=MAX_AVAILABILITY_FAILURE_THRESHOLD,
                            step=1,
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_COMMAND_COALESCE_MS,
                        default=options.get(
                            CONF_COMMAND_COALESCE_MS, DEFAULT_COMMAND_COALESCE_MS
                        ),
                    ): FiniteNumberSelector(
                        NumberSelectorConfig(
                            min=MIN_COMMAND_COALESCE_MS,
                            max=MAX_COMMAND_COALESCE_MS,
                            step=50,
                            unit_of_measurement="ms",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_FILTER_BASIS,
                        default=options.get(CONF_FILTER_BASIS, DEFAULT_FILTER_BASIS),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=list(FILTER_BASES),
                            mode=SelectSelectorMode.DROPDOWN,
                            translation_key=CONF_FILTER_BASIS,
                        )
                    ),
                    # filter maintenance of slave units
                    vol.Required(
                        CONF_SLAVE_FILTER_SOFT_RESET,
                        default=options.get(
                            CONF_SLAVE_FILTER_SOFT_RESET,
                            DEFAULT_SLAVE_FILTER_SOFT_RESET,
                        ),
                    ): BooleanSelector(),
                    vol.Required(
                        CONF_FILTER_ACK_TTL_DAYS,
                        default=options.get(
                            CONF_FILTER_ACK_TTL_DAYS, DEFAULT_FILTER_ACK_TTL_DAYS
                        ),
                    ): FiniteNumberSelector(
                        NumberSelectorConfig(
                            min=MIN_FILTER_ACK_TTL_DAYS,
                            max=MAX_FILTER_ACK_TTL_DAYS,
                            step=1,
                            unit_of_measurement="d",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    # averaged temperature and humidity
                    vol.Required(
                        CONF_AVERAGE_WINDOW_MIN,
                        default=options.get(
                            CONF_AVERAGE_WINDOW_MIN, DEFAULT_AVERAGE_WINDOW_MIN
                        ),
                    ): FiniteNumberSelector(
                        NumberSelectorConfig(
                            min=MIN_AVERAGE_WINDOW_MIN,
                            max=MAX_AVERAGE_WINDOW_MIN,
                            step=1,
                            unit_of_measurement="min",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_HUMIDITY_AVG_HYSTERESIS,
                        default=options.get(
                            CONF_HUMIDITY_AVG_HYSTERESIS, DEFAULT_AVG_HYSTERESIS
                        ),
                    ): FiniteNumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=MAX_HUMIDITY_AVG_HYSTERESIS,
                            step=0.1,
                            unit_of_measurement="%",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_TEMPERATURE_AVG_HYSTERESIS,
                        default=options.get(
                            CONF_TEMPERATURE_AVG_HYSTERESIS, DEFAULT_AVG_HYSTERESIS
                        ),
                    ): FiniteNumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=MAX_TEMPERATURE_AVG_HYSTERESIS,
                            step=0.1,
                            unit_of_measurement="K",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                }
            ),
        )

    async def async_step_volumes(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the room volume that each unit serves (optional)."""
        if user_input is not None:
            volumes = {
                serial: float(user_input[label])
                for label, serial in self._units.items()
                if user_input.get(label)
            }
            return self._finish(volumes)

        stored = self.config_entry.options.get(CONF_ROOM_VOLUMES) or {}
        return self.async_show_form(
            step_id="volumes",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        label, description={"suggested_value": stored.get(serial)}
                    ): FiniteNumberSelector(
                        NumberSelectorConfig(
                            min=1,
                            max=MAX_ROOM_VOLUME,
                            step=0.5,
                            unit_of_measurement="m\u00b3",
                            mode=NumberSelectorMode.BOX,
                        )
                    )
                    for label, serial in self._units.items()
                }
            ),
        )

    async def async_step_averaging(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Override window and hysteresis of the averages, one unit at a time."""
        if user_input is None:
            self._units = self._unit_labels()
            self._avg_queue = list(self._units.items())
            self._avg_result = {}
            if not self._avg_queue:
                if getattr(self.config_entry, "runtime_data", None) is None:
                    return self.async_abort(reason="entry_not_loaded")
                return self.async_abort(reason="no_units")
        else:
            _label, serial = self._avg_queue.pop(0)
            values = {
                key: float(user_input[key])
                for key in (
                    CONF_UNIT_WINDOW_MIN,
                    CONF_UNIT_HUMIDITY_HYSTERESIS,
                    CONF_UNIT_TEMPERATURE_HYSTERESIS,
                )
                if user_input.get(key) is not None
            }
            if values:
                self._avg_result[serial] = values
            if not self._avg_queue:
                data = {
                    k: v
                    for k, v in self.config_entry.options.items()
                    if k != CONF_AVERAGING_OVERRIDES
                }
                if self._avg_result:
                    data[CONF_AVERAGING_OVERRIDES] = self._avg_result
                return self.async_create_entry(data=data)

        label, serial = self._avg_queue[0]
        stored = (self.config_entry.options.get(CONF_AVERAGING_OVERRIDES) or {}).get(
            serial
        ) or {}

        def suggested(key: str) -> vol.Optional:
            return vol.Optional(key, description={"suggested_value": stored.get(key)})

        return self.async_show_form(
            step_id="averaging",
            description_placeholders={"unit": label},
            data_schema=vol.Schema(
                {
                    suggested(CONF_UNIT_WINDOW_MIN): _number(
                        MIN_AVERAGE_WINDOW_MIN, MAX_AVERAGE_WINDOW_MIN, 1, "min"
                    ),
                    suggested(CONF_UNIT_HUMIDITY_HYSTERESIS): _number(
                        0, MAX_HUMIDITY_AVG_HYSTERESIS, 0.1, "%"
                    ),
                    suggested(CONF_UNIT_TEMPERATURE_HYSTERESIS): _number(
                        0, MAX_TEMPERATURE_AVG_HYSTERESIS, 0.1, "K"
                    ),
                }
            ),
        )

    def _unit_labels(self) -> dict[str, str]:
        """Return the unit serials by form label (the unit name)."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        if runtime is None:
            return {}
        labels: dict[str, str] = {}
        for serial in sorted(hub_device_serials(runtime.coordinator)):
            name = runtime.coordinator.data.devices[serial].device.name or "Unit"
            label, number = name, 1
            while label in labels:
                number += 1
                label = f"{name} ({number})"
            labels[label] = serial
        return labels

    def _finish(self, volumes: dict[str, float] | None) -> ConfigFlowResult:
        """Store all options; the entry reloads afterwards."""
        data = dict(self._options)
        if volumes:
            data[CONF_ROOM_VOLUMES] = volumes
        return self.async_create_entry(data=data)

    # ------------------------------------------------------------------
    # NeuraCell-X pages
    # ------------------------------------------------------------------

    def _save_page(
        self,
        keys: tuple[str, ...],
        user_input: dict[str, Any],
        offered: frozenset[str] | None = None,
    ) -> ConfigFlowResult:
        """Replace the keys of one page, keep every other option.

        ``offered`` limits the keys the form showed: a key it did not offer is
        kept as it is, because the user could not have changed it.
        """
        replaced = keys if offered is None else tuple(k for k in keys if k in offered)
        data = {k: v for k, v in self.config_entry.options.items() if k not in replaced}
        data.update(
            {
                k: v
                for k, v in user_input.items()
                if k in replaced and v not in (None, "", [])
            }
        )
        return self.async_create_entry(data=data)

    async def async_step_radon(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure the radon protection (off while no source is set)."""
        options: Mapping[str, Any] = self.config_entry.options
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _radon_errors(user_input)
            if not errors:
                return self._save_page(RADON_PAGE_KEYS, user_input)
            options = {**options, **user_input}
        return self.async_show_form(
            step_id="radon",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_RADON_ENTITIES,
                        description={
                            "suggested_value": options.get(CONF_RADON_ENTITIES)
                        },
                    ): EntitySelector(
                        EntitySelectorConfig(
                            domain=["sensor", "number", "input_number"], multiple=True
                        )
                    ),
                    vol.Optional(
                        CONF_RADON_ALARM_ENTITY,
                        description={
                            "suggested_value": options.get(CONF_RADON_ALARM_ENTITY)
                        },
                    ): EntitySelector(
                        EntitySelectorConfig(
                            domain=["binary_sensor", "input_boolean", "switch"]
                        )
                    ),
                    vol.Optional(
                        CONF_RADON_THRESHOLD,
                        default=options.get(
                            CONF_RADON_THRESHOLD, DEFAULT_RADON_THRESHOLD
                        ),
                    ): _number(50, 1000, 1, "Bq/m\u00b3"),
                    vol.Optional(
                        CONF_RADON_HYSTERESIS,
                        default=options.get(
                            CONF_RADON_HYSTERESIS, DEFAULT_RADON_HYSTERESIS
                        ),
                    ): _number(0, 500, 1, "Bq/m\u00b3"),
                    vol.Optional(
                        CONF_RADON_FAN,
                        default=options.get(CONF_RADON_FAN, PROTECTION_FANS[0]),
                    ): _fan_selector(),
                    vol.Optional(
                        CONF_RADON_TIMEOUT,
                        default=options.get(CONF_RADON_TIMEOUT, DEFAULT_RADON_TIMEOUT),
                    ): _number(0, 1440, 1, "min"),
                }
            ),
        )

    async def async_step_dewpoint(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure the dew-point control (off while no source is set)."""
        options: Mapping[str, Any] = self.config_entry.options
        errors: dict[str, str] = {}
        units = self._unit_labels()
        if not units and getattr(self.config_entry, "runtime_data", None) is None:
            # Without a loaded entry the unit selection cannot be offered, and
            # saving the page would silently change it.
            return self.async_abort(reason="entry_not_loaded")
        if user_input is not None:
            errors = _dewpoint_errors(user_input)
            if not errors:
                offered = frozenset(DEW_PAGE_KEYS) - (
                    frozenset() if units else {CONF_DEW_BLOCK_DEVICES}
                )
                return self._save_page(DEW_PAGE_KEYS, user_input, offered)
            options = {**options, **user_input}

        def entity(key: str, domain: list[str], device_class: str | None = None) -> Any:
            config = EntitySelectorConfig(domain=domain)
            if device_class:
                config["device_class"] = device_class
            return (
                vol.Optional(key, description={"suggested_value": options.get(key)}),
                EntitySelector(config),
            )

        fields: dict[Any, Any] = dict(
            [
                entity(
                    CONF_DEW_BLOCK_ENTITY, ["binary_sensor", "input_boolean", "switch"]
                ),
                entity(
                    CONF_DEW_CONTROLLER_ENTITY,
                    ["binary_sensor", "input_boolean", "switch"],
                ),
                entity(CONF_DEW_INDOOR_TEMP, ["sensor"], "temperature"),
                entity(CONF_DEW_INDOOR_HUMIDITY, ["sensor"], "humidity"),
                entity(CONF_DEW_OUTDOOR_TEMP, ["sensor"], "temperature"),
                entity(CONF_DEW_OUTDOOR_HUMIDITY, ["sensor"], "humidity"),
            ]
        )
        if units:
            fields[
                vol.Optional(
                    CONF_DEW_BLOCK_DEVICES,
                    description={
                        "suggested_value": options.get(CONF_DEW_BLOCK_DEVICES)
                    },
                )
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=serial, label=label)
                        for label, serial in units.items()
                    ],
                    multiple=True,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
        fields.update(
            {
                vol.Optional(
                    CONF_DEW_MARGIN,
                    default=options.get(CONF_DEW_MARGIN, DEFAULT_DEW_MARGIN),
                ): _number(0, 20, 0.1, "\u00b0C"),
                vol.Optional(
                    CONF_DEW_HYSTERESIS,
                    default=options.get(CONF_DEW_HYSTERESIS, DEFAULT_DEW_HYSTERESIS),
                ): _number(0, 20, 0.1, "\u00b0C"),
                vol.Optional(
                    CONF_DEW_TIMEOUT,
                    default=options.get(CONF_DEW_TIMEOUT, DEFAULT_DEW_TIMEOUT),
                ): _number(0, 1440, 1, "min"),
                vol.Optional(
                    CONF_DEW_LOST_ACTION,
                    default=options.get(CONF_DEW_LOST_ACTION, LOST_KEEP),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=list(LOST_ACTIONS),
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key=CONF_DEW_LOST_ACTION,
                    )
                ),
                vol.Optional(
                    CONF_DEW_FALLBACK_TIMEOUT,
                    default=options.get(
                        CONF_DEW_FALLBACK_TIMEOUT, DEFAULT_DEW_FALLBACK_TIMEOUT
                    ),
                ): _number(0, 1440, 1, "min"),
                vol.Optional(
                    CONF_DEW_FALLBACK_FAN,
                    default=options.get(CONF_DEW_FALLBACK_FAN, PROTECTION_FANS[0]),
                ): _fan_selector(),
            }
        )
        return self.async_show_form(
            step_id="dewpoint", data_schema=vol.Schema(fields), errors=errors
        )


RADON_PAGE_KEYS = RADON_OPTION_KEYS
DEW_PAGE_KEYS = DEW_OPTION_KEYS
_COMPUTED_PAGE_KEYS = (
    CONF_DEW_INDOOR_TEMP,
    CONF_DEW_INDOOR_HUMIDITY,
    CONF_DEW_OUTDOOR_TEMP,
    CONF_DEW_OUTDOOR_HUMIDITY,
)


class FiniteNumberSelector(NumberSelector):
    """A number selector that refuses NaN (it is neither below nor above a limit)."""

    def __call__(self, data: Any) -> float:
        """Return the number; a value that is not finite is invalid."""
        value = super().__call__(data)
        if not math.isfinite(value):
            raise vol.Invalid("The number must be finite")
        return value


def _number(
    minimum: float, maximum: float, step: float, unit: str
) -> FiniteNumberSelector:
    return FiniteNumberSelector(
        NumberSelectorConfig(
            min=minimum,
            max=maximum,
            step=step,
            unit_of_measurement=unit,
            mode=NumberSelectorMode.BOX,
        )
    )


def _fan_selector() -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(
            options=list(PROTECTION_FANS),
            mode=SelectSelectorMode.DROPDOWN,
            translation_key="protection_fan",
        )
    )


def _radon_errors(user_input: dict[str, Any]) -> dict[str, str]:
    """Return form errors: the hysteresis must stay below the threshold."""
    threshold = user_input.get(CONF_RADON_THRESHOLD, DEFAULT_RADON_THRESHOLD)
    hysteresis = user_input.get(CONF_RADON_HYSTERESIS, DEFAULT_RADON_HYSTERESIS)
    if hysteresis >= threshold:
        return {CONF_RADON_HYSTERESIS: "radon_hysteresis_too_high"}
    return {}


def _dewpoint_errors(user_input: dict[str, Any]) -> dict[str, str]:
    """Return form errors: exactly one source kind, the four sensors together."""
    sensors = [bool(user_input.get(key)) for key in _COMPUTED_PAGE_KEYS]
    kinds = sum(
        (
            bool(user_input.get(CONF_DEW_BLOCK_ENTITY)),
            bool(user_input.get(CONF_DEW_CONTROLLER_ENTITY)),
            any(sensors),
        )
    )
    if kinds > 1:
        return {"base": "dewpoint_one_source"}
    if any(sensors) and not all(sensors):
        return {"base": "dewpoint_four_sensors"}
    return {}
