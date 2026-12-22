"""Battery T1: parsers, failed-reading counters, stale devices and the hub input."""

from __future__ import annotations

import copy
import math
import random
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from custom_components.ambientika_ventilation.const import DOMAIN
from custom_components.ambientika_ventilation.datapoints import DATAPOINTS
from custom_components.ambientika_ventilation.hub import AmbientikaHub, CloudHealth
from custom_components.ambientika_ventilation.models import (
    AmbientikaData,
    AmbientikaDevice,
    AmbientikaDeviceData,
    AmbientikaStatus,
    parse_house_status_metadata,
    parse_house_statuses,
    parse_houses,
    parse_schedule,
    parse_status,
)
from custom_components.ambientika_ventilation.stale import StaleDeviceTracker
from custom_components.ambientika_ventilation.unit_health import FailedReadingTracker
from homeassistant.helpers import device_registry as dr

from .battery_cloud_helpers import (
    GEMINI,
    MASTER,
    SLAVE,
    CloudSim,
    finite,
    iterations,
    mutate,
)
from .ha_testing import MockConfigEntry


def world() -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    sim = CloudSim()
    sim.add_unit(10, MASTER, device_id=1)
    sim.add_unit(10, SLAVE, device_id=2, role="SlaveOppositeMaster")
    sim.add_unit(10, GEMINI, device_id=3, gemini=True)
    houses = copy.deepcopy(list(sim.houses.values()))
    batch = {
        "zoneDevicesInfo": [
            {
                "zone": {"rooms": [{"devices": [d]}]},
                "statusPacket": sim.statuses[d["serialNumber"]],
            }
            for d in sim.devices_in(10)
            if d["deviceType"] != "Gemini"
        ],
        "geminiDevicesInfo": [
            {
                "device": d,
                "statusPacket": sim.statuses[d["serialNumber"]],
            }
            for d in sim.devices_in(10)
            if d["deviceType"] == "Gemini"
        ],
    }
    schedule = {
        "id": 5,
        "deviceId": 1,
        "timeSlots": [
            {
                "id": 1,
                "dayOfWeek": 1,
                "startTime": "06:00:00",
                "endTime": "07:00:00",
                "operatingMode": "Auto",
                "fanSpeed": "Low",
                "humidityLevel": "Normal",
                "lightSensorLevel": "Low",
            }
        ],
    }
    return houses, batch, schedule


# --- parser fuzz ----------------------------------------------------------------------


@pytest.mark.parametrize("seed", [101, 102, 103, 104])
def test_parsers_survive_mutated_payloads(seed) -> None:
    rng = random.Random(seed)
    houses, batch, schedule = world()
    status = batch["zoneDevicesInfo"][0]["statusPacket"]
    for _ in range(iterations(1500)):
        rate = rng.choice([0.03, 0.1, 0.3])
        devices = parse_houses(
            mutate(rng, houses, rate), mutate(rng, [{"id": 10, "latitude": 1.5}], rate)
        )
        for serial, device in devices.items():
            assert device.serial_number == serial
            assert serial == serial.strip() and serial
            assert device.name and device.name == device.name.strip()
            for value in (device.device_id, device.zone_id, device.house_id):
                assert value is None or type(value) is int

        parsed = parse_status(mutate(rng, status, rate), MASTER)
        for name in ("temperature", "humidity", "humidity_raw"):
            value = getattr(parsed, name)
            assert value is None or finite(value), (name, value)
        if parsed.humidity is not None:
            assert parsed.humidity <= 100
        assert parsed.serial_number

        for serial, packet in parse_house_statuses(mutate(rng, batch, rate)).items():
            assert packet.serial_number == serial and serial
        for serial, meta in parse_house_status_metadata(
            mutate(rng, batch, rate)
        ).items():
            assert serial
            assert meta.zone_index is None or type(meta.zone_index) is int
        slots = parse_schedule(mutate(rng, schedule, rate)).time_slots
        assert all(slot.slot_id is None or type(slot.slot_id) is int for slot in slots)


@pytest.mark.parametrize(
    "payload",
    [None, 5, "x", [], [None], {}, {"a": 1}, [[]], [{"houseId": "10"}], True, 1.5],
)
def test_parsers_accept_any_top_level_shape(payload) -> None:
    assert parse_houses(payload) == {}
    assert parse_houses(payload, payload) == {}
    assert parse_house_statuses(payload) == {}
    assert parse_house_status_metadata(payload) == {}
    assert parse_schedule(payload).time_slots == ()
    assert parse_status(payload, MASTER).serial_number == MASTER


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-CLOUD-02: parse_houses raises OverflowError for a coordinate that "
        "is an integer beyond the float range"
    ),
)
def test_a_huge_coordinate_does_not_break_discovery() -> None:
    houses, _, _ = world()
    parse_houses(houses, [{"id": 10, "latitude": 10**400, "longitude": 1}])


