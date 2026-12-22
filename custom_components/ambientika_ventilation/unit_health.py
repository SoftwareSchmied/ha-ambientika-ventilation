"""Per-unit counters of failed status readings (no Home Assistant imports)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(slots=True)
class UnitReadStats:
    """Failed status readings of one unit and its last outage.

    An outage is a run of consecutive failed readings; it ends with the next
    successful reading.
    """

    total: int = 0
    """Failed readings since the integration started."""
    streak: int = 0
    """Failed readings in a row, 0 while the unit reads fine."""
    last_kind: str | None = None
    last_failure_at: datetime | None = None
    outage_start: datetime | None = None
    """Start of the running outage, ``None`` while the unit reads fine."""
    last_outage_start: datetime | None = None
    last_outage_end: datetime | None = None
    last_outage_readings: int = 0

    @property
    def last_outage_seconds(self) -> int | None:
        """Return the length of the last finished outage in seconds."""
        if self.last_outage_start is None or self.last_outage_end is None:
            return None
        length = (self.last_outage_end - self.last_outage_start).total_seconds()
        return max(round(length), 0)

    def attributes(self) -> dict[str, Any]:
        """Return the outage description as entity attributes (ISO times)."""
        values: dict[str, Any] = {
            "current_streak": self.streak,
            "last_failure_kind": self.last_kind,
            "last_failure_at": _iso(self.last_failure_at),
            "outage_running": self.streak > 0,
            "outage_start": _iso(self.outage_start),
            "last_outage_start": _iso(self.last_outage_start),
            "last_outage_end": _iso(self.last_outage_end),
            "last_outage_seconds": self.last_outage_seconds,
            "last_outage_readings": self.last_outage_readings,
        }
        return {key: value for key, value in values.items() if value is not None}


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


class FailedReadingTracker:
    """Count failed status readings per unit."""

    def __init__(self) -> None:
        """Create an empty tracker."""
        self._units: dict[str, UnitReadStats] = {}

    def stats(self, serial: str) -> UnitReadStats:
        """Return the counters of a unit (zero values for an unseen unit)."""
        return self._units.get(serial) or UnitReadStats()

    def record(
        self, serial: str, *, failed: bool, kind: str | None, at: datetime
    ) -> bool:
        """Record one reading; return whether anything changed."""
        stats = self._units.get(serial)
        if failed:
            if stats is None:
                stats = self._units[serial] = UnitReadStats()
            if stats.streak == 0:
                stats.outage_start = at
            stats.streak += 1
            stats.total += 1
            stats.last_kind = kind
            stats.last_failure_at = at
            return True
        if stats is None or stats.streak == 0:
            return False
        stats.last_outage_start = stats.outage_start
        stats.last_outage_end = at
        stats.last_outage_readings = stats.streak
        stats.streak = 0
        stats.outage_start = None
        return True

    def forget(self, serial: str) -> None:
        """Drop the counters of a removed unit."""
        self._units.pop(serial, None)

    def export(self) -> dict[str, dict[str, Any]]:
        """Return the counters per unit for diagnostics (caller redacts keys)."""
        return {
            serial: {
                "total": stats.total,
                "streak": stats.streak,
                "last_kind": stats.last_kind,
                "last_outage_seconds": stats.last_outage_seconds,
                "last_outage_readings": stats.last_outage_readings,
            }
            for serial, stats in self._units.items()
        }
