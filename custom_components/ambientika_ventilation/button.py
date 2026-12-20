"""Button platform for Ambientika."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import AmbientikaRuntimeData
from .const import CONF_SLAVE_FILTER_SOFT_RESET
from .coordinator import AmbientikaCoordinator
from .entity import AmbientikaEntity
from .models import is_controllable_device, is_slave_device

PARALLEL_UPDATES = 1

RESET_FILTER = ButtonEntityDescription(
    key="reset_filter",
    translation_key="reset_filter",
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[AmbientikaRuntimeData],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up filter reset buttons and track newly discovered devices."""
    coordinator = entry.runtime_data.coordinator
    known: set[str] = set()
    # Options changes reload the entry, so the option is read once per setup.
    slave_reset = bool(entry.options.get(CONF_SLAVE_FILTER_SOFT_RESET, False))

    @callback
    def add_new_entities() -> None:
        serials = {
            serial
            for serial, device_data in coordinator.data.devices.items()
            if device_data.status is not None
            and (
                is_controllable_device(device_data.device, device_data.status)
                or (
                    slave_reset
                    and is_slave_device(device_data.device, device_data.status)
                )
            )
        } - known
        if serials:
            async_add_entities(
                AmbientikaResetFilterButton(coordinator, serial) for serial in serials
            )
            known.update(serials)

    add_new_entities()
    entry.async_on_unload(coordinator.async_add_topology_listener(add_new_entities))


class AmbientikaResetFilterButton(AmbientikaEntity, ButtonEntity):
    """Reset the filter status for one ventilation unit.

    A slave keeps its own counter, which the cloud cannot clear. Its button
    exists only with the option to record slave filter maintenance; the reset
    goes to the slave alone, never to its zone master (the master has its own
    button), and records the maintenance.
    """

    entity_description = RESET_FILTER

    def __init__(self, coordinator: AmbientikaCoordinator, serial: str) -> None:
        """Initialize the button."""
        super().__init__(coordinator, serial, RESET_FILTER.key)

    @property
    def available(self) -> bool:
        """Offer the reset once the filter is due soon (Medium) or overdue (Bad)."""
        status = self.status
        return (
            super().available
            and status is not None
            and status.filter_status in ("Medium", "Bad")
        )

    async def async_press(self) -> None:
        """Send the reset command; the read-back verification runs in the background."""
        await self.coordinator.async_reset_filter(self._serial)
