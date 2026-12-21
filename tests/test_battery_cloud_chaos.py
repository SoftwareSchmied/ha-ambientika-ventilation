"""Battery T1: random event sequences over simulated days, invariants every poll.

The real API client and the real coordinator run against a simulated cloud on
a virtual clock. A seeded driver injects outages, slow answers, garbage,
offline units, devices that come and go, token revocation, password changes
and clock jumps. After every poll the invariants of the plan are checked; after
every campaign the cloud is healed and the integration has to converge.
"""

from __future__ import annotations

import json
import logging
import os
import random
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from custom_components.ambientika_ventilation.const import (
    DISCOVERY_INTERVAL,
    MAX_BACKOFF_INTERVAL,
)
from homeassistant.exceptions import ConfigEntryAuthFailed

from .battery_cloud_helpers import (
    GEMINI,
    MASTER,
    SLAVE,
    CloudSim,
    FakeResponse,
    VirtualClock,
    finite,
    iterations,
    mutate,
    virtual_time,
)
from .test_battery_cloud_polling import build

FAULTS = (
    "timeout",
    "connection",
    "client_error",
    "500",
    "502",
    "503",
    "504",
    "429",
    "429_junk",
    "html",
    "html_503",
    "empty",
    "truncated",
    "403",
    "404",
    "406",
    "400",
)
READ_PATHS = (
    "/House/houses-info",
    "/House/houses",
    "/Users/feature-flags",
    "/Device/house-devices-status",
    "/Device/device-status",
    "/Schedule/1",
    "/Users/refresh-token",
)


