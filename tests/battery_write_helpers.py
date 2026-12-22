"""Builders and an independent payload oracle for the write-path battery."""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from custom_components.ambientika_ventilation.api import AmbientikaApiClient
from custom_components.ambientika_ventilation.const import DOMAIN
from custom_components.ambientika_ventilation.coordinator import AmbientikaCoordinator
from custom_components.ambientika_ventilation.models import (
    AmbientikaData,
    AmbientikaDevice,
    AmbientikaDeviceData,
    AmbientikaStatus,
)

from .ha_testing import MockConfigEntry

SERIAL = "AA0000000001"
SLAVE = "AA0000000002"
GEMINI = "AA0000000003"
HOUSE = 10

ALL_MODES = (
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
)
GEMINI_MODES = (
    "Smart",
    "Auto",
    "ManualHeatRecovery",
    "Night",
    "Surveillance",
    "TimedExpulsion",
    "Expulsion",
    "Intake",
    "Off",
)
# What the official app enables per mode (independent copy of the rules).
APP_WRITABLE = {
    "Smart": {"light_sensor_level"},
    "Auto": {"humidity_level", "light_sensor_level"},
    "ManualHeatRecovery": {"fan_speed"},
    "Night": set(),
    "AwayHome": set(),
    "Surveillance": {"humidity_level"},
    "TimedExpulsion": set(),
    "Expulsion": {"fan_speed"},
    "Intake": {"fan_speed"},
    "MasterSlaveFlow": {"fan_speed"},
    "SlaveMasterFlow": {"fan_speed"},
    "Off": set(),
}
PAYLOAD_KEYS = {
    "operating_mode",
    "fan_speed",
    "humidity_level",
    "light_sensor_level",
    "schedule_mode",
}
SETTING_FIELDS = ("fan_speed", "humidity_level", "light_sensor_level")
VALID_VALUES = {
    "operating_mode": ALL_MODES,
    "fan_speed": ("Low", "Medium", "High", "Turbo"),
    "humidity_level": ("Dry", "Normal", "Moist"),
    "light_sensor_level": ("Off", "Low", "Medium"),
}


def fuzz_iterations(default: int) -> int:
    """Return the iteration count; ``AMB_FUZZ_ITERATIONS`` overrides the default."""
    try:
        return int(os.environ.get("AMB_FUZZ_ITERATIONS", default))
    except ValueError:  # pragma: no cover
        return default


def fuzz_seed(base: int) -> int:
    """Return the seed; ``AMB_FUZZ_SEED`` shifts it for large local campaigns."""
    try:
        return base + int(os.environ.get("AMB_FUZZ_SEED", 0))
    except ValueError:  # pragma: no cover
        return base


class FakeCloud:
    """A cloud double: records every change-mode payload and echoes the state."""

    def __init__(self, status: AmbientikaStatus) -> None:
        self.state = status
        self.sent: list[dict[str, Any]] = []
        self.status_reads = 0
        self.apply = True
        self.fail: BaseException | None = None
        self.read_fail: BaseException | None = None
        self.reset_calls = 0
        self.api = AsyncMock()
        self.api.async_change_mode.side_effect = self._change
        self.api.async_device_status.side_effect = self._status
        self.api.async_reset_filter.side_effect = self._reset

    async def _change(self, serial: str, **payload: Any) -> None:
        # Run the real client's validation, so a value the client refuses
        # fails here exactly as it does against the cloud.
        await AmbientikaApiClient.async_change_mode(
            SimpleNamespace(_request=self._request),
            serial,
            **payload,  # type: ignore[arg-type]
        )
        self.sent.append({"serial": serial, **payload})
        if self.apply:
            self.state = replace(
                self.state,
                operating_mode=payload["operating_mode"],
                fan_speed=payload["fan_speed"],
                humidity_level=payload["humidity_level"],
                light_sensor_level=payload["light_sensor_level"],
                schedule_state=(
                    self.state.schedule_state
                    if self.state.schedule_state in (None, "NotAvailable")
                    else ("On" if payload["schedule_mode"] else "Off")
                ),
            )

    async def _request(self, method: str, path: str, **kwargs: Any) -> None:
        assert (method, path) == ("POST", "/Device/change-mode")
        if self.fail is not None:
            raise self.fail

    async def _status(self, serial: str) -> dict[str, Any]:
        self.status_reads += 1
        if self.read_fail is not None:
            raise self.read_fail
        s = self.state
        return {
            "deviceSerialNumber": serial,
            "operatingMode": s.operating_mode,
            "fanSpeed": s.fan_speed,
            "humidityLevel": s.humidity_level,
            "lightSensorLevel": s.light_sensor_level,
            "temperature": 21,
            "humidity": 50,
            "filtersStatus": s.filter_status,
            "deviceRole": s.device_role,
            "isScheduled": s.schedule_state,
            "isTurboAvailable": s.turbo_available,
            "lastOperatingMode": s.last_operating_mode,
        }

    async def _reset(self, serial: str) -> None:
        self.reset_calls += 1


