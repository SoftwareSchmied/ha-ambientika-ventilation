"""Security hardening: redirects, response size, names and the cloud address."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientSession
from aiohttp.streams import StreamReader
from custom_components.ambientika_ventilation import cloud_base_url
from custom_components.ambientika_ventilation.api import (
    AmbientikaApiClient,
    AmbientikaResponseError,
    _bounded_text,
)
from custom_components.ambientika_ventilation.const import (
    DEFAULT_BASE_URL,
    MAX_RESPONSE_BYTES,
)
from custom_components.ambientika_ventilation.naming import clean_name

from .test_api import FakeResponse


async def test_requests_never_follow_redirects() -> None:
    """A redirect must not carry the password or the token to another host."""
    session = MagicMock(spec=ClientSession)
    session.request = AsyncMock(
        return_value=FakeResponse(200, {"jwtToken": "t", "id": 1})
    )
    client = AmbientikaApiClient(
        cast(ClientSession, session), "https://example.test", "u", "p"
    )
    await client.async_authenticate()
    assert session.request.await_args.kwargs["allow_redirects"] is False


async def test_a_redirect_answer_is_an_error() -> None:
    """A 3xx answer is rejected instead of being followed."""
    session = MagicMock(spec=ClientSession)
    session.request = AsyncMock(return_value=FakeResponse(307, None))
    client = AmbientikaApiClient(
        cast(ClientSession, session), "https://example.test", "u", "p"
    )
    with pytest.raises(AmbientikaResponseError):
        await client.async_authenticate()


def _streamed(body: bytes, length: int | None) -> Any:
    reader = StreamReader(MagicMock(), 2**16, loop=asyncio.get_running_loop())
    reader.feed_data(body)
    reader.feed_eof()
    return SimpleNamespace(content=reader, content_length=length)


async def test_a_declared_huge_body_is_refused() -> None:
    """The announced length alone rejects an oversized body."""
    response = _streamed(b"{}", MAX_RESPONSE_BYTES + 1)
    with pytest.raises(AmbientikaResponseError):
        await _bounded_text(response)


async def test_an_undeclared_huge_body_is_cut_off() -> None:
    """A chunked body without a length is still bounded while it is read."""
    response = _streamed(b"x" * (MAX_RESPONSE_BYTES + 1), None)
    with pytest.raises(AmbientikaResponseError):
        await _bounded_text(response)


async def test_a_normal_body_is_read() -> None:
    """A small streamed body is returned as text."""
    assert await _bounded_text(_streamed('{"a": "ä"}'.encode(), None)) == '{"a": "ä"}'


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a\nb", "a b"),
        ("\tName\r\n", "Name"),
        ("x\x00y", "x y"),
        ('Quote " and \\ stay', 'Quote " and \\ stay'),
    ],
)
def test_names_lose_control_characters(raw: str, expected: str) -> None:
    """Control characters never reach the cloud."""
    assert clean_name(raw) == expected


def test_only_https_cloud_addresses_are_used() -> None:
    """A stored address that is not HTTPS falls back to the default."""
    assert cloud_base_url("https://example.test") == "https://example.test"
    assert cloud_base_url("http://evil.test") == DEFAULT_BASE_URL
    assert cloud_base_url(None) == DEFAULT_BASE_URL
    assert cloud_base_url(5) == DEFAULT_BASE_URL