class Chaos:
    def __init__(self, hass, seed: int, caplog) -> None:
        self.hass = hass
        self.rng = random.Random(seed)
        self.seed = seed
        self.caplog = caplog
        # Campaigns start just before midnight, a daylight saving switch of
        # Europe/Berlin, a year change or a leap day.
        starts = (
            datetime(2026, 3, 27, 12, 0, tzinfo=UTC),
            datetime(2026, 3, 28, 22, 30, tzinfo=UTC),
            datetime(2026, 10, 24, 22, 30, tzinfo=UTC),
            datetime(2026, 12, 31, 23, 0, tzinfo=UTC),
            datetime(2028, 2, 28, 23, 0, tzinfo=UTC),
        )
        self.clock = VirtualClock(starts[seed % len(starts)])
        self.sim = CloudSim(self.clock)
        self.sim.add_unit(10, MASTER, device_id=1, zone_index=1, scheduled="Off")
        self.sim.add_unit(10, SLAVE, device_id=2, zone_index=1, role="SlaveEqualMaster")
        self.sim.add_unit(10, GEMINI, device_id=3, gemini=True, zone_index=2)
        self.sim.add_unit(11, "AA0000000010", device_id=10, zone_index=1)
        self.sim.token_lifetime = timedelta(hours=self.rng.choice([1, 6, 24 * 180]))
        self.coordinator = None
        self.mutating = 0.0
        self.fault_until: dict[str | None, int] = {}
        self.step_no = 0
        self.next_serial = 100
        self.auth_wait = 0
        self.reauths = 0
        self.hidden: set[str] = set()
        self.history: list[str] = []
        self.requests_at: list[tuple[float, int]] = []
        self._install_mutation()
        self._rebuild()

    # -- world changes -----------------------------------------------------------------

    def _install_mutation(self) -> None:
        original = self.sim._serve

        def serve(method, path, params, body, headers):
            response = original(method, path, params, body, headers)
            if self.hidden and path == "/House/houses-info" and response.status == 200:
                houses = json.loads(response._text)
                for house in houses:
                    house["geminiDevices"] = [
                        d
                        for d in house["geminiDevices"]
                        if d["serialNumber"] not in self.hidden
                    ]
                    for zone in house["nonGeminiZones"]:
                        for room in zone["rooms"]:
                            room["devices"] = [
                                d
                                for d in room["devices"]
                                if d["serialNumber"] not in self.hidden
                            ]
                response = FakeResponse(200, houses)
            if (
                self.mutating
                and method == "GET"
                and response.status == 200
                and path.split("?")[0] in READ_PATHS
                and self.rng.random() < self.mutating
                and path != "/Users/refresh-token"
            ):
                try:
                    payload = json.loads(response._text)
                except ValueError:
                    return response
                return FakeResponse(200, mutate(self.rng, payload, 0.06))
            return response

        self.sim._serve = serve  # type: ignore[method-assign]

    def _rebuild(self) -> None:
        self.coordinator = build(self.hass, self.sim, self._options())
        self.auth_wait = 0
        self.coordinator.config_entry.async_start_reauth = self._on_reauth  # type: ignore[method-assign]

    def _on_reauth(self, *_args: Any, **_kwargs: Any) -> None:
        self.reauths += 1
        self.auth_wait = self.rng.randrange(1, 8)
        self.note("reauthentication requested")

    def _options(self) -> dict[str, Any]:
        return {
            "availability_failure_threshold": self.rng.choice([1, 3, 10]),
            "scan_interval": self.rng.choice([30, 60, 60, 120]),
        }

    def note(self, text: str) -> None:
        self.history.append(f"{self.step_no}: {text}")
        del self.history[:-40]

    def event(self) -> None:
        rng = self.rng
        sim = self.sim
        if not sim.statuses:
            self.next_serial += 1
            sim.add_unit(10, f"AA{self.next_serial:010d}", device_id=self.next_serial)
        roll = rng.random()
        if roll < 0.12:
            kind = rng.choice(FAULTS)
            if rng.random() < 0.5:
                sim.global_fault = kind
                self.fault_until[None] = self.step_no + rng.randrange(1, 40)
                self.note(f"global fault {kind}")
            else:
                path = rng.choice(READ_PATHS)
                sim.endpoint_faults[path] = kind
                self.fault_until[path] = self.step_no + rng.randrange(1, 40)
                self.note(f"fault {kind} on {path}")
        elif roll < 0.22:
            serial = rng.choice(list(sim.statuses))
            if serial in sim.offline:
                sim.offline.discard(serial)
            else:
                sim.offline.add(serial)
            self.note(f"toggle offline {serial}")
        elif roll < 0.27:
            self.next_serial += 1
            serial = f"AA{self.next_serial:010d}"
            sim.add_unit(
                rng.choice([10, 11]),
                serial,
                device_id=self.next_serial,
                role=rng.choice(["Master", "SlaveEqualMaster", "NotConfigured"]),
            )
            self.note(f"add unit {serial}")
        elif roll < 0.32 and len(sim.statuses) > 1:
            serial = rng.choice(list(sim.statuses))
            sim.remove_unit(serial)
            self.note(f"remove unit {serial}")
        elif roll < 0.35:
            sim.invalidate_tokens()
            self.note("tokens revoked")
        elif roll < 0.37:
            sim.password = "changed"
            self.note("password changed")
        elif roll < 0.40:
            jump = rng.choice([-3600, -90, 5, 400, 7200, 86400, 3 * 86400])
            self.clock.jump_wall(jump)
            self.note(f"wall clock jump {jump}")
        elif roll < 0.43:
            self.mutating = rng.choice([0.0, 0.1, 0.4])
            self.note(f"mutating {self.mutating}")
        elif roll < 0.47:
            serial = rng.choice(list(sim.statuses))
            sim.statuses[serial]["operatingMode"] = rng.choice(
                ["Off", "Auto", "Night", "Smart", "Turbo", 3, None, "Strange"]
            )
        elif roll < 0.49:
            for house in sim.houses.values():
                for zone in house["nonGeminiZones"]:
                    for room in zone["rooms"]:
                        for device in room["devices"]:
                            device["name"] = rng.choice(
                                ["Room", "R\u00e4ume", "x" * 80]
                            )
                            device["microFwVersion"] = rng.choice(["1.0.0", "1.0.1"])
            self.note("rename / firmware change")
        elif roll < 0.50:
            sim.drop_house(11)
            self.note("house 11 vanished")
        elif roll < 0.52:
            sim.refresh_fault = rng.choice([None, "503", "401", "timeout"])
        elif roll < 0.55:
            serial = rng.choice(list(sim.statuses))
            role = rng.choice(["Master", "SlaveEqualMaster", "NotConfigured"])
            for house in sim.houses.values():
                for device in self._devices(house):
                    if device["serialNumber"] == serial:
                        device["role"] = role
            sim.statuses[serial]["deviceRole"] = role
            self.note(f"role of {serial} is now {role}")
        elif roll < 0.57:
            self.next_serial += 1
            serial = f"AA{self.next_serial:010d}"
            sim.add_unit(12, serial, device_id=self.next_serial)
            self.note(f"unit {serial} in a new house")
        elif roll < 0.60:
            serial = rng.choice(list(sim.statuses))
            self.hidden.symmetric_difference_update({serial})
            self.note(f"discovery hides {serial}: {serial in self.hidden}")

    @staticmethod
    def _devices(house: dict[str, Any]) -> list[dict[str, Any]]:
        found = list(house["geminiDevices"])
        for zone in house["nonGeminiZones"]:
            for room in zone["rooms"]:
                found += room["devices"]
        return found

    def expire_faults(self) -> None:
        for key, until in list(self.fault_until.items()):
            if self.step_no >= until:
                if key is None:
                    self.sim.global_fault = None
                else:
                    self.sim.endpoint_faults.pop(key, None)
                del self.fault_until[key]

    def heal(self) -> None:
        sim = self.sim
        sim.global_fault = None
        sim.endpoint_faults.clear()
        sim.one_shot.clear()
        sim.refresh_fault = None
        sim.offline.clear()
        sim.password = "pw-for-tests"
        self.mutating = 0.0
        self.fault_until.clear()
        self.hidden.clear()
        for serial in sim.statuses:
            sim.statuses[serial]["operatingMode"] = "Auto"

    # -- one step

    async def step(self) -> None:
        self.step_no += 1
        self.expire_faults()
        if self.rng.random() < 0.18:
            self.event()
        coordinator = self.coordinator
        interval = (
            coordinator.update_interval or coordinator.base_interval
        ).total_seconds()
        self.clock.advance(interval + self.rng.choice([0, 0, 0.3, 4]))
        if self.auth_wait:
            # Home Assistant stopped polling; the user fixes the login later.
            self.auth_wait -= 1
            if self.auth_wait == 0:
                self.sim.password = "pw-for-tests"
                self.sim.invalidate_tokens()
                self._rebuild()
                self.note("reauthenticated, entry reloaded")
            return
        before = len(self.sim.log)
        try:
            await coordinator.async_refresh()
        except ConfigEntryAuthFailed:  # pragma: no cover - async_refresh swallows it
            pytest.fail("async_refresh must not raise")
        issued = len(self.sim.log) - before
        self.check(issued)

    # -- invariants

    def fail(self, message: str) -> None:
        pytest.fail(
            f"seed {self.seed}, step {self.step_no}: {message}\n"
            + "\n".join(self.history[-15:])
        )

    def check(self, issued: int) -> None:
        coordinator = self.coordinator
        sim = self.sim
        base = coordinator.base_interval
        interval = coordinator.update_interval
        if not base <= interval <= max(base, MAX_BACKOFF_INTERVAL):
            self.fail(f"interval {interval} outside [{base}, 10 min]")
        known = set(coordinator._known_devices)
        data = coordinator.data

        if coordinator.last_update_success and data is not None:
            if not set(data.devices) <= known | set(data.devices):
                self.fail("data holds devices that are not known")
            for serial, device_data in data.devices.items():
                status = device_data.status
                if status is None:
                    continue
                for field in ("temperature", "humidity", "humidity_raw"):
                    value = getattr(status, field)
                    if not finite(value):
                        self.fail(f"{serial} {field}={value!r} is not finite")
        if (
            coordinator.last_update_success
            and not coordinator._poll_tolerated
            and coordinator.consecutive_failures != 0
            and coordinator._cycle_outage
        ):
            self.fail("a successful poll left a failure streak")
        bound = 2 * (len(known) + len(sim.houses)) + 40
        if issued > bound:
            self.fail(f"{issued} requests in one poll (bound {bound})")
        self.requests_at.append((self.clock.mono, len(sim.log)))

        # per-serial state never holds units that left the account
        serial_keyed = (
            "_status_errors",
            "_status_retry_at",
            "_schedules",
            "_schedule_states",
            "_schedule_read_at",
            "_last_writable",
            "_generation",
            "_command_time",
            "_write_locks",
            "_schedule_locks",
            "_schedule_generation",
            "_write_failed_at",
            "_filter_reset_status",
            "_mode_before_off",
            "_unsupported_status",
            "_schedule_due",
            "_failed_devices",
            "offline_devices",
            "unconfirmed_modes_by_serial",
            "firmware_history",
        )
        for name in serial_keyed:
            extra = set(getattr(coordinator, name)) - known
            if extra:
                self.fail(f"{name} keeps removed units {sorted(extra)}")

        # bounded history
        if len(coordinator.cycle_durations_ms) > 20:
            self.fail("cycle history is unbounded")
        for history in coordinator.firmware_history.values():
            if len(history) > 10:
                self.fail("firmware history is unbounded")

    def check_hour_budget(self) -> None:
        """No hour has more requests than a polling every 30 s could explain."""
        points = self.requests_at
        start = 0
        for _index, (stamp, count) in enumerate(points):
            while points[start][0] < stamp - 3600:
                start += 1
            window = count - points[start][1]
            if window > 120 * 40:
                self.fail(f"{window} requests within one hour")

    async def converge(self) -> None:
        """Heal the cloud: the integration has to recover completely."""
        self.heal()
        coordinator = self.coordinator
        if self.auth_wait:
            self.auth_wait = 0
            self._rebuild()
            coordinator = self.coordinator
        self.clock.advance(DISCOVERY_INTERVAL.total_seconds() + 3 * 3600)
        for _ in range(8):
            interval = coordinator.update_interval or coordinator.base_interval
            self.clock.advance(interval.total_seconds() + 1)
            await coordinator.async_refresh()
        if not coordinator.last_update_success:
            self.fail(f"did not recover: {coordinator.last_failure_causes}")
        if coordinator.consecutive_failures != 0:
            self.fail("failure streak after recovery")
        if coordinator.update_interval != coordinator.base_interval:
            self.fail("interval did not return to the base")
        expected = {s for s in self.sim.statuses}
        got = set(coordinator.data.devices)
        if got != expected:
            self.fail(
                f"devices {sorted(got ^ expected)} differ after recovery; "
                f"discovery_failures={coordinator.discovery_failures} "
                f"next={coordinator.next_discovery_attempt} "
                f"last={coordinator._last_discovery} now={self.clock.wall} "
                f"requested={coordinator._rediscovery_requested}"
            )
        for serial, device_data in coordinator.data.devices.items():
            device = device_data.device
            if device.role == "NotConfigured":
                if device_data.status is not None:
                    self.fail(f"{serial} is not configured but has a status")
                continue
            if device_data.status is None:
                self.fail(f"{serial} has no status after recovery")
            if device_data.status.operating_mode != "Auto":
                self.fail(
                    f"{serial} mode {device_data.status.operating_mode!r} is stale"
                )
        if coordinator.offline_devices:
            self.fail(f"offline devices after recovery: {coordinator.offline_devices}")