@pytest.mark.xfail(
    strict=True,
    reason="BUG-CLOUD-02: NaN and infinite coordinates are kept as house location",
)
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_coordinate_is_not_a_location(value) -> None:
    houses, _, _ = world()
    devices = parse_houses(houses, [{"id": 10, "latitude": value, "longitude": value}])
    for device in devices.values():
        assert device.house_latitude is None
        assert device.house_longitude is None


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-CLOUD-02: an integer reading beyond the float range reaches the "
        "sensor, whose state calculation raises OverflowError"
    ),
)
def test_a_huge_humidity_reading_is_not_kept_as_a_number() -> None:
    parsed = parse_status({"humidity": 10**400, "operatingMode": "Auto"}, MASTER)
    for name in ("temperature", "humidity", "humidity_raw"):
        value = getattr(parsed, name)
        assert value is None or finite(value)


def test_nan_and_infinity_text_is_not_a_reading() -> None:
    for text in ("NaN", "nan", "inf", "-inf", "Infinity", "1e999", "-1e999"):
        parsed = parse_status({"temperature": text, "humidity": text}, MASTER)
        assert parsed.temperature is None and parsed.humidity is None, text


def test_the_status_serial_wins_over_a_mismatched_house_key() -> None:
    """A packet is stored under the serial it carries, never under another one."""
    _, batch, _ = world()
    batch["zoneDevicesInfo"][0]["statusPacket"]["deviceSerialNumber"] = SLAVE
    assert SLAVE in parse_house_statuses(batch)
    assert MASTER not in parse_house_statuses(batch)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-CLOUD-04: parse_house_statuses reads the serial of a batch packet "
        "case-sensitively while parse_status reads every field regardless of case"
    ),
)
def test_batch_packets_are_read_regardless_of_capitalization() -> None:
    """Docs (RELIABILITY): field names are read regardless of capitalization."""
    _, batch, _ = world()
    pascal = {
        key[0].upper() + key[1:]: value
        for key, value in batch["zoneDevicesInfo"][0]["statusPacket"].items()
    }
    batch["zoneDevicesInfo"][0]["statusPacket"] = pascal
    assert parse_status(pascal, "X").serial_number == MASTER
    assert MASTER in parse_house_statuses(batch)


def test_documented_weekday_numbers() -> None:
    schedule = {
        "timeSlots": [{"dayOfWeek": number} for number in (0, 1, 6, 7, -1, True)]
        + [{"dayOfWeek": "saturday"}, {"dayOfWeek": "3"}]
    }
    days = [slot.day_of_week for slot in parse_schedule(schedule).time_slots]
    assert days[:3] == ["Sunday", "Monday", "Saturday"]
    assert days[3:6] == [None, None, None]
    assert days[6:] == ["Saturday", "Wednesday"]


def test_both_signal_strength_spellings() -> None:
    assert parse_status({"signalStrenght": 202}, MASTER).signal_strength == 202
    assert parse_status({"signalStrength": 204}, MASTER).signal_strength == 204


# --- failed reading counters (model test) ---------------------------------------------


@pytest.mark.parametrize("seed", [201, 202, 203])
def test_failed_reading_tracker_matches_a_reference_model(seed) -> None:
    rng = random.Random(seed)
    tracker = FailedReadingTracker()
    serials = ["A", "B", "C"]
    total = dict.fromkeys(serials, 0)
    streak = dict.fromkeys(serials, 0)
    start: dict[str, datetime | None] = dict.fromkeys(serials)
    last: dict[str, tuple[datetime, datetime, int] | None] = dict.fromkeys(serials)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    for _ in range(iterations(4000)):
        now += timedelta(seconds=rng.choice([0, 1, 30, 60, 3600]))
        serial = rng.choice(serials)
        if rng.random() < 0.03:
            tracker.forget(serial)
            total[serial] = streak[serial] = 0
            start[serial] = last[serial] = None
            continue
        failed = rng.random() < 0.45
        changed = tracker.record(serial, failed=failed, kind="x", at=now)
        if failed:
            if streak[serial] == 0:
                start[serial] = now
            streak[serial] += 1
            total[serial] += 1
            assert changed
        elif streak[serial]:
            begun = start[serial]
            assert begun is not None
            last[serial] = (begun, now, streak[serial])
            streak[serial] = 0
            start[serial] = None
            assert changed
        else:
            assert not changed
        stats = tracker.stats(serial)
        assert (stats.total, stats.streak) == (total[serial], streak[serial])
        assert stats.outage_start == start[serial]
        attributes = stats.attributes()
        assert attributes["outage_running"] is (streak[serial] > 0)
        if last[serial] is not None:
            began, ended, readings = last[serial]  # type: ignore[misc]
            assert stats.last_outage_readings == readings
            assert stats.last_outage_seconds == round((ended - began).total_seconds())
            assert stats.last_outage_seconds >= 0
    exported = tracker.export()
    import json

    json.dumps(exported)
    assert set(exported) <= set(serials)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-CLOUD-05: last_outage_seconds is negative when the wall clock was "
        "set back during the outage"
    ),
)
def test_outage_length_is_never_negative_after_a_clock_step_back() -> None:
    tracker = FailedReadingTracker()
    start = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    tracker.record("A", failed=True, kind="timeout", at=start)
    tracker.record("A", failed=False, kind=None, at=start - timedelta(hours=1))
    seconds = tracker.stats("A").last_outage_seconds
    assert seconds is not None and seconds >= 0
    assert tracker.stats("A").attributes()["last_outage_seconds"] >= 0


