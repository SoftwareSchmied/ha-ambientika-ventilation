"""Helpers for the recorder battery: a real recorder over simulated traffic.

The tests run the integration in a Home Assistant test instance with the real
recorder (SQLite) and count the rows it wrote per entity. Time is moved with
the freezer; the timers of the integration are fired with
``async_fire_time_changed``, so no real time passes.
"""

from __future__ import annotations

import copy
import dataclasses
import os
import random
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from custom_components.ambientika_ventilation.api import AmbientikaApiError
from custom_components.ambientika_ventilation.const import DOMAIN
from custom_components.ambientika_ventilation.local.models import (
    Coupling,
    Direction,
    LocalSpeed,
)
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.db_schema import States, StatesMeta
from homeassistant.components.recorder.util import session_scope
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from sqlalchemy import func, select

from .ha_testing import MockConfigEntry, async_fire_time_changed
from .test_local_wiring import DATA
from .wiring_helpers import (
    MASTER,
    SECOND,
    two_zone_payload,
    zone_state,
)

try:
    from pytest_homeassistant.components.recorder.common import (
        async_wait_recording_done,
    )
except ImportError:  # the older community package
    from pytest_homeassistant_custom_component.components.recorder.common import (  # type: ignore[no-redef]
        async_wait_recording_done,
    )


@pytest.fixture
def recorder_db_url(
    tmp_path_factory: pytest.TempPathFactory, persistent_database: bool
):
    """Database of the test recorder.

    The test package creates ``hass`` first (an autouse fixture needs it) and
    its own fixture refuses that order, so the URL is provided here: in memory,
    or a file when the test asks for a persistent database.
    """
    if persistent_database:
        yield "sqlite:///" + str(tmp_path_factory.mktemp("recorder") / "test.db")
    else:
        yield "sqlite://"


__all__ = [
    "MASTER",
    "SECOND",
    "Sim",
    "async_wait_recording_done",
    "compile_statistics_until",
    "count_rows",
    "fetch_rows",
    "hours",
    "recorder_db_url",
    "rows_between",
    "statistics_issues",
    "statistics_metadata",
    "statistics_series",
]

OPTIONS = {
    "local_udp": "on",
    "raw_variants": True,
    "outdoor_temperature": "sensor.out_t",
    "outdoor_humidity": "sensor.out_h",
    "room_volumes": {MASTER: 40.0, SECOND: 30.0},
}


def hours(default: float) -> float:
    """Return the simulated hours: ``AMB_RECORDER_HOURS`` or ``default``."""
    return float(os.environ.get("AMB_RECORDER_HOURS", default))


def _count_rows(hass: HomeAssistant) -> Counter[str]:
    with session_scope(hass=hass, read_only=True) as session:
        query = (
            select(StatesMeta.entity_id, func.count())
            .join(States, States.metadata_id == StatesMeta.metadata_id)
            .group_by(StatesMeta.entity_id)
        )
        return Counter(dict(session.execute(query).all()))  # type: ignore[arg-type]


async def count_rows(hass: HomeAssistant) -> Counter[str]:
    """Return the number of rows in ``states`` per entity id (after a flush)."""
    await async_wait_recording_done(hass)
    return await get_instance(hass).async_add_executor_job(_count_rows, hass)


HRV_CYCLE = (
    (Direction.EXHAUST, 60.0),
    (Direction.STOPPED, 10.0),
    (Direction.INTAKE, 60.0),
    (Direction.STOPPED, 10.0),
)
"""One heat recovery cycle: 70 s per direction with a 10 s standstill between."""


@dataclasses.dataclass
class Unit:
    """One simulated unit: its cloud packet and its local frames."""

    serial: str
    zone: int
    packet: dict[str, Any]
    n: int = 0
    reversals: int = 0
    direction: Direction = Direction.EXHAUST
    coupling: Coupling = Coupling.OPPOSITE
    speed: LocalSpeed = LocalSpeed.MEDIUM
    heat_recovery: bool = False
    phase: int = 0
    phase_left: float = 60.0
    last_frame: float = -1e9
    silent: bool = False
    """No local frames are sent (the unit is off the network)."""


def rows_between(
    rows: list[tuple[str, float, str | None, int | None]],
    start: float,
    end: float = float("inf"),
) -> Counter[str]:
    """Count the rows with a state in ``[start, end)`` per entity."""
    return Counter(
        entity_id
        for entity_id, stamp, state, _attrs in rows
        if start <= stamp < end and state is not None
    )


