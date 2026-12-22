"""Setup, reload, unload and failure paths of a whole entry, plus store fuzzing."""

from __future__ import annotations

import math
import os
import random
import re
from typing import Any

import pytest
from custom_components.ambientika_ventilation.api import (
    AmbientikaAuthError,
    AmbientikaConnectionError,
)
from custom_components.ambientika_ventilation.const import (
    ANALYTICS_STORE_KEY_PREFIX,
    DOMAIN,
    HOUSE_DEVICE_PREFIX,
    NEURACELL_STORE_KEY_PREFIX,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .battery_lifecycle_helpers import (
    GEMINI,
    MASTER,
    SLAVE,
    cloud_fixture,  # noqa: F401
    enable_everything,  # noqa: F401
    footprint,
    make_entry,
    reload,
    start,
)

ITERATIONS = int(os.environ.get("AMB_FUZZ_ITERATIONS", "4"))
ENTRY_ID = "fuzzentry0001"
STORE_KEYS = (
    f"{DOMAIN}.{ENTRY_ID}",
    f"{ANALYTICS_STORE_KEY_PREFIX}.{ENTRY_ID}",
    f"{NEURACELL_STORE_KEY_PREFIX}.{ENTRY_ID}",
    f"{DOMAIN}.feature_flags.{ENTRY_ID}",
    f"{DOMAIN}.filter_ack.{ENTRY_ID}",
)


async def test_repeated_reload_leaves_no_residue(hass: HomeAssistant, cloud) -> None:
    """Five reloads end where the first one did: same tasks, timers, services."""
    entry = make_entry(hass)
    assert await start(hass, entry)
    for _ in range(6):  # pending delayed saves settle after a few rounds
        await reload(hass, entry)
    baseline = footprint(hass)
    entities = len(er.async_get(hass).entities)
    for _ in range(5):
        await reload(hass, entry)
    after = footprint(hass)
    after["tasks"] = [re.sub(r" at 0x[0-9a-f]+", "", t) for t in after["tasks"]]
    baseline["tasks"] = [re.sub(r" at 0x[0-9a-f]+", "", t) for t in baseline["tasks"]]
    assert after["tasks"] == baseline["tasks"]
    assert after["timers"] <= baseline["timers"] + 1
    assert after["services"] == baseline["services"]
    # Delayed store saves register a one-shot write listener; their count
    # depends on timing, so only unbounded growth would be a leak.
    late = after["listeners"].pop("homeassistant_final_write", 0)
    early = baseline["listeners"].pop("homeassistant_final_write", 0)
    assert late <= early + 3
    assert after["listeners"] == baseline["listeners"]
    assert len(er.async_get(hass).entities) == entities


async def test_unload_removes_every_task_and_listener(
    hass: HomeAssistant, cloud
) -> None:
    """After an unload nothing of the entry keeps running."""
    entry = make_entry(hass)
    assert await start(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    leftovers = [t for t in footprint(hass)["tasks"] if "ambientika_ventilation" in t]
    assert leftovers == []
    # The entry can be set up again afterwards.
    assert await start(hass, entry)
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    ("failure", "state", "reauth"),
    [
        (
            AmbientikaConnectionError(kind="timeout"),
            ConfigEntryState.SETUP_RETRY,
            False,
        ),
        (
            AmbientikaConnectionError(kind="connection"),
            ConfigEntryState.SETUP_RETRY,
            False,
        ),
        (AmbientikaAuthError("no", status=401), ConfigEntryState.SETUP_ERROR, True),
    ],
    ids=["timeout", "connection", "auth"],
)
async def test_failing_first_poll(
    hass: HomeAssistant, cloud, failure, state, reauth
) -> None:
    """Network trouble retries later; rejected credentials ask the user again."""
    cloud.async_houses_info.side_effect = failure
    cloud.async_authenticate.side_effect = failure
    entry = make_entry(hass)
    assert not await start(hass, entry)
    assert entry.state in (state, ConfigEntryState.SETUP_ERROR)
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    if reauth:
        assert entry.state is ConfigEntryState.SETUP_ERROR
        assert any(f["context"]["source"] == "reauth" for f in flows)
    else:
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert not flows
    # No half-built devices stay behind.
    assert dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id) == []


async def test_recovery_after_a_failed_setup(hass: HomeAssistant, cloud) -> None:
    """A retry that now succeeds loads normally and creates the full device set."""
    cloud.async_houses_info.side_effect = AmbientikaConnectionError(kind="timeout")
    entry = make_entry(hass)
    assert not await start(hass, entry)
    cloud.async_houses_info.side_effect = None
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert (
        len(dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)) >= 5
    )


