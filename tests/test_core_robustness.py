"""Tests of the core robustness fixes (unexpected errors, timers, pruning, tokens)."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from aiohttp import ClientSession
from custom_components.ambientika_ventilation import (
    ensure_unique_id,
    make_evaluate_hub,
)
from custom_components.ambientika_ventilation.analytics_manager import (
    TICK_SKIP_AFTER_REFRESH,
    AmbientikaAnalytics,
)
from custom_components.ambientika_ventilation.api import (
    AmbientikaApiClient,
    AmbientikaAuthError,
    AmbientikaServerError,
)
from custom_components.ambientika_ventilation.const import DOMAIN, LOGIN_REJECTED_PAUSE
from custom_components.ambientika_ventilation.coordinator import AmbientikaCoordinator
from custom_components.ambientika_ventilation.models import is_controllable_device
from homeassistant.exceptions import ConfigEntryError, HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed

from .ha_testing import MockConfigEntry
from .hub_helpers import HOUSE, MASTER, SLAVE, cloud, device, local, make_hub
from .test_api import BASE_URL, FakeResponse, future_expiry
from .test_coordinator_fixes import make
from .test_coordinator_robustness import batch
from .test_offline_readback import OFF_STATUS
from .test_resilience import MASTER as WRITE_UNIT
from .test_resilience import write_coordinator

API = "custom_components.ambientika_ventilation.api"
COORDINATOR = "custom_components.ambientika_ventilation.coordinator"


def unexpected_errors(caplog) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.getMessage().startswith("Ambientika poll failed unexpectedly")
        and record.levelno >= logging.ERROR
    ]


async def test_an_unexpected_poll_exception_is_a_counted_failure(
    hass, houses_payload, status_payload, caplog
) -> None:
    """A bug-like exception becomes UpdateFailed, is counted and logged once."""
    coordinator, api = make(hass, houses_payload, availability_failure_threshold=1)
    api.async_house_devices_status.return_value = batch(status_payload)
    broken = MagicMock(side_effect=KeyError("boom"))
    coordinator._filter_readings = broken

    with caplog.at_level(logging.DEBUG):
        for expected in (1, 2, 3):
            await coordinator.async_refresh()
            assert isinstance(coordinator.last_exception, UpdateFailed)
            assert coordinator.consecutive_failures == expected

    errors = unexpected_errors(caplog)
    assert len(errors) == 1
    assert errors[0].exc_info is not None
    assert api.metrics.error_kinds["unexpected"] == 3
    assert coordinator.last_failure_causes == ("unexpected: KeyError",)

    del coordinator._filter_readings
    await coordinator.async_refresh()
    assert coordinator.last_update_success is True
    assert coordinator.consecutive_failures == 0

    coordinator._filter_readings = broken
    caplog.clear()
    await coordinator.async_refresh()
    assert len(unexpected_errors(caplog)) == 1


def test_the_hub_timer_contains_exceptions(caplog) -> None:
    """A failing hub evaluation is logged once, and the local check still runs."""
    hub = MagicMock()
    local = MagicMock()
    hub.evaluate.side_effect = RuntimeError("boom")
    tick = make_evaluate_hub(hub, local)

    with caplog.at_level(logging.DEBUG):
        for _ in range(3):
            tick(datetime.now(UTC))

    assert local.check.call_count == 3
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert errors[0].exc_info is not None

    hub.evaluate.side_effect = None
    local.check.side_effect = ValueError("bad")
    caplog.clear()
    tick(datetime.now(UTC))
    tick(datetime.now(UTC))
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1


def test_the_hub_forgets_the_local_state_of_zones_that_left() -> None:
    hub, clock = make_hub()
    hub.update_cloud(cloud(device(MASTER, zone=1), device(SLAVE, zone=2)))
    hub.update_local(local(clock, zone=1))
    hub.update_local(local(clock, zone=2))
    assert hub.local_state(HOUSE, 2) is not None

    hub.update_cloud(cloud(device(MASTER, zone=1)))

    assert hub.local_state(HOUSE, 2) is None
    assert (HOUSE, 2) not in hub._streak
    assert hub.local_state(HOUSE, 1) is not None
    assert (HOUSE, 1) in hub._streak


async def test_forgetting_units_prunes_the_remaining_per_unit_entries(
    hass, houses_payload
) -> None:
    coordinator, _api = make(hass, houses_payload)
    serials = set(coordinator._known_devices)
    gone = sorted(serials)[0]
    kept = {s: coordinator._known_devices[s] for s in serials if s != gone}
    old = coordinator._known_devices[gone]
    coordinator._mode_before_off[gone] = "Auto"
    coordinator._rename_locks[("device", old.device_id)] = asyncio.Lock()
    coordinator._rename_locks[("zone", old.zone_id)] = asyncio.Lock()
    busy = asyncio.Lock()
    await busy.acquire()
    coordinator._rename_locks[("device", 999_999)] = busy
    still_used = next(iter(kept.values()))
    coordinator._rename_locks[("house", still_used.house_id)] = asyncio.Lock()

    coordinator._known_devices = kept
    coordinator._forget_units({gone})

    assert gone not in coordinator._mode_before_off
    assert ("device", old.device_id) not in coordinator._rename_locks
    assert ("zone", old.zone_id) not in coordinator._rename_locks or any(
        d.zone_id == old.zone_id for d in kept.values()
    )
    assert ("device", 999_999) in coordinator._rename_locks  # still in use
    assert ("house", still_used.house_id) in coordinator._rename_locks


# --- token refresh inside the pre-expiry margin ----------------------------


def routed_client(routes, *, expires_in: timedelta, password: str | None = "pw"):
    """Return a client whose answers are chosen by path; routes map to lists."""
    calls: list[str] = []

    async def request(method: str, url: str, **kwargs: Any) -> FakeResponse:
        path = url.removeprefix(BASE_URL)
        calls.append(path)
        answers = routes[path]
        return answers.pop(0) if len(answers) > 1 else answers[0]

    session = MagicMock(spec=ClientSession)
    session.request = AsyncMock(side_effect=request)
    client = AmbientikaApiClient(
        cast(ClientSession, session),
        BASE_URL,
        "user@example.com",
        password,
        token="old",
        user_id=1,
        expires_at=(datetime.now(UTC) + expires_in).isoformat(),
    )
    return client, calls


RENEWED = {"userId": 1, "token": "renewed", "validTo": future_expiry()}


async def test_a_failing_refresh_keeps_the_still_valid_token() -> None:
    client, calls = routed_client(
        {
            "/Users/refresh-token": [FakeResponse(503)],
            "/House/houses-info": [FakeResponse(200, [])],
        },
        expires_in=timedelta(minutes=2),
    )
    with patch(f"{API}.asyncio.sleep", new=AsyncMock()):
        assert await client.async_houses_info() == []
        refreshes = calls.count("/Users/refresh-token")
        assert refreshes >= 1
        # Within the pause the refresh is not tried again, requests still work.
        assert await client.async_houses_info() == []
        assert calls.count("/Users/refresh-token") == refreshes
        assert "/Users/authenticate" not in calls

        # After the pause it is retried and succeeds.
        client._refresh_retry_at = 0.0
        client._session.request.side_effect = None
        answers = {
            "/Users/refresh-token": FakeResponse(200, RENEWED),
            "/House/houses-info": FakeResponse(200, []),
        }

        async def request(method: str, url: str, **kwargs: Any) -> FakeResponse:
            return answers[url.removeprefix(BASE_URL)]

        client._session.request.side_effect = request
        assert await client.async_houses_info() == []
    assert client._token == "renewed"
    assert client._refresh_failures == 0


async def test_a_failing_refresh_of_an_expired_token_fails_the_request() -> None:
    client, _calls = routed_client(
        {"/Users/refresh-token": [FakeResponse(503)]},
        expires_in=timedelta(minutes=-1),
    )
    with (
        patch(f"{API}.asyncio.sleep", new=AsyncMock()),
        pytest.raises(AmbientikaServerError),
    ):
        await client.async_houses_info()


async def test_a_rejected_refresh_still_falls_back_to_the_login() -> None:
    client, calls = routed_client(
        {
            "/Users/refresh-token": [FakeResponse(401)],
            "/Users/authenticate": [
                FakeResponse(
                    200, {"id": 1, "jwtToken": "new", "expiresAt": future_expiry()}
                )
            ],
            "/House/houses-info": [FakeResponse(200, [])],
        },
        expires_in=timedelta(minutes=2),
    )
    assert await client.async_houses_info() == []
    assert "/Users/authenticate" in calls


# --- a write whose task is cancelled by a reload ---------------------------


async def test_a_write_on_the_wire_tells_its_caller_about_the_reload(
    hass, houses_payload
) -> None:
    coordinator, api = write_coordinator(hass, OFF_STATUS)
    started = asyncio.Event()

    async def hang(*_args: Any, **_kwargs: Any) -> None:
        started.set()
        await asyncio.Event().wait()

    api.async_change_mode.side_effect = hang
    caller = asyncio.ensure_future(
        coordinator.async_write_state(WRITE_UNIT, operating_mode="Auto")
    )
    await asyncio.wait_for(started.wait(), 5)
    for task in list(coordinator.config_entry._background_tasks):
        task.cancel()  # what the unload of the entry does

    with pytest.raises(HomeAssistantError) as error:
        await asyncio.wait_for(caller, 5)
    assert error.value.translation_key == "write_cancelled"


async def test_a_cancelled_caller_still_gets_its_own_cancellation(hass) -> None:
    coordinator, api = write_coordinator(hass, OFF_STATUS)
    started = asyncio.Event()

    async def slow(*_args: Any, **_kwargs: Any) -> None:
        started.set()
        await asyncio.sleep(0.05)

    api.async_change_mode.side_effect = slow
    caller = asyncio.ensure_future(
        coordinator.async_write_state(WRITE_UNIT, operating_mode="Auto")
    )
    await asyncio.wait_for(started.wait(), 5)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    await asyncio.sleep(0.1)
    api.async_change_mode.assert_awaited_once()  # the command itself went on


# --- schedule reads outside the status budget -------------------------------


def schedule_coordinator(hass, houses_payload, status_payload):
    coordinator, api = make(hass, houses_payload, flags={"weeklyScheduler": True})
    api.async_house_devices_status.return_value = batch(status_payload)
    return coordinator, api


async def test_a_slow_schedule_read_does_not_fail_the_status_poll(
    hass, houses_payload, status_payload
) -> None:
    coordinator, api = schedule_coordinator(hass, houses_payload, status_payload)

    async def hang(_device_id: int) -> dict[str, Any]:
        await asyncio.Event().wait()
        return {}

    api.async_schedule.side_effect = hang
    with (
        patch(f"{COORDINATOR}.SCHEDULE_READ_BUDGET", 0.05),
        patch.object(
            AmbientikaCoordinator,
            "cycle_budget",
            new_callable=PropertyMock,
            return_value=0.5,
        ),
    ):
        await coordinator.async_refresh()

    assert coordinator.last_update_success is True
    assert coordinator.consecutive_failures == 0
    assert coordinator.data.devices  # the statuses were kept
    assert coordinator._schedule_due  # the unread schedules stay due


async def test_schedules_are_read_in_slices_and_completed_reads_are_kept(
    hass, houses_payload, status_payload
) -> None:
    coordinator, api = schedule_coordinator(hass, houses_payload, status_payload)
    await coordinator.async_refresh()
    serials = [
        serial
        for serial, device in coordinator._known_devices.items()
        if device.device_id is not None and is_controllable_device(device)
    ]
    assert serials
    coordinator._schedules.clear()
    coordinator._schedule_read_at.clear()
    api.async_schedule.reset_mock()

    calls = 0

    async def read(_device_id: int) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"id": 5, "timeSlots": []}
        raise AmbientikaServerError(status=503)

    api.async_schedule.side_effect = read
    for serial in serials:
        coordinator._schedule_due.add(serial)
    with patch(f"{COORDINATOR}.SCHEDULE_READS_PER_POLL", 1):
        await coordinator.async_refresh()

    assert calls == 1  # one slice per poll
    assert coordinator.last_update_success is True
    assert len(coordinator._schedules) == 1  # the completed read is kept
    # Everything not read yet stays due for the next poll.
    assert set(serials) - set(coordinator._schedules) <= coordinator._schedule_due


# --- analytics: no second full refresh right after the poll -----------------


async def test_the_tick_skips_a_full_refresh_right_after_the_poll(
    hass, houses_payload
) -> None:
    analytics = AmbientikaAnalytics.__new__(AmbientikaAnalytics)
    now = [100.0]
    analytics._clock = lambda: now[0]
    analytics.engine = MagicMock(serials=())
    analytics._pending = {}
    analytics._wall_clock = lambda: datetime.now(UTC)
    analytics._tick_day = None
    analytics._values = {}
    analytics._active = True
    analytics._full_refresh_at = 95.0
    analytics.refresh = MagicMock()

    analytics._on_tick(datetime.now(UTC))
    analytics.refresh.assert_not_called()  # a poll refreshed 5 s ago

    now[0] = 95.0 + TICK_SKIP_AFTER_REFRESH + 1
    analytics._on_tick(datetime.now(UTC))
    analytics.refresh.assert_called_once_with()

    analytics.refresh.reset_mock()
    analytics._active = False
    analytics._on_tick(datetime.now(UTC))
    analytics.refresh.assert_not_called()


# --- legacy entries without a unique id -------------------------------------


def legacy_entry(hass, user_id: object = 42, **kwargs: Any) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"username": "user@example.com", "user_id": user_id},
        **kwargs,
    )
    entry.add_to_hass(hass)
    return entry


async def test_a_legacy_entry_gets_its_unique_id_at_setup(hass) -> None:
    entry = legacy_entry(hass)
    assert entry.unique_id is None

    ensure_unique_id(hass, entry)

    assert entry.unique_id == f"{DOMAIN}_42"


async def test_a_second_entry_for_the_same_account_is_refused(hass) -> None:
    first = legacy_entry(hass, title="First")
    ensure_unique_id(hass, first)
    second = legacy_entry(hass, title="Second")

    with pytest.raises(ConfigEntryError) as error:
        ensure_unique_id(hass, second)

    assert error.value.translation_key == "duplicate_account"
    assert second.unique_id is None
    # The first entry is not its own duplicate.
    ensure_unique_id(hass, first)


@pytest.mark.parametrize("user_id", [None, "42", 0, -1, True])
async def test_an_unusable_stored_user_id_leaves_the_entry_alone(hass, user_id) -> None:
    entry = legacy_entry(hass, user_id)
    ensure_unique_id(hass, entry)
    assert entry.unique_id is None


# --- the vendor integration signs in next to this one -----------------------


def invalidated_client(
    *, login_answers: list[FakeResponse]
) -> tuple[AmbientikaApiClient, dict[str, int]]:
    """Return a client whose old token was invalidated by another sign-in."""
    counts = {"login": 0, "ok": 0, "rejected": 0}
    logins = list(login_answers)

    async def request(method: str, url: str, **kwargs: Any) -> FakeResponse:
        path = url.removeprefix(BASE_URL)
        if path == "/Users/authenticate":
            counts["login"] += 1
            return logins.pop(0) if len(logins) > 1 else logins[0]
        if kwargs["headers"].get("Authorization") == "Bearer old":
            counts["rejected"] += 1
            return FakeResponse(401)
        counts["ok"] += 1
        return FakeResponse(200, [])

    session = MagicMock(spec=ClientSession)
    session.request = AsyncMock(side_effect=request)
    client = AmbientikaApiClient(
        cast(ClientSession, session),
        BASE_URL,
        "user@example.com",
        "pw",
        token="old",
        user_id=1,
        expires_at=future_expiry(),
    )
    return client, counts


NEW_LOGIN = FakeResponse(
    200, {"id": 1, "jwtToken": "new", "expiresAt": future_expiry()}
)


async def test_a_token_invalidated_by_another_sign_in_is_replaced_once() -> None:
    """Requests rejected together share one login and all succeed."""
    client, counts = invalidated_client(login_answers=[NEW_LOGIN])

    results = await asyncio.gather(*(client.async_houses_info() for _ in range(6)))

    assert results == [[]] * 6
    assert counts["login"] == 1
    assert counts["ok"] == 6


async def test_a_refused_login_is_paused_and_tried_again_afterwards() -> None:
    """No login storm while refused; the next attempt after the pause works."""
    client, counts = invalidated_client(
        login_answers=[FakeResponse(401, {"message": "busy"}), NEW_LOGIN]
    )

    outcomes = await asyncio.gather(
        *(client.async_houses_info() for _ in range(5)), return_exceptions=True
    )
    assert all(isinstance(item, AmbientikaAuthError) for item in outcomes)
    assert counts["login"] == 1  # the refusal is not repeated by the others

    # Still inside the pause: nothing is sent to the login endpoint.
    with pytest.raises(AmbientikaAuthError):
        await client.async_houses_info()
    assert counts["login"] == 1

    # After the pause the sign-in works again and requests recover.
    client._login_rejected_at = time.monotonic() - LOGIN_REJECTED_PAUSE - 1
    assert await client.async_houses_info() == []
    assert counts["login"] == 2
    assert client._login_rejected_at is None
