"""Battery T4: derived counters in a real Home Assistant (reload, midnight, DST)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from custom_components.ambientika_ventilation.analytics_descriptions import (
    DESCRIPTIONS,
    TOTAL_INCREASING,
)
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.entity import Entity

from .test_recorder_budget import (
    Frames,
    minutes,
    registry_of,
    setup_all,
)
from .wiring_helpers import fake_listeners, mock_api, patch_session

BERLIN = ZoneInfo("Europe/Berlin")
COUNTER_KEYS = {d.key for d in DESCRIPTIONS if d.state_class == TOTAL_INCREASING}
RESETTABLE = {"filter_hours"}


@pytest.fixture
def cloud(houses_payload, status_payload):
    api = mock_api(houses_payload, status_payload)
    with patch_session(api), fake_listeners():
        yield api


@pytest.fixture
def everything_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        Entity, "entity_registry_enabled_default", property(lambda self: True)
    )


class Watch:
    """Record the numeric states of every total_increasing entity."""

    def __init__(self, hass: HomeAssistant, ids: dict[str, str]) -> None:
        self.ids = ids
        self.last: dict[str, float] = {}
        self.errors: list[str] = []
        self.rows = 0
        self._off = hass.bus.async_listen(EVENT_STATE_CHANGED, self._on_changed)

    @callback
    def _on_changed(self, event: Event) -> None:
        entity_id = event.data["entity_id"]
        if entity_id not in self.ids:
            return
        new = event.data["new_state"]
        if new is None:
            return
        try:
            value = float(new.state)
        except ValueError:
            return  # unknown / unavailable
        self.rows += 1
        previous = self.last.get(entity_id)
        if previous is not None and value < previous - 1e-9:
            self.errors.append(f"{self.ids[entity_id]}: {previous} -> {value}")
        self.last[entity_id] = value

    def stop(self) -> None:
        self._off()


def _counter_ids(hass: HomeAssistant, entry) -> dict[str, str]:
    ids = {}
    for entity_id, item in registry_of(hass, entry).items():
        key = next((k for k in COUNTER_KEYS if item.unique_id.endswith(f"_{k}")), None)
        if key is not None and key not in RESETTABLE:
            ids[entity_id] = item.unique_id
    return ids


@pytest.mark.parametrize(
    "start",
    [
        datetime(2026, 3, 28, 23, 40, tzinfo=BERLIN),  # spring forward at 02:00
        datetime(2026, 10, 24, 23, 40, tzinfo=BERLIN),  # fall back at 03:00
    ],
    ids=["spring", "autumn"],
)
async def test_counters_never_fall_over_reloads_midnight_and_dst(
    hass: HomeAssistant,
    cloud,
    everything_enabled,
    freezer,
    hass_storage,
    caplog: pytest.LogCaptureFixture,
    start: datetime,
) -> None:
    caplog.set_level(logging.WARNING)
    await hass.config.async_set_time_zone("Europe/Berlin")
    freezer.move_to(start)
    entry = await setup_all(hass)
    frames = Frames(entry)
    frames.send(first=True)
    await hass.async_block_till_done()
    ids = _counter_ids(hass, entry)
    assert len(ids) > 40
    watch = Watch(hass, ids)
    try:
        for _ in range(5):  # five cycles: run, reload, run
            await minutes(hass, freezer, entry, frames, 25)
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
            runtime = entry.runtime_data
            import time

            runtime.hub._clock = time.monotonic
            runtime.analytics._clock = time.monotonic
            runtime.local._clock = time.monotonic
            frames = Frames(entry)
            frames.n = 10_000 * (_ + 1)
            frames.send(first=True)
            await hass.async_block_till_done()
        await minutes(hass, freezer, entry, frames, 60)
    finally:
        watch.stop()
    assert watch.errors == []
    assert watch.rows > 20
    freezer_now = datetime.now(BERLIN)
    assert freezer_now > start + timedelta(hours=2)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors == [], [r.getMessage() for r in errors[:3]]
    # the unit ran the whole time: its counters are positive and persisted
    saved = hass_storage[f"ambientika_ventilation.analytics.{entry.entry_id}"]["data"]
    assert any(d["operating_s"] > 3600 for d in saved["devices"].values())
