"""Maintenance record of the filter of slave units.

A slave keeps its own filter counter, and the cloud cannot clear it. With the
option "Record the filter maintenance of slaves" a reset of a slave records the
maintenance here instead. While the record holds, the filter status shown for
the slave reads Good; the value the unit itself reports is never changed. The
record ends when its validity runs out or when the unit's own value changes.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, FILTER_ACK_STORE_VERSION
from .store_util import async_load_store

LOGGER = logging.getLogger(__name__)

STORE_KEY_PREFIX = f"{DOMAIN}.filter_ack"
SAVE_DELAY_S = 1.0
GOOD = "Good"


def make_filter_ack_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """Return the store of the filter maintenance records of one entry."""
    return Store(hass, FILTER_ACK_STORE_VERSION, f"{STORE_KEY_PREFIX}.{entry_id}")


class FilterAcknowledgements:
    """Keep the maintenance records of slaves, persisted in a store."""

    def __init__(
        self,
        hass: HomeAssistant,
        store: Store[dict[str, Any]],
        *,
        enabled: bool,
        ttl_days: int,
        on_change: Callable[[], None],
    ) -> None:
        """Initialize without records; call :meth:`async_load` next."""
        self._hass = hass
        self._store = store
        self.enabled = enabled
        self._ttl_s = ttl_days * 86400.0
        self._on_change = on_change
        self._records: dict[str, dict[str, Any]] = {}
        self._timers: dict[str, CALLBACK_TYPE] = {}

    @property
    def ttl_seconds(self) -> float:
        """Return how long a record stays valid."""
        return self._ttl_s

    async def async_load(self) -> None:
        """Read the stored records; without the option nothing is kept."""
        stored = await async_load_store(self._store)
        if not self.enabled:
            if stored:
                await self._store.async_save(self._export())
            return
        records = stored.get("records") if isinstance(stored, dict) else None
        if not isinstance(records, dict):
            return
        now = _now()
        for serial, record in records.items():
            checked = _checked(record)
            if (
                isinstance(serial, str)
                and checked is not None
                and 0 <= now - checked["acked_at"] <= self._ttl_s
            ):
                self._records[serial] = checked
                self._arm(serial)

    def _export(self) -> dict[str, Any]:
        return {"records": self._records}

    def _schedule_save(self) -> None:
        self._store.async_delay_save(self._export, SAVE_DELAY_S)

    async def async_stop(self) -> None:
        """Cancel the expiry timers and write the records."""
        for cancel in self._timers.values():
            cancel()
        self._timers.clear()
        if self.enabled or self._records:
            await self._store.async_save(self._export())

    # ------------------------------------------------------------------

    def has_record(self, serial: str) -> bool:
        """Return whether a valid record exists for the unit."""
        record = self._records.get(serial)
        return (
            self.enabled
            and record is not None
            and _now() - record["acked_at"] <= self._ttl_s
        )

    def record(self, serial: str) -> dict[str, Any] | None:
        """Return a copy of the valid record of a unit."""
        return dict(self._records[serial]) if self.has_record(serial) else None

    def effective(self, serial: str, raw: str | None) -> str | None:
        """Return the filter status to show: Good while a record holds.

        An unknown raw value stays unknown, and a value that differs from the
        one recorded ends the record (:meth:`observe` then removes it).
        """
        if raw is None or not self.has_record(serial):
            return raw
        if raw != self._records[serial]["raw"]:
            return raw
        return GOOD

    def write(self, serial: str, raw: str) -> None:
        """Record the maintenance of a unit that still reports ``raw``."""
        self._records[serial] = {"acked_at": _now(), "raw": raw}
        self._arm(serial)
        self._schedule_save()

    def discard(self, serial: str, why: str) -> bool:
        """Remove the record of a unit; return whether there was one."""
        cancel = self._timers.pop(serial, None)
        if cancel is not None:
            cancel()
        if self._records.pop(serial, None) is None:
            return False
        self._schedule_save()
        LOGGER.info("Filter maintenance record of %s removed: %s", _tail(serial), why)
        return True

    def observe(self, serial: str, raw: str | None) -> None:
        """End the record when the unit's own value changed or time ran out."""
        record = self._records.get(serial)
        if record is None:
            return
        if _now() - record["acked_at"] > self._ttl_s:
            self.discard(serial, "its validity ran out")
        elif raw is not None and raw != record["raw"]:
            self.discard(serial, f"the unit now reports the filter as {raw}")

    # ------------------------------------------------------------------

    def _arm(self, serial: str) -> None:
        """Wake the listeners when the record runs out."""
        previous = self._timers.pop(serial, None)
        if previous is not None:
            previous()
        delay = max(self._records[serial]["acked_at"] + self._ttl_s - _now(), 0) + 1

        @callback
        def expired(_now_: Any) -> None:
            self._timers.pop(serial, None)
            self.observe(serial, None)
            self._on_change()

        self._timers[serial] = async_call_later(self._hass, delay, expired)


def _now() -> float:
    return dt_util.utcnow().timestamp()


def _tail(serial: str) -> str:
    return f"…{serial[-4:]}"


def _checked(record: Any) -> dict[str, Any] | None:
    """Return a well-formed stored record, else None."""
    if not isinstance(record, dict):
        return None
    acked_at = record.get("acked_at")
    raw = record.get("raw")
    if (
        isinstance(acked_at, bool)
        or not isinstance(acked_at, int | float)
        or acked_at != acked_at
        or not isinstance(raw, str)
    ):
        return None
    return {"acked_at": float(acked_at), "raw": raw}
