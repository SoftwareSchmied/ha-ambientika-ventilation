# ruff: noqa: RUF005
"""Battery T2: every mode x field x level x device type through the write path.

Expectation: either a valid cloud payload (checked by an independent oracle that
follows the official app's rules) or a translated validation error - never an
invalid payload and never a generic exception.
"""

from __future__ import annotations

import itertools
import random
from typing import Any

import pytest
from custom_components.ambientika_ventilation.models import AmbientikaStatus
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .battery_write_helpers import (
    ALL_MODES,
    APP_WRITABLE,
    GEMINI_MODES,
    SERIAL,
    VALID_VALUES,
    build,
    fuzz_iterations,
    fuzz_seed,
    make_status,
    modes_of,
    payload_violations,
)

SPEEDS = ("Low", "Medium", "High", "Turbo")
HUMS = ("Dry", "Normal", "Moist")
LIGHTS = ("Off", "Low", "Medium")
KEYS = ("operating_mode", "fan_speed", "humidity_level", "light_sensor_level")


async def attempt(
    hass: Any, status: AmbientikaStatus, request: dict[str, Any], **kw: Any
) -> tuple[str, Any]:
    coordinator, cloud = build(hass, status, **kw)
    try:
        await coordinator.async_write_state(SERIAL, **request)
    except ServiceValidationError as err:
        assert err.translation_key, f"untranslated validation error {err!r}"
        assert err.translation_domain == "ambientika_ventilation"
        assert not cloud.sent
        return "rejected", err
    except HomeAssistantError as err:
        # a value the API client refuses: translated, nothing reached the cloud
        assert getattr(err, "translation_key", None), f"untranslated {err!r}"
        assert not cloud.sent
        return "failed", err
    finally:
        await coordinator.async_shutdown()
    assert len(cloud.sent) == 1, (request, cloud.sent)
    return "sent", cloud.sent[0]


def turbo_ok(status: AmbientikaStatus, flags: dict[str, bool]) -> bool:
    return bool(status.turbo_available and flags.get("turboMode"))


@pytest.mark.parametrize("device_type", ["Ghost", "Diamond", "Icon", "Gemini"])
@pytest.mark.parametrize("current_mode", ALL_MODES)
async def test_single_field_requests_in_every_mode(
    hass, device_type: str, current_mode: str
) -> None:
    """Each single request is a valid payload or a translated error."""
    status = make_status(
        operating_mode=current_mode,
        fan_speed="Medium",
        humidity_level="Dry",
        light_sensor_level="Medium",
        turbo_available=True,
    )
    flags = {"turboMode": True}
    if device_type == "Gemini" and current_mode not in GEMINI_MODES:
        pytest.skip("a Gemini unit never reports this mode")
    cases = [{"operating_mode": m} for m in ALL_MODES + ("Turbo", "Bogus")]
    cases += [{"fan_speed": v} for v in SPEEDS + ("Night", "Bogus")]
    cases += [{"humidity_level": v} for v in HUMS + ("Bogus",)]
    cases += [{"light_sensor_level": v} for v in LIGHTS + ("Bogus",)]
    for request in cases:
        field, value = next(iter(request.items()))
        kind, result = await attempt(
            hass, status, request, device_type=device_type, flags=flags
        )
        valid_value = value in VALID_VALUES[field]
        if kind == "sent":
            assert valid_value, ("invalid value reached the cloud", request)
            bad = payload_violations(
                result,
                device_type=device_type,
                before=status,
                requested=request,
                turbo_allowed=True,
            )
            assert not bad, (device_type, current_mode, request, bad)
            continue
        if not valid_value:
            continue
        # a valid value was refused: only the rules may be the reason
        if field == "operating_mode":
            assert value not in modes_of(device_type), (
                "a mode of the device family was refused",
                device_type,
                request,
                result.translation_key,
            )
        else:
            assert field not in APP_WRITABLE[current_mode], (
                "a setting the app enables was refused",
                current_mode,
                request,
                result.translation_key,
            )


async def test_bogus_values_never_reach_the_cloud(hass) -> None:
    """Values the cloud does not know fail inside the integration, translated."""
    status = make_status(turbo_available=True)
    for request in (
        {"operating_mode": "Bogus"},
        {"operating_mode": "Turbo"},
        {"fan_speed": "Night"},
        {"fan_speed": "Bogus"},
        {"humidity_level": "Bogus"},
        {"light_sensor_level": "NotAvailable"},
    ):
        coordinator, cloud = build(hass, status, flags={"turboMode": True})
        try:
            await coordinator.async_write_state(SERIAL, **request)
        except HomeAssistantError as err:
            assert err.translation_key, f"untranslated {err!r} for {request}"
        else:
            raise AssertionError(f"accepted {request}: {cloud.sent}")
        finally:
            await coordinator.async_shutdown()
        assert not cloud.sent


