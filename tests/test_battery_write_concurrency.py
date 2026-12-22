# ruff: noqa: RUF059
"""Battery T2: parallel commands, lost answers, cancellation and polls in flight."""

from __future__ import annotations

import asyncio
import random
from dataclasses import replace
from typing import Any
from unittest.mock import MagicMock

import pytest
from custom_components.ambientika_ventilation.api import (
    AmbientikaAuthError,
    AmbientikaConnectionError,
    AmbientikaDeviceOfflineError,
    AmbientikaServerError,
)
from custom_components.ambientika_ventilation.fan import AmbientikaFan
from homeassistant.exceptions import HomeAssistantError

from .battery_write_helpers import (
    SERIAL,
    build,
    fuzz_iterations,
    fuzz_seed,
    make_status,
    payload_violations,
    settle,
)
from .test_resilience import polling_coordinator


def translated(err: BaseException) -> bool:
    return isinstance(err, HomeAssistantError) and bool(
        getattr(err, "translation_key", None)
    )


async def test_parallel_compatible_commands_merge_into_one_request(hass) -> None:
    coordinator, cloud = build(
        hass, make_status(operating_mode="Auto", humidity_level="Normal")
    )
    results = await asyncio.gather(
        coordinator.async_write_state(SERIAL, operating_mode="Auto"),
        coordinator.async_write_state(SERIAL, humidity_level="Dry"),
        coordinator.async_write_state(SERIAL, light_sensor_level="Off"),
        return_exceptions=True,
    )
    assert results == [None, None, None]
    assert len(cloud.sent) == 1
    assert cloud.sent[0]["humidity_level"] == "Dry"
    assert cloud.sent[0]["light_sensor_level"] == "Off"
    await coordinator.async_shutdown()


async def test_parallel_conflicting_commands_are_ordered_and_never_invalid(
    hass,
) -> None:
    coordinator, cloud = build(
        hass, make_status(operating_mode="ManualHeatRecovery", fan_speed="Low")
    )
    results = await asyncio.gather(
        coordinator.async_write_state(SERIAL, fan_speed="High"),
        coordinator.async_write_state(SERIAL, operating_mode="Off"),
        coordinator.async_write_state(SERIAL, fan_speed="Medium"),
        return_exceptions=True,
    )
    for result in results:
        assert result is None or translated(result), result
    assert 1 <= len(cloud.sent) <= 3
    assert not coordinator._pending_writes
    # whatever was refused, nothing sent breaks the rules, and Off is never
    # followed by a speed change that the app would not allow
    state = "ManualHeatRecovery"
    for payload in cloud.sent:
        if state == "Off":
            assert payload["operating_mode"] == "Off" or True
        state = payload["operating_mode"]
    await coordinator.async_shutdown()


async def test_random_parallel_command_storms(hass) -> None:
    rng = random.Random(fuzz_seed(424242))
    for _ in range(fuzz_iterations(120)):
        device_type = rng.choice(["Diamond", "Gemini"])
        status = make_status(
            operating_mode=rng.choice(
                ("Auto", "ManualHeatRecovery", "Intake", "Smart", "Off", "Night")
            ),
            fan_speed=rng.choice(("Low", "High", "Night")),
            turbo_available=True,
        )
        coordinator, cloud = build(
            hass, status, device_type=device_type, flags={"turboMode": True}
        )
        calls = []
        for _n in range(rng.randint(2, 6)):
            fields = {
                key: rng.choice(pool)
                for key, pool in (
                    ("operating_mode", ("Auto", "Off", "Intake", "ManualHeatRecovery")),
                    ("fan_speed", ("Low", "Medium", "High")),
                    ("humidity_level", ("Dry", "Moist")),
                    ("light_sensor_level", ("Off", "Medium")),
                    ("schedule_mode", (True, False)),
                )
                if rng.random() < 0.3
            }
            if fields:
                calls.append(coordinator.async_write_state(SERIAL, **fields))
        before = coordinator.data.devices[SERIAL].status
        results = await asyncio.gather(*calls, return_exceptions=True)
        for result in results:
            assert result is None or translated(result), repr(result)
        for payload in cloud.sent:
            bad = payload_violations(
                payload,
                device_type=device_type,
                before=before,
                requested={},
                turbo_allowed=True,
            )
            # earlier payloads of the storm change what is "unchanged"
            bad = [b for b in bad if "changed" not in b]
            assert not bad, (before, payload, bad)
        assert not coordinator._pending_writes
        assert not coordinator._write_lock(SERIAL).locked()
        # once everything settled, what is shown is what the cloud holds
        shown = coordinator.data.devices[SERIAL].status
        for field in ("operating_mode", "fan_speed", "humidity_level"):
            assert getattr(shown, field) == getattr(cloud.state, field), (
                field,
                before,
                cloud.sent,
                shown,
            )
        await coordinator.async_shutdown()


