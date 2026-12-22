"""Battery T1: the cloud client against a simulated cloud (tokens, faults, fuzz)."""

from __future__ import annotations

import asyncio
import json
import random
import types
from datetime import timedelta

import pytest
from custom_components.ambientika_ventilation import api as api_module
from custom_components.ambientika_ventilation.api import (
    AmbientikaApiError,
    AmbientikaAuthError,
    AmbientikaConnectionError,
    AmbientikaForbiddenError,
    AmbientikaNotFoundError,
    AmbientikaRateLimitError,
    AmbientikaResponseError,
    AmbientikaServerError,
    _retry_after,
    describe_error,
)
from custom_components.ambientika_ventilation.const import MAX_CONCURRENT_REQUESTS

from .battery_cloud_helpers import (
    MASTER,
    PASSWORD,
    CloudSim,
    FakeResponse,
    VirtualClock,
    iterations,
    make_client,
    virtual_time,
)


@pytest.fixture
def clock():
    with virtual_time(VirtualClock()) as vclock:
        yield vclock


@pytest.fixture
def sim(clock):
    cloud = CloudSim(clock)
    cloud.add_unit(10, MASTER, device_id=1)
    return cloud


READS = (
    ("async_houses_info", ()),
    ("async_houses", ()),
    ("async_feature_flags", ()),
    ("async_house_devices_status", (10,)),
    ("async_device_status", (MASTER,)),
    ("async_schedule", (1,)),
)


# --- token lifecycle ---------------------------------------------------------------


async def test_expired_token_is_refreshed_once_before_the_request(sim, clock) -> None:
    client = make_client(sim)
    client._expires_at = (clock.wall - timedelta(hours=1)).isoformat()

    await client.async_houses_info()

    assert sim.refreshes == 1
    assert sim.logins == 0
    assert sim.count("houses-info") == 1


async def test_parallel_requests_share_one_refresh(sim, clock) -> None:
    client = make_client(sim)
    client._expires_at = (clock.wall + timedelta(minutes=1)).isoformat()

    await asyncio.gather(*(client.async_houses_info() for _ in range(12)))

    assert sim.refreshes == 1
    assert sim.logins == 0


async def test_refresh_rejected_falls_back_to_login(sim, clock) -> None:
    client = make_client(sim)
    client._expires_at = (clock.wall - timedelta(minutes=1)).isoformat()
    sim.refresh_fault = "401"

    await client.async_houses_info()

    assert sim.logins == 1
    assert sim.count("houses-info") == 1


async def test_refresh_outage_with_valid_token_does_not_storm(sim, clock) -> None:
    """A failing refresh of a still valid token is retried with a growing pause."""
    client = make_client(sim)
    client._expires_at = (clock.wall + timedelta(minutes=3)).isoformat()
    sim.refresh_fault = "503"

    for _ in range(60):  # one request every 10 s for 10 minutes... until expiry
        clock.advance(2)
        await client.async_houses_info()

    assert sim.count("houses-info") == 60
    # 120 s of requests: the refresh is tried at 15, 30, 60 s pauses at most.
    assert sim.refreshes <= 5 * api_module.DEFAULT_ATTEMPTS, sim.refreshes
    assert sim.logins == 0


async def test_refresh_outage_after_expiry_raises_api_error(sim, clock) -> None:
    client = make_client(sim)
    client._expires_at = (clock.wall - timedelta(minutes=3)).isoformat()
    sim.refresh_fault = "503"

    with pytest.raises(AmbientikaApiError):
        await client.async_houses_info()
    assert sim.count("houses-info") == 0


async def test_token_revoked_during_parallel_poll_logs_in_once(sim) -> None:
    client = make_client(sim)
    sim.invalidate_tokens()

    results = await asyncio.gather(
        *(client.async_houses_info() for _ in range(20)), return_exceptions=True
    )

    assert all(isinstance(result, list) for result in results), results
    assert sim.logins == 1


async def test_wrong_password_logs_in_at_most_once_per_pause(sim, clock) -> None:
    client = make_client(sim)
    sim.invalidate_tokens()
    sim.password = "changed"

    results = await asyncio.gather(
        *(client.async_houses_info() for _ in range(20)), return_exceptions=True
    )
    assert all(isinstance(r, AmbientikaAuthError) for r in results), results
    assert sim.logins == 1

    for _ in range(10):
        with pytest.raises(AmbientikaAuthError):
            await client.async_houses_info()
    assert sim.logins == 1  # still inside the pause

    clock.advance(31)
    with pytest.raises(AmbientikaAuthError):
        await client.async_houses_info()
    assert sim.logins == 2


async def test_password_fixed_after_rejection_recovers(sim, clock) -> None:
    client = make_client(sim)
    sim.invalidate_tokens()
    sim.password = "changed"
    with pytest.raises(AmbientikaAuthError):
        await client.async_houses_info()
    sim.password = PASSWORD
    clock.advance(31)
    assert await client.async_houses_info()


