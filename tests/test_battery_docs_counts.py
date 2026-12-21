"""The entity counts of docs/ENTITIES.md match a real setup."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from custom_components.ambientika_ventilation.analytics_descriptions import DESCRIPTIONS
from custom_components.ambientika_ventilation.const import DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .ha_testing import MockConfigEntry
from .test_local_wiring import DATA
from .wiring_helpers import (
    SECOND,
    fake_listeners,
    mock_api,
    patch_session,
    two_zone_payload,
)

DOC = Path(__file__).resolve().parents[1] / "docs" / "ENTITIES.md"
OUTDOOR = {
    "outdoor_temperature": "sensor.out_t",
    "outdoor_humidity": "sensor.out_h",
}
CASES = {
    "Local reception on, no outdoor source": {"local_udp": "on"},
    "Local reception on, with outdoor source": {"local_udp": "on", **OUTDOOR},
    "Local reception off, no outdoor source": {"local_udp": "off"},
}


def _documented() -> dict[str, tuple[str, str, str, str]]:
    rows: dict[str, tuple[str, str, str, str]] = {}
    for line in DOC.read_text(encoding="utf-8").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 5 and cells[0] in CASES:
            rows[cells[0]] = tuple(c for c in cells[1:])  # type: ignore[assignment]
    return rows


def _pair(text: str) -> tuple[int, int]:
    enabled, total = re.fullmatch(r"(\d+) / (\d+)", text).groups()  # type: ignore[union-attr]
    return int(enabled), int(total)


async def _counts(
    hass: HomeAssistant, houses_payload: list[dict[str, Any]], status_payload, case
) -> dict[str, tuple[int, int]]:
    hass.states.async_set("sensor.out_t", "8", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.out_h", "70", {"unit_of_measurement": "%"})
    api = mock_api(two_zone_payload(houses_payload), status_payload)
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=f"{DOMAIN}_1", data=DATA, options=CASES[case]
    )
    entry.add_to_hass(hass)
    with patch_session(api), fake_listeners():
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    entries = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    serials = {"AABBCCDDEEFF", SECOND}
    unit_keys = {d.key for d in DESCRIPTIONS if d.scope == "device"}
    buckets: dict[str, list[bool]] = {"unit": [], "zone": [], "house": []}
    other = []
    for item in entries:
        uid = item.unique_id
        enabled = item.disabled_by is None
        if any(
            uid.startswith(s + "_") and uid[len(s) + 1 :] in unit_keys for s in serials
        ):
            buckets["unit"].append(enabled)
        elif re.match(r"^10_\d+_zone_", uid):
            buckets["zone"].append(enabled)
        elif uid.startswith("10_"):
            buckets["house"].append(enabled)
        else:
            other.append(uid)
    counts = {k: (sum(v), len(v)) for k, v in buckets.items()}
    return counts


@pytest.mark.parametrize("case", list(CASES))
async def test_documented_entity_counts(
    hass: HomeAssistant, houses_payload: list[dict[str, Any]], status_payload, case
) -> None:
    """Enabled counts of every scope and the zone and house totals match."""
    counts = await _counts(hass, houses_payload, status_payload, case)
    doc = _documented()[case]
    assert counts["unit"][0] == _pair(doc[0])[0]
    assert counts["zone"] == _pair(doc[1])
    assert counts["house"] == _pair(doc[2])


@pytest.mark.xfail(
    strict=True,
    reason=(
        "DOC-01: ENTITIES.md counts the air change rate in the unit total, but "
        "it exists only with a room volume (and is then enabled)"
    ),
)
@pytest.mark.parametrize("case", list(CASES))
async def test_documented_unit_totals(
    hass: HomeAssistant, houses_payload: list[dict[str, Any]], status_payload, case
) -> None:
    counts = await _counts(hass, houses_payload, status_payload, case)
    assert counts["unit"][1] == _pair(_documented()[case][0])[1]