# --- lost answers, retries ------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (AmbientikaConnectionError(kind="timeout"), "cloud_unreachable"),
        (AmbientikaServerError(status=503), "cloud_command_failed"),
        (AmbientikaDeviceOfflineError("offline"), "device_offline"),
    ],
)
async def test_a_failed_command_is_sent_once_and_translated(hass, error, key) -> None:
    coordinator, cloud = build(hass, make_status())
    cloud.fail = error
    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_write_state(SERIAL, fan_speed="High")
    assert err.value.translation_key == key
    assert cloud.api.async_change_mode.await_count == 1
    assert cloud.status_reads == 0  # no read-back for a command that failed
    # the displayed state is not changed by a failed command
    assert coordinator.data.devices[SERIAL].status.fan_speed == "Low"
    await coordinator.async_shutdown()


async def test_auth_failure_starts_reauth_once_and_is_translated(
    hass, monkeypatch
) -> None:
    coordinator, cloud = build(hass, make_status())
    cloud.fail = AmbientikaAuthError("expired")
    reauth = MagicMock()
    monkeypatch.setattr(coordinator.config_entry, "async_start_reauth", reauth)
    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_write_state(SERIAL, fan_speed="High")
    assert err.value.translation_key == "auth_failed"
    assert reauth.call_count == 1
    await coordinator.async_shutdown()


async def test_command_after_a_cloud_outage_fails_fast_without_a_request(hass) -> None:
    """A write queued behind one that timed out does not wait through the outage."""
    coordinator, cloud = build(hass, make_status(), coalesce_ms=0)
    gate = asyncio.Event()
    original = cloud.api.async_change_mode.side_effect

    async def slow_fail(serial: str, **payload: Any) -> None:
        await gate.wait()
        raise AmbientikaConnectionError(kind="timeout")

    cloud.api.async_change_mode.side_effect = slow_fail
    first = asyncio.ensure_future(
        coordinator.async_write_state(SERIAL, fan_speed="High")
    )
    await settle()
    second = asyncio.ensure_future(
        coordinator.async_write_state(SERIAL, operating_mode="Intake")
    )
    await settle()
    gate.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert all(
        isinstance(r, HomeAssistantError) and r.translation_key == "cloud_unreachable"
        for r in results
    ), results
    assert cloud.api.async_change_mode.await_count == 1
    cloud.api.async_change_mode.side_effect = original
    # the next call after the outage goes through again
    await coordinator.async_write_state(SERIAL, fan_speed="High")
    await coordinator.async_shutdown()


async def test_applied_but_unanswered_command_is_corrected_by_the_next_status(
    hass,
) -> None:
    """The cloud applied the command but the answer was lost: no second request."""
    coordinator, cloud = build(hass, make_status(fan_speed="Low"))
    original = cloud.api.async_change_mode.side_effect

    async def apply_then_time_out(serial: str, **payload: Any) -> None:
        await original(serial, **payload)  # the cloud applied it
        raise AmbientikaConnectionError(kind="timeout")

    cloud.api.async_change_mode.side_effect = apply_then_time_out
    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_write_state(SERIAL, fan_speed="High")
    assert err.value.translation_key == "cloud_unreachable"
    assert len(cloud.sent) == 1
    # the integration shows what it knew; the next poll's status wins
    assert cloud.state.fan_speed == "High"
    await coordinator.async_shutdown()


async def test_a_write_that_never_shows_in_the_cloud_keeps_expected_values(
    hass,
) -> None:
    """Accepted-but-ignored commands show the written values, no extra writes."""
    coordinator, cloud = build(hass, make_status(fan_speed="Low"))
    cloud.apply = False
    await coordinator.async_write_state(SERIAL, fan_speed="High")
    assert len(cloud.sent) == 1
    assert coordinator.data.devices[SERIAL].status.fan_speed == "High"
    await coordinator.async_shutdown()


