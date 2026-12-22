"""NeuraCell-X inside Home Assistant: random campaigns, restarts and option pages."""

from __future__ import annotations

import itertools
import logging
import random
from typing import Any
from unittest.mock import patch

import pytest
from custom_components.ambientika_ventilation import neuracell_ha
from custom_components.ambientika_ventilation.api import AmbientikaApiError
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from .battery_neuracell_helpers import VALID_MODES, fuzz_iterations
from .ha_testing import MockConfigEntry
from .options_helpers import open_page
from .test_local_wiring import GEMINI, state_of
from .test_neuracell_ha import (
    BLOCK,
    COMPUTED_OPTIONS,
    ORIGINAL,
    RADON,
    RADON_OPTIONS,
    STORE_PREFIX,
    Clock,
    Cloud,
    neuracell_device,
    neuracell_unique_ids,
    set_radon,
    settle,
    start,
    tick,
)
from .wiring_helpers import MASTER, fake_listeners, mock_api, patch_session

ALARM = "binary_sensor.alarm"
CONTROLLER = "binary_sensor.dew_controller"


@pytest.fixture
def clock():
    clock = Clock()
    with (
        patch.object(neuracell_ha, "monotonic", lambda: clock.mono),
        patch.object(neuracell_ha, "wall_clock", lambda: clock.wall),
    ):
        yield clock


@pytest.fixture
def cloud(houses_payload, status_payload, clock):
    api = mock_api(houses_payload, status_payload)
    with patch_session(api), fake_listeners():
        yield Cloud(api, status_payload)


def prefix(entry: MockConfigEntry) -> str:
    return f"{entry.entry_id}_neuracell_"


def switch_value(hass: HomeAssistant, entry: MockConfigEntry, domain: str, key: str):
    return state_of(hass, domain, prefix(entry) + key)


def check_payloads(cloud: Cloud, seen: int) -> int:
    """Every command sent to the cloud carries valid values; return the new count."""
    calls = cloud.api.async_change_mode.call_args_list
    for call in calls[seen:]:
        kwargs = call.kwargs
        assert kwargs["operating_mode"] in VALID_MODES, kwargs
        assert kwargs["fan_speed"] in ("Low", "Medium", "High", "Turbo", "Night"), (
            kwargs
        )
        assert kwargs["humidity_level"] in ("Dry", "Normal", "Moist"), kwargs
        assert kwargs["light_sensor_level"] in (
            "NotAvailable",
            "Off",
            "Low",
            "Medium",
        ), kwargs
    return len(calls)


# --- switched off means never write ------------------------------------------------


@pytest.mark.parametrize("seed", range(fuzz_iterations(3)))
async def test_without_sources_the_integration_never_writes_by_itself(
    hass: HomeAssistant, cloud: Cloud, clock: Clock, seed: int
) -> None:
    rng = random.Random(500 + seed)
    entry = await start(hass, clock)
    assert entry.runtime_data.neuracell is None
    writes = len(cloud.writes())
    for _ in range(25):
        for entity in (RADON, ALARM, BLOCK, CONTROLLER, "sensor.in_t", "sensor.in_h"):
            hass.states.async_set(
                entity,
                rng.choice(("0", "9999", "on", "off", "unavailable", "-5", "abc")),
                {"unit_of_measurement": rng.choice(("Bq/m\u00b3", "pCi/L", None))},
            )
        await tick(hass, clock, rng.choice((5, 30, 600, 7200)))
    assert len(cloud.writes()) == writes
    assert neuracell_unique_ids(hass, entry) == set()


