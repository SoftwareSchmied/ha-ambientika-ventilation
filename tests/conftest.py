"""Shared test fixtures for Ambientika."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import custom_components.ambientika_ventilation.fan  # noqa: F401
import pytest

pytest_plugins = "pytest_homeassistant_custom_component"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: Any) -> None:
    """Enable custom integrations for all tests."""


@pytest.fixture(autouse=True)
def instant_read_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip the real delays before reading a device back and merging commands."""
    for name in (
        "READBACK_DELAY",
        "FILTER_RESET_VERIFY_DELAY",
        "STATUS_SETTLE_TIME",
        "SLOT_CREATE_RETRY_DELAY",
    ):
        monkeypatch.setattr(
            f"custom_components.ambientika_ventilation.coordinator.{name}", 0
        )
    monkeypatch.setattr(
        "custom_components.ambientika_ventilation.coordinator."
        "DEFAULT_COMMAND_COALESCE_MS",
        0,
    )
    # Most tests expect the first failed poll to be reported; the tolerance has
    # its own tests that set the option.
    monkeypatch.setattr(
        "custom_components.ambientika_ventilation.coordinator."
        "DEFAULT_AVAILABILITY_FAILURE_THRESHOLD",
        1,
    )


@pytest.fixture(autouse=True)
def fan_platform() -> Any:
    """Provide the entity platform that Home Assistant sets while loading fans."""
    with patch(
        "custom_components.ambientika_ventilation.fan.entity_platform"
        ".async_get_current_platform"
    ) as get_platform:
        yield get_platform.return_value


@pytest.fixture
def houses_payload() -> list[dict[str, Any]]:
    """Return a representative multi-device account payload."""
    return [
        {
            "houseId": 10,
            "houseName": "Home",
            "houseZonesCount": 1,
            "houseDevicesCount": 2,
            "nonGeminiZones": [
                {
                    "id": 301,
                    "name": "Ground floor",
                    "rooms": [
                        {
                            "id": 201,
                            "name": "LivingRoom",
                            "roomDevicesCount": 1,
                            "devices": [
                                {
                                    "id": 101,
                                    "serialNumber": "AABBCCDDEEFF",
                                    "name": "Living room",
                                    "deviceType": "Diamond",
                                    "deviceSubtype": "Version160",
                                    "role": "Master",
                                    "zoneIndex": 1,
                                    "installation": "2025-01-02T03:04:05+00:00",
                                    "roomId": 201,
                                    "microFwVersion": "1.2.3",
                                    "radioFwVersion": "2.3.4",
                                    "radioAtCommandsFwVersion": "3.4.5",
                                }
                            ],
                        }
                    ],
                }
            ],
            "geminiDevices": [
                {
                    "id": 102,
                    "serialNumber": "112233445566",
                    "name": "Bedroom",
                    "deviceType": "Gemini",
                    "role": "Master",
                }
            ],
        }
    ]


@pytest.fixture
def status_payload() -> dict[str, Any]:
    """Return a complete current API status payload."""
    return {
        "deviceSerialNumber": "AABBCCDDEEFF",
        "operatingMode": "ManualHeatRecovery",
        "fanSpeed": "Medium",
        "humidityLevel": "Normal",
        "lightSensorLevel": "Low",
        "temperature": 21,
        "humidity": 48,
        "airQuality": "Good",
        "humidityAlarm": False,
        "filtersStatus": "Medium",
        "nightAlarm": False,
        "deviceRole": "Master",
        "lastOperatingMode": "ManualHeatRecovery",
        "signalStrenght": 73,
        "isScheduled": "Off",
        "isTurboAvailable": True,
    }