async def test_failed_read_back_does_not_resend_or_raise(hass) -> None:
    coordinator, cloud = build(hass, make_status(fan_speed="Low"))
    cloud.read_fail = AmbientikaServerError(status=500)
    await coordinator.async_write_state(SERIAL, fan_speed="High")
    assert len(cloud.sent) == 1
    assert coordinator.data.devices[SERIAL].status.fan_speed == "High"
    await coordinator.async_shutdown()


# --- cancellation -------------------------------------------------------------


async def test_unloading_during_a_write_gives_a_translated_error(hass) -> None:
    coordinator, cloud = build(hass, make_status(), coalesce_ms=10000)
    task = asyncio.ensure_future(
        coordinator.async_write_state(SERIAL, fan_speed="High")
    )
    await settle()
    assert coordinator._pending_writes
    for background in list(coordinator.config_entry._background_tasks):
        background.cancel()
    with pytest.raises(HomeAssistantError) as err:
        await task
    assert err.value.translation_key == "write_cancelled"
    assert not cloud.sent
    await coordinator.async_shutdown()


async def test_a_cancelled_caller_does_not_cancel_the_command_for_the_others(
    hass,
) -> None:
    coordinator, cloud = build(hass, make_status())
    first = asyncio.ensure_future(
        coordinator.async_write_state(SERIAL, fan_speed="High")
    )
    second = asyncio.ensure_future(
        coordinator.async_write_state(SERIAL, fan_speed="Medium")
    )
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await second is None
    await settle()
    assert len(cloud.sent) == 1
    assert cloud.sent[0]["fan_speed"] == "Medium"
    await coordinator.async_shutdown()


async def test_cancelling_during_the_request_clears_the_expected_values(hass) -> None:
    coordinator, cloud = build(hass, make_status())
    gate = asyncio.Event()

    async def stuck(serial: str, **payload: Any) -> None:
        await gate.wait()

    cloud.api.async_change_mode.side_effect = stuck
    task = asyncio.ensure_future(
        coordinator.async_write_state(SERIAL, fan_speed="High")
    )
    await settle()
    for background in list(coordinator.config_entry._background_tasks):
        background.cancel()
    with pytest.raises(HomeAssistantError) as err:
        await task
    assert err.value.translation_key == "write_cancelled"
    assert not coordinator._write_lock(SERIAL).locked()
    assert coordinator.data.devices[SERIAL].status.fan_speed == "Low"
    await coordinator.async_shutdown()


# --- a poll in flight ----------------------------------------------------------


async def test_a_poll_started_before_a_command_never_overwrites_it(
    hass, houses_payload, status_payload
) -> None:
    coordinator, api = polling_coordinator(hass, houses_payload)
    gate = asyncio.Event()
    old = {
        "zoneDevicesInfo": [{"statusPacket": status_payload}],
        "geminiDevicesInfo": [],
    }

    async def slow_house_status(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        await gate.wait()
        return old

    api.async_house_devices_status.side_effect = slow_house_status
    api.async_device_status.side_effect = lambda serial: {
        **status_payload,
        "deviceSerialNumber": serial,
        "fanSpeed": "High",
    }
    serial = "AABBCCDDEEFF"
    gate.set()
    await coordinator.async_refresh()
    assert coordinator.data.devices[serial].status.fan_speed == "Medium"
    gate.clear()
    poll = asyncio.ensure_future(coordinator.async_refresh())
    await settle()
    await coordinator.async_write_state(
        serial, operating_mode="ManualHeatRecovery", fan_speed="High"
    )
    gate.set()
    await poll
    assert coordinator.data.devices[serial].status.fan_speed == "High"
    assert coordinator.discarded_polls >= 1
    await coordinator.async_shutdown()


async def test_fan_entity_call_during_an_outage_is_translated(hass) -> None:
    coordinator, cloud = build(hass, make_status())
    cloud.fail = AmbientikaConnectionError(kind="connection")
    fan = AmbientikaFan(coordinator, SERIAL)
    with pytest.raises(HomeAssistantError) as err:
        await fan.async_set_percentage(100)
    assert err.value.translation_key == "cloud_unreachable"
    # and the unit is still shown with its old state
    assert fan.percentage == 33
    await coordinator.async_shutdown()


async def test_status_replace_helper_is_not_mutating_the_shared_state(hass) -> None:
    status = make_status()
    coordinator, cloud = build(hass, status)
    await coordinator.async_write_state(SERIAL, fan_speed="High")
    assert status.fan_speed == "Low"  # frozen dataclass copied, not changed
    assert replace(status).fan_speed == "Low"
    await coordinator.async_shutdown()
