"""A restart of Home Assistant with persisted storage and a real recorder."""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from custom_components.ambientika_ventilation.local.models import Coupling, Direction
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import Entity
from homeassistant.util import dt as dt_util

from .battery_recorder_helpers import (
    MASTER,
    SECOND,
    Sim,
    fetch_rows,
    recorder_db_url,  # noqa: F401
    rows_between,
)
from .wiring_helpers import fake_listeners, mock_api, patch_session

try:
    from pytest_homeassistant.common import (
        async_mock_restore_state_shutdown_restart,
    )
except ImportError:
    from pytest_homeassistant_custom_component.common import (  # type: ignore[no-redef]
        async_mock_restore_state_shutdown_restart,
    )

START = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


@pytest.fixture
def everything_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        Entity, "entity_registry_enabled_default", property(lambda self: True)
    )


def snapshot(hass: HomeAssistant, sim: Sim) -> dict[str, tuple[str, dict[str, Any]]]:
    out = {}
    for entity_id in sim.registry():
        state = hass.states.get(entity_id)
        if state is not None:
            out[entity_id] = (state.state, dict(state.attributes))
    return out


async def restart(hass: HomeAssistant, sim: Sim, freezer: Any, downtime: float) -> None:
    """Stop Home Assistant, wait ``downtime`` seconds and start it again."""
    entry = sim.entry
    assert entry is not None
    await async_mock_restore_state_shutdown_restart(hass)  # the shutdown dump
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=downtime))
    sim.elapsed += downtime
    await sim.start(entry)


async def test_counters_and_held_averages_survive_a_restart(
    recorder_mock,
    hass,
    hass_storage,
    houses_payload,
    status_payload,
    freezer,
) -> None:
    freezer.move_to(START)
    api = mock_api(houses_payload, status_payload)
    with patch_session(api), fake_listeners():
        sim = Sim(hass, freezer, api, houses_payload, status_payload)
        await sim.setup()
        await sim.advance(900)
        # Both units are switched off: the live means end and are held.
        for unit in sim.units.values():
            unit.packet["operatingMode"] = "Off"
            unit.heat_recovery = False
            unit.direction = Direction.STOPPED
            unit.coupling = Coupling.IDLE
        await sim.advance(700)
        before = snapshot(hass, sim)
        registry = sim.registry()
        sim.drift = False
        mark = dt_util.utcnow().timestamp()
        await restart(hass, sim, freezer, 600)
        await sim.advance(600)
        after = snapshot(hass, sim)
        rows = await fetch_rows(hass)

    unique = {e: i.unique_id for e, i in registry.items()}
    held = [unique[e] for e, (_s, a) in before.items() if a.get("held")]
    assert held, "no averages were held before the restart"
    lost, shrunk, held_lost = [], [], []
    for entity_id, (state, attrs) in before.items():
        if state in ("unknown", "unavailable"):
            continue
        new_state, new_attrs = after.get(entity_id, ("missing", {}))
        if new_state in ("unknown", "unavailable", "missing"):
            lost.append((unique[entity_id], state, new_state))
            continue
        if attrs.get("state_class") == "total_increasing" and float(new_state) < float(
            state
        ):
            shrunk.append((unique[entity_id], state, new_state))
        if attrs.get("held") and not new_attrs.get("held"):
            held_lost.append(unique[entity_id])
    # The mean of the last reversal intervals is a live measurement of the
    # tracker, which starts empty (the unit is switched off anyway).
    lost = [item for item in lost if not item[0].endswith("_half_cycle_duration")]
    print("ROWS lost after restart", lost)
    noisy = {
        unique[e]: c
        for e, c in rows_between(rows, mark).items()
        if c > 3 and e in unique
    }
    print("ROWS rows after restart", sum(rows_between(rows, mark).values()))
    assert not noisy, noisy
    assert not shrunk, shrunk
    assert not held_lost, held_lost
    assert not lost, lost


UNITS = (
    (MASTER, "sensor.livingroom_living_room_air_volume_moved"),
    (SECOND, "sensor.bedroom_bedroom_unit_air_volume_moved"),
)


def volumes(hass: HomeAssistant) -> dict[str, float]:
    return {serial: float(hass.states.get(entity).state) for serial, entity in UNITS}


async def stop_after_33_minutes(
    hass, hass_storage, houses_payload, status_payload, freezer
) -> dict[str, Any]:
    """Run 33 minutes, unload, wait three hours, start; return what was seen."""
    freezer.move_to(START)
    api = mock_api(houses_payload, status_payload)
    with patch_session(api), fake_listeners():
        sim = Sim(hass, freezer, api, houses_payload, status_payload)
        await sim.setup()
        await sim.advance(720)  # the last write of a counter is up to 5 min old
        engine = sim.entry.runtime_data.analytics.engine
        seen: dict[str, Any] = {
            "exact": engine.export_state()["devices"],
            "shown": volumes(hass),
            "stop": dt_util.utcnow().timestamp(),
        }
        await restart(hass, sim, freezer, 3 * 3600)
        seen["rows"] = await fetch_rows(hass)
        seen["saved"] = copy.deepcopy(
            next(v for k, v in hass_storage.items() if "analytics" in k)["data"]
        )
        seen["resumed"] = volumes(hass)
        await sim.advance(300)
        seen["later"] = volumes(hass)
    return seen


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-RECORDER-01: the held back counters are flushed after the platforms "
        "unloaded, so the exact value never reaches the database on unload"
    ),
)
async def test_unloading_writes_the_exact_counters_to_the_database(
    recorder_mock,
    hass,
    hass_storage,
    houses_payload,
    status_payload,
    freezer,
) -> None:
    """CHANGELOG 1.0.0: the exact value is written when the entry unloads."""
    seen = await stop_after_33_minutes(
        hass, hass_storage, houses_payload, status_payload, freezer
    )
    for serial, entity in UNITS:
        written = [
            float(state)
            for e, stamp, state, _a in seen["rows"]
            if e == entity
            and stamp <= seen["stop"]
            and state not in (None, "unknown", "unavailable")
        ]
        assert written[-1] == pytest.approx(
            seen["exact"][serial]["volume_m3"], abs=0.05
        )