async def test_token_only_account_never_logs_in(sim) -> None:
    client = make_client(sim, password=None)
    sim.invalidate_tokens()

    with pytest.raises(AmbientikaAuthError):
        await client.async_houses_info()
    assert sim.logins == 0


async def test_command_after_revoked_token_is_sent_exactly_once(sim) -> None:
    """A 401 on a command re-logs in and sends the command once with the new token."""
    client = make_client(sim)
    sim.invalidate_tokens()

    await client.async_change_mode(
        MASTER,
        operating_mode="Auto",
        fan_speed="Low",
        humidity_level="Normal",
        light_sensor_level="Low",
    )

    assert sim.logins == 1
    assert len(sim.commands) == 1  # applied by the cloud exactly once
    assert sim.count("change-mode") == 2  # the rejected attempt and the retry


async def test_renew_if_due_runs_once_for_parallel_callers(sim, clock) -> None:
    client = make_client(sim)
    client._expires_at = (clock.wall + timedelta(days=5)).isoformat()

    results = await asyncio.gather(
        *(client.async_renew_token_if_due(timedelta(days=30)) for _ in range(8))
    )

    assert sorted(results) == [False] * 7 + [True]
    assert sim.refreshes == 1


async def test_renew_if_due_with_server_error_is_an_api_error(sim, clock) -> None:
    client = make_client(sim)
    client._expires_at = (clock.wall + timedelta(days=5)).isoformat()
    sim.refresh_fault = "503"

    with pytest.raises(AmbientikaApiError):
        await client.async_renew_token_if_due(timedelta(days=30))
    # the working token is kept
    assert await client.async_houses_info()


@pytest.mark.parametrize(
    "stamp",
    [None, "", "garbage", "0000-00-00", "2026-13-45T00:00:00", 5, [], {}, "9" * 40],
)
async def test_login_with_odd_expiry_gets_a_conservative_expiry(
    sim, stamp, clock
) -> None:
    client = make_client(sim, token=False)
    original = sim._serve

    def serve(method, path, params, body, headers):
        if path == "/Users/authenticate":
            sim.logins += 1
            return FakeResponse(200, {"id": 42, "jwtToken": "t-1", "expiresAt": stamp})
        return original(method, path, params, body, headers)

    sim._serve = serve  # type: ignore[method-assign]
    token = await client.async_authenticate()

    assert token.token == "t-1"
    # a usable timestamp that is not already in the past
    assert api_module._expires_within(token.expires_at, timedelta(0)) is False


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        "ok",
        {},
        {"jwtToken": ""},
        {"jwtToken": "t", "id": True},
        {"jwtToken": "t", "id": "42"},
        {"jwtToken": 5, "id": 42},
        {"id": 42},
    ],
)
async def test_malformed_login_answers_are_response_errors(sim, body) -> None:
    client = make_client(sim, token=False)
    sim.one_shot.append(("/Users/authenticate", FakeResponse(200, body)))

    with pytest.raises(AmbientikaResponseError) as caught:
        await client.async_authenticate()
    assert not isinstance(caught.value, AmbientikaAuthError)


async def test_login_400_is_never_invalid_credentials(sim) -> None:
    client = make_client(sim, token=False)
    sim.one_shot.append(("/Users/authenticate", FakeResponse(400, {"message": "bad"})))

    with pytest.raises(AmbientikaResponseError) as caught:
        await client.async_authenticate()
    assert not isinstance(caught.value, AmbientikaAuthError)
    # and it does not start the login pause
    assert client._login_rejected_at is None


# --- HTTP status matrix ---------------------------------------------------------------

EXPECTED = {
    401: AmbientikaAuthError,
    403: AmbientikaForbiddenError,
    404: AmbientikaNotFoundError,
    429: AmbientikaRateLimitError,
}


@pytest.mark.parametrize(
    "code",
    [
        301,
        302,
        307,
        400,
        401,
        402,
        403,
        404,
        405,
        406,
        408,
        409,
        410,
        418,
        422,
        429,
        500,
        502,
        503,
        599,
    ],
)
async def test_status_matrix_only_raises_api_errors(sim, code) -> None:
    """Every status of every read endpoint ends in a typed, classified error."""
    sim.global_fault = f"status:{code}"
    for name, args in READS:
        client = make_client(sim)
        sim.log.clear()
        with pytest.raises(AmbientikaApiError) as caught:
            await getattr(client, name)(*args)
        error = caught.value
        assert error.status == code, (name, code, error)
        if code in EXPECTED:
            assert isinstance(error, EXPECTED[code]), (name, code, error)
        elif code >= 500:
            assert isinstance(error, AmbientikaServerError)
        else:
            assert not isinstance(error, AmbientikaAuthError | AmbientikaServerError)
        assert len(sim.log) <= 2 * api_module.DEFAULT_ATTEMPTS + 1


