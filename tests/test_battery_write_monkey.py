# ruff: noqa: F811
"""Battery T2: random service calls against a stateful, failing cloud double."""

from __future__ import annotations

import logging
import random
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import voluptuous as vol
from custom_components.ambientika_ventilation import fan as fan_module
from custom_components.ambientika_ventilation.api import (
    AmbientikaApiClient,
    AmbientikaAuthError,
    AmbientikaConnectionError,
    AmbientikaDeviceOfflineError,
    AmbientikaRateLimitError,
    AmbientikaServerError,
)
from custom_components.ambientika_ventilation.const import DOMAIN
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_platform
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .battery_write_helpers import (
    APP_WRITABLE,
    PAYLOAD_KEYS,
    VALID_VALUES,
    fuzz_iterations,
    fuzz_seed,
)
from .ha_testing import async_fire_time_changed
from .test_local_wiring import MASTER, cloud, setup_entry  # noqa: F401

ERRORS = (
    lambda: AmbientikaConnectionError(kind="timeout"),
    lambda: AmbientikaServerError(status=503),
    lambda: AmbientikaRateLimitError(status=429),
    lambda: AmbientikaDeviceOfflineError("offline"),
    lambda: AmbientikaAuthError("expired"),
)


@pytest.fixture(autouse=True)
def real_entity_platform():
    with patch.object(
        fan_module.entity_platform,
        "async_get_current_platform",
        lambda: entity_platform.current_platform.get(),
    ):
        yield


class StatefulCloud:
    """Make the shared API double behave like one unit with a memory."""

    def __init__(self, api: Any, packet: dict[str, Any], rng: random.Random) -> None:
        self.api = api
        self.state = dict(packet)
        self.rng = rng
        self.sent: list[dict[str, Any]] = []
        self.fail_rate = 0.0
        api.async_change_mode.side_effect = self.change
        api.async_device_status.side_effect = self.device_status
        api.async_house_devices_status.side_effect = self.house_status
        api.async_reset_filter.side_effect = self.reset

    async def _request(self, method: str, path: str, **kwargs: Any) -> None:
        return None

    async def change(self, serial: str, **payload: Any) -> None:
        await AmbientikaApiClient.async_change_mode(
            SimpleNamespace(_request=self._request),
            serial,
            **payload,  # type: ignore[arg-type]
        )
        if self.rng.random() < self.fail_rate:
            applied = self.rng.random() < 0.4
            if applied:
                self._apply(payload)
            raise self.rng.choice(ERRORS)()
        self.sent.append(payload)
        self._apply(payload)

    def _apply(self, payload: dict[str, Any]) -> None:
        self.state.update(
            operatingMode=payload["operating_mode"],
            fanSpeed=payload["fan_speed"],
            humidityLevel=payload["humidity_level"],
            lightSensorLevel=payload["light_sensor_level"],
        )
        if self.state.get("isScheduled") in ("On", "Off"):
            self.state["isScheduled"] = "On" if payload["schedule_mode"] else "Off"

    async def device_status(self, serial: str) -> dict[str, Any]:
        if self.rng.random() < self.fail_rate / 2:
            raise AmbientikaServerError(status=500)
        return {**self.state, "deviceSerialNumber": serial}

    async def house_status(self, *_a: Any, **_k: Any) -> dict[str, Any]:
        if self.rng.random() < self.fail_rate / 2:
            raise AmbientikaConnectionError(kind="timeout")
        return {
            "zoneDevicesInfo": [{"statusPacket": dict(self.state)}],
            "geminiDevicesInfo": [],
        }

    async def reset(self, serial: str) -> None:
        if self.rng.random() < self.fail_rate:
            raise self.rng.choice(ERRORS)()
        if self.rng.random() < 0.7:
            self.state["filtersStatus"] = "Good"

    def app_change(self) -> None:
        """The user changes something in the vendor app."""
        pick = self.rng.choice(("mode", "filter", "schedule", "speed"))
        if pick == "mode":
            self.state["operatingMode"] = self.rng.choice(
                ("Auto", "Off", "Night", "Intake", "Smart", "AwayHome", "Turbo")
            )
        elif pick == "filter":
            self.state["filtersStatus"] = self.rng.choice(("Good", "Medium", "Bad"))
        elif pick == "schedule":
            self.state["isScheduled"] = self.rng.choice(("On", "Off"))
        else:
            self.state["fanSpeed"] = self.rng.choice(
                ("Low", "Medium", "High", "Night", "Turbo")
            )


def entity(hass, domain: str, suffix: str) -> str | None:
    for item in er.async_get(hass).entities.values():
        if (
            item.platform == DOMAIN
            and item.domain == domain
            and item.unique_id.endswith(suffix)
            and MASTER in item.unique_id
        ):
            return item.entity_id
    return None


