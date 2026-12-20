"""Plausibility filter for the temperature and humidity of one unit.

Pure module without Home Assistant dependency (rules in docs/DERIVED_DATA.md).
One :class:`QuantityFilter` per (serial, quantity) holds back readings that
cannot be right and shows the last plausible value instead, for a limited time:

* hard ranges: temperature -40..85 C, humidity 1..100 % (anything else is a
  sensor or transfer glitch);
* a single humidity reading below 20 % is held back unless dry air (below
  25 %) was already seen in the last three readings or within the last hour;
* a held-back reading is replaced by the last plausible value for at most
  600 s, then the value is unknown;
* a status identical to the previous one is the same packet again (the cloud
  has no measurement timestamp): it repeats the earlier decision and never
  counts as a confirmation. After 120 s of identical status it counts as fresh.

The filter is fed with the raw status of a unit once per poll by the
coordinator, so sensors, hub snapshots and the analytics all see the same
filtered values.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Hashable
from dataclasses import dataclass, field
from typing import Final, Literal

Quantity = Literal["temperature", "humidity"]

TEMPERATURE_RANGE: Final = (-40.0, 85.0)
HUMIDITY_RANGE: Final = (1.0, 100.0)
HUMIDITY_SUSPECT_BELOW: Final = 20.0
"""A lone humidity reading below this value needs confirmation by dry air."""
HUMIDITY_DRY_BELOW: Final = 25.0
"""Readings below this value count as dry air that confirms a low reading."""
DRY_READINGS: Final = 3
"""A dry reading within the last N readings confirms a low reading."""
DRY_MEMORY_S: Final = 3600.0
"""A dry value that was shown within this time confirms a low reading."""
HOLD_MAX_S: Final = 600.0
"""Longest time the last plausible value stands in for held-back readings."""
DUPLICATE_AFTER_S: Final = 120.0
"""An identical status older than this counts as a fresh packet again."""


@dataclass(slots=True)
class QuantityFilter:
    """Filter of one measured quantity of one unit."""

    quantity: Quantity
    held_back: int = 0
    """Total number of readings held back (diagnostics counter)."""
    last_plausible: float | None = None
    last_plausible_at: float = 0.0
    bad_streak: int = 0
    last_dry_shown_at: float | None = None
    dry: deque[bool] = field(default_factory=lambda: deque(maxlen=DRY_READINGS))
    last_input: float | None = None
    last_output: float | None = None
    has_output: bool = False

    @property
    def held(self) -> bool:
        """Return whether the current reading is held back (value is stale)."""
        return self.bad_streak > 0

    def update(
        self, value: float | None, now: float, *, fresh: bool = True
    ) -> float | None:
        """Return the value to show for a reading (None: unknown).

        ``fresh`` False marks a repeated packet: the earlier decision is repeated
        and the reading does not count as a confirmation.
        """
        if value is None:
            # Nothing reported: nothing to judge, nothing to hold.
            return None
        if not fresh and self.has_output and self.last_input == value:
            return self._repeat(now)

        low, high = HUMIDITY_RANGE if self.quantity == "humidity" else TEMPERATURE_RANGE
        plausible = low <= value <= high
        if plausible and self.quantity == "humidity":
            plausible = self._humidity_confirmed(value, now)
        self.last_input = value
        self.has_output = True
        if plausible:
            self.last_plausible = value
            self.last_plausible_at = now
            self.bad_streak = 0
            self.last_output = value
            return value

        self.held_back += 1
        self.bad_streak += 1
        self.last_output = self._stand_in(now)
        return self.last_output

    def _humidity_confirmed(self, value: float, now: float) -> bool:
        seen_dry = any(self.dry) or (
            self.last_dry_shown_at is not None
            and now - self.last_dry_shown_at <= DRY_MEMORY_S
        )
        # The reading itself joins the memory whether or not it is shown.
        self.dry.append(value < HUMIDITY_DRY_BELOW)
        if value < HUMIDITY_SUSPECT_BELOW and not seen_dry:
            return False
        if value < HUMIDITY_DRY_BELOW:
            self.last_dry_shown_at = now
        return True

    def _stand_in(self, now: float) -> float | None:
        if (
            self.last_plausible is not None
            and now - self.last_plausible_at <= HOLD_MAX_S
        ):
            return self.last_plausible
        return None

    def _repeat(self, now: float) -> float | None:
        if self.bad_streak == 0:
            return self.last_output
        self.last_output = self._stand_in(now)
        return self.last_output


@dataclass(slots=True)
class _Unit:
    temperature: QuantityFilter
    humidity: QuantityFilter
    signature: Hashable | None = None
    signature_at: float = 0.0


class ReadingFilter:
    """Plausibility filters for all units of one account."""

    def __init__(self) -> None:
        """Create an empty filter set."""
        self._units: dict[str, _Unit] = {}

    def _unit(self, serial: str) -> _Unit:
        unit = self._units.get(serial)
        if unit is None:
            unit = self._units[serial] = _Unit(
                QuantityFilter("temperature"), QuantityFilter("humidity")
            )
        return unit

    def apply(
        self,
        serial: str,
        signature: Hashable,
        temperature: float | None,
        humidity: float | None,
        now: float,
    ) -> tuple[float | None, float | None]:
        """Return the (temperature, humidity) to show for one status.

        ``signature`` identifies the whole status (the raw status object): the
        same signature again within 120 s is a duplicate packet.
        """
        unit = self._unit(serial)
        fresh = (
            unit.signature is None
            or signature != unit.signature
            or now - unit.signature_at > DUPLICATE_AFTER_S
        )
        if fresh:
            unit.signature = signature
            unit.signature_at = now
        return (
            unit.temperature.update(temperature, now, fresh=fresh),
            unit.humidity.update(humidity, now, fresh=fresh),
        )

    def is_held(self, serial: str) -> bool:
        """Return whether the unit currently shows a stand-in for a reading."""
        unit = self._units.get(serial)
        return unit is not None and (unit.temperature.held or unit.humidity.held)

    def held_back_counts(self) -> dict[str, dict[str, int]]:
        """Return the counters of held-back readings by unit and quantity."""
        return {
            serial: {
                "temperature": unit.temperature.held_back,
                "humidity": unit.humidity.held_back,
            }
            for serial, unit in self._units.items()
        }

    def total_held_back(self) -> int:
        """Return the number of held-back readings of all units."""
        return sum(
            unit.temperature.held_back + unit.humidity.held_back
            for unit in self._units.values()
        )

    def forget(self, serial: str) -> None:
        """Drop the state of a removed unit."""
        self._units.pop(serial, None)
