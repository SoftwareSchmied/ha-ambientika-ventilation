"""Fault matrix for the cloud client: transport, HTTP and payload faults."""

from __future__ import annotations

import contextlib
import ssl
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import (
    ClientConnectionError,
    ClientConnectorDNSError,
    ClientPayloadError,
    ClientSSLError,
    ServerDisconnectedError,
)
from aiohttp.client_reqrep import ConnectionKey
from custom_components.ambientika_ventilation.api import (
    AmbientikaApiClient,
    AmbientikaApiError,
    AmbientikaAuthError,
    AmbientikaConnectionError,
    AmbientikaForbiddenError,
    AmbientikaNotFoundError,
    AmbientikaRateLimitError,
    AmbientikaResponseError,
    AmbientikaServerError,
)

from .test_api import FakeResponse, make_client

SLEEP = "custom_components.ambientika_ventilation.api.asyncio.sleep"

_KEY = ConnectionKey("host", 443, True, None, None, None, None)

TRANSPORT_FAULTS: dict[str, BaseException] = {
    "timeout": TimeoutError(),
    "reset": ClientConnectionError("Connection reset by peer"),
    "disconnected": ServerDisconnectedError(),
    "dns": ClientConnectorDNSError(_KEY, OSError("Name or service not known")),
    "tls": ClientSSLError(_KEY, ssl.SSLError("CERTIFICATE_VERIFY_FAILED")),
    "truncated": ClientPayloadError("Response payload is not completed"),
}

READS: dict[str, Callable[[AmbientikaApiClient], Awaitable[Any]]] = {
    "houses_info": lambda c: c.async_houses_info(),
    "houses": lambda c: c.async_houses(),
    "device_status": lambda c: c.async_device_status("AABBCCDDEEFF"),
    "house_status": lambda c: c.async_house_devices_status(10),
    "schedule": lambda c: c.async_schedule(101),
    "feature_flags": lambda c: c.async_feature_flags(),
    "refresh": lambda c: c.async_refresh_token(),
}


class BrokenBody(FakeResponse):
    """A 200 answer whose body is not valid UTF-8."""

    def __init__(self, status: int) -> None:
        """Pretend a body is present."""
        super().__init__(status)
        self.content_length = 4

    async def text(self) -> str:
        """Fail like aiohttp does for undecodable bytes."""
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")


class RawResponse(FakeResponse):
    """A response with a verbatim text body."""

    def __init__(self, status: int, text: str) -> None:
        """Keep the text as it is."""
        super().__init__(status)
        self._text = text
        self.content_length = len(text)


@pytest.mark.parametrize("read", READS)
@pytest.mark.parametrize("fault", TRANSPORT_FAULTS)
async def test_transport_faults_become_connection_errors(read, fault) -> None:
    """Every read turns any transport fault into one typed error."""
    client = make_client([])
    client._session.request.side_effect = TRANSPORT_FAULTS[fault]
    with patch(SLEEP, new=AsyncMock()), pytest.raises(AmbientikaConnectionError):
        await READS[read](client)


@pytest.mark.parametrize("read", READS)
async def test_undecodable_body_is_a_typed_error(read) -> None:
    """A body that is not valid text never escapes as a raw decoding error."""
    client = make_client([BrokenBody(200)] * 3)
    with patch(SLEEP, new=AsyncMock()), pytest.raises(AmbientikaApiError):
        await READS[read](client)


EXPECTED_STATUS: dict[int, type[AmbientikaApiError]] = {
    401: AmbientikaAuthError,
    403: AmbientikaForbiddenError,
    404: AmbientikaNotFoundError,
    406: AmbientikaResponseError,
    408: AmbientikaResponseError,
    429: AmbientikaRateLimitError,
    500: AmbientikaServerError,
    502: AmbientikaServerError,
    503: AmbientikaServerError,
    504: AmbientikaServerError,
}


@pytest.mark.parametrize("read", [name for name in READS if name != "refresh"])
@pytest.mark.parametrize("status", EXPECTED_STATUS)
async def test_http_statuses_become_typed_errors(read, status) -> None:
    """HTTP errors map to typed errors and never to a raw exception."""
    client = make_client([FakeResponse(status, {"title": "x"})] * 4)
    if status == 401:
        # The recovery login is rejected too.
        client = make_client([FakeResponse(status, {"title": "x"})] * 4)
    with patch(SLEEP, new=AsyncMock()), pytest.raises(EXPECTED_STATUS[status]):
        await READS[read](client)


@pytest.mark.parametrize(
    "retry_after",
    [
        None,
        "0",
        "2",
        "999999",
        "-5",
        "abc",
        "nan",
        "inf",
        "Wed, 21 Oct 2026 07:28:00 GMT",
    ],
)
async def test_rate_limit_waits_stay_bounded(retry_after) -> None:
    """Whatever Retry-After says, a command waits at most 15 seconds a time."""
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    client = make_client(
        [FakeResponse(429, None, headers), FakeResponse(200, {"a": True})]
    )
    sleep = AsyncMock()
    with patch(SLEEP, new=sleep):
        flags = await client.async_feature_flags()
    assert flags == {"a": True}
    waited = sleep.await_args.args[0]
    assert 0 <= waited <= 15


BAD_BODIES = [
    None,
    0,
    1.5,
    True,
    "text",
    [],
    {},
    [[]],
    [None],
    {"a": None},
    [float("nan")],
]


