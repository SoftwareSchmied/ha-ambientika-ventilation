"""Entity base for the derived values of the analytics engine.

The entities are generic and description driven: all behaviour comes from the
:class:`~.analytics_descriptions.DerivedDescription` of the value. An entity
writes state only when the engine reports its key in ``Derived.changed`` (the
recorder budget), so heartbeats and unchanged values never write state.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from homeassistant.core import callback
from homeassistant.helpers.entity import Entity

from .analytics_descriptions import TOTAL_INCREASING
from .analytics_manager import AVAILABILITY_KEY, AmbientikaAnalytics, DerivedTarget


class AmbientikaDerivedEntity(Entity):
    """Entity of one derived value in one scope (unit, zone or house)."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _unrecorded_attributes = frozenset(
        {"measurement_context", "air_quality_raw", "partial"}
    )
    """Volatile helper attributes; they must not fill the recorder."""

    def __init__(self, analytics: AmbientikaAnalytics, target: DerivedTarget) -> None:
        """Initialize the entity with the target built by the analytics runtime."""
        description = target.description
        self._analytics = analytics
        self._derived = description
        self._scope_id = target.scope_id
        self._attr_unique_id = target.unique_id
        self._attr_device_info = target.device_info
        self._value: Any = analytics.values(target.scope_id).get(description.key)

    @property
    def available(self) -> bool:
        """Follow the unit (or any unit of the zone or house) that delivers the data.

        Cumulative counters are totals: they keep their last value, so they stay
        available when the unit is not.
        """
        if self._derived.state_class == TOTAL_INCREASING:
            return True
        return self._analytics.scope_available(self._scope_id)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Mark estimates and add the helper values of the description."""
        attributes: dict[str, Any] = {}
        if self._derived.estimate:
            attributes["estimate"] = True
        values = self._analytics.values(self._scope_id)
        for key in self._derived.attributes:
            if (value := values.get(key)) is not None:
                # ``<key>_held`` of the key ``<key>`` is the attribute ``held``.
                # Times are shown as ISO text, like ``last_contact``.
                attributes[key.removeprefix(f"{self._derived.key}_")] = (
                    value.isoformat() if isinstance(value, datetime) else value
                )
        if self._derived.partial and values.get(f"{self._derived.key}_partial"):
            attributes["partial"] = True
        return attributes or None

    async def async_added_to_hass(self) -> None:
        """Follow the engine's reportable changes of this scope."""
        self.async_on_remove(
            self._analytics.subscribe(self._scope_id, self._on_changed)
        )

    @callback
    def _on_changed(self, changed: Mapping[str, Any]) -> None:
        key = self._derived.key
        if AVAILABILITY_KEY in changed:
            self.async_write_ha_state()
        elif key in changed:
            self._value = changed[key]
            self.async_write_ha_state()