@pytest.mark.parametrize("seed", range(fuzz_iterations(3)))
async def test_quiet_sources_never_cause_a_write(
    hass: HomeAssistant, cloud: Cloud, clock: Clock, seed: int
) -> None:
    """Below the threshold, unusable values and a released block: nothing is sent."""
    rng = random.Random(600 + seed)
    hass.states.async_set(RADON, "10", {"unit_of_measurement": "Bq/m\u00b3"})
    hass.states.async_set(ALARM, "off")
    hass.states.async_set(BLOCK, "off")
    entry = await start(
        hass,
        clock,
        {
            **RADON_OPTIONS,
            "radon_alarm_entity": ALARM,
            "dewpoint_block_entity": BLOCK,
            "radon_meter_timeout": 0,
            "dewpoint_source_timeout": 0,
        },
    )
    writes = len(cloud.writes())
    for _ in range(40):
        roll = rng.random()
        if roll < 0.5:
            value = rng.choice(
                ("unavailable", "unknown", "abc", "", "0", "299", "-4", "nan", "5")
            )
            # 5 pCi/L are 185 Bq/m3, but 299 pCi/L would be far above the threshold
            unit = (
                "pCi/L" if value in ("0", "5") and rng.random() < 0.5 else "Bq/m\u00b3"
            )
            hass.states.async_set(RADON, value, {"unit_of_measurement": unit})
        elif roll < 0.7:
            hass.states.async_set(
                ALARM, rng.choice(("off", "unavailable", "unknown", "bogus"))
            )
        else:
            hass.states.async_set(
                BLOCK, rng.choice(("off", "unavailable", "unknown", "bogus"))
            )
        await tick(hass, clock, rng.choice((1, 30, 900, 4000)))
    assert len(cloud.writes()) == writes
    assert entry.runtime_data.neuracell.controller.holds == {}
    # 299 Bq/m3 is below the threshold, and "0 within 3 minutes" never triggers
    for domain, key in (("binary_sensor", "radon_protection"),):
        assert switch_value(hass, entry, domain, key).state == "off"


# --- the random campaign ---------------------------------------------------------


CAMPAIGNS: tuple[dict[str, Any], ...] = (
    {**RADON_OPTIONS},
    {**RADON_OPTIONS, "radon_alarm_entity": ALARM, "dewpoint_block_entity": BLOCK},
    {**RADON_OPTIONS, **COMPUTED_OPTIONS},
    {
        "dewpoint_controller_entity": CONTROLLER,
        "dewpoint_block_devices": [MASTER],
        "dewpoint_source_timeout": 5,
        "dewpoint_fallback_timeout": 10,
        "dewpoint_lost_action": "block",
    },
    {
        **RADON_OPTIONS,
        "dewpoint_block_entity": BLOCK,
        "dewpoint_lost_action": "release",
        "dewpoint_source_timeout": 2,
        "radon_meter_timeout": 0,
        "radon_hysteresis": 0,
    },
)
CALM: dict[str, tuple[str, dict[str, Any]]] = {
    RADON: ("10", {"unit_of_measurement": "Bq/m\u00b3"}),
    ALARM: ("off", {}),
    BLOCK: ("off", {}),
    CONTROLLER: ("on", {}),
    "sensor.in_t": ("21", {"unit_of_measurement": "\u00b0C"}),
    "sensor.in_h": ("50", {}),
    "sensor.out_t": ("5", {"unit_of_measurement": "\u00b0C"}),
    "sensor.out_h": ("40", {}),
}
NOISE = ("unavailable", "unknown", "abc", "", "nan", "-3")


def random_value(rng: random.Random, entity: str) -> tuple[str, dict[str, Any]]:
    if rng.random() < 0.2:
        return rng.choice(NOISE), {}
    if entity == RADON:
        unit = rng.choice(("Bq/m\u00b3", "pCi/L"))
        return str(rng.choice((0, 10, 249, 250, 299, 300, 301, 450, 1500, 9))), {
            "unit_of_measurement": unit
        }
    if entity in (ALARM, BLOCK, CONTROLLER):
        return rng.choice(("on", "off")), {}
    if entity.endswith("_t"):
        return str(rng.choice((-10, 0, 5, 12, 21, 30))), {
            "unit_of_measurement": rng.choice(("\u00b0C", "\u00b0F"))
        }
    return str(rng.choice((20, 40, 60, 80, 95, 100))), {}