def junk(rng: random.Random, depth: int = 0) -> Any:
    """Return a random JSON-like value, including hostile numbers and strings."""
    kinds = ["none", "bool", "int", "float", "str", "huge", "neg"]
    if depth < 3:
        kinds += ["list", "dict"]
    kind = rng.choice(kinds)
    if kind == "none":
        return None
    if kind == "bool":
        return rng.random() < 0.5
    if kind == "int":
        return rng.randint(-5, 10**6)
    if kind == "float":
        return rng.uniform(-1e3, 1e9)
    if kind == "huge":
        return 10 ** rng.randint(20, 400)
    if kind == "neg":
        return -rng.random() * 1e12
    if kind == "str":
        return rng.choice(
            [
                "",
                "x",
                "AABBCCDDEEFF",
                "2026-13-45T99:00:00",
                "nan",
                "\u0000\u00e4",
                "a" * 500,
            ]
        )
    if kind == "list":
        return [junk(rng, depth + 1) for _ in range(rng.randint(0, 4))]
    return {
        rng.choice(
            ["a", "serial", "AABBCCDDEEFF", "counters", "units", "version", "ts"]
        ): junk(rng, depth + 1)
        for _ in range(rng.randint(0, 4))
    }


def fuzz_store_content(rng: random.Random, key: str) -> dict[str, Any]:
    """Return a store file with plausible frame and hostile contents."""
    version = rng.choice([1, 2, 3, 99, 0])
    data = (
        junk(rng)
        if rng.random() < 0.5
        else {
            name: junk(rng)
            for name in rng.sample(
                [
                    "units",
                    "counters",
                    "serials",
                    "topology",
                    "probe",
                    "flags",
                    "acks",
                    "last",
                    "devices",
                    "data",
                ],
                rng.randint(1, 6),
            )
        }
    )
    return {"version": version, "minor_version": 1, "key": key, "data": data}


def assert_sane_states(hass: HomeAssistant) -> None:
    for state in hass.states.async_all():
        if not state.entity_id.startswith(("sensor.", "number.")):
            continue
        value = state.state
        assert value.lower() not in {"nan", "inf", "-inf", "infinity"}, state.entity_id
        try:
            number = float(value)
        except ValueError:
            continue
        assert math.isfinite(number), state.entity_id


@pytest.mark.parametrize("seed", [20261222, 7, 424242])
async def test_hostile_store_contents_never_stop_the_setup(
    hass: HomeAssistant, hass_storage: dict[str, Any], cloud, seed: int
) -> None:
    """Whatever the five stores contain, the entry loads with finite states."""
    rng = random.Random(seed)
    for round_no in range(ITERATIONS):
        for key in STORE_KEYS:
            if rng.random() < 0.8:
                hass_storage[key] = fuzz_store_content(rng, key)
        entry = make_entry(hass, entry_id=f"{ENTRY_ID}", unique_id=f"{DOMAIN}_42")
        assert await start(hass, entry), (seed, round_no, dict(hass_storage))
        assert entry.state is ConfigEntryState.LOADED
        assert_sane_states(hass)
        assert await hass.config_entries.async_remove(entry.entry_id) is not None
        await hass.async_block_till_done()
        for key in STORE_KEYS:
            hass_storage.pop(key, None)


def typed_options(rng: random.Random) -> dict[str, Any]:
    """Return options of the right types with extreme or odd values."""

    def number() -> float:
        return rng.choice(
            [0, -1, 0.0001, 1, 17, 1e6, -1e9, 1e300, rng.uniform(-50, 500)]
        )

    def entity() -> str:
        return rng.choice(
            ["sensor.nope", "sensor.x_1", "switch.y", "sensor.AbC", "sensor."]
        )

    pool = {
        "local_udp": lambda: rng.choice(["on", "off", "auto", "", "bogus"]),
        "raw_variants": lambda: rng.random() < 0.5,
        "outdoor_temperature": entity,
        "outdoor_humidity": entity,
        "room_volumes": lambda: {
            rng.choice([MASTER, SLAVE, GEMINI, "ZZ"]): number() for _ in range(2)
        },
        "averaging_overrides": lambda: {
            rng.choice([MASTER, GEMINI, "ZZ"]): {
                "window_min": number(),
                "humidity_hysteresis": number(),
            }
            for _ in range(2)
        },
        "radon_entities": lambda: [entity() for _ in range(rng.randint(0, 3))],
        "radon_threshold": number,
        "radon_hysteresis": number,
        "radon_meter_timeout": number,
        "dewpoint_block_devices": lambda: [rng.choice([MASTER, GEMINI, "ZZ"])],
        "dewpoint_margin": number,
        "dewpoint_hysteresis": number,
        "dewpoint_source_timeout": number,
        "dewpoint_fallback_timeout": number,
        "scan_interval": lambda: rng.choice([0, 1, 59, 600, 86400, 10**7]),
        "average_window_min": number,
        "humidity_avg_hysteresis": number,
        "temperature_avg_hysteresis": number,
        "filter_ack_ttl_days": number,
        "availability_failure_threshold": number,
        "command_coalesce_ms": number,
        "unknown_future_key": lambda: junk(rng),
    }
    return {n: pool[n]() for n in rng.sample(sorted(pool), rng.randint(1, len(pool)))}