def _fetch_rows(hass: HomeAssistant) -> list[tuple[str, float, str | None, int | None]]:
    with session_scope(hass=hass, read_only=True) as session:
        query = (
            select(
                StatesMeta.entity_id,
                States.last_updated_ts,
                States.state,
                States.attributes_id,
            )
            .join(StatesMeta, States.metadata_id == StatesMeta.metadata_id)
            .order_by(States.last_updated_ts, States.state_id)
        )
        return [
            (row[0], row[1] or 0.0, row[2], row[3]) for row in session.execute(query)
        ]


async def fetch_rows(
    hass: HomeAssistant,
) -> list[tuple[str, float, str | None, int | None]]:
    """Return every row of ``states`` as (entity, time, state, attributes id)."""
    await async_wait_recording_done(hass)
    return await get_instance(hass).async_add_executor_job(_fetch_rows, hass)


@contextmanager
def _frozen_clocks() -> Iterator[None]:
    """Give the runtime objects the monotonic clock of the frozen time.

    Their default clock is the real ``time.monotonic``, bound when the modules
    were imported. Switching it after the setup would let the first update see
    a jump of the clock and credit a gap that never happened.
    """
    from custom_components.ambientika_ventilation.analytics_manager import (
        AmbientikaAnalytics,
    )
    from custom_components.ambientika_ventilation.hub import AmbientikaHub
    from custom_components.ambientika_ventilation.local_manager import (
        AmbientikaLocal,
    )

    patches = []
    for cls in (AmbientikaAnalytics, AmbientikaHub, AmbientikaLocal):
        original = cls.__init__

        def wrapped(
            self: Any, *args: Any, _orig: Any = original, **kwargs: Any
        ) -> None:
            _orig(self, *args, **kwargs)
            self._clock = time.monotonic

        patches.append(patch.object(cls, "__init__", wrapped))
    with ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        yield


class Sim:
    """Two masters in two zones behind a cloud double, driven in 10 s steps."""

    def __init__(
        self,
        hass: HomeAssistant,
        freezer: Any,
        api: Any,
        houses_payload: list[dict[str, Any]],
        status_payload: dict[str, Any],
        seed: int = 1,
    ) -> None:
        self.hass = hass
        self.freezer = freezer
        self.api = api
        self.rng = random.Random(seed)
        self.payload = two_zone_payload(houses_payload)
        base = status_payload
        self.units = {
            MASTER: Unit(MASTER, 1, {**base, "deviceSerialNumber": MASTER}),
            SECOND: Unit(
                SECOND,
                2,
                {
                    **base,
                    "deviceSerialNumber": SECOND,
                    "operatingMode": "Expulsion",
                    "fanSpeed": "Low",
                    "humidity": 52,
                    "temperature": 22,
                },
                coupling=Coupling.SAME,
                speed=LocalSpeed.LOW,
            ),
        }
        self.units[MASTER].heat_recovery = True
        self.entry: MockConfigEntry | None = None
        self.elapsed = 0.0
        self.outage = False
        self.dark: set[str] = set()
        """Units the cloud returns no status for (the account stays reachable)."""
        self.drift = True
        self.api.async_houses_info.return_value = self.payload
        self.api.async_house_devices_status.side_effect = self._house_status
        self.api.async_device_status.side_effect = self._device_status

    # --- the cloud double ---------------------------------------------------

    def _house_status(self, _house_id: int) -> dict[str, Any]:
        if self.outage:
            raise AmbientikaApiError("outage")
        return {
            "zoneDevicesInfo": [
                {"statusPacket": copy.deepcopy(unit.packet)}
                for unit in self.units.values()
                if unit.serial not in self.dark
            ],
            "geminiDevicesInfo": [],
        }

    def _device_status(self, serial: str) -> dict[str, Any]:
        if self.outage or serial in self.dark:
            raise AmbientikaApiError("outage")
        return copy.deepcopy(self.units[serial].packet)

    def wander(self) -> None:
        """Room readings: integers that drift by a step now and then."""
        for unit in self.units.values():
            if self.rng.random() < 0.35:
                unit.packet["humidity"] = min(
                    85, max(25, unit.packet["humidity"] + self.rng.choice((-1, 1)))
                )
            if self.rng.random() < 0.08:
                unit.packet["temperature"] = min(
                    27, max(17, unit.packet["temperature"] + self.rng.choice((-1, 1)))
                )

    def units_first(self) -> str:
        return MASTER

    # --- setup --------------------------------------------------------------

    async def setup(self, options: dict[str, Any] | None = None) -> MockConfigEntry:
        entry = self.make_entry(options)
        await self.start(entry)
        return entry

    def make_entry(self, options: dict[str, Any] | None = None) -> MockConfigEntry:
        self.hass.states.async_set(
            "sensor.out_t", "8", {"unit_of_measurement": "\u00b0C"}
        )
        self.hass.states.async_set("sensor.out_h", "70", {"unit_of_measurement": "%"})
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id=f"{DOMAIN}_42",
            data=DATA,
            options={**OPTIONS, **(options or {})},
        )
        entry.add_to_hass(self.hass)
        return entry

    async def start(self, entry: MockConfigEntry) -> None:
        with _frozen_clocks():
            assert await self.hass.config_entries.async_setup(entry.entry_id)
            await self.hass.async_block_till_done()
        self.entry = entry
        runtime = entry.runtime_data
        runtime.hub._clock = time.monotonic
        runtime.analytics._clock = time.monotonic
        runtime.local._clock = time.monotonic
        for unit in self.units.values():
            if not unit.silent:
                self.send_frame(unit, first=True)
        await self.hass.async_block_till_done()

    # --- traffic ------------------------------------------------------------

    def send_frame(self, unit: Unit, first: bool = False) -> None:
        assert self.entry is not None
        unit.n += 1
        state = zone_state(
            n=unit.n,
            zone=unit.zone,
            coupling=unit.coupling,
            direction=unit.direction,
            speed=unit.speed,
            wall=dt_util.utcnow(),
        )
        state = dataclasses.replace(state, reversals=unit.reversals)
        unit.last_frame = self.elapsed
        self.entry.runtime_data.local._on_state(state, first)

    def local_traffic(self, dt: float) -> None:
        """Frames at every change and a heartbeat every 30 s."""
        for unit in self.units.values():
            if unit.silent:
                continue
            changed = False
            if unit.heat_recovery:
                unit.phase_left -= dt
                if unit.phase_left <= 0:
                    unit.phase = (unit.phase + 1) % len(HRV_CYCLE)
                    unit.direction, unit.phase_left = HRV_CYCLE[unit.phase]
                    unit.coupling = Coupling.OPPOSITE
                    if unit.direction is not Direction.STOPPED:
                        unit.reversals += 1
                    changed = True
            if changed or self.elapsed - unit.last_frame >= 30:
                self.send_frame(unit, first=changed)

    async def advance(self, seconds: float, step: float = 10.0) -> None:
        """Run the traffic for ``seconds`` in steps; fire the timers each step."""
        remaining = seconds
        while remaining > 1e-9:
            dt = min(step, remaining)
            remaining -= dt
            self.elapsed += dt
            self.freezer.tick(timedelta(seconds=dt))
            if self.drift and int(self.elapsed) % 60 < dt:
                self.wander()
            self.local_traffic(dt)
            async_fire_time_changed(self.hass, dt_util.utcnow())
            await self.hass.async_block_till_done()

    def registry(self) -> dict[str, er.RegistryEntry]:
        assert self.entry is not None
        return {
            item.entity_id: item
            for item in er.async_entries_for_config_entry(
                er.async_get(self.hass), self.entry.entry_id
            )
        }