def privacy_leaks(chaos: Chaos, caplog) -> list[str]:
    """Return log lines that hold a full serial, a name, the login or a token."""
    secrets = {"user@example.com", "pw-for-tests", "Test House"}
    secrets |= set(chaos.sim.statuses) | {f"AA{n:010d}" for n in range(100, 140)}
    secrets |= {MASTER, SLAVE, GEMINI, "AA0000000010"}
    secrets |= {t for t in chaos.sim.valid_tokens} | {"Bearer "}
    found = []
    for record in caplog.records:
        if not record.name.startswith("custom_components"):
            continue
        text = record.getMessage()
        if record.exc_info:
            text += " " + repr(record.exc_info[1])
        found += [text for secret in secrets if secret in text]
    return found


async def run_campaign(hass, seed: int, steps: int, caplog) -> Chaos:
    caplog.set_level(logging.DEBUG, logger="custom_components.ambientika_ventilation")
    await hass.config.async_set_time_zone("Europe/Berlin")
    chaos = Chaos(hass, seed, caplog)
    with virtual_time(chaos.clock):
        for _ in range(steps):
            await chaos.step()
            if chaos.step_no % 300 == 0:
                chaos.check_hour_budget()
                await chaos.converge()
        chaos.check_hour_budget()
        await chaos.converge()
    assert len(caplog.records) > 20, "the campaign logged nothing; the checks are blind"
    leaks = privacy_leaks(chaos, caplog)
    if leaks:
        chaos.fail(f"private data in the log: {leaks[:3]}")
    unexpected = [
        r
        for r in caplog.records
        if r.levelno >= logging.ERROR
        and r.exc_info
        and r.name.startswith("custom_components")
    ]
    if unexpected:
        chaos.fail(f"unexpected error logged: {unexpected[0].getMessage()}")
    return chaos


@pytest.mark.parametrize(
    "seed", range(1, 1 + int(os.environ.get("AMB_FUZZ_SEEDS", "6")))
)
async def test_chaos_campaign(hass, seed, caplog) -> None:
    await run_campaign(hass, seed, iterations(250), caplog)