async def test_unloading_saves_the_exact_counters_and_a_restart_adds_nothing(
    recorder_mock,
    hass,
    hass_storage,
    houses_payload,
    status_payload,
    freezer,
) -> None:
    """The store holds the exact values; the three hours of downtime add nothing."""
    seen = await stop_after_33_minutes(
        hass, hass_storage, houses_payload, status_payload, freezer
    )
    for serial, _entity in UNITS:
        exact = seen["exact"][serial]["volume_m3"]
        assert seen["saved"]["devices"][serial]["volume_m3"] == pytest.approx(
            exact, abs=0.05
        )
        assert seen["resumed"][serial] == pytest.approx(exact, abs=0.05)
        assert seen["later"][serial] >= seen["resumed"][serial]
        assert seen["later"][serial] - seen["resumed"][serial] <= 3.4


async def test_a_real_stop_keeps_the_exact_counters_without_unloading(
    recorder_mock,
    hass,
    hass_storage,
    houses_payload,
    status_payload,
    freezer,
) -> None:
    """Home Assistant does not unload entries when it stops: the store is enough."""
    from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE

    freezer.move_to(START)
    api = mock_api(houses_payload, status_payload)
    with patch_session(api), fake_listeners():
        sim = Sim(hass, freezer, api, houses_payload, status_payload)
        await sim.setup()
        await sim.advance(720)
        exact = sim.entry.runtime_data.analytics.engine.export_state()["devices"]
        hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await hass.async_block_till_done()
        saved = next(v for k, v in hass_storage.items() if "analytics" in k)["data"]
        for serial, _entity in UNITS:
            assert saved["devices"][serial]["volume_m3"] == pytest.approx(
                exact[serial]["volume_m3"], abs=0.05
            ), serial
            assert saved["devices"][serial]["energy_kwh"] == pytest.approx(
                exact[serial]["energy_kwh"], abs=1e-6
            )
        # The process ends here: nothing of the integration runs any more.
        with patch(
            "custom_components.ambientika_ventilation.analytics_manager."
            "AmbientikaAnalytics.async_stop"
        ):
            await restart(hass, sim, freezer, 600)
        resumed = volumes(hass)
    for serial, _entity in UNITS:
        assert resumed[serial] == pytest.approx(exact[serial]["volume_m3"], abs=0.05)


def connection_states(hass: HomeAssistant, sim: Sim) -> dict[str, Any]:
    wanted = ("_cloud_connection", "_local_connection", "_cloud_reachable")
    return {
        item.unique_id: hass.states.get(entity_id)
        for entity_id, item in sim.registry().items()
        if item.unique_id.endswith(wanted)
    }


async def test_the_last_contact_survives_a_restart_during_an_outage(
    recorder_mock,
    hass,
    hass_storage,
    houses_payload,
    status_payload,
    freezer,
) -> None:
    """A sensor that is off before and after the restart keeps its contact time."""
    freezer.move_to(START)
    api = mock_api(houses_payload, status_payload)
    with patch_session(api), fake_listeners():
        sim = Sim(hass, freezer, api, houses_payload, status_payload)
        await sim.setup()
        await sim.advance(600)
        contact = dt_util.utcnow().replace(microsecond=0)
        sim.dark = {MASTER}
        sim.units[MASTER].silent = True
        await sim.advance(600)
        before = connection_states(hass, sim)
        assert len(before) == 5
        off = {u: s for u, s in before.items() if s.state == "off"}
        assert set(off) == {f"{MASTER}_cloud_connection", f"{MASTER}_local_connection"}
        for unique_id, state in off.items():
            parsed = dt_util.parse_datetime(state.attributes["last_contact"])
            assert parsed is not None
            assert contact - timedelta(seconds=90) <= parsed <= contact, unique_id
        await restart(hass, sim, freezer, 120)
        await sim.advance(240)
        after = connection_states(hass, sim)
    for unique_id, state in off.items():
        now = after[unique_id]
        if now.state == "unavailable":
            # The local sensor waits for the first frame of the new run.
            assert unique_id.endswith("_local_connection"), unique_id
            continue
        assert now.state == "off", unique_id
        assert now.attributes.get("last_contact") == state.attributes["last_contact"]


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-RECORDER-02: a sensor restored as on that is off after the start has "
        "no last_contact; the restored last_reported is not used"
    ),
)
async def test_a_unit_that_is_dark_after_the_restart_names_its_last_contact(
    recorder_mock,
    hass,
    hass_storage,
    houses_payload,
    status_payload,
    freezer,
) -> None:
    """The unit answered before the stop and is silent after the start.

    docs/RELIABILITY.md: while a sensor is off, ``last_contact`` holds the time
    of the last contact. The restored state carries it as ``last_reported``.
    """
    freezer.move_to(START)
    api = mock_api(houses_payload, status_payload)
    with patch_session(api), fake_listeners():
        sim = Sim(hass, freezer, api, houses_payload, status_payload)
        await sim.setup()
        await sim.advance(300)
        sim.dark = {MASTER}
        await restart(hass, sim, freezer, 120)
        await sim.advance(240)
        states = connection_states(hass, sim)
    cloud = states[f"{MASTER}_cloud_connection"]
    assert cloud.state == "off"
    print("ROWS last_contact of a unit dark after a restart:", cloud.attributes)
    assert cloud.attributes.get("last_contact")