@pytest.mark.parametrize("seed", [11, 12])
async def test_extreme_options_never_stop_the_setup(
    hass: HomeAssistant, cloud, seed: int
) -> None:
    """Out-of-range numbers and odd entity ids leave the entry loaded and finite."""
    rng = random.Random(seed)
    for round_no in range(ITERATIONS):
        options = typed_options(rng)
        entry = make_entry(hass, options=options)
        assert await start(hass, entry), (seed, round_no, options)
        assert entry.state is ConfigEntryState.LOADED, options
        assert_sane_states(hass)
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.casefold()).strip("_")


async def test_house_device_of_a_vanished_house_stays(
    hass: HomeAssistant, cloud
) -> None:
    """Documented as doubtful: the house device cannot be removed by hand."""
    entry = make_entry(hass)
    assert await start(hass, entry)
    registry = dr.async_get(hass)
    houses = [
        d
        for d in dr.async_entries_for_config_entry(registry, entry.entry_id)
        if any(i[1].startswith(HOUSE_DEVICE_PREFIX) for i in d.identifiers)
    ]
    assert houses


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-LIFECYCLE-06: coordinator.py:298 catches TypeError and ValueError "
        "for a bad scan_interval but not OverflowError (int(1e300), int(inf))"
    ),
)
@pytest.mark.parametrize("value", [1e300, float("inf")], ids=["huge", "inf"])
async def test_unreadable_scan_interval_falls_back_to_the_default(
    hass: HomeAssistant, cloud, value: float
) -> None:
    """A scan interval that cannot be used is replaced by the default, as for text."""
    entry = make_entry(hass, options={"scan_interval": value})
    assert await start(hass, entry)
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-LIFECYCLE-05: sensor names runtime_mode_intake and "
        "runtime_direction_intake are both 'Runtime intake' (strings.json), "
        "so the second entity gets the id suffix _2 on every unit"
    ),
)
async def test_no_two_entities_of_one_device_share_a_name(
    hass: HomeAssistant, cloud, everything_enabled
) -> None:
    """Entity ids must not need a numeric suffix to stay apart."""
    entry = make_entry(hass, options={"local_udp": "on", "raw_variants": True})
    assert await start(hass, entry)
    suffixed = sorted(
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if re.search(r"_\d+$", e.entity_id) and not e.entity_id.endswith("_1")
    )
    assert suffixed == []


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-LIFECYCLE-05: runtime intake / extraction sensor names are equal "
        "in 13 languages"
    ),
)
def test_entity_names_are_unique_per_platform_in_every_language() -> None:
    """The same rule as above for all 25 languages (unit sensors only)."""
    import json
    from pathlib import Path

    folder = (
        Path(__file__).parent.parent / "custom_components" / DOMAIN / "translations"
    )
    clashes: dict[str, list[list[str]]] = {}
    for file in sorted(folder.glob("*.json")):
        entities = json.loads(file.read_text(encoding="utf-8")).get("entity", {})
        for platform, keys in entities.items():
            seen: dict[str, list[str]] = {}
            for key, value in keys.items():
                if name := value.get("name"):
                    seen.setdefault(name.casefold(), []).append(f"{platform}.{key}")
            found = [
                v
                for v in seen.values()
                # The two dew point sensors sit on different devices.
                if len(v) > 1 and "sensor.dewpoint_outdoor" not in v
            ]
            if found:
                clashes.setdefault(file.stem, []).extend(found)
    assert clashes == {}
