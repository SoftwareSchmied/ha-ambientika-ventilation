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


class WindowMean:
    """Sliding, time-weighted mean of one quantity of one unit."""

    def __init__(self) -> None:
        """Create an empty window."""
        self._records: deque[tuple[float, float | None]] = deque()
        self._shown: float | None = None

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
        if self._records and self._records[-1][0] >= now:
            # Same instant (a second update in the same tick): the newer wins.
            self._records.pop()
        self._records.append((now, value))
        start = now - window_s
        # One record before the window stays: its hold reaches into the window.
        while len(self._records) > 1 and self._records[1][0] <= start:
            self._records.popleft()

        mean = self._mean(now, start, window_s, max_gap_s, max_age_s)
        return self._hold(mean, hysteresis)

    def _mean(
        self,
        now: float,
        start: float,
        window_s: float,
        max_gap_s: float,
        max_age_s: float,
    ) -> float | None:
        total = weight_sum = 0.0
        readings = 0
        newest: float | None = None
        records = list(self._records)
        for index, (at, value) in enumerate(records):
            if value is None:
                continue
            end = records[index + 1][0] if index + 1 < len(records) else now
            held_until = min(end, at + max_gap_s)
            weight = held_until - max(at, start)
            newest = at
            if weight <= 0:
                continue
            total += value * weight
            weight_sum += weight
            readings += 1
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
