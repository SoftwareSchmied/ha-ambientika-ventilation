"""Regression tests for the CPU cost of the analytics updates."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.ambientika_ventilation.analytics_manager import (
    AmbientikaAnalytics,
)

from .hub_helpers import cloud, device, local, make_hub


def build_analytics(zones: int) -> tuple[AmbientikaAnalytics, MagicMock]:
    """Return an analytics runtime over ``zones`` zones with two units each."""
    hub, clock = make_hub()
    devices = []
    for zone in range(zones):
        devices.append(device(f"AA{zone:04d}00000A", zone=zone))
        devices.append(
            device(f"AA{zone:04d}00000B", zone=zone, role="SlaveEqualToMaster")
        )
    data = cloud(*devices)
    hub.update_cloud(data, at=clock.now)
    for zone in range(zones):
        hub.update_local(local(clock, n=1, zone=zone), at=clock.now)
    coordinator = SimpleNamespace(
        data=data, reading_filter=MagicMock(), filter_acks=MagicMock()
    )
    coordinator.reading_filter.is_held.return_value = False
    coordinator.filter_acks.effective.side_effect = lambda _serial, raw: raw
    hass = MagicMock()
    hass.states.get.return_value = None
    local_manager = MagicMock()
    local_manager.mode = "auto"
    analytics = AmbientikaAnalytics(
        hass,
        SimpleNamespace(options={}, data={}, entry_id="entry"),
        coordinator,
        hub,
        local_manager,
        MagicMock(),
        clock=clock,
        wall_clock=lambda: datetime(2026, 1, 1, tzinfo=UTC),
    )
    engine = MagicMock(wraps=analytics.engine)
    analytics.engine = engine
    return analytics, engine


def test_local_change_updates_only_the_units_of_its_zone() -> None:
    """A frame of one zone must not recompute every unit of the account."""
    analytics, engine = build_analytics(zones=5)
    analytics.refresh()
    assert engine.update.call_count == 10
    engine.reset_mock()

    zone_units = ("AA000200000A", "AA000200000B")
    analytics._on_local_change(zone_units)

    assert [call.args[0] for call in engine.update.call_args_list] == list(zone_units)
    engine.zone_values.assert_called_once()
    engine.house_values.assert_called_once()


def test_poll_refresh_still_updates_every_unit() -> None:
    """The poll and the timer keep updating all units."""
    analytics, engine = build_analytics(zones=3)
    analytics.refresh()
    assert engine.update.call_count == 6
    assert engine.zone_values.call_count == 3


def test_schedule_slots_stay_out_of_the_recorder() -> None:
    """A full weekly schedule would exceed the recorder's attribute size limit."""
    from custom_components.ambientika_ventilation.sensor import (
        AmbientikaScheduleSensor,
    )

    assert "time_slots" in AmbientikaScheduleSensor._unrecorded_attributes