@pytest.mark.parametrize("name_args", READS, ids=[r[0] for r in READS])
async def test_poll_reads_make_exactly_one_attempt_per_failure(sim, name_args) -> None:
    name, args = name_args
    client = make_client(sim)
    for fault in ("timeout", "connection", "503", "429", "html_503"):
        sim.endpoint_faults = {}
        sim.global_fault = fault
        before = len(sim.log)
        with pytest.raises(AmbientikaApiError):
            await getattr(client, name)(*args)
        polled = name in (
            "async_house_devices_status",
            "async_device_status",
            "async_schedule",
        )
        attempts = len(sim.log) - before
        assert attempts == (1 if polled else api_module.DEFAULT_ATTEMPTS), (
            name,
            fault,
            attempts,
        )


async def test_redirects_are_never_followed(sim) -> None:
    client = make_client(sim)
    await client.async_houses_info()
    assert all(k.get("allow_redirects") is False for k in sim.kwargs_log)

    sim.one_shot.append(
        ("*", FakeResponse(302, None, {"Location": "https://evil.test/"}))
    )
    with pytest.raises(AmbientikaResponseError):
        await client.async_houses_info()


# --- timing, cancellation, concurrency ------------------------------------------------


async def test_hanging_responses_time_out_and_free_the_slots(sim, monkeypatch) -> None:
    monkeypatch.setattr(api_module, "REQUEST_TIMEOUT", 0.05)
    client = make_client(sim)
    hang = asyncio.Event()

    async def hanging(*_a, **_k):
        await hang.wait()

    real = sim.request
    sim.request = hanging  # type: ignore[method-assign]
    client._session.request = hanging
    results = await asyncio.gather(
        *(client.async_device_status(MASTER) for _ in range(9)),
        return_exceptions=True,
    )
    assert all(isinstance(r, AmbientikaConnectionError) for r in results)
    assert all(r.kind == "timeout" for r in results)
    assert client._semaphore._value == MAX_CONCURRENT_REQUESTS  # type: ignore[attr-defined]

    client._session.request = real
    assert await client.async_device_status(MASTER)


async def test_cancelled_requests_release_their_slot(sim) -> None:
    client = make_client(sim)
    gate = asyncio.Event()
    entered = 0

    async def slow(*_a, **_k):
        nonlocal entered
        entered += 1
        await gate.wait()
        return FakeResponse(200, {})

    real = client._session.request
    client._session.request = slow
    tasks = [
        asyncio.ensure_future(client.async_device_status(MASTER)) for _ in range(8)
    ]
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert entered == MAX_CONCURRENT_REQUESTS
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)

    client._session.request = real
    assert client._semaphore._value == MAX_CONCURRENT_REQUESTS  # type: ignore[attr-defined]
    assert await client.async_device_status(MASTER)


async def test_commands_do_not_queue_behind_hanging_polls(sim) -> None:
    client = make_client(sim)
    gate = asyncio.Event()
    real = client._session.request

    async def selective(method, url, **kwargs):
        if "device-status" in url:
            await gate.wait()
        return await real(method, url, **kwargs)

    client._session.request = selective
    polls = [
        asyncio.ensure_future(client.async_device_status(MASTER)) for _ in range(6)
    ]
    await asyncio.sleep(0)
    await asyncio.wait_for(client.async_reset_filter(MASTER), 2)
    gate.set()
    await asyncio.gather(*polls, return_exceptions=True)


async def test_never_more_than_three_requests_in_flight(sim) -> None:
    client = make_client(sim)
    current = 0
    peak = 0
    real = client._session.request

    async def counted(method, url, **kwargs):
        nonlocal current, peak
        current += 1
        peak = max(peak, current)
        try:
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return await real(method, url, **kwargs)
        finally:
            current -= 1

    client._session.request = counted
    await asyncio.gather(*(client.async_house_devices_status(10) for _ in range(25)))
    assert peak <= MAX_CONCURRENT_REQUESTS


# --- Retry-After and backoff ----------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "0",
        "-5",
        "nan",
        "NaN",
        "inf",
        "-inf",
        "1e999",
        " 7 ",
        "5.5",
        "",
        "soon",
        "Wed, 21 Oct 2015 07:28:00 GMT",
        "\u0665",
        "1_0",
        "0x10",
        "9" * 400,
    ],
)
def test_retry_after_is_always_a_bounded_finite_pause(value) -> None:
    response = types.SimpleNamespace(headers={"Retry-After": value})

    pause = _retry_after(response, 0)  # type: ignore[arg-type]
    assert isinstance(pause, float)
    assert 0.0 <= pause <= 15.0