@pytest.mark.parametrize("device_type", ["Ghost", "Gemini"])
async def test_combined_requests_exhaustive_on_representative_states(
    hass, device_type: str
) -> None:
    """All combinations of (mode, fan, humidity, light) from two start states."""
    starts = [
        make_status(operating_mode="Auto", fan_speed="Night", humidity_level="Moist"),
        make_status(
            operating_mode="Off",
            fan_speed="High",
            humidity_level="Dry",
            light_sensor_level="Off",
            turbo_available=True,
        ),
    ]
    checked = 0
    for status in starts:
        flags = {"turboMode": status.turbo_available}
        for combo in itertools.product(
            (None, *ALL_MODES), (None, *SPEEDS), (None, *HUMS), (None, *LIGHTS)
        ):
            request = {k: v for k, v in zip(KEYS, combo, strict=True) if v is not None}
            if not request:
                continue
            if device_type == "Gemini" and status.operating_mode not in GEMINI_MODES:
                continue
            kind, result = await attempt(
                hass, status, request, device_type=device_type, flags=flags
            )
            checked += 1
            if kind == "sent":
                bad = payload_violations(
                    result,
                    device_type=device_type,
                    before=status,
                    requested=request,
                    turbo_allowed=turbo_ok(status, flags),
                )
                assert not bad, (device_type, status.operating_mode, request, bad)
            else:
                mode = request.get("operating_mode") or status.operating_mode
                outside = [
                    f
                    for f in ("fan_speed", "humidity_level", "light_sensor_level")
                    if f in request and f not in APP_WRITABLE[mode]
                ]
                gemini_bad = device_type == "Gemini" and mode not in GEMINI_MODES
                assert outside or gemini_bad, (
                    "valid request refused",
                    device_type,
                    status.operating_mode,
                    request,
                    result.translation_key,
                )
    assert checked > 2000


async def test_fuzzed_status_and_request_space(hass) -> None:
    """Random reported states (with junk) x random requests: payload is valid."""
    rng = random.Random(fuzz_seed(20260221))
    junk = (None, "", "Night", "Standby", "Bogus", "NotAvailable", "Turbo")
    sent_count = rejected = 0
    for _ in range(fuzz_iterations(300)):
        device_type = rng.choice(["Ghost", "Diamond", "Icon", "Gemini", None])
        status = make_status(
            operating_mode=rng.choice((*ALL_MODES, "Turbo", None, "Bogus")),
            fan_speed=rng.choice((*SPEEDS, *junk)),
            humidity_level=rng.choice((*HUMS, *junk)),
            light_sensor_level=rng.choice((*LIGHTS, *junk)),
            filter_status=rng.choice(("Good", "Medium", "Bad", None)),
            schedule_state=rng.choice(("Off", "On", None, "NotAvailable")),
            turbo_available=rng.random() < 0.5,
            device_type=device_type,
        )
        flags = {"turboMode": rng.random() < 0.5}
        if device_type == "Gemini" and status.operating_mode in (
            "AwayHome",
            "MasterSlaveFlow",
            "SlaveMasterFlow",
        ):
            continue  # a Gemini unit never reports a mode its family lacks
        request: dict[str, Any] = {}
        for key, pool in (
            ("operating_mode", (*ALL_MODES, "Turbo", "Bogus")),
            ("fan_speed", (*SPEEDS, "Night")),
            ("humidity_level", HUMS),
            ("light_sensor_level", LIGHTS),
        ):
            if rng.random() < 0.35:
                request[key] = rng.choice(pool)
        if rng.random() < 0.2:
            request["schedule_mode"] = rng.choice((True, False))
        if not request:
            continue
        coordinator, cloud = build(
            hass,
            status,
            device_type=device_type or "Diamond",
            flags=flags,
        )
        try:
            await coordinator.async_write_state(SERIAL, **request)
        except ServiceValidationError as err:
            assert err.translation_key
            assert not cloud.sent
            rejected += 1
            continue
        except HomeAssistantError as err:
            # only a value the API client itself refuses may end up here
            assert err.translation_key == "cloud_command_failed", err
            assert request.get("fan_speed") == "Night" or request.get(
                "operating_mode"
            ) in ("Turbo", "Bogus"), request
            assert not cloud.sent
            rejected += 1
            continue
        finally:
            await coordinator.async_shutdown()
        sent_count += 1
        assert len(cloud.sent) == 1
        payload = cloud.sent[0]
        bad = payload_violations(
            payload,
            device_type=device_type or "Diamond",
            before=status,
            requested={k: v for k, v in request.items() if k != "schedule_mode"},
            turbo_allowed=turbo_ok(status, flags),
        )
        assert not bad, (status, request, bad)
        settings = {k: v for k, v in request.items() if k != "schedule_mode"}
        if status.filter_status == "Bad" and settings:
            raise AssertionError(f"write under filter lock: {request}")
        if (
            status.schedule_state == "On"
            and settings
            and request.get("schedule_mode") is not False
        ):
            raise AssertionError(f"write under schedule lock: {request}")
    assert sent_count and rejected


@pytest.mark.xfail(
    strict=False,
    reason="DOUBT-WRITE-01: an automatic Turbo speed is written back unchanged "
    "even when Turbo is not permitted (the schedule path writes High)",
)
async def test_unchanged_turbo_is_not_written_back_without_permission(hass) -> None:
    """A reported automatic Turbo speed must not be written when Turbo is off."""
    status = make_status(
        operating_mode="Auto", fan_speed="Turbo", turbo_available=False
    )
    kind, payload = await attempt(
        hass, status, {"humidity_level": "Dry"}, flags={"turboMode": True}
    )
    assert kind == "sent"
    assert payload["fan_speed"] != "Turbo"


async def test_night_mode_requests_send_a_writable_speed(hass) -> None:
    """Switching to Night keeps a real speed; Night is only ever a mode."""
    status = make_status(operating_mode="Auto", fan_speed="Night")
    kind, payload = await attempt(hass, status, {"operating_mode": "Night"})
    assert kind == "sent"
    assert payload["operating_mode"] == "Night"
    assert payload["fan_speed"] in ("Low", "Medium", "High")