def make_status(**fields: Any) -> AmbientikaStatus:
    base = {
        "serial_number": SERIAL,
        "operating_mode": "ManualHeatRecovery",
        "fan_speed": "Low",
        "humidity_level": "Normal",
        "light_sensor_level": "Low",
        "filter_status": "Good",
        "schedule_state": "Off",
        "device_role": "Master",
        "turbo_available": False,
    }
    base.update(fields)
    return AmbientikaStatus(**base)


def build(
    hass: Any,
    status: AmbientikaStatus,
    *,
    device_type: str = "Diamond",
    role: str = "Master",
    flags: dict[str, bool] | None = None,
    options: dict[str, Any] | None = None,
    serial: str = SERIAL,
    coalesce_ms: int | None = None,
) -> tuple[AmbientikaCoordinator, FakeCloud]:
    """Return a coordinator with one unit, wired to a recording cloud double."""
    opts = dict(options or {})
    if coalesce_ms is not None:
        opts["command_coalesce_ms"] = coalesce_ms
    entry = MockConfigEntry(domain=DOMAIN, data={}, options=opts)
    entry.add_to_hass(hass)
    cloud = FakeCloud(status)
    coordinator = AmbientikaCoordinator(hass, entry, cloud.api)
    coordinator.data = AmbientikaData(
        devices={
            serial: AmbientikaDeviceData(
                device=AmbientikaDevice(
                    serial_number=serial,
                    name="Test Unit",
                    role=role,
                    device_type=device_type,
                    house_id=HOUSE,
                    device_id=101,
                    zone_id=301,
                ),
                status=replace(status, serial_number=serial),
            )
        },
        feature_flags=dict(flags or {}),
    )
    return coordinator, cloud


async def settle(times: int = 8) -> None:
    for _ in range(times):
        await asyncio.sleep(0)


def modes_of(device_type: str) -> tuple[str, ...]:
    return GEMINI_MODES if device_type == "Gemini" else ALL_MODES


def payload_violations(
    payload: dict[str, Any],
    *,
    device_type: str,
    before: AmbientikaStatus,
    requested: dict[str, Any],
    turbo_allowed: bool,
) -> list[str]:
    """Return every rule a sent payload breaks (empty when it is valid).

    Rules follow the official app: only the fields the target mode enables may
    differ from the unit's reported state, Night is never a speed, Turbo needs
    the unit's permission, the mode must exist for the device family.
    """
    bad: list[str] = []
    if set(payload) - {"serial"} != PAYLOAD_KEYS:
        bad.append(f"keys {sorted(payload)}")
    mode = payload.get("operating_mode")
    if mode not in modes_of(device_type) or mode == "Turbo":
        bad.append(f"mode {mode!r} not offered for {device_type}")
    for field, allowed in VALID_VALUES.items():
        if field == "light_sensor_level" and requested.get(field) is None:
            allowed = (*allowed, "NotAvailable")  # a unit without the sensor
        if payload.get(field) not in allowed:
            bad.append(f"{field}={payload.get(field)!r} invalid")
    if payload.get("fan_speed") == "Night":
        bad.append("Night written as a speed")
    if not isinstance(payload.get("schedule_mode"), bool):
        bad.append("schedule_mode not a bool")
    if (
        payload.get("fan_speed") == "Turbo"
        and not turbo_allowed
        and requested.get("fan_speed") != "Turbo"
        and before.fan_speed != "Turbo"
    ):
        bad.append("Turbo invented without permission")
    writable = APP_WRITABLE.get(mode, set())
    for field in SETTING_FIELDS:
        explicit = requested.get(field)
        if explicit is not None and field not in writable:
            bad.append(f"{field} requested in {mode} but the app disables it")
        if explicit is not None and payload.get(field) != explicit:
            bad.append(f"{field} requested {explicit} sent {payload.get(field)}")
        if explicit is None and field not in writable:
            reported = getattr(before, field)
            if mode == "AwayHome" and field == "humidity_level":
                continue  # Away mode runs at the normal target
            if (
                field == "fan_speed"
                and reported == "Turbo"
                and not turbo_allowed
                and payload.get(field) == "High"
            ):
                continue  # a reported Turbo without permission is written as High
            if reported in VALID_VALUES[field] and payload.get(field) != reported:
                bad.append(
                    f"{field} changed {reported}->{payload.get(field)} in {mode}"
                )
    return bad