def test_unseen_unit_has_zero_stats_and_does_not_grow_the_tracker() -> None:
    tracker = FailedReadingTracker()
    for index in range(1000):
        assert not tracker.record(
            f"S{index}", failed=False, kind=None, at=datetime.now(UTC)
        )
        assert tracker.stats(f"S{index}").total == 0
    assert tracker.export() == {}


# --- stale device removal (model test) ------------------------------------------------


@pytest.mark.parametrize("seed", [301, 302, 303])
async def test_stale_tracker_matches_a_reference_model(hass, seed, monkeypatch) -> None:
    rng = random.Random(seed)
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    serials = [f"AA00000000{n:02d}" for n in range(6)]
    for serial in serials:
        registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, serial)}
        )
    # devices that must never be touched
    for prefix in ("cloud_", "house_", "neuracell_x_"):
        registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{prefix}x")}
        )
    clock = {"now": datetime(2026, 3, 1, tzinfo=UTC)}
    monkeypatch.setattr(
        "custom_components.ambientika_ventilation.stale.dt_util.utcnow",
        lambda: clock["now"],
    )
    tracker = StaleDeviceTracker(hass, entry)
    missing: dict[str, tuple[int, datetime]] = {}
    alive = set(serials)
    for _ in range(iterations(400)):
        clock["now"] += timedelta(seconds=rng.choice([60, 3600, 6 * 3600, 30 * 3600]))
        reported = {s for s in alive if rng.random() < 0.8}
        if rng.random() < 0.1:
            reported = set()
        removed = tracker.async_discovered(reported)
        expected_removed = []
        if reported:
            for serial in sorted(alive):
                if serial in reported:
                    missing.pop(serial, None)
                    continue
                count, first = missing.get(serial, (0, clock["now"]))
                count += 1
                missing[serial] = (count, first)
                if count >= 4 and clock["now"] - first >= timedelta(hours=24):
                    expected_removed.append(serial)
            for serial in expected_removed:
                alive.discard(serial)
                missing.pop(serial, None)
        assert sorted(removed) == expected_removed
        for serial in serials:
            found = registry.async_get_device_by_identifier(
                (DOMAIN, serial), entry.entry_id
            )
            assert (found is not None) == (serial in alive), serial
        for prefix in ("cloud_", "house_", "neuracell_x_"):
            assert registry.async_get_device_by_identifier(
                (DOMAIN, f"{prefix}x"), entry.entry_id
            )
        assert set(tracker.missing) <= set(serials)
        if not alive:
            alive = set(serials)  # restore for more coverage
            for serial in serials:
                registry.async_get_or_create(
                    config_entry_id=entry.entry_id, identifiers={(DOMAIN, serial)}
                )
            missing.clear()


# --- the hub input --------------------------------------------------------------------


def _status(rng: random.Random, serial: str) -> AmbientikaStatus | None:
    if rng.random() < 0.15:
        return None
    return AmbientikaStatus(
        serial_number=serial,
        operating_mode=rng.choice(["Auto", "Off", "Night", "Smart", None, "Weird"]),
        fan_speed=rng.choice(["Low", "Medium", "High", "Night", "Turbo", None]),
        humidity_level=rng.choice(["Dry", "Normal", "Moist", None]),
        light_sensor_level=rng.choice(["Off", "Low", None]),
        temperature=rng.choice([21.0, None, -3.5, 120.0]),
        humidity=rng.choice([48.0, None, 0.0, 100.0]),
    )


