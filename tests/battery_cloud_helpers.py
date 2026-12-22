"""A simulated cloud, a virtual clock and fuzz helpers for the cloud battery."""

from __future__ import annotations

import copy
import json
import math
import os
import random
import types
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

from aiohttp import ClientConnectionError, ClientError

PKG = "custom_components.ambientika_ventilation"
BASE_URL = "https://cloud.test"
PASSWORD = "pw-for-tests"
USERNAME = "user@example.com"
MASTER = "AA0000000001"
SLAVE = "AA0000000002"
GEMINI = "AA0000000003"


def iterations(default: int) -> int:
    """Return the fuzz iteration count (``AMB_FUZZ_ITERATIONS`` overrides it)."""
    raw = os.environ.get("AMB_FUZZ_ITERATIONS")
    if raw is None:
        return default
    try:
        return max(1, int(raw))
    except ValueError:
        return default


class VirtualClock:
    """Monotonic and wall clock that only move when a test says so."""

    def __init__(self, wall: datetime | None = None) -> None:
        self.mono = 100_000.0
        self.wall = wall or datetime(2026, 3, 27, 12, 0, tzinfo=UTC)

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.wall += timedelta(seconds=seconds)

    def jump_wall(self, seconds: float) -> None:
        """Move only the wall clock (a manual change or a time sync)."""
        self.wall += timedelta(seconds=seconds)


@contextmanager
def virtual_time(clock: VirtualClock) -> Iterator[VirtualClock]:
    """Replace the clocks of the cloud modules by ``clock`` (nothing else)."""

    class VirtualDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return clock.wall.astimezone(tz) if tz else clock.wall.replace(tzinfo=None)

    import asyncio

    async def sleep(seconds: float, result: Any = None) -> Any:
        clock.advance(max(0.0, seconds))
        await asyncio.sleep(0)
        return result

    real_asyncio = asyncio
    fake_asyncio = types.SimpleNamespace(
        Lock=real_asyncio.Lock,
        Semaphore=real_asyncio.Semaphore,
        timeout=real_asyncio.timeout,
        sleep=sleep,
    )
    fake_time = types.SimpleNamespace(
        monotonic=lambda: clock.mono, time=lambda: clock.wall.timestamp()
    )
    with ExitStack() as stack:
        stack.enter_context(patch(f"{PKG}.api.time", fake_time))
        stack.enter_context(patch(f"{PKG}.api.asyncio", fake_asyncio))
        stack.enter_context(patch(f"{PKG}.api.datetime", VirtualDatetime))
        stack.enter_context(patch(f"{PKG}.coordinator.time", fake_time))
        stack.enter_context(patch(f"{PKG}.coordinator.datetime", VirtualDatetime))
        stack.enter_context(
            patch(
                f"{PKG}.stale.dt_util",
                types.SimpleNamespace(utcnow=lambda: clock.wall),
            )
        )
        yield clock


class FakeResponse:
    """An aiohttp response double with a raw body."""

    def __init__(
        self,
        status: int = 200,
        body: str | bytes | object | None = None,
        headers: dict[str, str] | None = None,
        *,
        raw: bool = False,
        content_length: int | str | None = "auto",
    ) -> None:
        self.status = status
        self.headers = headers or {}
        if body is None:
            text = ""
        elif raw:
            text = body if isinstance(body, str) else body.decode("utf-8", "replace")  # type: ignore[union-attr]
        else:
            text = json.dumps(body)
        self._text = text
        self.content_length = len(text) if content_length == "auto" else content_length

    async def text(self) -> str:
        return self._text