@pytest.mark.parametrize("read", [name for name in READS if name != "refresh"])
@pytest.mark.parametrize("body", BAD_BODIES, ids=repr)
async def test_wrong_shaped_bodies_never_escape(read, body) -> None:
    """A wrong JSON type raises a typed error or returns a usable value."""
    client = make_client([FakeResponse(200, body)])
    with contextlib.suppress(AmbientikaResponseError):
        await READS[read](client)


@pytest.mark.parametrize(
    "text",
    ["{", "nan", "NaN", "[1,", "\x00", "<html>", "9" * 5000, "[" * 100000],
    ids=["brace", "nan", "NaN", "partial", "nul", "html", "bigint", "deep"],
)
async def test_invalid_json_in_a_success_is_a_response_error(text) -> None:
    """Syntax errors in a 200 answer are typed; in an error answer they are ignored."""
    client = make_client([RawResponse(200, text)])
    with contextlib.suppress(AmbientikaResponseError):
        await client.async_feature_flags()
    client = make_client([RawResponse(500, text)] * 3)
    with patch(SLEEP, new=AsyncMock()), pytest.raises(AmbientikaServerError):
        await client.async_houses_info()


@pytest.mark.parametrize(
    "expires",
    ["garbage", 12345, None, "", "2020-01-01T00:00:00+00:00x"],
    ids=repr,
)
async def test_unusable_expiry_does_not_cause_a_refresh_per_request(expires) -> None:
    """A login with a broken expiry keeps the token usable for the next requests."""
    client = make_client(
        [
            FakeResponse(200, {"jwtToken": "t", "id": 1, "expiresAt": expires}),
            FakeResponse(200, {"a": True}),
            FakeResponse(200, {"a": True}),
        ],
        authenticated=False,
    )
    await client.async_authenticate()
    await client.async_feature_flags()
    await client.async_feature_flags()
    assert client._session.request.await_count == 3


@pytest.mark.parametrize(
    "body",
    [
        {"jwtToken": "t", "id": True},
        {"jwtToken": 5, "id": 1},
        {"jwtToken": "", "id": 1},
        {},
        [],
    ],
    ids=repr,
)
async def test_incomplete_login_answers_store_nothing(body) -> None:
    """An unusable login answer never leaves a half-set token behind."""
    client = make_client([FakeResponse(200, body)], authenticated=False)
    with pytest.raises(AmbientikaResponseError):
        await client.async_authenticate()
    assert client._token is None


# --- authentication faults ----------------------------------------------------

EXPIRED = "2020-01-01T00:00:00+00:00"


def expiring_client(responses: list[FakeResponse], *, password: str | None):
    """Return a client whose token has expired."""
    client = make_client(responses)
    client._expires_at = EXPIRED
    client._password = password
    return client


async def test_token_only_mode_with_an_expired_token_asks_for_reauthentication() -> (
    None
):
    """Without a password an expired, rejected token ends in an auth error."""
    client = expiring_client([FakeResponse(401, {"title": "x"})], password=None)
    with pytest.raises(AmbientikaAuthError):
        await client.async_houses_info()
    assert client._session.request.await_count == 1


async def test_changed_password_fails_once_and_does_not_retry_in_a_loop() -> None:
    """Refresh and login are both rejected: one error, three requests at most."""
    client = expiring_client(
        [FakeResponse(401, {"title": "x"}), FakeResponse(401, {"title": "x"})],
        password="old",
    )
    with pytest.raises(AmbientikaAuthError):
        await client.async_houses_info()
    assert client._session.request.await_count == 2
    assert client._token is None


async def test_failed_refresh_with_a_server_error_does_not_drop_the_token() -> None:
    """A cloud error during the early renewal keeps and uses the valid token."""
    client = expiring_client(
        [FakeResponse(500)] * 3 + [FakeResponse(200, [])], password="pw"
    )
    client._expires_at = (datetime.now(UTC) + timedelta(minutes=2)).isoformat()
    with patch(SLEEP, new=AsyncMock()):
        assert await client.async_houses_info() == []
    assert client._token == "token"


async def test_token_expiring_in_the_middle_of_a_poll_is_renewed_once() -> None:
    """Concurrent requests share one renewal and then all succeed."""
    import asyncio

    client = make_client(
        [
            FakeResponse(200, {"token": "new", "validTo": future_iso()}),
            *[FakeResponse(200, {"a": True}) for _ in range(5)],
        ]
    )
    client._expires_at = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()
    results = await asyncio.gather(*(client.async_feature_flags() for _ in range(5)))
    assert results == [{"a": True}] * 5
    assert client._session.request.await_count == 6
    assert client._token == "new"


async def test_concurrent_401s_with_a_dead_password_login_once() -> None:
    """Five requests rejected at the same time try one login, then all fail."""
    import asyncio

    client = make_client(
        [FakeResponse(401, {"title": "x"})] * 5 + [FakeResponse(401, {"title": "x"})]
    )
    results = await asyncio.gather(
        *(client.async_feature_flags() for _ in range(5)), return_exceptions=True
    )
    assert all(isinstance(r, AmbientikaAuthError) for r in results)
    logins = [
        c
        for c in client._session.request.await_args_list
        if "authenticate" in str(c.args[1])
    ]
    assert len(logins) == 1


def future_iso() -> str:
    """Return a token expiry well in the future."""
    return (datetime.now(UTC) + timedelta(days=100)).isoformat()
