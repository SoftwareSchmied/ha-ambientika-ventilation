"""Ambientika integration setup."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, EVENT_HOMEASSISTANT_CLOSE
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.ssl import client_context

from .actions import async_register_actions
from .analytics_manager import AmbientikaAnalytics, make_analytics_store
from .api import (
    AmbientikaApiClient,
    AmbientikaApiError,
    AmbientikaAuthError,
    AmbientikaToken,
    describe_error,
)
from .const import (
    CLOUD_TTL_FACTOR,
    CONF_BASE_URL,
    CONF_EXPIRES_AT,
    CONF_RAW_VARIANTS,
    CONF_TOKEN,
    CONF_USER_ID,
    CONF_VARIANTS_ENABLED,
    CONNECT_TIMEOUT,
    DEFAULT_BASE_URL,
    DEFAULT_RAW_VARIANTS,
    DOMAIN,
    INTEGRATION_TITLE,
    KEEPALIVE_TIMEOUT,
    LEGACY_INTEGRATION_TITLES,
    MIN_CLOUD_TTL,
    PLATFORMS,
    REQUEST_TIMEOUT,
    RETIRED_UNIQUE_ID_SUFFIXES,
    TOKEN_CHECK_INTERVAL,
    TOKEN_RENEW_BEFORE,
)
from .coordinator import AmbientikaCoordinator, make_feature_flags_store
from .datapoints import variant_keys
from .filter_ack import make_filter_ack_store
from .hub import EVALUATE_INTERVAL_S, AmbientikaHub
from .local_manager import AmbientikaLocal, make_store
from .neuracell_ha import NeuraCellManager, make_neuracell_store
from .stale import is_removable

LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration-level actions (rename)."""
    async_register_actions(hass)
    return True


def cloud_base_url(value: object) -> str:
    """Return the stored cloud address, or the default unless it is HTTPS.

    The config flow always stores the default. A hand-edited entry must never
    make the integration send the password or token over plain HTTP.
    """
    if isinstance(value, str) and value.lower().startswith("https://"):
        return value
    if value is not None:
        LOGGER.warning("Ignoring a stored cloud address that is not HTTPS")
    return DEFAULT_BASE_URL


def create_session(hass: HomeAssistant) -> aiohttp.ClientSession:
    """Create the session of one entry with long-lived keep-alive connections.

    The shared Home Assistant session closes idle connections after 15 s while
    the cloud keeps them for about two minutes, so every poll would open a new
    TLS connection. A dedicated session reuses it.
    """
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(
            ssl=client_context(), keepalive_timeout=KEEPALIVE_TIMEOUT
        ),
        timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT, connect=CONNECT_TIMEOUT),
    )


@dataclass(slots=True)
class AmbientikaRuntimeData:
    """Runtime objects owned by one config entry."""

    api: AmbientikaApiClient
    coordinator: AmbientikaCoordinator
    hub: AmbientikaHub
    local: AmbientikaLocal
    analytics: AmbientikaAnalytics
    raw_variants: bool = False
    neuracell: NeuraCellManager | None = None


