"""The UDP listener survives bad input and logs a persistent failure once."""

from __future__ import annotations

import asyncio
import logging
import socket
from unittest.mock import patch

import pytest
from custom_components.ambientika_ventilation.local import listener as module
from custom_components.ambientika_ventilation.local.listener import (
    AmbientikaUdpListener,
    UdpBindError,
)

HOUSE = 0x0A0B0C0D
BASE = 45000


def frame(zone: int = 0, state: int = 0x25) -> bytes:
    return bytes([0x65, 0x30 | zone, state]) + HOUSE.to_bytes(4, "big")


def make_listener(on_state, **kwargs) -> AmbientikaUdpListener:
    return AmbientikaUdpListener(
        HOUSE, [0], on_state, base_port=BASE, source_base_port=None, **kwargs
    )


def test_a_failing_callback_is_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    """A callback that keeps failing does not write a traceback per frame."""

    def boom(_state, _changed) -> None:
        raise RuntimeError("bad")

    listener = make_listener(boom)
    with caplog.at_level(logging.ERROR, logger=module.__name__):
        for n in range(50):
            listener._on_datagram(BASE, frame(0, 0x25 + (n % 2) * 4), ("192.0.2.1", 1))
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1


def test_a_failing_decoder_does_not_escape_the_protocol(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unexpected error while handling a datagram is contained and logged once."""
    listener = make_listener(lambda *_: None)
    with (
        patch.object(module, "decode_frame", side_effect=ValueError("odd")),
        caplog.at_level(logging.ERROR, logger=module.__name__),
    ):
        for _ in range(20):
            listener._on_datagram(BASE, frame(), ("192.0.2.1", 1))
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1


async def test_watchdog_survives_a_failing_evaluation() -> None:
    """One exception in the freshness check does not end the timer task."""
    listener = make_listener(lambda *_: None, evaluate_interval=0.001)
    calls = 0

    def evaluate() -> list:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("once")
        return []

    listener.tracker.evaluate = evaluate  # type: ignore[method-assign]
    task = asyncio.get_running_loop().create_task(listener._watchdog())
    try:
        for _ in range(200):
            await asyncio.sleep(0.005)
            if calls >= 3:
                break
        assert calls >= 3
        assert not task.done()
    finally:
        task.cancel()


@pytest.mark.usefixtures("socket_enabled")
async def test_socket_is_closed_when_the_endpoint_cannot_be_created() -> None:
    """A socket bound but not adopted by an endpoint is not leaked."""
    sockets: list[socket.socket] = []
    real_bind = module._bind_socket

    def tracking_bind(host: str, port: int) -> socket.socket:
        sockets.append(real_bind(host, port))
        return sockets[-1]

    listener = make_listener(lambda *_: None, bind_host="127.0.0.1")
    loop = asyncio.get_running_loop()
    with (
        patch.object(module, "_bind_socket", tracking_bind),
        patch.object(loop, "create_datagram_endpoint", side_effect=OSError("no")),
        pytest.raises(UdpBindError),
    ):
        await listener.start()
    assert len(sockets) == 1
    assert sockets[0].fileno() == -1
    await listener.stop()