def build_calls(hass, rng: random.Random) -> list[tuple[str, str, dict[str, Any]]]:
    fan_id = entity(hass, "fan", "ventilation")
    climate_id = entity(hass, "climate", "climate")
    calls: list[tuple[str, str, dict[str, Any]]] = [
        ("fan", "turn_on", {"entity_id": fan_id}),
        ("fan", "turn_on", {"entity_id": fan_id, "percentage": rng.randint(0, 100)}),
        ("fan", "turn_off", {"entity_id": fan_id}),
        (
            "fan",
            "set_percentage",
            {"entity_id": fan_id, "percentage": rng.randint(0, 100)},
        ),
        ("fan", "set_preset_mode", {"entity_id": fan_id, "preset_mode": "night"}),
        ("fan", "set_preset_mode", {"entity_id": fan_id, "preset_mode": "zzz"}),
        (
            DOMAIN,
            "set_state",
            {
                "entity_id": fan_id,
                **{
                    key: rng.choice(options)
                    for key, options in (
                        ("operating_mode", ["auto", "night", "intake", "off", "smart"]),
                        ("fan_speed", ["low", "medium", "high", "turbo"]),
                        ("humidity_level", ["dry", "normal", "moist"]),
                        ("light_sensor_level", ["off", "low", "medium"]),
                    )
                    if rng.random() < 0.4
                },
            },
        ),
        ("climate", "turn_on", {"entity_id": climate_id}),
        ("climate", "turn_off", {"entity_id": climate_id}),
        (
            "climate",
            "set_hvac_mode",
            {"entity_id": climate_id, "hvac_mode": rng.choice(["off", "fan_only"])},
        ),
        (
            "climate",
            "set_preset_mode",
            {
                "entity_id": climate_id,
                "preset_mode": rng.choice(["auto", "smart", "night", "away", "x"]),
            },
        ),
        (
            "climate",
            "set_fan_mode",
            {"entity_id": climate_id, "fan_mode": rng.choice(["low", "high", "turbo"])},
        ),
        (
            "climate",
            "set_humidity",
            {"entity_id": climate_id, "humidity": rng.randint(30, 80)},
        ),
    ]
    for key, options in (
        ("operating_mode", ["auto", "smart", "intake", "off", "night"]),
        ("humidity_level", ["dry", "normal", "moist"]),
        ("light_sensor_level", ["off", "low", "medium"]),
    ):
        select_id = entity(hass, "select", key)
        if select_id:
            calls.append(
                (
                    "select",
                    "select_option",
                    {"entity_id": select_id, "option": rng.choice(options)},
                )
            )
    switch_id = entity(hass, "switch", "schedule_control")
    if switch_id:
        calls.append(
            ("switch", rng.choice(["turn_on", "turn_off"]), {"entity_id": switch_id})
        )
    button_id = entity(hass, "button", "reset_filter")
    if button_id:
        calls.append(("button", "press", {"entity_id": button_id}))
    calls.append(
        (
            DOMAIN,
            rng.choice(["rename_device", "rename_zone", "rename_house"]),
            {"entity_id": fan_id, "name": rng.choice(["Room", " Tidy ", "", "x" * 60])},
        )
    )
    return [item for item in calls if item[2].get("entity_id")]


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_service_monkey(hass, cloud, caplog, seed: int) -> None:
    rng = random.Random(fuzz_seed(seed))
    simulated = StatefulCloud(cloud, cloud.async_device_status.side_effect(MASTER), rng)
    entry = await setup_entry(hass)
    runtime = entry.runtime_data
    caplog.set_level(logging.WARNING)
    steps = fuzz_iterations(60)
    refused = ok = 0
    for step in range(steps):
        simulated.fail_rate = rng.choice((0.0, 0.0, 0.2, 0.6))
        if rng.random() < 0.15:
            simulated.app_change()
        domain, service, data = rng.choice(build_calls(hass, rng))
        sent_before = len(simulated.sent)
        try:
            await hass.services.async_call(domain, service, data, blocking=True)
        except (HomeAssistantError, vol.Invalid) as err:
            if isinstance(err, HomeAssistantError) and not hasattr(
                err, "translation_key"
            ):
                pytest.fail(f"seed {seed} step {step}: plain error {err!r}")
            refused += 1
        else:
            ok += 1
        await hass.async_block_till_done(wait_background_tasks=True)
        for payload in simulated.sent[sent_before:]:
            assert set(payload) == PAYLOAD_KEYS - {"serial"} | set(), payload
            for field, allowed in VALID_VALUES.items():
                assert payload[field] in allowed or (
                    field == "light_sensor_level" and payload[field] == "NotAvailable"
                ), (seed, step, payload)
            assert payload["fan_speed"] != "Night"
            assert isinstance(payload["schedule_mode"], bool)
            assert payload["operating_mode"] in APP_WRITABLE
        assert not any(runtime.coordinator._pending_writes.values()), seed
        if rng.random() < 0.3:
            async_fire_time_changed(
                hass, dt_util.utcnow() + timedelta(seconds=rng.randint(30, 400))
            )
            await hass.async_block_till_done(wait_background_tasks=True)
    # the coordinator reports an injected outage once at error level (HA's own
    # message); anything else at error level is a defect
    errors = [
        r
        for r in caplog.records
        if r.levelno >= logging.ERROR
        and not r.getMessage().startswith("Error fetching ambientika_ventilation data")
    ]
    assert not errors, [r.getMessage() for r in errors]
    assert ok and refused
    for lock in runtime.coordinator._write_locks.values():
        assert not lock.locked()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