AmbientikaConfigEntry = ConfigEntry[AmbientikaRuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: AmbientikaConfigEntry) -> bool:
    """Set up Ambientika from a config entry."""
    if entry.title in LEGACY_INTEGRATION_TITLES:
        hass.config_entries.async_update_entry(entry, title=INTEGRATION_TITLE)
    ensure_unique_id(hass, entry)

    def update_token(token: AmbientikaToken) -> None:
        data = {
            **entry.data,
            CONF_USER_ID: token.user_id,
            CONF_TOKEN: token.token,
            CONF_EXPIRES_AT: token.expires_at,
        }
        hass.config_entries.async_update_entry(
            entry,
            data=data,
            unique_id=entry.unique_id or f"{DOMAIN}_{token.user_id}",
        )

    session = create_session(hass)
    close_listener_fired = False

    async def close_session(_event: Event | None = None) -> None:
        nonlocal close_listener_fired
        close_listener_fired = True
        await session.close()

    unsubscribe_close = hass.bus.async_listen_once(
        EVENT_HOMEASSISTANT_CLOSE, close_session
    )

    async def release_session() -> None:
        if not close_listener_fired:
            unsubscribe_close()
        await session.close()

    entry.async_on_unload(release_session)

    api = AmbientikaApiClient(
        session,
        cloud_base_url(entry.data.get(CONF_BASE_URL)),
        entry.data[CONF_USERNAME],
        entry.data.get(CONF_PASSWORD),
        token=entry.data.get(CONF_TOKEN),
        user_id=entry.data.get(CONF_USER_ID),
        expires_at=entry.data.get(CONF_EXPIRES_AT),
        token_callback=update_token,
    )
    coordinator = AmbientikaCoordinator(hass, entry, api)
    hub = AmbientikaHub(cloud_ttl_s=cloud_ttl(coordinator.base_interval))
    coordinator.hub = hub
    hub.on_command_expired = coordinator.note_unconfirmed_command
    local = AmbientikaLocal(hass, entry, coordinator, hub, make_store(hass, entry))
    await local.async_load()
    entry.async_on_unload(local.attach())
    analytics = AmbientikaAnalytics(
        hass, entry, coordinator, hub, local, make_analytics_store(hass, entry)
    )
    await analytics.async_load()
    await coordinator.filter_acks.async_load()
    entry.async_on_unload(coordinator.filter_acks.async_stop)
    await coordinator.async_config_entry_first_refresh()
    raw_variants = bool(entry.options.get(CONF_RAW_VARIANTS, DEFAULT_RAW_VARIANTS))
    entry.runtime_data = AmbientikaRuntimeData(
        api=api,
        coordinator=coordinator,
        hub=hub,
        local=local,
        analytics=analytics,
        raw_variants=raw_variants,
    )
    coordinator.command_observer = analytics
    neuracell = NeuraCellManager(
        hass, entry, coordinator, make_neuracell_store(hass, entry)
    )
    await neuracell.async_load()
    if neuracell.active:
        entry.runtime_data.neuracell = neuracell
        coordinator.protection = neuracell
        neuracell.cleanup_registry()
        entry.async_on_unload(neuracell.attach())
        entry.async_on_unload(neuracell.async_stop)
    else:
        neuracell.cleanup_registry()
    entry.async_on_unload(analytics.attach())
    analytics.refresh()
    entry.async_on_unload(analytics.async_stop)

    entry.async_on_unload(
        async_track_time_interval(
            hass,
            make_evaluate_hub(hub, local),
            timedelta(seconds=EVALUATE_INTERVAL_S),
        )
    )
    entry.async_on_unload(local.async_stop)

    async def renew_token(_now: datetime | None = None) -> None:
        try:
            if await api.async_renew_token_if_due(TOKEN_RENEW_BEFORE):
                LOGGER.info("Renewed the Ambientika token ahead of its expiry")
        except AmbientikaAuthError:
            LOGGER.warning(
                "The Ambientika token could not be renewed; starting reauthentication"
            )
            entry.async_start_reauth(hass)
        except AmbientikaApiError as err:
            LOGGER.warning(
                "Unable to renew the Ambientika token ahead of its expiry (%s); "
                "it will be retried daily",
                describe_error(err),
            )

    entry.async_on_unload(
        async_track_time_interval(hass, renew_token, TOKEN_CHECK_INTERVAL)
    )
    await renew_token()
    if raw_variants:
        enable_variant_entities(hass, entry)
        entry.async_on_unload(track_new_variant_entities(hass, entry))
    else:
        disable_variant_entities(hass, entry)
    remove_retired_entities(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await local.async_start()
    return True


def ensure_unique_id(hass: HomeAssistant, entry: AmbientikaConfigEntry) -> None:
    """Give a legacy entry its account identifier, or refuse a duplicate.

    Entries created before the identifier existed only get it with the first
    token update, so until then a second entry for the same account could be
    added. The stored user id is enough to set it at once; if another entry
    holds the same account, this one does not start.
    """
    user_id = entry.data.get(CONF_USER_ID)
    if entry.unique_id is not None or isinstance(user_id, bool):
        return
    if not isinstance(user_id, int) or user_id <= 0:
        return
    unique_id = f"{DOMAIN}_{user_id}"
    other = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, unique_id)
    if other is not None and other.entry_id != entry.entry_id:
        LOGGER.error(
            "Another Ambientika entry (%s) already uses this account; remove "
            "this duplicate entry",
            other.title,
        )
        raise ConfigEntryError(
            translation_domain=DOMAIN, translation_key="duplicate_account"
        )
    hass.config_entries.async_update_entry(entry, unique_id=unique_id)


def make_evaluate_hub(
    hub: AmbientikaHub, local: AmbientikaLocal
) -> Callable[[datetime], None]:
    """Return the 10 s timer callback that cannot be stopped by an exception.

    Each step is guarded on its own, so a failing hub evaluation does not skip
    the local check. A failure is logged with its stack trace once per step and
    then at debug level until the step works again; the timer keeps running.
    """
    failing: set[str] = set()

    def step(name: str, action: Callable[[], None]) -> None:
        try:
            action()
        except Exception:
            if name in failing:
                LOGGER.debug("Ambientika %s check failed again", name, exc_info=True)
            else:
                failing.add(name)
                LOGGER.exception(
                    "Ambientika %s check failed; further failures are logged "
                    "at debug level",
                    name,
                )
        else:
            failing.discard(name)

    @callback
    def evaluate_hub(_now: datetime) -> None:
        step("hub", hub.evaluate)
        step("local", local.check)

    return evaluate_hub


def cloud_ttl(scan_interval: timedelta) -> float:
    """Return how long a cloud poll counts as fresh (2.5 scan intervals, >= 150 s)."""
    return max(MIN_CLOUD_TTL, CLOUD_TTL_FACTOR * scan_interval.total_seconds())


