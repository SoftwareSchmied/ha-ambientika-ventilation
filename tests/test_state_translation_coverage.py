"""Every state a platform can emit has a translation."""

from __future__ import annotations

import json
from pathlib import Path

from custom_components.ambientika_ventilation.const import (
    API_TO_HA,
    FAN_SPEEDS,
    FILTER_RESET_STATES,
    OPERATING_MODES,
    REPORTED_OPERATING_MODES,
)
from custom_components.ambientika_ventilation.select import SELECTS
from custom_components.ambientika_ventilation.sensor import (
    DEVICE_SENSORS,
    SENSORS,
)

ROOT = Path(__file__).parents[1] / "custom_components" / "ambientika_ventilation"


def _entity(language: str) -> dict:
    return json.loads((ROOT / "translations" / f"{language}.json").read_text("utf-8"))[
        "entity"
    ]


def test_core_enum_sensors_translate_every_option() -> None:
    """Enum sensors of the status and device data have a state per option."""
    for language in ("en", "de"):
        sensors = _entity(language)["sensor"]
        for description in (*SENSORS, *DEVICE_SENSORS):
            if not description.enum_values:
                continue
            states = set(sensors[description.translation_key]["state"])
            expected = {API_TO_HA[value] for value in description.enum_values}
            assert expected <= states, (language, description.key, expected - states)


def test_zone_mode_and_filter_reset_sensors_translate_every_option() -> None:
    """The slave's zone mode and the filter reset state are translated."""
    for language in ("en", "de"):
        sensors = _entity(language)["sensor"]
        zone = set(sensors["zone_operating_mode"]["state"])
        assert {API_TO_HA[mode] for mode in REPORTED_OPERATING_MODES} <= zone
        assert set(FILTER_RESET_STATES) <= set(sensors["filter_reset_status"]["state"])


def test_selects_climate_and_fan_translate_every_option() -> None:
    """Select options, climate presets, fan modes and the fan preset exist."""
    for language in ("en", "de"):
        entity = _entity(language)
        for description in SELECTS:
            states = set(entity["select"][description.key]["state"])
            expected = {API_TO_HA[value] for value in description.api_options}
            assert expected <= states, (language, description.key)
        attributes = entity["climate"]["ventilation"]["state_attributes"]
        presets = set(attributes["preset_mode"]["state"])
        assert {API_TO_HA[m] for m in OPERATING_MODES if m != "Off"} <= presets
        assert {API_TO_HA[speed] for speed in FAN_SPEEDS} <= set(
            attributes["fan_mode"]["state"]
        )
        fan = entity["fan"]["ventilation"]["state_attributes"]["preset_mode"]["state"]
        assert "night" in fan