@pytest.mark.parametrize("seed", [401, 402, 403])
def test_hub_survives_random_cloud_input(seed) -> None:
    rng = random.Random(seed)
    now = {"t": 5000.0}
    hub = AmbientikaHub(clock=lambda: now["t"])
    serials = ["S1", "S2", "S3", "S4"]
    last_reachable_at: float | None = None
    for _ in range(iterations(1500)):
        now["t"] += rng.choice([0.0, 1.0, 10.0, 60.0, 400.0])
        roll = rng.random()
        if roll < 0.45:
            present = [s for s in serials if rng.random() < 0.8]
            devices = {
                s: AmbientikaDeviceData(
                    device=AmbientikaDevice(
                        s,
                        f"Unit {s}",
                        house_id=rng.choice([10, 11, None]),
                        zone_index=rng.choice([1, 2, None]),
                        role=rng.choice(["Master", "SlaveEqualMaster", None]),
                        device_type=rng.choice(["Diamond", "Gemini", None]),
                    ),
                    status=_status(rng, s),
                )
                for s in present
            }
            failed = frozenset(s for s in present if rng.random() < 0.2)
            hub.update_cloud(
                AmbientikaData(devices=devices, failed_devices=failed), at=now["t"]
            )
            last_reachable_at = now["t"]
        elif roll < 0.55:
            junk = rng.choice([None, "x", 5, AmbientikaData()])
            hub.update_cloud(junk)  # type: ignore[arg-type]
            if isinstance(junk, AmbientikaData):
                last_reachable_at = now["t"]
        elif roll < 0.65:
            hub.update_cloud_status(
                rng.choice([*serials, "ghost"]), _status(rng, "S1"), at=now["t"]
            )
        elif roll < 0.75:
            hub.set_expected(
                rng.choice([*serials, "ghost"]),
                {
                    "operating_mode": rng.choice(["Auto", None, "Off"]),
                    "fan_speed": rng.choice(["Low", None]),
                    "bogus": 1,
                },
                ttl=rng.choice([-5.0, 0.0, 30.0, 1e9]),
                at=now["t"],
            )
        elif roll < 0.8:
            hub.clear_expected(rng.choice([*serials, "ghost"]), at=now["t"])
        elif roll < 0.9:
            hub.update_cloud_health(
                CloudHealth(
                    last_success_at=rng.choice([None, now["t"], now["t"] - 1e6]),
                    consecutive_failures=rng.choice([0, 1, 3, 99]),
                    requests_total=rng.choice([0, 5, -1]),
                    failures_total=rng.choice([0, 9, 99]),
                ),
                at=now["t"],
            )
        else:
            hub.evaluate(now["t"])

        for serial in [*serials, "ghost"]:
            for key in DATAPOINTS:
                resolved = hub.resolve(serial, key)
                assert finite(resolved.value), (serial, key, resolved.value)
                assert resolved.age_s is None or resolved.age_s >= 0
                assert resolved.fresh <= set(resolved.variants) | set(resolved.fresh)
            liveness = hub.liveness(serial)
            if liveness is not None:
                assert liveness.data_source in (
                    "local_udp",
                    "cloud",
                    "degraded",
                    "offline",
                )
        # a hub that has not been fed for the freshness time is not reachable
        if last_reachable_at is not None and now["t"] - last_reachable_at >= 150:
            assert not hub.cloud_reachable()
        assert 0 <= (hub.cloud_health.success_rate or 0) <= 1


def test_hub_cloud_health_success_rate_is_bounded() -> None:
    for total in (-3, 0, 1, 10):
        for failed in (0, 1, 10, 99):
            rate = CloudHealth(requests_total=total, failures_total=failed).success_rate
            assert rate is None or 0 <= rate <= 1


@pytest.mark.parametrize("seed", [411, 412])
def test_hub_topology_import_rejects_junk(seed) -> None:
    rng = random.Random(seed)
    valid = {
        "version": 1,
        "devices": {
            MASTER: {
                "house_id": 10,
                "zone_index": 1,
                "role": "Master",
                "device_type": "X",
            }
        },
    }
    for _ in range(iterations(800)):
        hub = AmbientikaHub()
        data = mutate(rng, valid, 0.3)
        if rng.random() < 0.1:
            data = rng.choice([None, 5, "x", [], {"version": 1, "devices": []}])
        count = hub.import_topology(data)
        assert count == len(hub.serials)
        for key in DATAPOINTS:
            for serial in hub.serials:
                assert finite(hub.resolve(serial, key).value)
        assert math.isfinite(len(hub.serials))
