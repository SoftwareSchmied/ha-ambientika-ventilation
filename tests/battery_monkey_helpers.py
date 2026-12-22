"""Seeded chaos driver for the whole integration (cloud, UDP, services, time).

A ``World`` plays the Ambientika cloud behind the real API client (only the
transport is replaced, so retries, parsers and error classes are the real
ones). A ``Monkey`` mixes cloud faults, UDP frames, service calls, option
changes, entity toggles, reloads, restarts and time jumps step by step, and
checks the invariants of the whole system after every step.

A run is a list of ``Action`` objects drawn from one seeded generator; the
execution of an action uses no randomness, so any list can be replayed (and
cut down by hand) with ``Monkey.run_actions``.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import random
import re
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, ClassVar
from unittest.mock import AsyncMock, patch

import aiohttp
import voluptuous as vol
from custom_components.ambientika_ventilation import api as api_module
from custom_components.ambientika_ventilation.api import (
    AmbientikaApiClient,
    AmbientikaResponseError,
)
from custom_components.ambientika_ventilation.const import (
    API_TO_HA,
    DOMAIN,
    HUMIDITY_LEVELS,
    LIGHT_SENSOR_LEVELS,
    MODE_WRITABLE_FIELDS,
    OPERATING_MODES,
    WRITABLE_FAN_SPEEDS,
)
from custom_components.ambientika_ventilation.local.listener import (
    AmbientikaUdpListener,
    UdpBindError,
)
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .ha_testing import MockConfigEntry, async_fire_time_changed
from .test_local_wiring import DATA
from .wiring_helpers import HOUSE_ID, MASTER, SECOND, session_double

GEMINI = "112233445566"
SERIALS = (MASTER, GEMINI, SECOND)
ZONE_OF = {MASTER: 1, SECOND: 2}
ROLES = ("Master", "SlaveEqualMaster", "SlaveOppositeMaster")
FILTERS = ("Good", "Medium", "Bad")
QUALITY = ("Good", "Medium", "Bad")
SCHEDULE_STATES = ("NotAvailable", "Off", "On")
MODES = OPERATING_MODES
STEP_SECONDS = 30
JUMPS = (5, 30, 60, 61, 90, 300, 900, 1800, 3600, 7200, 4 * 3600, 86400, 3 * 86400)
START_TIMES = (
    "2027-03-27 21:00:00+00:00",  # a few hours before the spring change
    "2027-03-28 00:30:00+00:00",  # at the change (01:00 UTC)
    "2027-10-30 21:30:00+00:00",  # a few hours before the autumn change
    "2027-10-31 00:30:00+00:00",
    "2027-06-15 21:55:00+00:00",  # five minutes before local midnight
    "2027-12-31 22:50:00+00:00",  # over the new year
    "2027-01-10 11:00:00+00:00",
)
GARBAGE_PAYLOADS: tuple[Any, ...] = (None, [], "text", 7, {}, [1, 2], {"x": [None]})


# --- the cloud ----------------------------------------------------------------


class FakeResponse:
    """The little the real client reads from a response."""

    def __init__(self, status: int, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self.headers = headers or {}
        self.content_length = None


@dataclass
class Fault:
    """One fault regime of the fake cloud."""

    kind: str
    scope: str = "all"  # all, read, write, status, houses, auth
    code: int = 500
    remaining: int | None = None  # requests it still applies to; None = until cleared
    variant: int = 0

    def matches(self, scope: str) -> bool:
        return (
            self.scope == "all"
            or self.scope == scope
            or (self.scope == "read" and scope in ("status", "houses", "read"))
        )


def _corrupt(payload: Any, variant: int) -> Any:
    """Return a deterministic damaged copy of a valid payload."""
    rng = random.Random(variant)
    payload = copy.deepcopy(payload)
    targets: list[tuple[Any, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key in list(node):
                targets.append((node, key))
                walk(node[key])
        elif isinstance(node, list):
            for index in range(len(node)):
                targets.append((node, index))
                walk(node[index])

    walk(payload)
    if not targets:
        return payload
    for _ in range(rng.randint(1, 4)):
        container, key = rng.choice(targets)
        try:
            action = rng.randrange(6)
            if action == 0:
                del container[key]
            elif action == 1:
                container[key] = None
            elif action == 2:
                container[key] = rng.choice(["", "x" * 300, "\u00e4\u2603", "1e999"])
            elif action == 3:
                container[key] = rng.choice([-1, 0, 2**70, 1e308, -(2**63), True])
            elif action == 4:
                container[key] = rng.choice([[], {}, [None], {"a": 1}])
            else:
                container[key] = float(rng.choice(["nan", "inf", "-inf"]))
        except (KeyError, IndexError, TypeError):
            continue
    return payload


class World:
    """The fake cloud: devices, statuses, schedules, faults and a request log."""

    def __init__(self, houses_payload: list[dict[str, Any]], status: dict[str, Any]):
        self.base_houses = copy.deepcopy(houses_payload)
        self.template = copy.deepcopy(status)
        self.present: set[str] = {MASTER, GEMINI}
        self.second_role = "Master"
        self.names = {MASTER: "Living room", GEMINI: "Bedroom", SECOND: "Upper unit"}
        self.house_name = "Test House"
        self.statuses: dict[str, dict[str, Any]] = {}
        for serial in SERIALS:
            self.statuses[serial] = {**status, "deviceSerialNumber": serial}
        self.offline: set[str] = set()
        self.fault: Fault | None = None
        self.login_ok = True
        self.turbo_flag = True
        self.reset_works = True
        self.slots: dict[int, list[dict[str, Any]]] = {}
        self.next_slot = 1
        self.has_schedule = True
        # request log: (monotonic, kind, path)
        self.requests: list[tuple[float, str, str]] = []
        self.writes: list[dict[str, Any]] = []
        self.violations: list[str] = []
        self.served: dict[str, deque[dict[str, Any]]] = {
            s: deque(maxlen=12) for s in SERIALS
        }
        self.served_roles: dict[str, str] = {}
        # The integration keeps the last writable value of a unit for good.
        self.ever_served: dict[tuple[str, str], set[str]] = {}
        self.lenient_fields = False
        self.fault_hits = Counter()
        self.filter_resets: Counter[str] = Counter()
        self.told_absent: set[str] = set()
        self.told_gone_at: dict[str, float] = {}

    def set_filter(self, serial: str, value: str) -> None:
        """Set the filter status; a step back to Good is a reset (documented)."""
        current = self.statuses[serial].get("filtersStatus")
        if value == "Good" and current in ("Medium", "Bad"):
            self.filter_resets[serial] += 1
        self.statuses[serial]["filtersStatus"] = value

    # -- payloads --

    def role_of(self, serial: str) -> str:
        return self.second_role if serial == SECOND else "Master"

    def houses(self) -> list[dict[str, Any]]:
        payload = copy.deepcopy(self.base_houses)
        house = payload[0]
        house["houseName"] = self.house_name
        zone = house["nonGeminiZones"][0]
        device = zone["rooms"][0]["devices"][0]
        device["name"] = self.names[MASTER]
        if MASTER not in self.present:
            zone["rooms"][0]["devices"] = []
        if GEMINI not in self.present:
            house["geminiDevices"] = []
        else:
            house["geminiDevices"][0]["name"] = self.names[GEMINI]
        if SECOND in self.present:
            second = copy.deepcopy(zone)
            second["id"] = 302
            second["name"] = "Upper floor"
            room = second["rooms"][0]
            room["id"] = 202
            room["name"] = "Bedroom"
            room["devices"] = [
                {
                    **device,
                    "id": 103,
                    "serialNumber": SECOND,
                    "name": self.names[SECOND],
                    "zoneIndex": 2,
                    "roomId": 202,
                    "role": self.second_role,
                }
            ]
            house["nonGeminiZones"].append(second)
        house["houseZonesCount"] = len(house["nonGeminiZones"])
        house["houseDevicesCount"] = len(self.present)
        return payload

    def packet(self, serial: str) -> dict[str, Any]:
        packet = copy.deepcopy(self.statuses[serial])
        packet["deviceSerialNumber"] = serial
        packet["deviceRole"] = self.role_of(serial)
        return packet

    def house_status(self) -> dict[str, Any]:
        zones = []
        for serial in (MASTER, SECOND):
            if serial in self.present and serial not in self.offline:
                zones.append({"statusPacket": self.packet(serial)})
        gemini = []
        if GEMINI in self.present and GEMINI not in self.offline:
            gemini.append({"statusPacket": self.packet(GEMINI)})
        return {"zoneDevicesInfo": zones, "geminiDevicesInfo": gemini}

    # -- request handling --

    def scope_of(self, method: str, path: str) -> str:
        if path.startswith("/Users/"):
            return "auth"
        if path == "/House/houses-info":
            return "houses"
        if path.startswith("/Device/house-devices-status") or path.startswith(
            "/Device/device-status"
        ):
            return "status"
        if method != "GET" or path.startswith("/Device/reset-filter"):
            return "write"
        return "read"

    def handle(
        self,
        method: str,
        path: str,
        params: dict[str, str] | None,
        body: dict[str, Any] | None,
        headers: dict[str, str],
    ) -> tuple[FakeResponse, Any]:
        scope = self.scope_of(method, path)
        self.requests.append((time.monotonic(), scope, path))
        fault = self.fault
        if fault is not None and fault.matches(scope):
            if fault.remaining is not None:
                fault.remaining -= 1
                if fault.remaining <= 0:
                    self.fault = None
            self.fault_hits[fault.kind] += 1
            outcome = self._faulty(fault, method, path, params, body, scope)
            if outcome is not None:
                return outcome
        return self._ok(method, path, params, body)

    def _faulty(
        self,
        fault: Fault,
        method: str,
        path: str,
        params: dict[str, str] | None,
        body: dict[str, Any] | None,
        scope: str,
    ) -> tuple[FakeResponse, Any] | None:
        kind = fault.kind
        if kind == "http":
            bodies: tuple[Any, ...] = (
                None,
                "Status packet not found!",
                {"message": "Device not found", "traceId": "t-1"},
                {"title": "Problem", "traceId": "t-2", "detail": "nope"},
                "House not found",
                "Invalid",
            )
            return FakeResponse(fault.code), bodies[fault.variant % len(bodies)]
        if kind == "timeout":
            raise TimeoutError
        if kind == "conn":
            raise aiohttp.ClientConnectionError("down")
        if kind == "badjson":
            raise AmbientikaResponseError("Ambientika returned invalid JSON")
        if kind == "garbage":
            return FakeResponse(200), GARBAGE_PAYLOADS[
                fault.variant % len(GARBAGE_PAYLOADS)
            ]
        if kind == "partial":
            _, payload = self._ok(method, path, params, body)
            return FakeResponse(200), _corrupt(payload, fault.variant)
        if kind == "lost" and scope == "write":
            self._ok(method, path, params, body)  # applied, answer lost
            raise TimeoutError
        return None

    def _ok(
        self,
        method: str,
        path: str,
        params: dict[str, str] | None,
        body: dict[str, Any] | None,
    ) -> tuple[FakeResponse, Any]:
        ok = FakeResponse(200)
        if path == "/Users/authenticate":
            if not self.login_ok:
                return FakeResponse(401), {"message": "bad credentials"}
            return ok, {
                "jwtToken": "fake-token",
                "id": 42,
                "expiresAt": "2099-01-01T00:00:00+00:00",
            }
        if path == "/Users/refresh-token":
            return ok, {
                "token": "fake-token-2",
                "userId": 42,
                "validTo": "2099-01-01T00:00:00+00:00",
            }
        if path == "/Users/feature-flags":
            return ok, {"turboMode": self.turbo_flag}
        if path == "/House/houses-info":
            gone = set(SERIALS) - self.present
            now = time.monotonic()
            for serial in gone:
                self.told_gone_at.setdefault(serial, now)
            for serial in list(self.told_gone_at):
                if serial not in gone:
                    del self.told_gone_at[serial]
            self.told_absent = {
                serial for serial, at in self.told_gone_at.items() if now - at > 600
            }
            return ok, self.houses()
        if path == "/House/houses":
            return ok, []
        if path == "/Device/house-devices-status":
            payload = self.house_status()
            for info in payload["zoneDevicesInfo"] + payload["geminiDevicesInfo"]:
                self._served(info["statusPacket"])
            return ok, payload
        if path == "/Device/device-status":
            serial = (params or {}).get("deviceSerialNumber", "")
            if serial not in SERIALS or serial not in self.present:
                return FakeResponse(400), {"message": "Device not found"}
            if serial in self.offline:
                return FakeResponse(404), "Status packet not found!"
            packet = self.packet(serial)
            self._served(packet)
            return ok, packet
        if path == "/Device/change-mode":
            return self._change_mode(body or {})
        if path == "/Device/reset-filter":
            serial = (params or {}).get("deviceSerialNumber", "")
            if serial in self.told_absent:
                self.violations.append(
                    f"filter reset for a unit reported gone {serial}"
                )
                return FakeResponse(400), {"message": "Device not found"}
            # the integration restarts its own filter count when the cloud accepts
            self.filter_resets[serial] += 1
            if self.reset_works:
                self.set_filter(serial, "Good")
            return ok, None
        if path.startswith("/house/rename-"):
            return self._rename(path, body or {})
        if path.startswith("/Schedule/"):
            return self._schedule(method, path, body or {})
        return FakeResponse(404), None

    def _served(self, packet: dict[str, Any]) -> None:
        serial = packet["deviceSerialNumber"]
        self.served[serial].append(copy.deepcopy(packet))
        for key in ("fanSpeed", "humidityLevel", "lightSensorLevel"):
            self.ever_served.setdefault((serial, key), set()).add(repr(packet.get(key)))
        self.served_roles[serial] = packet.get("deviceRole", "Master")

    def _change_mode(self, body: dict[str, Any]) -> tuple[FakeResponse, Any]:
        self.writes.append(copy.deepcopy(body))
        problems = self.check_payload(body)
        self.violations.extend(problems)
        serial = body.get("deviceSerialNumber")
        if serial not in self.present:
            return FakeResponse(400), {"message": "Device not found"}
        if serial in self.offline:
            return FakeResponse(406), None
        status = self.statuses[serial]
        for key in ("operatingMode", "fanSpeed", "humidityLevel", "lightSensorLevel"):
            if key in body:
                status[key] = body[key]
        if "isScheduleMode" in body:
            status["isScheduled"] = "On" if body["isScheduleMode"] else "Off"
        return FakeResponse(200), None

    def check_payload(self, body: dict[str, Any]) -> list[str]:
        """Return the rule violations of one change-mode payload."""
        found: list[str] = []
        expected = {
            "deviceSerialNumber",
            "operatingMode",
            "fanSpeed",
            "humidityLevel",
            "lightSensorLevel",
            "isScheduleMode",
        }
        if set(body) != expected:
            found.append(f"payload keys {sorted(body)}")
            return found
        serial = body["deviceSerialNumber"]
        if serial in self.told_absent:
            found.append(f"command for a unit the cloud reported as gone: {serial}")
        role = self.served_roles.get(serial, "Master")
        if role != "Master":
            found.append(f"command for a read-only unit ({role}): {serial}")
        if body["operatingMode"] not in OPERATING_MODES:
            found.append(f"invalid operating mode {body['operatingMode']!r}")
            return found
        if body["fanSpeed"] not in WRITABLE_FAN_SPEEDS:
            found.append(f"invalid fan speed {body['fanSpeed']!r}")
        if body["humidityLevel"] not in HUMIDITY_LEVELS:
            found.append(f"invalid humidity level {body['humidityLevel']!r}")
        if body["lightSensorLevel"] not in LIGHT_SENSOR_LEVELS:
            found.append(f"invalid light sensor level {body['lightSensorLevel']!r}")
        if not isinstance(body["isScheduleMode"], bool):
            found.append("isScheduleMode is not a boolean")
        if self.lenient_fields:
            return found
        writable = MODE_WRITABLE_FIELDS[body["operatingMode"]]
        seen = list(self.served.get(serial, ())) or [self.statuses.get(serial, {})]
        for name, key in (
            ("fan_speed", "fanSpeed"),
            ("humidity_level", "humidityLevel"),
            ("light_sensor_level", "lightSensorLevel"),
        ):
            if name in writable:
                continue
            known = {repr(packet.get(key)) for packet in seen}
            known.add(repr(self.statuses.get(serial, {}).get(key)))
            known |= self.ever_served.get((serial, key), set())
            if repr(body[key]) not in known and body[key] not in ("Low", "Normal"):
                found.append(
                    f"{key}={body[key]!r} sent in {body['operatingMode']} "
                    f"(not writable there, cloud shows {sorted(known)})"
                )
        return found

    def _rename(self, path: str, body: dict[str, Any]) -> tuple[FakeResponse, Any]:
        self.writes.append({"path": path, **copy.deepcopy(body)})
        name = body.get("newName")
        if not isinstance(name, str) or not name.strip() or len(name) > 100:
            self.violations.append(f"rename with an unusable name {name!r}")
            return FakeResponse(400), None
        if name != name.strip() or any(ord(ch) < 32 for ch in name):
            self.violations.append(f"rename with an unclean name {name!r}")
        if path == "/house/rename-house":
            self.house_name = name
        elif path == "/house/rename-device":
            for serial, device_id in ((MASTER, 101), (GEMINI, 102), (SECOND, 103)):
                if body.get("deviceId") == device_id:
                    self.names[serial] = name
        return FakeResponse(200), None

    def _schedule(
        self, method: str, path: str, body: dict[str, Any]
    ) -> tuple[FakeResponse, Any]:
        parts = path.strip("/").split("/")
        device_id = int(parts[1]) if parts[1].isdigit() else -1
        slots = self.slots.setdefault(device_id, [])
        if method == "GET":
            if not self.has_schedule:
                return FakeResponse(404), {"title": "no schedule", "traceId": "t-3"}
            return FakeResponse(200), {
                "id": 5,
                "timeSlots": copy.deepcopy(slots),
            }
        self.writes.append({"path": path, "method": method, **copy.deepcopy(body)})
        if method == "POST":
            if any(_overlap(slot, body) for slot in slots):
                return FakeResponse(400), {"title": "overlap", "traceId": "t-4"}
            slot = {**body, "id": self.next_slot}
            self.next_slot += 1
            slots.append(slot)
            return FakeResponse(200), None
        slot_id = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else -1
        found = [slot for slot in slots if slot.get("id") == slot_id]
        if not found:
            return FakeResponse(404), None
        if method == "DELETE":
            slots.remove(found[0])
        elif method == "PUT":
            others = [slot for slot in slots if slot is not found[0]]
            if any(_overlap(slot, body) for slot in others):
                return FakeResponse(400), {"title": "overlap", "traceId": "t-4"}
            found[0].update(body)
        return FakeResponse(200), None


def _overlap(slot: dict[str, Any], other: dict[str, Any]) -> bool:
    if slot.get("dayOfWeek") != other.get("dayOfWeek"):
        return False
    return bool(
        str(slot.get("startTime")) < str(other.get("endTime"))
        and str(other.get("startTime")) < str(slot.get("endTime"))
    )


def make_client_class(world: World) -> type[AmbientikaApiClient]:
    """Return the real client with its transport replaced by the world."""

    class ChaosApiClient(AmbientikaApiClient):
        async def _send(  # type: ignore[override]
            self, pool, method, path, params, json_body, headers
        ):
            async with pool:
                return world.handle(method, path, params, json_body, headers)

    return ChaosApiClient


# --- the local network ----------------------------------------------------------


class _Transport:
    def close(self) -> None:
        return None


class MonkeyListener(AmbientikaUdpListener):
    """The real listener (decoder, tracker, watchdog) without sockets."""

    instances: ClassVar[list[MonkeyListener]] = []
    failing_ports: ClassVar[set[int]] = set()

    def __init__(self, house_id, zones, on_state, **kwargs: Any) -> None:
        kwargs.setdefault("clock", lambda: time.monotonic())
        super().__init__(house_id, zones, on_state, **kwargs)
        self.house_id = house_id
        MonkeyListener.instances.append(self)

    async def _bind_missing(self) -> None:
        failed: dict[int, int | None] = {}
        for zone in sorted(self._zones):
            port = self._base_port + zone
            if port in MonkeyListener.failing_ports:
                failed[port] = 98
            elif port not in self._transports:
                self._transports[port] = _Transport()  # type: ignore[assignment]
        self._bind_errors = failed
        if failed:
            first = min(failed)
            raise UdpBindError(first, failed[first], failed)

    def deliver(self, zone: int, data: bytes, host: str, source_port: int) -> bool:
        port = self._base_port + zone
        if not self._running or port not in self._transports:
            return False
        self._on_datagram(port, data, (host, source_port))
        return True


def udp_frame(zone: int, state: int, house: int = HOUSE_ID) -> bytes:
    return bytes([0x65, 0x30 | (zone & 0x0F), state & 0xFF]) + house.to_bytes(4, "big")


# --- actions ----------------------------------------------------------------------


@dataclass
class Action:
    """One step of a run; ``params`` is plain data, so a run can be replayed."""

    name: str
    params: dict[str, Any] = field(default_factory=dict)

    def __repr__(self) -> str:
        return f"Action({self.name!r}, {self.params!r})"


class Violation(AssertionError):
    """An invariant failed."""


FOREIGN_TIMERS = (
    "delayed_write",
    "_async_setup_cleanup",
    "config_entries",
    "entity_registry",
    "device_registry",
    "RELOAD_AFTER",
    "_async_setup_again",
)
"""Timers that belong to Home Assistant itself, not to the integration."""

ERROR_ALLOWED = re.compile(
    r"^(Error fetching|Authentication failed while fetching) "
    r"ambientika_ventilation data"
)


class _Collector(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class Monkey:
    """Seeded driver: draws actions, runs them and checks the invariants."""

    def __init__(
        self,
        hass: HomeAssistant,
        freezer: Any,
        houses_payload: list[dict[str, Any]],
        status_payload: dict[str, Any],
        *,
        seed: int = 0,
        start: str | None = None,
    ) -> None:
        self.hass = hass
        self.freezer = freezer
        self.seed = seed
        self.rng = random.Random(seed)
        self.world = World(houses_payload, status_payload)
        self.start = start or self.rng.choice(START_TIMES)
        self.entry: MockConfigEntry | None = None
        self.options: dict[str, Any] = {"local_udp": "on"}
        self.trace: list[Action] = []
        self.steps = 0
        self.errors = _Collector()
        self.loop_errors: list[dict[str, Any]] = []
        self.ticks_last_fault = -10_000.0
        self.totals: dict[str, float] = {}
        self.total_dates: dict[str, Any] = {}
        self.unexplained: list[str] = []
        self.last_requests = 0
        self.max_container = 0
        self.max_tasks = 0
        self.max_timers = 0
        self.baseline: dict[str, Any] | None = None
        self.units_changed_state = 0
        self.reload_marker = 0
        self.stats: Counter[str] = Counter()
        self._patches: list[Any] = []
        self._poll_notes: list[str] = []
        self.requests_per_hour_max = 0
        self.udp_ever_sent = False
        self.restored = False
        self.amnesty: set[str] = set()
        self.reset_credit: Counter[str] = Counter()
        self.seen_resets: Counter[str] = Counter()

    # -- set-up / tear-down --

    async def begin(self) -> None:
        hass = self.hass
        await hass.config.async_set_time_zone("Europe/Berlin")
        self.freezer.move_to(self.start)
        self._install_patches()
        self._set_externals(temp="8", hum="70")
        self.old_handler = hass.loop.get_exception_handler()
        hass.loop.set_exception_handler(self._on_loop_error)
        logging.getLogger().addHandler(self.errors)
        await self.load(first=True)
        self.baseline = None

    def _on_loop_error(self, _loop: Any, context: dict[str, Any]) -> None:
        self.loop_errors.append(context)

    def _install_patches(self) -> None:
        world = self.world
        client_class = make_client_class(world)

        def make_client(session, base_url, username, password, **kwargs):
            return client_class(session, base_url, username, password, **kwargs)

        def mono() -> float:
            return time.monotonic()

        def clocked(original):
            def init(self_, *args, **kwargs):
                kwargs.setdefault("clock", mono)
                return original(self_, *args, **kwargs)

            return init

        from custom_components.ambientika_ventilation import (
            analytics_manager,
            local_manager,
        )
        from custom_components.ambientika_ventilation import hub as hub_module

        self.probe = AsyncMock(return_value={})
        MonkeyListener.instances = []
        MonkeyListener.failing_ports = set()
        specs = [
            patch(
                "custom_components.ambientika_ventilation.create_session",
                side_effect=lambda _hass: session_double(),
            ),
            patch(
                "custom_components.ambientika_ventilation.AmbientikaApiClient",
                side_effect=make_client,
            ),
            patch(
                "custom_components.ambientika_ventilation.local_manager."
                "AmbientikaUdpListener",
                MonkeyListener,
            ),
            patch(
                "custom_components.ambientika_ventilation.local_manager.probe",
                self.probe,
            ),
            patch.object(
                hub_module.AmbientikaHub,
                "__init__",
                clocked(hub_module.AmbientikaHub.__init__),
            ),
            patch.object(
                local_manager.AmbientikaLocal,
                "__init__",
                clocked(local_manager.AmbientikaLocal.__init__),
            ),
            patch.object(
                analytics_manager.AmbientikaAnalytics,
                "__init__",
                clocked(analytics_manager.AmbientikaAnalytics.__init__),
            ),
            patch.object(api_module, "_backoff", lambda attempt: 0.0),
            patch.object(api_module, "_retry_after", lambda response, attempt: 0.0),
        ]
        for spec in specs:
            spec.start()
            self._patches.append(spec)

    async def end(self) -> None:
        """Unload and check that nothing is left; remove the patches."""
        try:
            await self.unload()
            await self.settle()
            self.check_released()
            self.check_now(final=True)
        finally:
            self.restore()

    def restore(self) -> None:
        """Remove the patches and handlers; safe to call more than once."""
        logging.getLogger().removeHandler(self.errors)
        if self._patches:
            self.hass.loop.set_exception_handler(self.old_handler)
        for spec in reversed(self._patches):
            spec.stop()
        self._patches.clear()

    # -- state of the loop --

    async def settle(self) -> None:
        """Let all work finish; a request that hangs is released by moving time."""
        hass = self.hass
        pending = asyncio.ensure_future(
            hass.async_block_till_done(wait_background_tasks=True)
        )
        for attempt in range(6000):
            await asyncio.sleep(0)
            if pending.done():
                break
            if attempt % 400 == 399:
                self.freezer.tick(timedelta(seconds=8))
                async_fire_time_changed(hass)
        else:
            pending.cancel()
            raise Violation("the event loop did not settle (hanging task)")
        await pending

    async def drive(self, awaitable: Any) -> Any:
        """Await ``awaitable``; sleepers in it are released by moving time on."""
        task = asyncio.ensure_future(awaitable)
        for attempt in range(6000):
            await asyncio.sleep(0)
            if task.done():
                return task.result()
            if attempt % 400 == 399:
                self.freezer.tick(timedelta(seconds=3))
                async_fire_time_changed(self.hass)
        task.cancel()
        raise Violation("an operation did not finish (hanging await)")

    def _watch(self, label: str = "") -> None:
        import os

        name = os.environ.get("AMB_WATCH")
        if not name:
            return
        for entity_id in name.split(","):
            state = self.hass.states.get(entity_id)
            print(
                "WATCH",
                self.steps,
                label,
                dt_util.utcnow().isoformat(),
                entity_id,
                state.state if state else None,
                {
                    k: v
                    for k, v in (state.attributes if state else {}).items()
                    if k
                    in ("held", "since", "last_reset", "measurement_context", "phase")
                },
            )

    def _footprint(self) -> dict[str, Any]:
        current = asyncio.current_task()
        footprint = {
            "tasks": sorted(
                repr(task.get_coro())
                for task in asyncio.all_tasks()
                if task is not current and not task.done()
            ),
            "timers": 0,
            "timer_names": sorted(
                name
                for name in (
                    repr(handle._callback)[:90]
                    + repr(getattr(handle, "_args", ""))[:260]
                    for handle in self.hass.loop._scheduled
                    if not handle.cancelled()
                )
                if not any(token in name for token in FOREIGN_TIMERS)
            ),
            "listeners": dict(self.hass.bus.async_listeners()),
        }
        footprint["timers"] = len(footprint["timer_names"])
        return footprint

    def check_released(self) -> None:
        if self.baseline is None:
            return
        after = self._footprint()
        if after["tasks"] != self.baseline["tasks"]:
            raise Violation(
                "tasks left after unload: "
                f"{set(after['tasks']) ^ set(self.baseline['tasks'])}"
            )
        if after["timers"] > self.baseline["timers"]:
            raise Violation(
                f"timers left after unload: {after['timers']} > "
                f"{self.baseline['timers']}: {after['timer_names']} "
                f"(baseline {self.baseline['timer_names']})"
            )
        for event, count in after["listeners"].items():
            if event == "homeassistant_final_write":
                continue  # a pending delayed save of a Store, written at the stop
            if count > self.baseline["listeners"].get(event, 0):
                raise Violation(f"bus listeners left after unload for {event}")

    # -- entry life cycle --

    def _wire_clocks(self) -> None:
        return None  # the constructors were patched to take the frozen clock

    async def load(self, first: bool = False) -> None:
        hass = self.hass
        if first:
            self.entry = MockConfigEntry(
                domain=DOMAIN,
                unique_id=f"{DOMAIN}_42",
                data=DATA,
                options=dict(self.options),
            )
            self.entry.add_to_hass(hass)
            ok = await self.drive(hass.config_entries.async_setup(self.entry.entry_id))
        else:
            assert self.entry is not None
            if self.entry.state.value != "not_loaded":
                await self.drive(hass.config_entries.async_unload(self.entry.entry_id))
                await self.settle()
            hass.config_entries.async_update_entry(self.entry, options=self.options)
            ok = await self.drive(hass.config_entries.async_setup(self.entry.entry_id))
        await self.settle()
        self.stats["setups"] += 1
        if not ok and self.entry is not None:
            self.stats["setup_failed"] += 1
        self.reload_marker += 1

    async def unload(self) -> None:
        assert self.entry is not None
        if self.entry.state.value in ("loaded", "setup_retry"):
            await self.drive(self.hass.config_entries.async_unload(self.entry.entry_id))
            self.stats["unloads"] += 1
        await self.settle()

    @property
    def loaded(self) -> bool:
        return self.entry is not None and self.entry.state.value == "loaded"

    # -- externals --

    def _set_externals(self, temp: str, hum: str) -> None:
        hass = self.hass
        hass.states.async_set("sensor.out_t", temp, {"unit_of_measurement": "\u00b0C"})
        hass.states.async_set("sensor.out_h", hum, {"unit_of_measurement": "%"})
        hass.states.async_set(
            "weather.out",
            "sunny",
            {"temperature": 9, "humidity": 60, "temperature_unit": "\u00b0C"},
        )
        hass.states.async_set(
            "sensor.radon", "80", {"unit_of_measurement": "Bq/m\u00b3"}
        )
        hass.states.async_set("sensor.in_t", "21", {"unit_of_measurement": "\u00b0C"})
        hass.states.async_set("sensor.in_h", "50", {"unit_of_measurement": "%"})

    # -- action generation --

    WEIGHTS = (
        ("advance", 26),
        ("cloud_fault", 7),
        ("cloud_clear", 5),
        ("cloud_values", 12),
        ("cloud_topology", 3),
        ("cloud_misc", 3),
        ("udp", 14),
        ("service", 16),
        ("services_parallel", 3),
        ("options", 2),
        ("entity_toggle", 2),
        ("external", 3),
        ("reload", 1),
        ("unload_load", 1),
        ("restart", 1),
        ("quiet", 1),
    )

    def draw(self) -> Action:
        rng = self.rng
        names, weights = zip(*self.WEIGHTS, strict=True)
        name = rng.choices(names, weights)[0]
        return getattr(self, f"_gen_{name}")()

    def _gen_advance(self) -> Action:
        return Action("advance", {"seconds": self.rng.choice(JUMPS)})

    def _gen_cloud_fault(self) -> Action:
        rng = self.rng
        kind = rng.choice(
            ["http", "http", "timeout", "conn", "badjson", "garbage", "partial", "lost"]
        )
        return Action(
            "cloud_fault",
            {
                "kind": kind,
                "scope": rng.choice(
                    ["all", "all", "read", "status", "houses", "write", "auth"]
                ),
                "code": rng.choice([400, 401, 403, 404, 406, 429, 500, 502, 503]),
                "remaining": rng.choice([None, 1, 2, 3, 5, 20]),
                "variant": rng.randrange(1000),
            },
        )

    def _gen_cloud_clear(self) -> Action:
        return Action("cloud_clear", {})

    def _gen_cloud_values(self) -> Action:
        rng = self.rng
        serial = rng.choice(SERIALS)
        field_name = rng.choice(
            [
                "temperature",
                "humidity",
                "operatingMode",
                "fanSpeed",
                "humidityLevel",
                "lightSensorLevel",
                "filtersStatus",
                "humidityAlarm",
                "nightAlarm",
                "airQuality",
                "signalStrenght",
                "isScheduled",
                "offline",
                "bad",
            ]
        )
        pick = rng.random()
        return Action(
            "cloud_values",
            {
                "serial": serial,
                "field": field_name,
                "pick": pick,
                "n": rng.randrange(99),
            },
        )

    def _gen_cloud_topology(self) -> Action:
        rng = self.rng
        return Action(
            "cloud_topology",
            {
                "what": rng.choice(
                    ["second", "gemini", "master", "role", "rename", "second"]
                ),
                "n": rng.randrange(3),
            },
        )

    def _gen_cloud_misc(self) -> Action:
        return Action(
            "cloud_misc",
            {
                "what": self.rng.choice(
                    ["turbo", "login", "reset_works", "schedule", "probe"]
                ),
                "value": self.rng.random() < 0.5,
            },
        )

    def _gen_udp(self) -> Action:
        rng = self.rng
        kind = rng.choice(
            [
                "valid",
                "valid",
                "valid",
                "conflict",
                "garbage",
                "short",
                "foreign_house",
                "wrong_port",
                "flood",
                "other_host",
                "reverse",
            ]
        )
        return Action(
            "udp",
            {
                "kind": kind,
                "serial": rng.choice([MASTER, MASTER, SECOND, GEMINI]),
                "n": rng.choice([1, 1, 2, 5, 40, 300]),
                "seed": rng.randrange(10**6),
            },
        )

    def _gen_service(self) -> Action:
        return Action("service", self._service_spec())

    def _gen_services_parallel(self) -> Action:
        return Action(
            "services_parallel",
            {"calls": [self._service_spec() for _ in range(self.rng.randint(2, 5))]},
        )

    def _service_spec(self) -> dict[str, Any]:
        rng = self.rng
        kind = rng.choice(
            [
                "fan",
                "fan",
                "climate",
                "climate",
                "select",
                "select",
                "switch",
                "button",
                "set_state",
                "set_state",
                "calendar",
                "calendar",
                "rename",
                "unknown_entity",
            ]
        )
        return {"kind": kind, "pick": rng.random(), "seed": rng.randrange(10**6)}

    def _gen_options(self) -> Action:
        return Action("options", {"seed": self.rng.randrange(10**6)})

    def _gen_entity_toggle(self) -> Action:
        return Action(
            "entity_toggle",
            {"pick": self.rng.random(), "disable": self.rng.random() < 0.6},
        )

    def _gen_external(self) -> Action:
        return Action("external", {"seed": self.rng.randrange(10**6)})

    def _gen_reload(self) -> Action:
        return Action("reload", {})

    def _gen_unload_load(self) -> Action:
        return Action("unload_load", {"gap": self.rng.choice([0, 60, 3600, 86400])})

    def _gen_restart(self) -> Action:
        return Action("restart", {"gap": self.rng.choice([0, 30, 600, 7200])})

    def _gen_quiet(self) -> Action:
        return Action("quiet", {})

    # -- running --

    async def run(self, steps: int) -> None:
        for _ in range(steps):
            await self.step(self.draw())

    async def run_actions(self, actions: list[Action]) -> None:
        for action in actions:
            await self.step(action)

    async def step(self, action: Action) -> None:
        self.trace.append(action)
        self.steps += 1
        before = len(self.world.requests)
        try:
            await getattr(self, f"_do_{action.name}")(**action.params)
            await self.settle()
            self._watch("after " + action.name)
            self.check_now()
        except Violation as err:
            raise self._failure(err) from err
        except Exception as err:
            raise self._failure(err) from err
        self.last_requests = len(self.world.requests) - before

    def _failure(self, err: BaseException) -> AssertionError:
        base = max(len(self.trace) - 12, 0)
        tail = "\n".join(
            f"  {base + i:4d} {a!r}" for i, a in enumerate(self.trace[base:])
        )
        return AssertionError(
            f"monkey seed={self.seed} start={self.start} step={self.steps}: "
            f"{type(err).__name__}: {err}\nlast actions "
            f"(total {len(self.trace)}):\n{tail}"
        )

    # -- time --

    async def _do_advance(self, seconds: int) -> None:
        hass = self.hass
        requests_before = len(self.world.requests)
        start = time.monotonic()
        if seconds <= 7200:
            # steps of at most 60 s keep the engines' own gap rules realistic
            step = STEP_SECONDS if seconds <= 1800 else 60
            remaining = seconds
            while remaining > 0:
                chunk = min(step, remaining)
                remaining -= chunk
                self.freezer.tick(timedelta(seconds=chunk))
                async_fire_time_changed(hass)
                await self.settle()
                self._watch("fine")
        else:
            # a clock jump (suspend): everything that is due fires once
            self.freezer.tick(timedelta(seconds=seconds))
            async_fire_time_changed(hass)
            await self.settle()
            for _ in range(6):
                self.freezer.tick(timedelta(seconds=60))
                async_fire_time_changed(hass)
                await self.settle()
                self._watch("after-jump")
        elapsed = max(time.monotonic() - start, 1.0)
        self._budget(len(self.world.requests) - requests_before, elapsed)

    def _budget(self, requests: int, elapsed: float) -> None:
        """Bound the requests of a stretch of time (reads and writes together)."""
        self.stats["requests"] += requests
        minutes = elapsed / 60.0
        # one poll per minute is at most ~9 requests with retries and discovery;
        # UDP-triggered refreshes and read-backs add to it
        allowed = 30 + 14 * minutes if minutes <= 120 else 30 + 14 * 120
        if requests > allowed:
            raise Violation(
                f"{requests} cloud requests in {elapsed:.0f} s (allowed {allowed:.0f})"
            )
        if minutes >= 1:
            self.requests_per_hour_max = max(
                self.requests_per_hour_max, requests / minutes * 60
            )

    # -- cloud actions --

    async def _do_cloud_fault(
        self, kind: str, scope: str, code: int, remaining: int | None, variant: int
    ) -> None:
        self.world.fault = Fault(kind, scope, code, remaining, variant)
        if kind in ("partial", "garbage") and scope in ("all", "houses", "read"):
            # a damaged discovery can drop units (BUG-MONKEY-02, BUG-MONKEY-03)
            self.amnesty.update(SERIALS)
            self.amnesty.add("group")
        self.ticks_last_fault = time.monotonic()

    async def _do_cloud_clear(self) -> None:
        self.world.fault = None

    async def _do_cloud_values(
        self, serial: str, field: str, pick: float, n: int
    ) -> None:
        world = self.world
        status = world.statuses[serial]
        if field == "temperature":
            status[field] = pick * 60 - 20 if n % 5 else (-40, 60, 0, -273)[n % 4]
        elif field == "humidity":
            status[field] = round(pick * 100) if n % 5 else (0, 100, 101, -1)[n % 4]
        elif field == "operatingMode":
            status[field] = MODES[int(pick * len(MODES)) % len(MODES)]
        elif field == "fanSpeed":
            status[field] = ("Low", "Medium", "High", "Night")[int(pick * 4) % 4]
        elif field == "humidityLevel":
            status[field] = HUMIDITY_LEVELS[int(pick * 3) % 3]
        elif field == "lightSensorLevel":
            status[field] = ("Off", "Low", "Medium")[int(pick * 3) % 3]
        elif field == "filtersStatus":
            order = {"Good": 0, "Medium": 1, "Bad": 2}
            current = order.get(str(status.get(field)), 0)
            if pick < 0.2:
                world.set_filter(serial, "Good")
            else:
                world.set_filter(serial, FILTERS[min(current + 1, 2)])
        elif field in ("humidityAlarm", "nightAlarm"):
            status[field] = pick < 0.5
        elif field == "airQuality":
            status[field] = QUALITY[int(pick * 3) % 3]
        elif field == "signalStrenght":
            status[field] = (int(pick * 100), -5, 400, 0)[n % 4]
        elif field == "isScheduled":
            status[field] = SCHEDULE_STATES[int(pick * 3) % 3]
        elif field == "offline":
            world.offline.symmetric_difference_update({serial})
        else:  # bad: a value of the wrong kind
            key = (
                "temperature",
                "humidity",
                "fanSpeed",
                "operatingMode",
                "airQuality",
            )[n % 5]
            status[key] = (
                None,
                "abc",
                float("nan"),
                float("inf"),
                10**30,
                [1],
                True,
                "",
            )[int(pick * 8) % 8]

    def _forget_totals(self, serial: str | None) -> None:
        """Counters of a unit the cloud dropped start again (see the report)."""
        registry = er.async_get(self.hass)
        for entity_id in list(self.totals):
            item = registry.async_get(entity_id)
            unique = item.unique_id if item is not None else entity_id
            if (
                serial is None
                or unique.startswith(serial)
                or unique.startswith(("house_", "zone_"))
            ):
                self.totals.pop(entity_id)

    async def _do_cloud_topology(self, what: str, n: int) -> None:
        world = self.world
        before = set(world.present)
        if what == "second":
            world.present.symmetric_difference_update({SECOND})
        elif what == "gemini":
            world.present.symmetric_difference_update({GEMINI})
        elif what == "master":
            world.present.symmetric_difference_update({MASTER})
        elif what == "role":
            world.second_role = ROLES[n % 3]
        elif what == "rename":
            world.names[SERIALS[n % 3]] = f"Unit {n}"
        if not world.present:
            world.present.add(MASTER)
        self.amnesty.update(before - world.present)
        if before != world.present:
            self.amnesty.add("group")

    def _is_group(self, entity_id: str) -> bool:
        item = er.async_get(self.hass).async_get(entity_id)
        unique = item.unique_id if item is not None else entity_id
        return unique.startswith(("house_", "zone_")) or unique[:1].isdigit()

    async def _do_cloud_misc(self, what: str, value: bool) -> None:
        world = self.world
        if what == "turbo":
            world.turbo_flag = value
        elif what == "login":
            world.login_ok = value
        elif what == "reset_works":
            world.reset_works = value
        elif what == "schedule":
            world.has_schedule = value
        elif what == "probe":
            self.probe.return_value = {}

    # -- UDP --

    def _state_byte(self, serial: str) -> int:
        status = self.world.statuses[serial]
        mode = status.get("operatingMode")
        direction = 0 if mode == "Off" else 1
        speed = {"Night": 0, "Low": 1, "Medium": 2, "High": 3}.get(
            str(status.get("fanSpeed")), 1
        )
        return (2 << 4) | (direction << 2) | speed

    async def _do_udp(self, kind: str, serial: str, n: int, seed: int) -> None:
        rng = random.Random(seed)
        listeners = [
            item
            for item in MonkeyListener.instances
            if item._running and item.house_id == HOUSE_ID
        ]
        if not listeners:
            return
        listener = listeners[-1]
        zone = ZONE_OF.get(serial, 1)
        host, port = "192.0.2.10", 46000 + zone
        count = n
        for index in range(count):
            data: bytes
            if kind == "valid":
                data = udp_frame(zone, self._state_byte(serial))
            elif kind == "conflict":
                data = udp_frame(zone, rng.randrange(256))
            elif kind == "garbage":
                data = bytes(rng.randrange(256) for _ in range(rng.randrange(0, 40)))
            elif kind == "short":
                data = udp_frame(zone, self._state_byte(serial))[: rng.randrange(7)]
            elif kind == "foreign_house":
                data = udp_frame(zone, self._state_byte(serial), rng.randrange(2**32))
            elif kind == "wrong_port":
                port = rng.choice([1, 46000, 46000 + zone + 1, 65535])
                data = udp_frame(zone, self._state_byte(serial))
            elif kind == "other_host":
                host = f"198.51.100.{rng.randrange(1, 250)}"
                data = udp_frame(zone, rng.randrange(256))
            elif kind == "reverse":
                state = self._state_byte(serial) ^ (0b11 << 2 if index % 2 else 0)
                data = udp_frame(zone, state)
            else:  # flood
                data = udp_frame(zone, rng.randrange(256))
            listener.deliver(zone, data, host, port)
            self.udp_ever_sent = True
            if kind in ("reverse",) and index % 2:
                await self.settle()
                self.freezer.tick(timedelta(seconds=rng.choice([30, 70, 71, 80])))
        self.stats["udp_frames"] += count
        await self.settle()

    # -- services --

    def _entities(self, domain: str) -> list[str]:
        if self.entry is None:
            return []
        registry = er.async_get(self.hass)
        return sorted(
            item.entity_id
            for item in er.async_entries_for_config_entry(registry, self.entry.entry_id)
            if item.domain == domain and item.disabled_by is None
        )

    def _target(self, rng: random.Random, domain: str) -> str:
        found = self._entities(domain)
        if not found or rng.random() < 0.04:
            return f"{domain}.does_not_exist"
        return rng.choice(found)

    def _build_call(
        self, spec: dict[str, Any]
    ) -> tuple[str, str, dict[str, Any], bool]:
        rng = random.Random(spec["seed"])
        kind = spec["kind"]
        ha = lambda values: [API_TO_HA[value] for value in values]  # noqa: E731
        junk = rng.random() < 0.25

        def pick(options: list[Any], bad: Any = "bogus") -> Any:
            if junk and rng.random() < 0.7:
                return rng.choice([bad, "", None, 7, "OFF", " night "])
            return rng.choice(options)

        if kind == "fan":
            entity = self._target(rng, "fan")
            service = rng.choice(
                ["turn_on", "turn_off", "set_percentage", "set_preset_mode", "toggle"]
            )
            data: dict[str, Any] = {"entity_id": entity}
            if service == "turn_on" and rng.random() < 0.5:
                data["percentage"] = rng.choice([0, 1, 33, 34, 66, 67, 100, 101, -5])
                if rng.random() < 0.3:
                    data["preset_mode"] = pick(["night"])
            if service == "set_percentage":
                data["percentage"] = rng.choice(
                    [0, 1, 25, 33, 50, 67, 100, 150, -1, 3.5, "x"]
                )
            if service == "set_preset_mode":
                data["preset_mode"] = pick(["night", "smart", "auto"])
            return "fan", service, data, False
        if kind == "climate":
            entity = self._target(rng, "climate")
            service = rng.choice(
                [
                    "set_hvac_mode",
                    "set_preset_mode",
                    "set_fan_mode",
                    "set_humidity",
                    "turn_on",
                    "turn_off",
                ]
            )
            data = {"entity_id": entity}
            if service == "set_hvac_mode":
                data["hvac_mode"] = pick(["off", "fan_only", "heat", "auto"])
            elif service == "set_preset_mode":
                data["preset_mode"] = pick(ha(MODES))
            elif service == "set_fan_mode":
                data["fan_mode"] = pick(["low", "medium", "high", "turbo"])
            elif service == "set_humidity":
                data["humidity"] = rng.choice([0, 30, 40, 50, 60, 70, 100, 101, -4, 55])
            return "climate", service, data, False
        if kind == "select":
            entity = self._target(rng, "select")
            options = [*ha(MODES), "low", "medium", "high", "dry", "normal", "moist"]
            return (
                "select",
                "select_option",
                {"entity_id": entity, "option": pick(options)},
                False,
            )
        if kind == "switch":
            return (
                "switch",
                rng.choice(["turn_on", "turn_off", "toggle"]),
                {"entity_id": self._target(rng, "switch")},
                False,
            )
        if kind == "button":
            return "button", "press", {"entity_id": self._target(rng, "button")}, False
        if kind == "set_state":
            data = {"entity_id": self._target(rng, "fan")}
            for field_name, values in (
                ("operating_mode", MODES),
                ("fan_speed", WRITABLE_FAN_SPEEDS),
                ("humidity_level", HUMIDITY_LEVELS),
                ("light_sensor_level", LIGHT_SENSOR_LEVELS[1:]),
            ):
                if rng.random() < 0.45:
                    data[field_name] = pick(ha(values))
            return DOMAIN, "set_state", data, False
        if kind == "calendar":
            entity = self._target(rng, "calendar")
            service = rng.choice(
                [
                    "set_time_slot",
                    "set_time_slot",
                    "delete_time_slot",
                    "clear_schedule",
                    "copy_schedule_day",
                    "get_schedule",
                ]
            )
            days = [
                "monday",
                "tuesday",
                "wednesday",
                "thursday",
                "friday",
                "saturday",
                "sunday",
            ]
            data = {"entity_id": entity}
            if service == "set_time_slot":
                if rng.random() < 0.6:
                    data["day"] = pick(days)
                    data["start"] = rng.choice(
                        ["06:00:00", "00:00:00", "23:59:00", "25:00", "x"]
                    )
                    data["end"] = rng.choice(
                        ["07:30:00", "23:59:59", "05:00:00", "00:00:00"]
                    )
                    data["operating_mode"] = pick(ha(MODES))
                    data["fan_speed"] = pick(ha(WRITABLE_FAN_SPEEDS))
                    data["humidity_level"] = pick(ha(HUMIDITY_LEVELS))
                    data["light_sensor_level"] = pick(ha(LIGHT_SENSOR_LEVELS[1:]))
                else:
                    data["slot_id"] = rng.choice([1, 2, 3, 99, 0, -1])
                    data["fan_speed"] = pick(ha(WRITABLE_FAN_SPEEDS))
            elif service == "delete_time_slot":
                data["slot_id"] = rng.choice([1, 2, 3, 99, 0, "x"])
            elif service == "clear_schedule":
                data["confirm"] = rng.choice([True, True, False])
            elif service == "copy_schedule_day":
                data["source_day"] = pick(days)
                data["target_days"] = rng.choice(
                    [[days[1]], days[1:4], [], "friday", ["monday", "monday"]]
                )
                data["confirm"] = rng.choice([True, True, False])
            return (
                DOMAIN if service != "x" else "calendar",
                service,
                data,
                service == "get_schedule",
            )
        if kind == "rename":
            service = rng.choice(["rename_device", "rename_zone", "rename_house"])
            name = rng.choice(
                [
                    "Kitchen",
                    "",
                    "   ",
                    "x" * 200,
                    "K\u00fcche \u2603",
                    "  padded  ",
                    "line\nbreak",
                    "tab\tname",
                    "\u202eRTL",
                    "a" * 30,
                    "0",
                ]
            )
            data = {"name": name}
            found = self._entities(rng.choice(["sensor", "fan", "climate"]))
            if found and rng.random() > 0.1:
                data["entity_id"] = rng.choice(found)
            elif rng.random() < 0.5:
                data["entity_id"] = ["fan.does_not_exist"]
            return DOMAIN, service, data, False
        return "fan", "turn_on", {"entity_id": "fan.does_not_exist"}, False

    async def _call(self, spec: dict[str, Any]) -> None:
        domain, service, data, response = self._build_call(spec)
        self.stats["service_calls"] += 1
        try:
            await self.drive(
                self.hass.services.async_call(
                    domain, service, data, blocking=True, return_response=response
                )
            )
            self.stats["service_ok"] += 1
        except vol.Invalid:
            self.stats["service_invalid"] += 1
        except HomeAssistantError as err:
            self.stats["service_error"] += 1
            self.stats[
                f"err:{getattr(err, 'translation_key', None) or type(err).__name__}"
            ] += 1
            self._check_error_text(domain, service, err)
        except Exception as err:
            import traceback

            frames = "".join(traceback.format_tb(err.__traceback__)[-4:])
            raise Violation(
                f"{domain}.{service} {data!r} raised {type(err).__name__}: {err}"
                f"\n{frames}"
            ) from err

    def _check_error_text(self, domain: str, service: str, err: Exception) -> None:
        text = str(err)
        key = getattr(err, "translation_key", None)
        if not text.strip():
            raise Violation(f"{domain}.{service}: empty error text ({err!r})")
        if re.search(r"\{[a-z_]+\}", text):
            raise Violation(f"{domain}.{service}: placeholder left in {text!r}")
        if key and text == key:
            raise Violation(f"{domain}.{service}: untranslated error {text!r}")
        if "400: Bad Request" in text:
            raise Violation(f"{domain}.{service}: generic error text {text!r}")

    async def _do_service(self, **spec: Any) -> None:
        await self._call(spec)

    async def _do_services_parallel(self, calls: list[dict[str, Any]]) -> None:
        results = await asyncio.gather(
            *(self._call(spec) for spec in calls), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result

    # -- options, entities, life cycle --

    def _random_options(self, seed: int) -> dict[str, Any]:
        rng = random.Random(seed)
        options: dict[str, Any] = {
            "local_udp": rng.choice(["on", "on", "auto", "off"]),
            "scan_interval": rng.choice([30, 60, 60, 120, 600]),
            "raw_variants": rng.random() < 0.3,
            "average_window_min": rng.choice([1, 5, 30, 240]),
            "availability_failure_threshold": rng.choice([1, 3, 10]),
            "command_coalesce_ms": rng.choice([0, 400, 10000]),
            "filter_basis": rng.choice(["operating", "on_time"]),
            "slave_filter_soft_reset": rng.random() < 0.3,
        }
        if rng.random() < 0.5:
            options["outdoor_temperature"] = "sensor.out_t"
            options["outdoor_humidity"] = "sensor.out_h"
        if rng.random() < 0.2:
            options["outdoor_weather"] = "weather.out"
        if rng.random() < 0.5:
            options["room_volumes"] = {MASTER: 40.0, GEMINI: 30.0, SECOND: 25.0}
        if rng.random() < 0.4:
            options["radon_entities"] = ["sensor.radon"]
            options["radon_protection_fan"] = rng.choice(["low", "medium", "high"])
            options["radon_threshold"] = rng.choice([100, 300])
        if rng.random() < 0.3:
            options["dewpoint_indoor_temp_entity"] = "sensor.in_t"
            options["dewpoint_indoor_humidity_entity"] = "sensor.in_h"
            options["dewpoint_outdoor_temp_entity"] = "sensor.out_t"
            options["dewpoint_outdoor_humidity_entity"] = "sensor.out_h"
            options["dewpoint_lost_action"] = rng.choice(["keep", "fallback"])
            options["dewpoint_fallback_fan"] = rng.choice(["low", "medium"])
        self.world.lenient_fields = "radon_entities" in options or any(
            key.startswith("dewpoint") for key in options
        )
        return options

    async def _do_options(self, seed: int) -> None:
        self.options = self._random_options(seed)
        assert self.entry is not None
        self.hass.config_entries.async_update_entry(self.entry, options=self.options)
        if self.loaded:
            await self.drive(self.hass.config_entries.async_reload(self.entry.entry_id))
        else:
            await self.load()
        self.stats["option_changes"] += 1

    async def _do_entity_toggle(self, pick: float, disable: bool) -> None:
        if self.entry is None:
            return
        registry = er.async_get(self.hass)
        items = sorted(
            er.async_entries_for_config_entry(registry, self.entry.entry_id),
            key=lambda item: item.entity_id,
        )
        if not items:
            return
        item = items[int(pick * len(items)) % len(items)]
        registry.async_update_entity(
            item.entity_id,
            disabled_by=er.RegistryEntryDisabler.USER if disable else None,
        )
        self.stats["entity_toggles"] += 1

    async def _do_external(self, seed: int) -> None:
        rng = random.Random(seed)
        values = [
            "8",
            "0",
            "-30",
            "unknown",
            "unavailable",
            "abc",
            "nan",
            "",
            "1e9",
            "75",
        ]
        for entity, unit in (
            ("sensor.out_t", "\u00b0C"),
            ("sensor.out_h", "%"),
            ("sensor.radon", rng.choice(["Bq/m\u00b3", "pCi/L", "ppm"])),
            ("sensor.in_t", "\u00b0C"),
            ("sensor.in_h", "%"),
        ):
            if rng.random() < 0.6:
                self.hass.states.async_set(
                    entity,
                    rng.choice([*values, str(rng.randrange(0, 600))]),
                    {"unit_of_measurement": unit},
                )

    async def _do_reload(self) -> None:
        if self.loaded:
            assert self.entry is not None
            await self.drive(self.hass.config_entries.async_reload(self.entry.entry_id))
            self.stats["reloads"] += 1
        else:
            await self.load()

    async def _do_unload_load(self, gap: int) -> None:
        if self.loaded:
            await self.unload()
            self.check_released_after_first_unload()
        if gap:
            self.freezer.tick(timedelta(seconds=gap))
            async_fire_time_changed(self.hass)
            await self.settle()
        await self.load()

    def check_released_after_first_unload(self) -> None:
        if self.baseline is None:
            self.baseline = self._footprint()

        else:
            self.check_released()

    async def _do_restart(self, gap: int) -> None:
        """Stop and start Home Assistant with the persisted storage."""
        if self.loaded:
            await self._dump_restore_states()
            await self.unload()
            self.check_released_after_first_unload()
        if gap:
            self.freezer.tick(timedelta(seconds=gap))
        await self._reload_restore_states()
        await self.load()
        self.stats["restarts"] += 1

    async def _dump_restore_states(self) -> None:
        from homeassistant.helpers import restore_state

        try:
            await restore_state.async_get(self.hass).async_dump_states()
        except Exception:  # restore data is not part of every test hass
            self.restored = False

    async def _reload_restore_states(self) -> None:
        from homeassistant.helpers import restore_state

        try:
            await restore_state.async_get(self.hass).async_load()
        except Exception:
            self.restored = False

    async def _do_quiet(self) -> None:
        """Ten minutes of nothing, twice: the second must not change any state."""
        world = self.world
        if not self.loaded:
            return
        saved = (world.fault, set(world.offline))
        world.fault = None
        await self._quiet_step(13 * 3600)  # beyond the longest hold (12 h)
        window = int(self.options.get("average_window_min", 30))
        window += 3 * int(self.options.get("scan_interval", 60)) // 60
        for _ in range(
            max(2 * window + 15, 130)
        ):  # the averages fill their window again
            await self._quiet_step(60)
        for _ in range(40):  # a further stretch that may still show a late settle
            await self._quiet_step(30)
        local_date = dt_util.now().date()
        changes: Counter[str] = Counter()
        details: dict[str, Any] = {}

        def on_change(event: Any) -> None:
            old, new = event.data.get("old_state"), event.data.get("new_state")
            if old is None or new is None:
                return
            if old.state == new.state and old.attributes == new.attributes:
                return
            changes[event.data["entity_id"]] += 1
            details.setdefault(
                event.data["entity_id"],
                (
                    old.state,
                    new.state,
                    _attribute_diff(old, new),
                    str(dt_util.utcnow()),
                ),
            )

        window_start = str(dt_util.utcnow())
        unsubscribe = self.hass.bus.async_listen("state_changed", on_change)
        try:
            for _ in range(20):
                await self._quiet_step()
        finally:
            unsubscribe()
        if dt_util.now().date() == local_date and changes:
            noisy = {
                eid: count
                for eid, count in changes.items()
                if not self._explained_change(eid)
            }
            if noisy:
                shown = {eid: (count, details.get(eid)) for eid, count in noisy.items()}
                raise Violation(
                    f"states changed without any input (window from {window_start}): "
                    f"{shown}"
                )
        world.fault = saved[0]

    async def _quiet_step(self, seconds: int = 30) -> None:
        self.freezer.tick(timedelta(seconds=seconds))
        async_fire_time_changed(self.hass)
        await self.settle()
        self._watch("quiet")

    def _explained_change(self, entity_id: str) -> bool:
        """Entities that integrate the time (counters) or report the clock."""
        state = self.hass.states.get(entity_id)
        if state is None:
            return True
        if state.attributes.get("state_class") == "total_increasing":
            return True
        unique = ""
        registry = er.async_get(self.hass).async_get(entity_id)
        if registry is not None:
            unique = registry.unique_id
        timeish = (
            "runtime_",
            "operating_hours",
            "_today",
            "_since",
            "filter_hours",
            "filter_remaining",
            "powered_on",
            "failed_readings",
            "last_failure",
            "_age",
            "_confirmed",
            "alarm_duration",
            "cloud_success_rate",
            "cloud_last_latency",
            "consecutive_failures",
            "last_failure_kind",
            "_cloud_connection",
            "_local_connection",
            "filter_alarm_predicted",
        )
        return any(token in unique for token in timeish)

    # -- invariants --

    def check_now(self, final: bool = False) -> None:
        world = self.world
        if world.violations:
            raise Violation("cloud write rule: " + "; ".join(world.violations[:5]))
        if self.loop_errors:
            context = self.loop_errors[0]
            raise Violation(
                f"unhandled exception in the loop: {context.get('message')} "
                f"{context.get('exception')!r}"
            )
        self._check_logs()
        self._check_states()
        self._check_sizes()

    def _check_logs(self) -> None:
        fresh = self.errors.records
        self.errors.records = []
        for record in fresh:
            message = record.getMessage()
            if (
                message.startswith("Derived data update failed")
                and record.exc_info
                and record.exc_info[0] is OverflowError
            ):
                self.stats["BUG-MONKEY-01"] += 1  # known, see the regression test
                continue
            allowed_window = time.monotonic() - self.ticks_last_fault < 7 * 86400
            if ERROR_ALLOWED.match(message) and (
                allowed_window or self.world.offline or self.world.fault
            ):
                continue
            raise Violation(
                f"ERROR log line from {record.name}: {message[:300]}"
                + (f" ({record.exc_info[0].__name__})" if record.exc_info else "")
            )

    def _check_states(self) -> None:
        if self.entry is None:
            return
        registry = er.async_get(self.hass)
        ids = {
            item.entity_id
            for item in er.async_entries_for_config_entry(registry, self.entry.entry_id)
        }
        today = dt_util.now().date()
        for serial, count in self.world.filter_resets.items():
            self.reset_credit[serial] += count - self.seen_resets[serial]
            self.seen_resets[serial] = count
        for entity_id in ids:
            state = self.hass.states.get(entity_id)
            if state is None:
                continue
            value = state.state
            if value in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                continue
            attrs = state.attributes
            numeric = (
                state.domain == "sensor"
                and (
                    attrs.get("state_class") is not None
                    or attrs.get("unit_of_measurement") is not None
                )
                and attrs.get("device_class") not in ("timestamp", "date", "enum")
            )
            if numeric:
                try:
                    number = float(value)
                except ValueError as err:
                    raise Violation(
                        f"{entity_id}: numeric sensor has state {value!r}"
                    ) from err
                if not math.isfinite(number):
                    raise Violation(f"{entity_id}: state {value!r}")
                if attrs.get("state_class") == "total_increasing":
                    previous = self.totals.get(entity_id)
                    if previous is not None and number < previous - 1e-6:
                        if self._documented_reset(entity_id, today):
                            self.stats["total_resets"] += 1
                        else:
                            raise Violation(
                                f"{entity_id}: total_increasing fell "
                                f"{previous} -> {number} (unique id "
                                f"{er.async_get(self.hass).async_get(entity_id).unique_id}"
                                f", credits {dict(self.reset_credit)}, "
                                f"amnesty {sorted(self.amnesty)})"
                            )
                    self.totals[entity_id] = number
            else:
                lowered = value.lower()
                if lowered in ("nan", "inf", "-inf", "infinity", "-infinity"):
                    raise Violation(f"{entity_id}: state {value!r}")
        self.total_dates["last"] = today

    def _documented_reset(self, entity_id: str, today: Any) -> bool:
        """A daily counter starts again at midnight; a filter counter at a reset."""
        if self.total_dates.get("last") != today:
            return True
        registry = er.async_get(self.hass).async_get(entity_id)
        unique = registry.unique_id if registry is not None else entity_id
        if (
            unique.startswith(("house_", "zone_")) or unique[:1].isdigit()
        ) and "group" in self.amnesty:
            return True
        if unique.split("_")[0] in self.amnesty:
            return True
        if "filter" not in unique:
            return False
        serial = unique.split("_")[0]
        if self.reset_credit[serial] > 0:
            self.reset_credit[serial] -= 1
            return True
        return False

    def _check_sizes(self) -> None:
        self.max_tasks = max(self.max_tasks, len(asyncio.all_tasks()))
        self.max_timers = max(self.max_timers, len(self.hass.loop._scheduled))
        if not self.loaded:
            return
        runtime = self.entry.runtime_data  # type: ignore[union-attr]
        biggest = 0
        seen: set[int] = set()
        for name in ("coordinator", "hub", "local", "analytics"):
            biggest = max(biggest, _largest(getattr(runtime, name), seen, 0))
        self.max_container = max(self.max_container, biggest)
        if biggest > 20_000:
            raise Violation(f"a container grew to {biggest} items")
        if len(self.world.requests) > 0:
            self.world.requests = self.world.requests[-5000:]
        if len(self.world.writes) > 5000:
            self.world.writes = self.world.writes[-1000:]

    # -- reporting --

    def summary(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "steps": self.steps,
            "requests_per_hour_max": round(self.requests_per_hour_max),
            "max_container": self.max_container,
            "max_tasks": self.max_tasks,
            "max_timers": self.max_timers,
            "writes": len(self.world.writes),
            **dict(self.stats),
        }


def _attribute_diff(old: Any, new: Any) -> dict[str, Any]:
    keys = set(old.attributes) | set(new.attributes)
    return {
        key: (old.attributes.get(key), new.attributes.get(key))
        for key in sorted(keys)
        if old.attributes.get(key) != new.attributes.get(key)
    }


def _largest(obj: Any, seen: set[int], depth: int) -> int:
    """Return the largest container size reachable from ``obj`` (bounded walk)."""
    if depth > 3 or id(obj) in seen:
        return 0
    seen.add(id(obj))
    biggest = 0
    if isinstance(obj, dict | list | set | deque | tuple | frozenset):
        biggest = len(obj)
        items = obj.values() if isinstance(obj, dict) else obj
        if biggest > 2000:
            return biggest
        for item in list(items)[:200]:
            if isinstance(item, str | int | float | bool | bytes) or item is None:
                continue
            biggest = max(biggest, _largest(item, seen, depth + 1))
        return biggest
    attrs = getattr(obj, "__dict__", None)
    if attrs is None:
        slots = getattr(type(obj), "__slots__", ())
        attrs = {name: getattr(obj, name, None) for name in slots}
    module = getattr(type(obj), "__module__", "")
    if not module.startswith("custom_components"):
        return 0
    for value in list(attrs.values()):
        if isinstance(value, str | int | float | bool | bytes) or value is None:
            continue
        biggest = max(biggest, _largest(value, seen, depth + 1))
    return biggest


__all__ = [
    "GEMINI",
    "MASTER",
    "SECOND",
    "Action",
    "Monkey",
    "Violation",
    "World",
    "datetime",
    "json",
]