class CloudSim:
    """A tiny in-memory Ambientika cloud for the real API client.

    It validates tokens, serves the read endpoints and can inject faults. All
    state is plain data so a test can change the world between two polls.
    """

    def __init__(self, clock: VirtualClock | None = None) -> None:
        self.clock = clock or VirtualClock()
        self.houses: dict[int, dict[str, Any]] = {}
        self.statuses: dict[str, dict[str, Any]] = {}
        self.offline: set[str] = set()
        self.valid_tokens: set[str] = set()
        self.token_lifetime = timedelta(days=180)
        self.password = PASSWORD
        self.feature_flags: dict[str, Any] = {
            "turboMode": True,
            "weeklyScheduler": True,
        }
        self.schedules: dict[int, Any] = {}
        self.log: list[tuple[float, str, str, dict[str, str] | None]] = []
        self.kwargs_log: list[dict[str, Any]] = []
        self.logins = 0
        self.commands: list[tuple[str, Any]] = []
        self.refreshes = 0
        self._token_counter = 0
        # fault injection -----------------------------------------------------
        self.global_fault: str | None = None
        self.endpoint_faults: dict[str, str] = {}
        self.one_shot: deque[tuple[str, FakeResponse | Exception]] = deque()
        self.hooks: list[Callable[[str, str, dict[str, str] | None], None]] = []
        self.refresh_fault: str | None = None

    # -- world -----------------------------------------------------------------

    def add_unit(
        self,
        house_id: int,
        serial: str,
        *,
        device_id: int,
        role: str = "Master",
        zone_index: int = 1,
        name: str | None = None,
        gemini: bool = False,
        scheduled: str = "NotAvailable",
        temperature: Any = 21,
        humidity: Any = 48,
    ) -> None:
        house = self.houses.setdefault(
            house_id,
            {
                "houseId": house_id,
                "houseName": f"Test House {house_id}",
                "houseZonesCount": 1,
                "houseDevicesCount": 0,
                "nonGeminiZones": [
                    {"id": house_id * 10 + 1, "name": "Zone", "rooms": []}
                ],
                "geminiDevices": [],
            },
        )
        device = {
            "id": device_id,
            "serialNumber": serial,
            "name": name or f"Unit {serial[-4:]}",
            "deviceType": "Gemini" if gemini else "Diamond",
            "role": role,
            "zoneIndex": zone_index,
            "microFwVersion": "1.0.0",
        }
        if gemini:
            house["geminiDevices"].append(device)
        else:
            zone = house["nonGeminiZones"][0]
            if not zone["rooms"]:
                zone["rooms"].append(
                    {"id": house_id * 100, "name": "LivingRoom", "devices": []}
                )
            zone["rooms"][0]["devices"].append(device)
        house["houseDevicesCount"] += 1
        self.statuses[serial] = {
            "deviceSerialNumber": serial,
            "operatingMode": "ManualHeatRecovery",
            "fanSpeed": "Medium",
            "humidityLevel": "Normal",
            "lightSensorLevel": "Low",
            "temperature": temperature,
            "humidity": humidity,
            "airQuality": "Good",
            "humidityAlarm": False,
            "filtersStatus": "Good",
            "nightAlarm": False,
            "deviceRole": role,
            "lastOperatingMode": "ManualHeatRecovery",
            "signalStrenght": 200,
            "isScheduled": scheduled,
            "isTurboAvailable": True,
        }

    def remove_unit(self, serial: str) -> None:
        for house in self.houses.values():
            for zone in house["nonGeminiZones"]:
                for room in zone["rooms"]:
                    room["devices"] = [
                        d for d in room["devices"] if d["serialNumber"] != serial
                    ]
            house["geminiDevices"] = [
                d for d in house["geminiDevices"] if d["serialNumber"] != serial
            ]
        self.statuses.pop(serial, None)
        self.offline.discard(serial)

    def devices_in(self, house_id: int) -> list[dict[str, Any]]:
        house = self.houses[house_id]
        found = [
            d
            for zone in house["nonGeminiZones"]
            for room in zone["rooms"]
            for d in room["devices"]
        ]
        found += list(house["geminiDevices"])
        return found

    def serials_in(self, house_id: int) -> list[str]:
        return [d["serialNumber"] for d in self.devices_in(house_id)]

    def drop_house(self, house_id: int) -> None:
        for serial in self.serials_in(house_id) if house_id in self.houses else []:
            self.statuses.pop(serial, None)
            self.offline.discard(serial)
        self.houses.pop(house_id, None)

    def invalidate_tokens(self) -> None:
        self.valid_tokens.clear()

    # -- request counting ---------------------------------------------------------

    def requests_between(
        self, start: float, end: float
    ) -> list[tuple[float, str, str]]:
        return [(t, m, p) for t, m, p, _ in self.log if start <= t < end]

    def count(self, path_part: str) -> int:
        return sum(1 for _, _, p, _ in self.log if path_part in p)

    # -- server ------------------------------------------------------------------

    def new_token(self) -> tuple[str, str]:
        self._token_counter += 1
        token = f"tok-{self._token_counter}"
        self.valid_tokens.add(token)
        expires = (self.clock.wall + self.token_lifetime).isoformat()
        return token, expires

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        **_kwargs: Any,
    ) -> FakeResponse:
        path = url[len(BASE_URL) :]
        self.kwargs_log.append(dict(_kwargs))
        self.log.append((self.clock.mono, method, path, params))
        for hook in list(self.hooks):
            hook(method, path, params)
        if self.one_shot and (
            self.one_shot[0][0] in ("*", path) or path.startswith(self.one_shot[0][0])
        ):
            _, item = self.one_shot.popleft()
            if isinstance(item, Exception):
                raise item
            return item
        fault = self.endpoint_faults.get(path.split("?")[0]) or self.global_fault
        if fault is not None:
            return self._fault(fault)
        return self._serve(method, path, params or {}, json, headers or {})

    @staticmethod
    def _fault(fault: str) -> FakeResponse:
        if fault.startswith("status:"):
            return FakeResponse(int(fault[7:]), {"message": "x"})
        if fault == "timeout":
            raise TimeoutError
        if fault == "connection":
            raise ClientConnectionError("down")
        if fault == "client_error":
            raise ClientError("boom")
        if fault in ("500", "502", "503", "504"):
            return FakeResponse(int(fault), {"title": "Server error"})
        if fault == "429":
            return FakeResponse(429, None, {"Retry-After": "3"})
        if fault == "429_junk":
            return FakeResponse(429, None, {"Retry-After": "soon"})
        if fault == "html":
            return FakeResponse(200, "<html>maintenance</html>", raw=True)
        if fault == "html_503":
            return FakeResponse(503, "<html>maintenance</html>", raw=True)
        if fault == "empty":
            return FakeResponse(200, None)
        if fault == "truncated":
            return FakeResponse(200, '{"zoneDevicesInfo": [{"statusPa', raw=True)
        if fault in ("401", "403", "404", "406", "400"):
            return FakeResponse(int(fault), {"message": "nope"})
        raise AssertionError(fault)

    def _authorized(self, headers: dict[str, str]) -> bool:
        auth = headers.get("Authorization", "")
        return auth.startswith("Bearer ") and auth[7:] in self.valid_tokens

    def _serve(
        self,
        method: str,
        path: str,
        params: dict[str, str],
        body: Any,
        headers: dict[str, str],
    ) -> FakeResponse:
        if path == "/Users/authenticate":
            self.logins += 1
            if not isinstance(body, dict) or body.get("password") != self.password:
                return FakeResponse(
                    401, {"message": "Username or password is incorrect"}
                )
            token, expires = self.new_token()
            return FakeResponse(
                200, {"id": 42, "jwtToken": token, "expiresAt": expires}
            )
        if not self._authorized(headers):
            return FakeResponse(401, {"title": "Unauthorized"})
        if path == "/Users/refresh-token":
            self.refreshes += 1
            if self.refresh_fault:
                return self._fault(self.refresh_fault)
            token, expires = self.new_token()
            return FakeResponse(200, {"token": token, "userId": 42, "validTo": expires})
        if path == "/House/houses-info":
            return FakeResponse(200, list(self.houses.values()))
        if path == "/House/houses":
            return FakeResponse(
                200,
                [
                    {"id": hid, "address": "1 Test Street", "timezone": 1}
                    for hid in self.houses
                ],
            )
        if path == "/Users/feature-flags":
            return FakeResponse(200, self.feature_flags)
        if path == "/Device/house-devices-status":
            try:
                house_id = int(params["houseId"])
            except (KeyError, ValueError):
                return FakeResponse(400, {"message": "bad"})
            if house_id not in self.houses:
                return FakeResponse(404, "House not found")
            infos = []
            for device in self.devices_in(house_id):
                if device["serialNumber"] in self.offline:
                    continue
                infos.append(
                    {
                        "zone": {"rooms": [{"devices": [device]}]},
                        "statusPacket": self.statuses[device["serialNumber"]],
                    }
                )
            return FakeResponse(
                200, {"zoneDevicesInfo": infos, "geminiDevicesInfo": []}
            )
        if path == "/Device/device-status":
            serial = params.get("deviceSerialNumber", "")
            if serial in self.offline:
                return FakeResponse(404, "Status packet not found!")
            if serial not in self.statuses:
                return FakeResponse(400, "Device not found")
            return FakeResponse(200, self.statuses[serial])
        if path == "/Device/change-mode":
            self.commands.append((path, body))
            return FakeResponse(200, None)
        if path == "/Device/reset-filter":
            self.commands.append((path, params))
            return FakeResponse(200, None)
        if path.startswith("/Schedule/"):
            return FakeResponse(200, {"id": 1, "timeSlots": []})
        return FakeResponse(404, {"title": "unknown"})