@pytest.mark.parametrize("seed", range(fuzz_iterations(5)))
async def test_random_campaign_keeps_the_invariants_and_gives_everything_back(
    hass: HomeAssistant,
    cloud: Cloud,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
    seed: int,
) -> None:
    rng = random.Random(700 + seed)
    options = CAMPAIGNS[seed % len(CAMPAIGNS)]
    for entity, (value, attributes) in CALM.items():
        hass.states.async_set(entity, value, attributes)
    entry = await start(hass, clock, options)
    coordinator = entry.runtime_data.coordinator
    manager = entry.runtime_data.neuracell
    entities = list(CALM)
    intent = {MASTER: "ManualHeatRecovery", GEMINI: "ManualHeatRecovery"}
    seen = len(cloud.api.async_change_mode.call_args_list)
    caplog.set_level(logging.WARNING)
    for step in range(30):
        roll = rng.random()
        if roll < 0.45:
            entity = rng.choice(entities)
            value, attributes = random_value(rng, entity)
            hass.states.async_set(entity, value, attributes)
            await settle(hass)
        elif roll < 0.65:
            serial = rng.choice((MASTER, GEMINI))
            mode = rng.choice(("Auto", "Night", "ManualHeatRecovery", "Off", "Smart"))
            kwargs: dict[str, Any] = {"operating_mode": mode}
            try:
                await coordinator.async_write_state(serial, **kwargs)
            except ServiceValidationError:
                pass
            else:
                intent[serial] = mode
        elif roll < 0.7:
            # one failing cloud answer
            cloud.api.async_change_mode.side_effect = AmbientikaApiError("boom")
            await tick(hass, clock, 31)
            cloud.api.async_change_mode.side_effect = cloud.change
        elif roll < 0.8:
            await coordinator.async_refresh()
            await settle(hass)
        else:
            await tick(hass, clock, rng.choice((5, 31, 31, 400, 2000, 7200)))
        seen = check_payloads(cloud, seen)
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR], (
            seed,
            step,
            caplog.text[-800:],
        )
        for item in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        ):
            if "_neuracell_" in item.unique_id and item.domain == "sensor":
                state = hass.states.get(item.entity_id)
                assert state is not None
                if state.state not in ("unknown", "unavailable"):
                    assert abs(float(state.state)) < 1e9
    # Calm: every source quiet, the cloud reliable.
    for entity, (value, attributes) in CALM.items():
        hass.states.async_set(entity, value, attributes)
    await settle(hass)
    for _ in range(12):
        await tick(hass, clock, 31)
        await coordinator.async_refresh()
        await settle(hass)
    assert manager.controller.holds == {}, manager.controller.holds
    modes = {serial: modes[0] for serial, modes in cloud.modes().items()}
    assert modes == intent, (seed, modes, intent)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert await hass.config_entries.async_unload(entry.entry_id)


# --- a restart while the units are blocked ------------------------------------------


async def test_restart_while_blocked_keeps_the_baseline_and_restores_after_release(
    hass: HomeAssistant, cloud: Cloud, clock: Clock, hass_storage: dict[str, Any]
) -> None:
    for entity, (value, attributes) in CALM.items():
        hass.states.async_set(entity, value, attributes)
    options = {**COMPUTED_OPTIONS}
    entry = await start(hass, clock, options)
    hass.states.async_set("sensor.out_t", "19", {"unit_of_measurement": "\u00b0C"})
    hass.states.async_set("sensor.out_h", "80")
    await settle(hass)
    assert cloud.modes()[MASTER][0] == "Off"
    assert cloud.modes()[MASTER][1:] == ORIGINAL[MASTER][1:]
    stored = None
    assert await hass.config_entries.async_unload(entry.entry_id)
    stored = hass_storage[f"{STORE_PREFIX}{entry.entry_id}"]["data"]["holds"]
    assert stored[MASTER]["mode"] == "ManualHeatRecovery"

    # still blocked after the restart: nothing is restored, even after the grace
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)
    await tick(hass, clock, 200)
    assert cloud.modes()[MASTER][0] == "Off"
    assert switch_value(hass, entry, "binary_sensor", "dewpoint_block").state == "on"

    # the user asks for Night while it is blocked: kept, applied on release
    coordinator = entry.runtime_data.coordinator
    await coordinator.async_write_state(MASTER, operating_mode="Night")
    assert cloud.modes()[MASTER][0] == "Off"
    hass.states.async_set("sensor.out_t", "0", {"unit_of_measurement": "\u00b0C"})
    hass.states.async_set("sensor.out_h", "30")
    await settle(hass)
    await tick(hass, clock, 31)
    assert cloud.modes()[MASTER][0] == "Night"
    assert cloud.modes()[GEMINI] == ORIGINAL[GEMINI]
    assert entry.runtime_data.neuracell.controller.holds == {}