async def compile_statistics_until(
    hass: HomeAssistant, start: datetime, end: datetime
) -> None:
    """Compile the five-minute (and hourly) statistics of ``[start, end)``."""
    from homeassistant.components.recorder.tasks import StatisticsTask

    await async_wait_recording_done(hass)
    instance = get_instance(hass)
    period = start
    while period + timedelta(minutes=5) <= end:
        instance.queue_task(StatisticsTask(period, False))
        period += timedelta(minutes=5)
    await async_wait_recording_done(hass)


async def statistics_issues(hass: HomeAssistant) -> dict[str, list[Any]]:
    """Return what ``validate_statistics`` reports (Developer tools, Statistics)."""
    from homeassistant.components.recorder.statistics import validate_statistics

    await async_wait_recording_done(hass)
    return await get_instance(hass).async_add_executor_job(validate_statistics, hass)


async def statistics_metadata(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """Return the metadata of the recorder statistics per statistic id."""
    from homeassistant.components.recorder.statistics import get_metadata

    await async_wait_recording_done(hass)
    found = await get_instance(hass).async_add_executor_job(
        lambda: get_metadata(hass, statistic_source="recorder")
    )
    return {statistic_id: dict(meta) for statistic_id, (_id, meta) in found.items()}


async def statistics_series(
    hass: HomeAssistant, start: datetime, end: datetime, statistic_ids: set[str]
) -> dict[str, list[dict[str, Any]]]:
    """Return the five-minute statistics rows (state and sum) per statistic id."""
    from homeassistant.components.recorder.statistics import statistics_during_period

    await async_wait_recording_done(hass)
    return await get_instance(hass).async_add_executor_job(
        lambda: statistics_during_period(
            hass,
            start,
            end,
            statistic_ids,
            "5minute",
            None,
            {"state", "sum", "mean", "min", "max"},
        )
    )