def make_client(sim: CloudSim, *, token: bool = True, password: str | None = PASSWORD):
    """Return a real API client wired to the simulated cloud."""
    from unittest.mock import MagicMock

    from custom_components.ambientika_ventilation.api import AmbientikaApiClient

    session = MagicMock()
    session.request = sim.request
    kwargs: dict[str, Any] = {}
    if token:
        tok, expires = sim.new_token()
        kwargs = {"token": tok, "user_id": 42, "expires_at": expires}
    return AmbientikaApiClient(session, BASE_URL, USERNAME, password, **kwargs)


# --- fuzz generators -------------------------------------------------------------

JUNK_VALUES: list[Any] = [
    None,
    True,
    False,
    0,
    -1,
    1,
    255,
    2**31,
    2**63,
    10**30,
    1.5,
    -0.0,
    1e308,
    -1e308,
    1e-320,
    float("nan"),
    float("inf"),
    float("-inf"),
    "",
    " ",
    "x",
    "NaN",
    "inf",
    "1_0",
    "1e999",
    "\u00e4\u00f6\u00fc",
    "\U0001f600" * 5,
    "\x00",
    "\u202e",
    "A" * 5000,
    [],
    [None],
    [[]],
    {},
    {"a": None},
    "Master",
    "Off",
    "Auto",
]


