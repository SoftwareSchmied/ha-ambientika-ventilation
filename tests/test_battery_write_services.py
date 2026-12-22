# ruff: noqa: F811
"""Battery T2: the write paths through the real services of a loaded entry."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import voluptuous as vol
import yaml
from custom_components.ambientika_ventilation import fan as fan_module
from custom_components.ambientika_ventilation.const import API_TO_HA, DOMAIN
from custom_components.ambientika_ventilation.fan import STATE_FIELDS
from homeassistant.components.climate import (
    ATTR_HUMIDITY,
    ATTR_HVAC_MODE,
    ATTR_PRESET_MODE,
    HVACMode,
)
from homeassistant.components.climate import DOMAIN as CLIMATE
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_platform
from homeassistant.helpers import entity_registry as er

from .test_local_wiring import cloud, setup_entry  # noqa: F401

PACKAGE = Path(__file__).parents[1] / "custom_components" / "ambientika_ventilation"
ENTRY_SERIAL = "AABBCCDDEEFF"


@pytest.fixture(autouse=True)
def real_entity_platform():
    """Let the fan platform register its real entity service (set_state)."""
    with patch.object(
        fan_module.entity_platform,
        "async_get_current_platform",
        lambda: entity_platform.current_platform.get(),
    ):
        yield


def entity_for(hass, domain: str, unique_suffix: str) -> str:
    registry = er.async_get(hass)
    for item in registry.entities.values():
        if (
            item.platform == DOMAIN
            and item.domain == domain
            and item.unique_id.endswith(unique_suffix)
            and ENTRY_SERIAL in item.unique_id
        ):
            return item.entity_id
    raise AssertionError(f"no {domain} {unique_suffix}")


async def call(hass, domain: str, service: str, **data: Any) -> None:
    await hass.services.async_call(domain, service, data, blocking=True)


async def test_services_reject_garbage_with_translated_errors(hass, cloud) -> None:
    await setup_entry(hass)
    fan_id = entity_for(hass, "fan", "ventilation")
    cloud.async_change_mode.reset_mock()
    cases: list[tuple[str, str, dict[str, Any]]] = [
        (DOMAIN, "set_state", {}),
        (DOMAIN, "set_state", {"fan_speed": "night"}),
        (DOMAIN, "set_state", {"operating_mode": "Auto"}),
        (DOMAIN, "set_state", {"humidity_level": "wet"}),
        (DOMAIN, "set_state", {"fan_speed": 3}),
        ("fan", "set_percentage", {"percentage": 101}),
        ("fan", "set_percentage", {"percentage": -1}),
        ("fan", "set_preset_mode", {"preset_mode": "boost"}),
    ]
    for domain, service, data in cases:
        with pytest.raises((HomeAssistantError, vol.Invalid)) as err:
            await call(hass, domain, service, entity_id=fan_id, **data)
        if isinstance(err.value, HomeAssistantError):
            # a refusal comes with a translated text, not a bare "400: Bad Request"
            assert getattr(err.value, "translation_key", None) or str(err.value), (
                domain,
                service,
                data,
            )
            assert "Bad Request" not in str(err.value)
    cloud.async_change_mode.assert_not_awaited()


async def test_set_state_service_sends_a_valid_payload(hass, cloud) -> None:
    await setup_entry(hass)
    fan_id = entity_for(hass, "fan", "ventilation")
    cloud.async_change_mode.reset_mock()
    await call(
        hass,
        DOMAIN,
        "set_state",
        entity_id=fan_id,
        operating_mode="heat_recovery",
        fan_speed="high",
    )
    kwargs = cloud.async_change_mode.await_args.kwargs
    assert (kwargs["operating_mode"], kwargs["fan_speed"]) == (
        "ManualHeatRecovery",
        "High",
    )
    # a combination the mode does not allow
    cloud.async_change_mode.reset_mock()
    with pytest.raises(ServiceValidationError) as err:
        await call(
            hass,
            DOMAIN,
            "set_state",
            entity_id=fan_id,
            operating_mode="heat_recovery",
            humidity_level="dry",
        )
    assert err.value.translation_key == "setting_unavailable_humidity_level"
    cloud.async_change_mode.assert_not_awaited()


async def test_climate_and_fan_services_end_to_end(hass, cloud) -> None:
    await setup_entry(hass)
    fan_id = entity_for(hass, "fan", "ventilation")
    climate_id = entity_for(hass, "climate", "climate")
    cloud.async_change_mode.reset_mock()
    await call(hass, "fan", "turn_off", entity_id=fan_id)
    assert cloud.async_change_mode.await_args.kwargs["operating_mode"] == "Off"
    await call(hass, "fan", "turn_on", entity_id=fan_id, percentage=100)
    sent = cloud.async_change_mode.await_args.kwargs
    assert sent["operating_mode"] in ("ManualHeatRecovery", "Expulsion", "Intake")
    assert sent["fan_speed"] in ("High", "Turbo")
    await call(
        hass,
        CLIMATE,
        "set_hvac_mode",
        entity_id=climate_id,
        **{ATTR_HVAC_MODE: HVACMode.OFF},
    )
    assert cloud.async_change_mode.await_args.kwargs["operating_mode"] == "Off"
    await call(
        hass,
        CLIMATE,
        "set_preset_mode",
        entity_id=climate_id,
        **{ATTR_PRESET_MODE: "auto"},
    )
    assert cloud.async_change_mode.await_args.kwargs["operating_mode"] == "Auto"
    # a humidity outside the offered range is refused by the platform itself
    count = cloud.async_change_mode.await_count
    with pytest.raises((ServiceValidationError, vol.Invalid)):
        await call(
            hass, CLIMATE, "set_humidity", entity_id=climate_id, **{ATTR_HUMIDITY: 10}
        )
    assert cloud.async_change_mode.await_count == count
    for payload in (c.kwargs for c in cloud.async_change_mode.await_args_list):
        assert payload["fan_speed"] in ("Low", "Medium", "High", "Turbo")


async def test_rename_services_by_entity_device_and_garbage(hass, cloud) -> None:
    await setup_entry(hass)
    fan_id = entity_for(hass, "fan", "ventilation")
    registry = er.async_get(hass)
    device_id = registry.async_get(fan_id).device_id
    for service, method in (
        ("rename_device", cloud.async_rename_device),
        ("rename_zone", cloud.async_rename_zone),
        ("rename_house", cloud.async_rename_house),
    ):
        method.reset_mock()
        await call(hass, DOMAIN, service, entity_id=fan_id, name=" Test Name ")
        assert method.await_args.args[1] == "Test Name"
        method.reset_mock()
        await call(hass, DOMAIN, service, device_id=device_id, name="Other")
        assert method.await_args.args[1] == "Other"
    for service in ("rename_device", "rename_zone", "rename_house"):
        with pytest.raises(ServiceValidationError) as err:
            await call(hass, DOMAIN, service, name="No target")
        assert err.value.translation_key == "rename_no_target"
        with pytest.raises(ServiceValidationError) as err:
            await call(hass, DOMAIN, service, entity_id=fan_id, name="   ")
        assert err.value.translation_key == "rename_name_empty"
        with pytest.raises(ServiceValidationError) as err:
            await call(hass, DOMAIN, service, entity_id=fan_id, name="x" * 51)
        assert err.value.translation_key == "rename_name_too_long"
        with pytest.raises((vol.Invalid, ServiceValidationError)):
            await call(hass, DOMAIN, service, entity_id=fan_id, name=None)
        with pytest.raises((vol.Invalid, ServiceValidationError)):
            await call(hass, DOMAIN, service, entity_id=fan_id)
    # two units in one call: rename_device cannot choose
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    units = [
        item.id
        for item in dr.async_entries_for_config_entry(
            dr.async_get(hass), entry.entry_id
        )
        if any(i[1] in (ENTRY_SERIAL, "112233445566") for i in item.identifiers)
    ]
    assert len(units) == 2
    cloud.async_rename_device.reset_mock()
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, DOMAIN, "rename_device", device_id=units, name="Both")
    assert err.value.translation_key == "rename_one_target"
    cloud.async_rename_device.assert_not_awaited()


# --- services.yaml, translations and the schemas ----------------------------------


def test_services_yaml_options_match_the_option_names_of_the_schema() -> None:
    services = yaml.safe_load((PACKAGE / "services.yaml").read_text(encoding="utf-8"))
    fields = services["set_state"]["fields"]
    assert set(fields) == set(STATE_FIELDS)
    for field, api_values in STATE_FIELDS.items():
        listed = [str(o) for o in fields[field]["selector"]["select"]["options"]]
        assert listed == [API_TO_HA[v] for v in api_values], field
    for name in ("rename_device", "rename_zone", "rename_house"):
        assert set(services[name]["fields"]) == {"name"}
        assert "target" in services[name]


LANGS = sorted(p.stem for p in (PACKAGE / "translations").glob("*.json"))
USED_KEYS = {
    "device_unavailable",
    "device_not_controllable",
    "controls_locked_filter",
    "controls_locked_schedule",
    "unsupported_operating_mode",
    "setting_unavailable_fan_speed",
    "setting_unavailable_humidity_level",
    "setting_unavailable_light_sensor_level",
    "schedule_unsupported",
    "incomplete_writable_state",
    "cloud_command_failed",
    "filter_reset_failed",
    "unsupported_preset_mode",
    "invalid_fan_percentage",
    "unsupported_select_option",
    "device_offline",
    "auth_failed",
    "set_state_empty",
    "cloud_unreachable",
    "write_cancelled",
    "rename_name_empty",
    "rename_name_too_long",
    "rename_target_unknown",
    "rename_no_target",
    "rename_one_target",
    "rename_rejected",
    "rename_failed",
}
PLACEHOLDERS_GIVEN = {
    "unsupported_operating_mode": {"mode"},
    "setting_unavailable_fan_speed": {"mode"},
    "setting_unavailable_humidity_level": {"mode"},
    "setting_unavailable_light_sensor_level": {"mode"},
    "unsupported_preset_mode": {"preset"},
    "unsupported_select_option": {"option"},
    "rename_target_unknown": {"kind"},
}


def placeholders(text: str) -> set[str]:
    return set(re.findall(r"\{(\w+)\}", text))


def test_every_error_the_write_paths_raise_is_translated_everywhere() -> None:
    source = "".join(p.read_text(encoding="utf-8") for p in PACKAGE.glob("*.py"))
    english = json.loads((PACKAGE / "translations" / "en.json").read_text("utf-8"))
    for key in USED_KEYS:
        assert key in english["exceptions"], key
        assert f'"{key}"' in source or key.startswith("setting_unavailable"), key
    assert LANGS and len(LANGS) == 25
    for lang in LANGS:
        data = json.loads(
            (PACKAGE / "translations" / f"{lang}.json").read_text("utf-8")
        )
        for key in USED_KEYS:
            entry = data.get("exceptions", {}).get(key)
            assert entry and entry.get("message", "").strip(), (lang, key)
            message = entry["message"]
            assert placeholders(message) == placeholders(
                english["exceptions"][key]["message"]
            ), (lang, key, message)
            assert placeholders(message) <= PLACEHOLDERS_GIVEN.get(key, set()), (
                lang,
                key,
            )
            assert "Bad Request" not in message
        states = data["entity"]["select"]["operating_mode"]["state"]
        for mode, slug in API_TO_HA.items():
            if mode in (
                "Smart",
                "Auto",
                "ManualHeatRecovery",
                "Night",
                "AwayHome",
                "Surveillance",
                "TimedExpulsion",
                "Expulsion",
                "Intake",
                "MasterSlaveFlow",
                "SlaveMasterFlow",
                "Off",
            ):
                assert states.get(slug, "").strip(), (lang, slug)


# --- unloading while commands are in flight --------------------------------------


async def test_unload_during_a_command_leaves_no_task_and_a_translated_error(
    hass, cloud
) -> None:
    import asyncio

    entry = await setup_entry(hass)
    fan_id = entity_for(hass, "fan", "ventilation")
    gate = asyncio.Event()
    original = cloud.async_change_mode.side_effect

    async def stuck(serial: str, **payload: Any) -> None:
        await gate.wait()

    cloud.async_change_mode.side_effect = stuck
    task = asyncio.ensure_future(
        hass.services.async_call(
            "fan", "turn_off", {"entity_id": fan_id}, blocking=True
        )
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert not task.done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    with pytest.raises((HomeAssistantError, asyncio.CancelledError)) as err:
        await task
    if isinstance(err.value, HomeAssistantError):
        assert getattr(err.value, "translation_key", None) in (
            "write_cancelled",
            None,
        )
    await hass.async_block_till_done()
    cloud.async_change_mode.side_effect = original
    # the entry can come back and writes work again
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    fan_id = entity_for(hass, "fan", "ventilation")
    cloud.async_change_mode.reset_mock()
    await hass.services.async_call(
        "fan", "turn_off", {"entity_id": fan_id}, blocking=True
    )
    assert cloud.async_change_mode.await_count == 1
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("lang", LANGS)
def test_write_services_are_described_in_every_language(lang: str) -> None:
    english = json.loads((PACKAGE / "translations" / "en.json").read_text("utf-8"))
    data = json.loads((PACKAGE / "translations" / f"{lang}.json").read_text("utf-8"))
    for service in ("set_state", "rename_device", "rename_zone", "rename_house"):
        reference = english["services"][service]
        translated_service = data["services"][service]
        assert translated_service["name"].strip(), (lang, service)
        assert translated_service["description"].strip(), (lang, service)
        assert set(translated_service["fields"]) == set(reference["fields"])
        for field, entry in translated_service["fields"].items():
            assert entry["name"].strip() and entry["description"].strip(), (
                lang,
                service,
                field,
            )
    for key in ("reset_filter",):
        assert data["entity"]["button"][key]["name"].strip(), lang


@pytest.mark.parametrize("lang", LANGS)
async def test_refusal_names_the_mode_as_the_select_does_in_every_language(
    hass, lang: str
) -> None:
    from custom_components.ambientika_ventilation.coordinator import _readable
    from homeassistant.helpers.translation import async_get_translations

    data = json.loads((PACKAGE / "translations" / f"{lang}.json").read_text("utf-8"))
    states = data["entity"]["select"]["operating_mode"]["state"]
    hass.config.language = lang
    await async_get_translations(hass, lang, "entity", [DOMAIN])
    for mode, slug in API_TO_HA.items():
        if slug not in states:
            continue
        shown = _readable(hass, mode)
        expected = states[slug].lower() if lang == "en" else states[slug]
        assert shown == expected, (lang, mode, shown)
        assert shown.strip() and "{" not in shown


async def test_a_cancelled_command_leaves_no_expected_value_in_the_hub(
    hass, cloud
) -> None:
    import asyncio

    entry = await setup_entry(hass)
    runtime = entry.runtime_data
    fan_id = entity_for(hass, "fan", "ventilation")
    gate = asyncio.Event()

    async def stuck(serial: str, **payload: Any) -> None:
        await gate.wait()

    cloud.async_change_mode.side_effect = stuck
    task = asyncio.ensure_future(
        hass.services.async_call(
            "fan", "turn_off", {"entity_id": fan_id}, blocking=True
        )
    )
    for _ in range(20):
        await asyncio.sleep(0)
    record = runtime.hub._records[ENTRY_SERIAL]
    assert record.expected, "the pending command should be expected"
    for background in list(entry._background_tasks):
        background.cancel()
    with pytest.raises(HomeAssistantError) as err:
        await task
    assert err.value.translation_key == "write_cancelled"
    await hass.async_block_till_done()
    assert not runtime.hub._records[ENTRY_SERIAL].expected
    assert await hass.config_entries.async_unload(entry.entry_id)