def remove_retired_entities(hass: HomeAssistant, entry: AmbientikaConfigEntry) -> int:
    """Delete registry entries of entities that no version provides any more.

    Otherwise they stay as unavailable "restored" entities that only the user
    could delete by hand.
    """
    registry = er.async_get(hass)
    retired = [
        item.entity_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        if item.unique_id.endswith(RETIRED_UNIQUE_ID_SUFFIXES)
    ]
    for entity_id in retired:
        registry.async_remove(entity_id)
    remembered = list(entry.data.get(CONF_VARIANTS_ENABLED, ()))
    alive = [u for u in remembered if not u.endswith(RETIRED_UNIQUE_ID_SUFFIXES)]
    if len(alive) != len(remembered):
        data = {**entry.data, CONF_VARIANTS_ENABLED: alive}
        if not alive:
            data.pop(CONF_VARIANTS_ENABLED)
        hass.config_entries.async_update_entry(entry, data=data)
    return len(retired)


def _variant_suffixes() -> tuple[str, ...]:
    return tuple(
        f"_{key}_{variant}" for key in variant_keys() for variant in ("cloud", "local")
    )


def _remember_variants(
    hass: HomeAssistant, entry: AmbientikaConfigEntry, unique_ids: set[str]
) -> None:
    """Store which variant entities the integration enabled (entry data)."""
    known = set(entry.data.get(CONF_VARIANTS_ENABLED, ()))
    if not unique_ids or unique_ids <= known:
        return
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_VARIANTS_ENABLED: sorted(known | unique_ids)}
    )


def enable_variant_entities(hass: HomeAssistant, entry: AmbientikaConfigEntry) -> int:
    """Enable the raw `_cloud`/`_local` variant entities; return how many changed.

    Only entities disabled by the integration are touched, never a choice of
    the user, and each one is remembered so that switching the option off
    disables exactly these again. Run before the platforms load so no reload
    is needed.
    """
    registry = er.async_get(hass)
    suffixes = _variant_suffixes()
    enabled: set[str] = set()
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            item.disabled_by is er.RegistryEntryDisabler.INTEGRATION
            and item.unique_id.endswith(suffixes)
        ):
            registry.async_update_entity(item.entity_id, disabled_by=None)
            enabled.add(item.unique_id)
    _remember_variants(hass, entry, enabled)
    return len(enabled)


def disable_variant_entities(hass: HomeAssistant, entry: AmbientikaConfigEntry) -> int:
    """Disable again the variant entities that the integration enabled itself.

    Entities the user enabled (or disabled) on their own are not remembered and
    stay as the user left them. Run before the platforms load.
    """
    remembered = set(entry.data.get(CONF_VARIANTS_ENABLED, ()))
    if not remembered:
        return 0
    registry = er.async_get(hass)
    changed = 0
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.unique_id in remembered and item.disabled_by is None:
            registry.async_update_entity(
                item.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
            )
            changed += 1
    data = dict(entry.data)
    data.pop(CONF_VARIANTS_ENABLED)
    hass.config_entries.async_update_entry(entry, data=data)
    return changed


def track_new_variant_entities(
    hass: HomeAssistant, entry: AmbientikaConfigEntry
) -> CALLBACK_TYPE:
    """Remember variant entities that are created enabled while the option is on.

    New units get their variants enabled from the start; they belong to the
    integration's choice as well and are disabled again with the option.
    """
    suffixes = _variant_suffixes()
    registry = er.async_get(hass)

    @callback
    def created(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        if event.data["action"] != "create":
            return
        item = registry.async_get(event.data["entity_id"])
        if (
            item is not None
            and item.config_entry_id == entry.entry_id
            and item.disabled_by is None
            and item.unique_id.endswith(suffixes)
        ):
            _remember_variants(hass, entry, {item.unique_id})

    return hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, created)


async def async_unload_entry(hass: HomeAssistant, entry: AmbientikaConfigEntry) -> bool:
    """Unload an Ambientika config entry."""
    # The final exact write goes out while the entities still listen; the
    # unload callbacks run only after the platforms are gone.
    runtime = getattr(entry, "runtime_data", None)
    if runtime is not None:
        await runtime.analytics.async_stop()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: AmbientikaConfigEntry) -> None:
    """Delete the cached topology, probe result and counters of a removed entry."""
    await make_store(hass, entry).async_remove()
    await make_analytics_store(hass, entry).async_remove()
    await make_neuracell_store(hass, entry).async_remove()
    await make_feature_flags_store(hass, entry).async_remove()
    await make_filter_ack_store(hass, entry.entry_id).async_remove()


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    entry: AmbientikaConfigEntry,
    device_entry: dr.DeviceEntry,
) -> bool:
    """Allow removal only after a device disappeared from the cloud account."""
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        # The entry is not loaded (setup failed or is being retried), so the
        # cloud topology is unknown and nothing can be called gone.
        return False
    return is_removable(runtime.coordinator.data.devices, device_entry)