async def test_the_dew_computation_uses_fahrenheit_sensors_like_celsius_ones(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    for entity, value, unit in (
        ("sensor.in_t", "69.8", "\u00b0F"),  # 21 C
        ("sensor.in_h", "50", "%"),
        ("sensor.out_t", "66.2", "\u00b0F"),  # 19 C
        ("sensor.out_h", "80", "%"),
    ):
        hass.states.async_set(entity, value, {"unit_of_measurement": unit})
    entry = await start(hass, clock, COMPUTED_OPTIONS)
    assert switch_value(hass, entry, "binary_sensor", "dewpoint_block").state == "on"
    assert float(switch_value(hass, entry, "sensor", "dewpoint_indoor").state) == (
        pytest.approx(10.2, abs=0.1)
    )
    assert cloud.modes()[MASTER][0] == "Off"


# --- protection and the user's changes -----------------------------------------------


async def test_user_changes_during_protection_are_validated_and_applied_afterwards(
    hass: HomeAssistant,
    cloud: Cloud,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    set_radon(hass, "10")
    entry = await start(hass, clock, RADON_OPTIONS)
    coordinator = entry.runtime_data.coordinator
    set_radon(hass, "500")
    await settle(hass)
    writes = len(cloud.writes())
    caplog.set_level(logging.INFO)

    # Humidity level is not part of Heat Recovery (the baseline mode): invalid.
    with pytest.raises(ServiceValidationError):
        await coordinator.async_write_state(MASTER, humidity_level="Dry")
    with pytest.raises(ServiceValidationError):
        await coordinator.async_write_state(MASTER, operating_mode="NoSuchMode")
    # A valid fan speed is kept, once per hold the log says so.
    await coordinator.async_write_state(MASTER, fan_speed="High")
    await coordinator.async_write_state(MASTER, fan_speed="Low")
    assert len(cloud.writes()) == writes
    assert caplog.text.count("changes for") == 1
    assert "held until protection ends" in caplog.text

    set_radon(hass, "10")
    await settle(hass)
    assert cloud.modes()[MASTER] == ("ManualHeatRecovery", "Low", "Normal")
    assert cloud.modes()[GEMINI] == ORIGINAL[GEMINI]

    # The next hold logs again.
    caplog.clear()
    set_radon(hass, "500")
    await settle(hass)
    await coordinator.async_write_state(MASTER, operating_mode="Off")
    assert caplog.text.count("changes for") == 1
    set_radon(hass, "10")
    await settle(hass)
    assert cloud.modes()[MASTER][0] == "Off"


async def test_a_user_off_during_a_block_is_kept_for_the_release(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    hass.states.async_set(BLOCK, "on")
    entry = await start(hass, clock, {"dewpoint_block_entity": BLOCK})
    assert cloud.modes()[MASTER][0] == "Off"
    await entry.runtime_data.coordinator.async_write_state(
        MASTER, operating_mode="Night"
    )
    assert cloud.modes()[MASTER][0] == "Off"
    hass.states.async_set(BLOCK, "off")
    await settle(hass)
    assert cloud.modes()[MASTER][0] == "Night"


async def test_the_block_leaves_units_that_are_not_selected_alone(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    hass.states.async_set(BLOCK, "on")
    entry = await start(
        hass,
        clock,
        {"dewpoint_block_entity": BLOCK, "dewpoint_block_devices": [GEMINI]},
    )
    assert cloud.modes()[GEMINI][0] == "Off"
    assert cloud.modes()[MASTER] == ORIGINAL[MASTER]
    # the unselected unit takes user changes at once
    await entry.runtime_data.coordinator.async_write_state(
        MASTER, operating_mode="Night"
    )
    assert cloud.modes()[MASTER][0] == "Night"


async def test_attribute_only_changes_of_a_source_are_noticed(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    hass.states.async_set(RADON, "9", {"unit_of_measurement": "Bq/m\u00b3"})
    await start(hass, clock, RADON_OPTIONS)
    assert cloud.modes() == ORIGINAL
    # The same state text, now in pCi/L: 9 pCi/L are 333 Bq/m3.
    hass.states.async_set(RADON, "9", {"unit_of_measurement": "pCi/L"})
    await settle(hass)
    assert cloud.modes()[MASTER][0] == "Intake"


async def test_state_reports_keep_a_quiet_meter_connected(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    set_radon(hass, "42")
    entry = await start(hass, clock, {**RADON_OPTIONS, "radon_meter_timeout": 10})
    for _ in range(8):
        await tick(hass, clock, 300)
        set_radon(hass, "42")  # the same state again: a state report
        await settle(hass)
        assert (
            switch_value(hass, entry, "binary_sensor", "radon_meter_connected").state
            == "on"
        )


async def test_one_entity_in_two_roles_feeds_both(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    hass.states.async_set(ALARM, "off")
    entry = await start(
        hass,
        clock,
        {"radon_alarm_entity": ALARM, "dewpoint_block_entity": ALARM},
    )
    hass.states.async_set(ALARM, "on")
    await settle(hass)
    assert switch_value(hass, entry, "binary_sensor", "radon_protection").state == "on"
    assert switch_value(hass, entry, "binary_sensor", "dewpoint_block").state == "on"
    assert cloud.modes()[MASTER][0] == "Intake"  # radon wins
    hass.states.async_set(ALARM, "off")
    await settle(hass)
    assert cloud.modes() == ORIGINAL


async def test_a_reload_while_a_unit_is_held_continues_the_protection(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    set_radon(hass, "10")
    entry = await start(hass, clock, RADON_OPTIONS)
    set_radon(hass, "500")
    await settle(hass)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)
    await tick(hass, clock, 200)
    assert cloud.modes()[MASTER][0] == "Intake"
    set_radon(hass, "10")
    await settle(hass)
    assert cloud.modes() == ORIGINAL
    assert entry.runtime_data.neuracell.controller.holds == {}


# --- entities for every combination of sources ----------------------------------------


def option_sets() -> list[tuple[str, dict[str, Any]]]:
    radon = {
        "none": {},
        "sensor": {"radon_entities": [RADON]},
        "alarm": {"radon_alarm_entity": ALARM},
        "both": {"radon_entities": [RADON], "radon_alarm_entity": ALARM},
    }
    dew = {
        "none": {},
        "block": {"dewpoint_block_entity": BLOCK},
        "controller": {"dewpoint_controller_entity": CONTROLLER},
        "computed": COMPUTED_OPTIONS,
        "three": {k: v for k, v in list(COMPUTED_OPTIONS.items())[:3]},
    }
    return [
        (f"{r}-{d}", {**ro, **do})
        for (r, ro), (d, do) in itertools.product(radon.items(), dew.items())
    ]


def expected_keys(options: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    if options.get("radon_entities") or options.get("radon_alarm_entity"):
        keys |= {"radon_protection", "radon_meter_connected"}
    if options.get("radon_entities"):
        keys.add("radon_level")
    computed = all(options.get(k) for k in COMPUTED_OPTIONS)
    if (
        options.get("dewpoint_block_entity")
        or options.get("dewpoint_controller_entity")
        or computed
    ):
        keys |= {"dewpoint_block", "dewpoint_controller_connected", "dewpoint_fallback"}
    if (
        computed
        and not options.get("dewpoint_block_entity")
        and not options.get("dewpoint_controller_entity")
    ):
        keys |= {"dewpoint_indoor", "dewpoint_outdoor"}
    return keys


async def test_entities_follow_every_combination_of_sources(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    for entity, (value, attributes) in CALM.items():
        hass.states.async_set(entity, value, attributes)
    entry = await start(hass, clock)
    for name, options in option_sets():
        assert await hass.config_entries.async_unload(entry.entry_id), name
        hass.config_entries.async_update_entry(
            entry, options={"local_udp": "off", **options}
        )
        assert await hass.config_entries.async_setup(entry.entry_id), name
        await settle(hass)
        found = {
            uid.removeprefix(prefix(entry)) for uid in neuracell_unique_ids(hass, entry)
        }
        assert found == expected_keys(options), name
        assert (neuracell_device(hass, entry) is not None) == bool(found), name
        for item in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        ):
            if "_neuracell_" in item.unique_id:
                state = hass.states.get(item.entity_id)
                assert state is not None, (name, item.unique_id)
                if item.domain == "sensor" and state.state not in (
                    "unknown",
                    "unavailable",
                ):
                    value = float(state.state)
                    assert value == value and abs(value) < 1e9
        assert cloud.modes() == ORIGINAL, name


# --- the options pages ----------------------------------------------------------------


async def test_radon_page_limits_and_saving_of_edge_values(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    entry = await start(hass, clock)
    for threshold, hysteresis in ((50, 0), (1000, 500), (300, 50), (51, 50)):
        result = await open_page(hass, entry.entry_id, "radon")
        assert result["type"] is FlowResultType.FORM
        done = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "radon_entities": [RADON],
                "radon_threshold": threshold,
                "radon_hysteresis": hysteresis,
                "radon_protection_fan": "high",
                "radon_meter_timeout": 0,
            },
        )
        assert done["type"] is FlowResultType.CREATE_ENTRY
        assert done["data"]["radon_threshold"] == threshold
        assert done["data"]["radon_hysteresis"] == hysteresis
        assert done["data"]["radon_meter_timeout"] == 0
        assert done["data"]["local_udp"] == "off"
        await settle(hass)
    for bad in (
        {"radon_threshold": 49},
        {"radon_threshold": 1001},
        {"radon_hysteresis": -1},
        {"radon_hysteresis": 501},
        {"radon_meter_timeout": -1},
        {"radon_meter_timeout": 1441},
        {"radon_protection_fan": "turbo"},
        {"radon_entities": "not a list"},
    ):
        result = await open_page(hass, entry.entry_id, "radon")
        with pytest.raises(InvalidData):
            await hass.config_entries.options.async_configure(result["flow_id"], bad)
        hass.config_entries.options.async_abort(result["flow_id"])
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_radon_page_rejects_a_hysteresis_not_below_the_threshold(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    entry = await start(hass, clock)
    result = await open_page(hass, entry.entry_id, "radon")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "radon_entities": [RADON],
            "radon_threshold": 100,
            "radon_hysteresis": 100,
            "radon_protection_fan": "high",
            "radon_meter_timeout": 30,
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"radon_hysteresis": "radon_hysteresis_too_high"}
    hass.config_entries.options.async_abort(result["flow_id"])
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_dewpoint_page_accepts_exactly_the_documented_source_choices(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    entry = await start(hass, clock)
    fields = {
        "dewpoint_block_entity": BLOCK,
        "dewpoint_controller_entity": CONTROLLER,
        "dewpoint_indoor_temp_entity": "sensor.in_t",
        "dewpoint_indoor_humidity_entity": "sensor.in_h",
        "dewpoint_outdoor_temp_entity": "sensor.out_t",
        "dewpoint_outdoor_humidity_entity": "sensor.out_h",
    }
    names = list(fields)
    for mask in range(1 << len(names)):
        chosen = {n: fields[n] for i, n in enumerate(names) if mask >> i & 1}
        sensors = [n for n in chosen if n not in names[:2]]
        kinds = (
            ("dewpoint_block_entity" in chosen)
            + ("dewpoint_controller_entity" in chosen)
            + bool(sensors)
        )
        if kinds > 1:
            error = "dewpoint_one_source"
        elif sensors and len(sensors) != 4:
            error = "dewpoint_four_sensors"
        else:
            error = None
        result = await open_page(hass, entry.entry_id, "dewpoint")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], chosen
        )
        if error:
            assert result["type"] is FlowResultType.FORM, chosen
            assert result["errors"] == {"base": error}, chosen
            hass.config_entries.options.async_abort(result["flow_id"])
        else:
            assert result["type"] is FlowResultType.CREATE_ENTRY, chosen
            for name in names:
                assert (name in result["data"]) == (name in chosen), (name, chosen)
            assert result["data"]["dewpoint_margin"] == 1.0
            assert result["data"]["local_udp"] == "off"
            await settle(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_clearing_the_pages_switches_the_protection_off_and_releases_units(
    hass: HomeAssistant, cloud: Cloud, clock: Clock
) -> None:
    set_radon(hass, "10")
    entry = await start(hass, clock, RADON_OPTIONS)
    set_radon(hass, "500")
    await settle(hass)
    assert cloud.modes()[MASTER][0] == "Intake"
    result = await open_page(hass, entry.entry_id, "radon")
    done = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"radon_threshold": 300, "radon_hysteresis": 50, "radon_meter_timeout": 30},
    )
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert "radon_entities" not in done["data"]
    hass.config_entries.async_update_entry(entry, options=done["data"])
    assert await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)
    await tick(hass, clock, 200)
    assert cloud.modes() == ORIGINAL
    assert neuracell_unique_ids(hass, entry) == set()
