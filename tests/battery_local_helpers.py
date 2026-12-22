"""Shared builders for the local reception test battery (no sockets, fake clock)."""

from __future__ import annotations

import os
from typing import Any

from custom_components.ambientika_ventilation.hub import AmbientikaHub
from custom_components.ambientika_ventilation.local.listener import (
    AmbientikaUdpListener,
)
from custom_components.ambientika_ventilation.local.models import (
    LOCAL_LOST_AFTER,
    LOCAL_STALE_AFTER,
    UDP_BASE_PORT,
    UDP_SOURCE_BASE_PORT,
)

from .hub_helpers import FakeClock, cloud, device

HOUSE = 0x0A0B0C0D
"""Synthetic house id used by all battery tests."""
SERIAL_MASTER = "AA0000000001"
SERIAL_SLAVE = "AA0000000002"
HOST = "192.0.2.10"
OTHER_HOST = "192.0.2.99"
STALE = LOCAL_STALE_AFTER
LOST = LOCAL_LOST_AFTER


def iterations(default: int) -> int:
    """Return the fuzz iteration count (``AMB_FUZZ_ITERATIONS`` overrides)."""
    raw = os.environ.get("AMB_FUZZ_ITERATIONS")
    if raw is None:
        return default
    try:
        return max(int(raw), 1)
    except ValueError:
        return default


def frame_bytes(
    zone: int = 1, state: int = 0x25, house: int = HOUSE, header: int = 0x65
) -> bytes:
    """Return one 7 byte broadcast frame."""
    return bytes([header, 0x30 | zone, state]) + house.to_bytes(4, "big")


def state_byte(coupling: int, direction: int, speed: int) -> int:
    """Pack the ``MS`` byte (coupling nibble, direction bits 3-2, stage bits 1-0)."""
    return (coupling << 4) | (direction << 2) | speed


def source_for(zone: int, host: str = HOST) -> tuple[str, int]:
    """Return the sender address a genuine master of ``zone`` uses."""
    return (host, UDP_SOURCE_BASE_PORT + zone)


def port_for(zone: int) -> int:
    """Return the local port of ``zone``."""
    return UDP_BASE_PORT + zone


class Rig:
    """Listener (no sockets) wired to a hub, with one shared fake clock.

    Mirrors what ``AmbientikaLocal`` does: every state callback goes to
    ``hub.update_local``; the watchdog is run by hand with :meth:`tick`.
    """

    def __init__(
        self,
        *,
        zones: tuple[int, ...] = (1,),
        roles: dict[str, tuple[str, int]] | None = None,
    ) -> None:
        self.clock = FakeClock()
        self.hub = AmbientikaHub(clock=self.clock, wall_clock=self.clock.wall)
        self.states: list[tuple[Any, bool]] = []
        self.listener = AmbientikaUdpListener(
            HOUSE, zones, self._on_state, clock=self.clock
        )
        self.roles = roles or {
            SERIAL_MASTER: ("Master", 1),
            SERIAL_SLAVE: ("SlaveOppositeMaster", 1),
        }
        self.cloud_poll()

    def _on_state(self, state: Any, changed: bool) -> None:
        self.states.append((state, changed))
        self.hub.update_local(state)

    def cloud_poll(
        self, *, failed: frozenset[str] = frozenset(), mode: str = ""
    ) -> None:
        """Feed a successful cloud poll with all devices of ``roles``."""
        devices = [
            device(
                serial,
                role=role,
                house=HOUSE,
                zone=zone,
                **({"mode": mode} if mode else {}),
            )
            for serial, (role, zone) in self.roles.items()
        ]
        self.hub.update_cloud(cloud(*devices, failed=failed))

    def send(
        self,
        data: bytes,
        *,
        zone: int | None = None,
        host: str = HOST,
        src_port: int | None = None,
        dest_port: int | None = None,
    ) -> None:
        """Deliver one datagram to the listener as a genuine master would."""
        z = (data[1] & 0x0F) if zone is None and len(data) > 1 else (zone or 0)
        addr = (host, UDP_SOURCE_BASE_PORT + z if src_port is None else src_port)
        port = UDP_BASE_PORT + z if dest_port is None else dest_port
        self.listener._on_datagram(port, data, addr)

    def advance(self, seconds: float) -> None:
        """Move the clock."""
        self.clock.advance(seconds)

    def tick(self) -> None:
        """Run one watchdog step of the listener and one hub timer step."""
        for state in self.listener.tracker.evaluate():
            self._on_state(state, True)
        self.hub.evaluate()

    def run(self, seconds: float, step: float = 10.0) -> None:
        """Advance ``seconds`` in ``step`` pieces, ticking after each piece."""
        left = seconds
        while left > 1e-9:
            part = min(step, left)
            self.advance(part)
            self.tick()
            left -= part