async def test_a_command_never_waits_longer_than_a_bounded_time(sim, clock) -> None:
    """Three attempts with the worst allowed Retry-After stay under a minute."""
    client = make_client(sim)
    sim.global_fault = "429"
    sim.one_shot.extend(
        [("*", FakeResponse(429, None, {"Retry-After": "9999"})) for _ in range(5)]
    )
    start = clock.mono
    with pytest.raises(AmbientikaRateLimitError):
        await client.async_reset_filter(MASTER)
    assert clock.mono - start <= 3 * 15 + 3 * 8
    assert sim.count("reset-filter") == api_module.DEFAULT_ATTEMPTS


# --- privacy of metrics and messages --------------------------------------------------


async def test_metrics_and_error_texts_never_hold_secrets(sim) -> None:
    client = make_client(sim)
    await client.async_houses_info()
    await client.async_house_devices_status(10)
    await client.async_device_status(MASTER)
    sim.global_fault = "503"
    errors = []
    for name, args in READS:
        try:
            await getattr(client, name)(*args)
        except AmbientikaApiError as err:
            errors.append(err)
    sim.global_fault = None
    sim.password = "other"
    sim.invalidate_tokens()
    try:
        await client.async_device_status(MASTER)
    except AmbientikaApiError as err:
        errors.append(err)

    dump = json.dumps(client.metrics.as_dict())
    dump += " ".join(f"{err} {describe_error(err)} {err.kind}" for err in errors)
    for secret in (PASSWORD, "tok-", "Test House", "Unit 0001", "user@example.com"):
        assert secret not in dump
    assert MASTER not in dump
    assert not any(
        part.isdigit()
        for key in client.metrics.last_response_shapes
        for part in key.split("/")
    )


# --- fuzz -----------------------------------------------------------------------------


def _random_response(rng: random.Random) -> FakeResponse | Exception:
    roll = rng.random()
    if roll < 0.12:
        return rng.choice([TimeoutError(), TimeoutError()])
    if roll < 0.2:
        from aiohttp import ClientConnectionError, ClientPayloadError

        return rng.choice([ClientConnectionError("x"), ClientPayloadError("x")])
    status = rng.choice(
        [200] * 6 + [201, 204, 301, 400, 401, 403, 404, 406, 429, 500, 503]
    )
    headers = {}
    if rng.random() < 0.3:
        headers["Retry-After"] = rng.choice(["1", "x", "nan", "-1", "1e9", ""])
    if rng.random() < 0.3:
        headers["Content-Type"] = rng.choice(
            ["application/json", "application/problem+json", "text/html", "\u00e4"]
        )
    kind = rng.random()
    if kind < 0.25:
        body = rng.choice(
            [
                b"",
                b"\xff\xfe\x00",
                b"{",
                b"[1,2",
                b"\xef\xbb\xbf{}",
                b'{"a": NaN}',
                b"[Infinity]",
                b"1" * 6000,
                b"[" * 100_000,
                b'{"jwtToken": "x"}',
                bytes(rng.randrange(256) for _ in range(rng.randrange(40))),
            ]
        )
        return FakeResponse(status, body, headers, raw=True)
    if kind < 0.4:
        return FakeResponse(
            status,
            rng.choice(
                [None, [], {}, "text", 5, True, {"message": "Device not found"}]
            ),
            headers,
            content_length=rng.choice([None, 0, 3, "auto", 10**9]),
        )
    return FakeResponse(
        status,
        {"zoneDevicesInfo": rng.choice([None, [], "x", [{"statusPacket": []}]])},
        headers,
    )


@pytest.mark.parametrize("seed", [11, 12, 13])
async def test_fuzzed_responses_only_raise_api_errors(sim, seed) -> None:
    rng = random.Random(seed)
    client = make_client(sim)
    for _ in range(iterations(250)):
        name, args = rng.choice((*READS, ("async_authenticate", ())))  # type: ignore[operator]
        if rng.random() < 0.3:
            sim.invalidate_tokens()
        for _ in range(rng.randrange(1, 4)):
            sim.one_shot.append(("*", _random_response(rng)))
        before = (
            client.metrics.successful_requests + client.metrics.failed_requests,
            len(sim.log),
        )
        try:
            result = await getattr(client, name)(*args)
        except AmbientikaApiError:
            pass
        except BaseException as err:
            pytest.fail(f"seed {seed}: {name} raised {type(err).__name__}: {err}")
        else:
            assert result is not None
        sim.one_shot.clear()
        # every attempt that reached the transport is counted exactly once
        counted = client.metrics.successful_requests + client.metrics.failed_requests
        assert counted - before[0] == len(sim.log) - before[1], (seed, name)
        if client._login_rejected_at is not None:
            sim.password = PASSWORD
            sim.clock.advance(31)
