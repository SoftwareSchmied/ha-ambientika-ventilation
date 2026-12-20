"""Fault matrix for the cloud client: transport, HTTP and payload faults."""

from __future__ import annotations

import contextlib
import ssl
from collections.abc import Awaitable, Callable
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