def junk(rng: random.Random) -> Any:
    value = rng.choice(JUNK_VALUES)
    return copy.deepcopy(value)


def mutate(rng: random.Random, value: Any, rate: float = 0.08, depth: int = 0) -> Any:
    """Return a mutated deep copy of a JSON-like value."""
    if rng.random() < rate:
        action = rng.random()
        if action < 0.45:
            return junk(rng)
        if action < 0.55 and isinstance(value, dict | list):
            return type(value)()
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for key, child in value.items():
            roll = rng.random()
            if roll < rate / 2:
                continue  # drop the key
            out[key] = mutate(rng, child, rate, depth + 1)
            if roll > 1 - rate / 2:
                out[f"{key}x"] = junk(rng)  # an unknown extra field
            if rng.random() < rate / 4:
                out[str(key).swapcase()] = out[key]  # case variant duplicate
        if rng.random() < rate / 2:
            out[rng.choice(["id", "serialNumber", "houseId", "name"])] = junk(rng)
        return out
    if isinstance(value, list):
        items = [mutate(rng, child, rate, depth + 1) for child in value]
        if items and rng.random() < rate:
            items.append(copy.deepcopy(rng.choice(items)))  # duplicate entry
        if items and rng.random() < rate / 2:
            items.pop(rng.randrange(len(items)))
        if rng.random() < rate / 2:
            items.append(junk(rng))
        return items
    return value


def finite(value: Any) -> bool:
    """Return whether a numeric value is a real, finite number (or not numeric)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return True
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False
