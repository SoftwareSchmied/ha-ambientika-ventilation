"""Time-weighted sliding mean of valid room readings (no Home Assistant import).

Used for the averaged temperature and humidity (docs/DERIVED_DATA.md). The
caller feeds one record per update: the reading when it is a valid room
reading, ``None`` otherwise (unit idle or still settling, reading held back).

Each reading holds from its own time until the next record, but for at most
``max_gap_s`` (two poll intervals). A ``None`` record therefore ends the hold of
the reading before it, and time without valid records adds no weight at all.

* mean = sum(x_i * w_i) / sum(w_i) over the window, ``w_i`` the held seconds
  inside the window;
* unknown while the weight is below the minimum coverage (120 s, or the window
  if that is shorter) or fewer than two readings carry weight;
* unknown when the newest valid reading is older than ``max_age_s``;
* an optional hysteresis keeps the shown value until the mean moved by at least
  that much.
"""

from __future__ import annotations

from collections import deque
from typing import Final

MIN_COVERAGE_S: Final = 120.0
MIN_READINGS: Final = 2
MAX_GAP_POLLS: Final = 2
MAX_AGE_S: Final = 600.0
"""Longest time the average is reported after the last valid reading."""
DECIMALS: Final = 1


REBUILD_AFTER: Final = 1024
"""Window pops between exact recomputations of the running sums (float drift)."""


def _share(
    at: float, value: float | None, end: float, max_gap_s: float
) -> tuple[float, float, int]:
    """Return (weight, value * weight, count) of a reading held until ``end``."""
    if value is None:
        return 0.0, 0.0, 0
    weight = min(end, at + max_gap_s) - at
    if weight <= 0:
        return 0.0, 0.0, 0
    return weight, value * weight, 1


class WindowMean:
    """Sliding, time-weighted mean of one quantity of one unit.

    Every record but the newest has a fixed hold (until the next record), so
    their weights are kept as running sums. Only the oldest record (clipped by
    the window start) and the newest (held until now) are computed per update,
    which makes an update O(1) amortised with the exact semantics above.
    """

    def __init__(self) -> None:
        """Create an empty window."""
        self._records: deque[tuple[float, float | None]] = deque()
        self._shown: float | None = None
        self._gap = MAX_GAP_POLLS * 1.0
        self._weight = 0.0
        self._weighted = 0.0
        self._count = 0
        self._newest: float | None = None
        self._pops = 0

    def update(
        self,
        now: float,
        value: float | None,
        *,
        window_s: float,
        max_gap_s: float,
        hysteresis: float = 0.0,
        max_age_s: float = MAX_AGE_S,
    ) -> float | None:
        """Record a reading (None: not a valid reading) and return the mean."""
        records = self._records
        dirty = max_gap_s != self._gap
        self._gap = max_gap_s
        if records and records[-1][0] >= now:
            # Same instant (a second update in the same tick): the newer wins.
            at, old = records.pop()
            dirty = dirty or at != now
            if old is not None and at == self._newest:
                self._newest = self._last_valid()
            if records and not dirty:
                # Its hold ended at the dropped record; it is open again.
                self._add(records[-1], at, -1)
        if records and not dirty:
            self._add(records[-1], now, 1)
        records.append((now, value))
        if value is not None:
            self._newest = now
        start = now - window_s
        # One record before the window stays: its hold reaches into the window.
        while len(records) > 1 and records[1][0] <= start:
            if not dirty:
                self._add(records[0], records[1][0], -1)
            old_at, old_value = records.popleft()
            self._pops += 1
            if old_value is not None and old_at == self._newest:
                self._newest = None
        if dirty or self._pops >= REBUILD_AFTER:
            self._rebuild()

        mean = self._mean(now, start, window_s, max_age_s)
        return self._hold(mean, hysteresis)

    def _last_valid(self) -> float | None:
        for at, value in reversed(self._records):
            if value is not None:
                return at
        return None

    def _add(self, record: tuple[float, float | None], end: float, sign: int) -> None:
        weight, weighted, count = _share(record[0], record[1], end, self._gap)
        self._weight += sign * weight
        self._weighted += sign * weighted
        self._count += sign * count

    def _rebuild(self) -> None:
        self._weight = self._weighted = 0.0
        self._count = 0
        self._pops = 0
        records = self._records
        previous: tuple[float, float | None] | None = None
        for record in records:
            if previous is not None:
                self._add(previous, record[0], 1)
            previous = record
        self._newest = self._last_valid()

    def _mean(
        self, now: float, start: float, window_s: float, max_age_s: float
    ) -> float | None:
        records = self._records
        total, weight_sum, readings = self._weighted, self._weight, self._count
        first_at, first_value = records[0]
        if len(records) > 1:
            # The oldest record is held until the next one, clipped by the window.
            end = records[1][0]
            full = _share(first_at, first_value, end, self._gap)
            if first_value is not None:
                held = min(end, first_at + self._gap) - max(first_at, start)
                clipped = (held, first_value * held, 1) if held > 0 else (0.0, 0.0, 0)
                weight_sum += clipped[0] - full[0]
                total += clipped[1] - full[1]
                readings += clipped[2] - full[2]
        last_at, last_value = records[-1]
        if last_value is not None:
            held = min(now, last_at + self._gap) - max(last_at, start)
            if held > 0:
                total += last_value * held
                weight_sum += held
                readings += 1
        newest = self._newest
        if (
            newest is None
            or readings < MIN_READINGS
            or weight_sum < min(MIN_COVERAGE_S, window_s)
            or now - newest > max_age_s
        ):
            return None
        return round(total / weight_sum, DECIMALS)

    def _hold(self, mean: float | None, hysteresis: float) -> float | None:
        if (
            mean is None
            or hysteresis <= 0
            or self._shown is None
            or abs(mean - self._shown) >= hysteresis - 1e-9
        ):
            self._shown = mean
            return mean
        return self._shown
