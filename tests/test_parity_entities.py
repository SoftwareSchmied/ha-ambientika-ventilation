"""Entities that bring the integration to parity with the vendor integration."""

from __future__ import annotations

import importlib
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from custom_components.ambientika_ventilation.climate import (
    AmbientikaClimate,
    humidity_level_for_percent,
)
from custom_components.ambientika_ventilation.climate import (
    async_setup_entry as async_setup_climate,
)
from custom_components.ambientika_ventilation.const import (
    FAN_SPEED_INDEX,
    FILTER_STATUS_INDEX,
    HUMIDITY_LEVEL_INDEX,
    OPERATING_MODE_INDEX,
)
from custom_components.ambientika_ventilation.models import (
    AmbientikaDevice,
    AmbientikaDeviceData,
    AmbientikaStatus,
)
from custom_components.ambientika_ventilation.select import SELECTS
from custom_components.ambientika_ventilation.select import (
    async_setup_entry as async_setup_selects,
)
from custom_components.ambientika_ventilation.sensor import (
    SENSORS,
    AmbientikaSensor,
    AmbientikaZoneModeSensor,
    signal_dbm,
)
from custom_components.ambientika_ventilation.sensor import (
    async_setup_entry as async_setup_sensors,
)
from homeassistant.components.climate import ClimateEntityFeature, HVACMode
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import EntityCategory
from homeassistant.exceptions import ServiceValidationError

from .ha_testing import device_info_field
from .hub_helpers import fake_entry
from .test_entities import SERIAL, coordinator_with_status

ROOT = Path(__file__).parents[1] / "custom_components" / "ambientika_ventilation"


def set_status(coordinator, **changes) -> None:
    data = coordinator.data.devices[SERIAL]
    coordinator.data.devices[SERIAL] = replace(
        data, status=replace(data.status, **changes)
    )


def make_climate(coordinator=None, derived=None) -> AmbientikaClimate:
    coordinator = coordinator or coordinator_with_status()
    analytics = MagicMock()
    analytics.values.return_value = derived or {}
    return AmbientikaClimate(coordinator, analytics, SERIAL)


def sensor_by_key(key: str):
    return next(item for item in SENSORS if item.key == key)


# --- climate ------------------------------------------------------------------


def test_climate_identity_and_static_capabilities() -> None:
    """Named like the device, serial-based id, honest humidity scale, no action."""
    climate = make_climate()

    assert climate.unique_id == f"{SERIAL}_climate"
    assert climate.name is None
    assert climate.hvac_modes == [HVACMode.OFF, HVACMode.FAN_ONLY]
    assert climate.min_humidity == 40
    assert climate.max_humidity == 75
    assert climate.target_humidity_step == 5
    assert climate.hvac_action is None
    assert ("ambientika_ventilation", SERIAL) in device_info_field(
        climate.device_info, "identifiers"
    )


def test_climate_state_mirrors_the_unit() -> None:
    """Mode, preset, speed and target follow the status packet."""
    coordinator = coordinator_with_status()
    climate = make_climate(coordinator)

    assert climate.hvac_mode is HVACMode.FAN_ONLY
    assert climate.preset_mode == "heat_recovery"
    assert "off" not in climate.preset_modes
    assert "away" in climate.preset_modes
    assert climate.fan_mode == "medium"
    assert climate.fan_modes == ["low", "medium", "high", "turbo"]
    assert climate.target_humidity == 60
    assert climate.current_temperature == 21
    assert climate.current_humidity == 48

    set_status(coordinator, operating_mode="Off", humidity_level="Dry")
    assert climate.hvac_mode is HVACMode.OFF
    assert climate.preset_mode is None
    assert climate.target_humidity == 40

    set_status(coordinator, operating_mode=None, humidity_level=None, fan_speed=None)
    assert climate.hvac_mode is None
    assert climate.fan_mode is None
    assert climate.target_humidity is None


def test_climate_without_status_reports_nothing() -> None:
    """A unit without a status packet has no values and no controls."""
    coordinator = coordinator_with_status()
    coordinator.data.devices[SERIAL] = replace(
        coordinator.data.devices[SERIAL], status=None
    )
    climate = make_climate(coordinator)

    assert climate.supported_features == ClimateEntityFeature(0)
    assert climate.hvac_mode is None
    assert climate.preset_mode is None
    assert climate.current_temperature is None
    assert climate.current_humidity is None
    assert climate.target_humidity is None
    assert climate.fan_modes == ["low", "medium", "high"]


def test_climate_preset_modes_follow_the_device_type() -> None:
    """Gemini units do not offer the away and flow modes."""
    coordinator = coordinator_with_status()
    gemini = make_climate(coordinator)
    coordinator.data.devices[SERIAL] = replace(
        coordinator.data.devices[SERIAL],
        device=replace(coordinator.data.devices[SERIAL].device, device_type="Gemini"),
    )

    assert "away" not in gemini.preset_modes
    assert "smart" in gemini.preset_modes
    set_status(coordinator, operating_mode="AwayHome")
    assert gemini.preset_mode is None


def test_climate_prefers_the_last_valid_room_values() -> None:
    """The analytics engine's room values win over the raw readings."""
    climate = make_climate(derived={"room_temperature": 23, "room_humidity": 51})

    assert climate.current_temperature == 23.0
    assert climate.current_humidity == 51.0


def test_climate_shows_night_and_turbo_read_only() -> None:
    """Reported Night and a no longer allowed Turbo are listed but not settable."""
    coordinator = coordinator_with_status()
    climate = make_climate(coordinator)

    set_status(coordinator, fan_speed="Night", turbo_available=False)
    assert climate.fan_mode == "night"
    assert climate.fan_modes == ["low", "medium", "high", "night"]

    set_status(coordinator, fan_speed="Turbo", turbo_available=False)
    assert climate.fan_mode == "turbo"
    assert climate.fan_modes == ["low", "medium", "high", "turbo"]

    set_status(coordinator, fan_speed="Turbo", turbo_available=True)
    assert climate.fan_modes == ["low", "medium", "high", "turbo"]


def test_climate_features_follow_the_mode_and_locks() -> None:
    """Controls appear only where the official app enables them."""
    coordinator = coordinator_with_status()
    climate = make_climate(coordinator)
    base = (
        ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
        | ClimateEntityFeature.PRESET_MODE
    )

    assert climate.supported_features == base | ClimateEntityFeature.FAN_MODE
    set_status(coordinator, operating_mode="Auto")
    assert climate.supported_features == base | ClimateEntityFeature.TARGET_HUMIDITY
    set_status(coordinator, operating_mode="Night")
    assert climate.supported_features == base
    # Locks keep the features; the write path raises the translated lock error.
    set_status(coordinator, operating_mode="Auto", filter_status="Bad")
    assert climate.supported_features == base | ClimateEntityFeature.TARGET_HUMIDITY
    set_status(coordinator, filter_status="Good", schedule_state="On")
    assert climate.supported_features == base | ClimateEntityFeature.TARGET_HUMIDITY


@pytest.mark.parametrize(
    ("percent", "level"),
    [
        (0, "Dry"),
        (40, "Dry"),
        (50, "Dry"),
        (51, "Normal"),
        (60, "Normal"),
        (67, "Normal"),
        (68, "Moist"),
        (75, "Moist"),
        (100, "Moist"),
    ],
)
def test_humidity_percent_maps_to_the_closest_level(percent: int, level: str) -> None:
    """A percentage becomes the nearest of the three real levels."""
    assert humidity_level_for_percent(percent) == level


async def test_climate_commands_go_through_the_coordinator() -> None:
    """Every command is one validated write."""
    coordinator = coordinator_with_status()
    climate = make_climate(coordinator)
    write = coordinator.async_write_state

    await climate.async_turn_off()
    write.assert_awaited_with(SERIAL, operating_mode="Off")
    await climate.async_set_hvac_mode(HVACMode.OFF)
    write.assert_awaited_with(SERIAL, operating_mode="Off")
    await climate.async_set_preset_mode("smart")
    write.assert_awaited_with(SERIAL, operating_mode="Smart")
    await climate.async_set_fan_mode("high")
    write.assert_awaited_with(SERIAL, fan_speed="High")
    await climate.async_set_fan_mode("turbo")
    write.assert_awaited_with(SERIAL, fan_speed="Turbo")
    await climate.async_set_humidity(75)
    write.assert_awaited_with(SERIAL, humidity_level="Moist")
    await climate.async_set_humidity(41)
    write.assert_awaited_with(SERIAL, humidity_level="Dry")


async def test_climate_turn_on_restores_the_last_mode_like_the_fan() -> None:
    """Turning on from Off brings the last user mode back, else heat recovery."""
    coordinator = coordinator_with_status()
    climate = make_climate(coordinator)
    write = coordinator.async_write_state
    set_status(coordinator, operating_mode="Off", last_operating_mode="Auto")

    await climate.async_turn_on()
    write.assert_awaited_with(SERIAL, operating_mode="Auto")
    await climate.async_set_hvac_mode(HVACMode.FAN_ONLY)
    write.assert_awaited_with(SERIAL, operating_mode="Auto")

    set_status(coordinator, last_operating_mode="Off")
    await climate.async_turn_on()
    write.assert_awaited_with(SERIAL, operating_mode="ManualHeatRecovery")

    set_status(coordinator, operating_mode="Night")
    await climate.async_turn_on()
    write.assert_awaited_with(SERIAL, operating_mode="Night")

    write.reset_mock()
    coordinator.data.devices[SERIAL] = replace(
        coordinator.data.devices[SERIAL], status=None
    )
    await climate.async_turn_on()
    write.assert_not_awaited()


async def test_climate_rejects_values_that_cannot_be_written() -> None:
    """Off, Night as a speed, an unavailable Turbo and unknown modes are refused."""
    coordinator = coordinator_with_status()
    climate = make_climate(coordinator)
    set_status(coordinator, turbo_available=False, fan_speed="Night")

    for call, value in (
        (climate.async_set_preset_mode, "off"),
        (climate.async_set_preset_mode, "bogus"),
        (climate.async_set_fan_mode, "night"),
        (climate.async_set_fan_mode, "turbo"),
    ):
        with pytest.raises(ServiceValidationError) as error:
            await call(value)
        assert error.value.translation_key == "unsupported_select_option"
    coordinator.async_write_state.assert_not_awaited()


async def test_climate_follows_derived_room_changes() -> None:
    """The entity writes its state when the engine changes a room value."""
    climate = make_climate()
    climate.async_write_ha_state = MagicMock()

    climate._on_derived({"comfort": "dry"})
    climate.async_write_ha_state.assert_not_called()
    climate._on_derived({"room_humidity": 50})
    climate._on_derived({"room_temperature": 22})
    assert climate.async_write_ha_state.call_count == 2


async def test_climate_subscribes_to_the_engine() -> None:
    """Adding the entity subscribes to its unit's derived values."""
    climate = make_climate()
    climate.hass = MagicMock()
    climate.async_on_remove = MagicMock()
    climate.platform = MagicMock()
    climate.entity_id = "climate.test"
    unsubscribe = MagicMock()
    climate._analytics.subscribe.return_value = unsubscribe

    await climate.async_added_to_hass()

    climate._analytics.subscribe.assert_called_once_with(SERIAL, climate._on_derived)
    climate.async_on_remove.assert_any_call(unsubscribe)


async def test_climate_platform_creates_masters_only(hass) -> None:
    """Slaves and units without a status get no climate entity; late ones do."""
    coordinator = coordinator_with_status()
    master = coordinator.data.devices[SERIAL]
    slave = AmbientikaDeviceData(
        device=AmbientikaDevice(
            serial_number="SLAVE0000001", name="Slave", role="SlaveEqualMaster"
        ),
        status=AmbientikaStatus(serial_number="SLAVE0000001", operating_mode="Auto"),
    )
    silent = AmbientikaDeviceData(
        device=AmbientikaDevice(
            serial_number="SILENT000001", name="Silent", role="Master"
        ),
        status=None,
    )
    coordinator.data.devices.update({"SLAVE0000001": slave, "SILENT000001": silent})
    entry = fake_entry(coordinator)
    added: list[AmbientikaClimate] = []

    await async_setup_climate(hass, entry, added.extend)
    assert [item.unique_id for item in added] == [f"{SERIAL}_climate"]

    coordinator.data.devices["SILENT000001"] = replace(
        silent,
        status=AmbientikaStatus(serial_number="SILENT000001", operating_mode="Auto"),
    )
    listener = coordinator.async_add_topology_listener.call_args.args[0]
    listener()
    listener()
    assert [item.unique_id for item in added] == [
        f"{SERIAL}_climate",
        "SILENT000001_climate",
    ]
    assert master is coordinator.data.devices[SERIAL]


# --- reported fan speed and signal strength -----------------------------------


def test_reported_fan_speed_sensor() -> None:
    """The cloud-reported speed (also Night and Turbo) is an enabled enum sensor."""
    coordinator = coordinator_with_status()
    description = sensor_by_key("fan_speed")
    sensor = AmbientikaSensor(coordinator, SERIAL, description)

    assert sensor.unique_id == f"{SERIAL}_fan_speed"
    assert description.entity_registry_enabled_default is True
    assert description.device_class is SensorDeviceClass.ENUM
    assert sensor.options == ["low", "medium", "high", "night", "turbo"]
    assert sensor.native_value == "medium"
    for reported, state in (("Night", "night"), ("Turbo", "turbo")):
        set_status(coordinator, fan_speed=reported)
        assert sensor.native_value == state
    set_status(coordinator, fan_speed="Auto")
    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {"raw_value": "Auto"}


@pytest.mark.parametrize(
    ("raw", "dbm"),
    [
        (204, -52),
        (231, -25),
        (128, -128),
        (255, -1),
        (127, None),
        (0, None),
        (300, None),
        (None, None),
    ],
)
def test_signal_dbm_is_the_signed_byte(raw: int | None, dbm: int | None) -> None:
    """Raw minus 256, accepted only for a plausible negative dBm value."""
    assert signal_dbm(raw) == dbm


def test_signal_strength_dbm_sensor() -> None:
    """A disabled diagnostic dBm sensor next to the unchanged raw sensor."""
    coordinator = coordinator_with_status()
    set_status(coordinator, signal_strength=204)
    description = sensor_by_key("signal_strength_dbm")
    sensor = AmbientikaSensor(coordinator, SERIAL, description)
    raw = AmbientikaSensor(coordinator, SERIAL, sensor_by_key("signal_strength"))

    assert sensor.unique_id == f"{SERIAL}_signal_strength_dbm"
    assert sensor.native_value == -52
    assert raw.native_value == 204
    assert description.device_class is SensorDeviceClass.SIGNAL_STRENGTH
    assert description.native_unit_of_measurement == "dBm"
    assert description.state_class is SensorStateClass.MEASUREMENT
    assert description.entity_category is EntityCategory.DIAGNOSTIC
    assert description.entity_registry_enabled_default is False


# --- numeric twins ------------------------------------------------------------


def test_numeric_twins_use_the_documented_indexes() -> None:
    """The indexes are a stable contract; they must never be reordered."""
    assert OPERATING_MODE_INDEX == {
        "Smart": 0,
        "Auto": 1,
        "ManualHeatRecovery": 2,
        "Night": 3,
        "AwayHome": 4,
        "Surveillance": 5,
        "TimedExpulsion": 6,
        "Expulsion": 7,
        "Intake": 8,
        "MasterSlaveFlow": 9,
        "SlaveMasterFlow": 10,
        "Off": 11,
        "Turbo": 12,
    }
    assert FAN_SPEED_INDEX == {"Low": 0, "Medium": 1, "High": 2, "Night": 3, "Turbo": 4}
    assert HUMIDITY_LEVEL_INDEX == {"Dry": 0, "Normal": 1, "Moist": 2}
    assert FILTER_STATUS_INDEX == {"Good": 0, "Medium": 1, "Bad": 2}


def test_numeric_twin_sensors() -> None:
    """Disabled diagnostic measurements that follow the enum values."""
    coordinator = coordinator_with_status()
    expected = {
        "operating_mode_num": 2,
        "fan_speed_num": 1,
        "humidity_level_num": 1,
        "filter_status_num": 1,
    }
    for key, value in expected.items():
        description = sensor_by_key(key)
        sensor = AmbientikaSensor(coordinator, SERIAL, description)
        assert sensor.unique_id == f"{SERIAL}_{key}"
        assert sensor.native_value == value
        assert description.state_class is SensorStateClass.MEASUREMENT
        assert description.entity_category is EntityCategory.DIAGNOSTIC
        assert description.entity_registry_enabled_default is False
        assert description.device_class is None

    set_status(
        coordinator,
        operating_mode="Off",
        fan_speed="Turbo",
        humidity_level="Moist",
        filter_status="Bad",
    )
    assert [
        AmbientikaSensor(coordinator, SERIAL, sensor_by_key(key)).native_value
        for key in expected
    ] == [11, 4, 2, 2]
    set_status(coordinator, operating_mode="Bogus", fan_speed=None)
    assert (
        AmbientikaSensor(
            coordinator, SERIAL, sensor_by_key("operating_mode_num")
        ).native_value
        is None
    )
    assert (
        AmbientikaSensor(
            coordinator, SERIAL, sensor_by_key("fan_speed_num")
        ).native_value
        is None
    )


def test_air_quality_has_no_second_numeric_twin() -> None:
    """The derived air quality index already is the numeric air quality."""
    assert "air_quality_num" not in {item.key for item in SENSORS}


# --- zone master mode of slaves -----------------------------------------------

SLAVE = "SLAVE0000001"


def zone_coordinator(*, master_status: bool = True, master_zone: int = 1):
    coordinator = coordinator_with_status()
    master = coordinator.data.devices[SERIAL]
    coordinator.data.devices[SERIAL] = replace(
        master,
        device=replace(master.device, house_id=10, zone_index=master_zone),
        status=replace(master.status, operating_mode="Night")
        if master_status
        else None,
    )
    coordinator.data.devices[SLAVE] = AmbientikaDeviceData(
        device=AmbientikaDevice(
            serial_number=SLAVE,
            name="Slave",
            role="SlaveOppositeMaster",
            house_id=10,
            zone_index=1,
        ),
        status=AmbientikaStatus(serial_number=SLAVE, operating_mode="Auto"),
    )
    return coordinator


def test_zone_mode_sensor_shows_the_master_mode() -> None:
    """The slave shows the master's mode of the same house and zone."""
    coordinator = zone_coordinator()
    sensor = AmbientikaZoneModeSensor(coordinator, SLAVE)

    assert sensor.unique_id == f"{SLAVE}_zone_operating_mode"
    assert sensor.native_value == "night"
    assert sensor.available is True
    assert "off" in sensor.options
    assert "turbo" in sensor.options


def test_zone_mode_sensor_is_unavailable_without_a_master_status() -> None:
    """No master, a master without status, a failed or foreign master: unavailable."""
    sensor = AmbientikaZoneModeSensor(zone_coordinator(master_status=False), SLAVE)
    assert sensor.available is False
    assert sensor.native_value is None

    other_zone = AmbientikaZoneModeSensor(zone_coordinator(master_zone=2), SLAVE)
    assert other_zone.available is False

    coordinator = zone_coordinator()
    coordinator.data = replace(coordinator.data, failed_devices=frozenset({SERIAL}))
    assert AmbientikaZoneModeSensor(coordinator, SLAVE).available is False

    coordinator = zone_coordinator()
    slave = coordinator.data.devices[SLAVE]
    coordinator.data.devices[SLAVE] = replace(
        slave, device=replace(slave.device, zone_index=None)
    )
    assert AmbientikaZoneModeSensor(coordinator, SLAVE).available is False

    coordinator = zone_coordinator()
    sensor = AmbientikaZoneModeSensor(coordinator, SLAVE)
    del coordinator.data.devices[SLAVE]
    assert sensor.available is False


def test_zone_mode_sensor_keeps_unknown_modes_unknown() -> None:
    """A mode the integration does not know is not invented."""
    coordinator = zone_coordinator()
    master = coordinator.data.devices[SERIAL]
    coordinator.data.devices[SERIAL] = replace(
        master, status=replace(master.status, operating_mode="Future")
    )
    assert AmbientikaZoneModeSensor(coordinator, SLAVE).native_value is None


async def test_zone_mode_sensor_exists_for_slaves_only(hass) -> None:
    """Masters get none; a slave gets it once, also when its role shows up late."""
    coordinator = zone_coordinator()
    entry = fake_entry(coordinator)
    added: list[object] = []
    await async_setup_sensors(hass, entry, added.extend)

    def zone_sensors() -> list[str]:
        return [
            item.unique_id
            for item in added
            if isinstance(item, AmbientikaZoneModeSensor)
        ]

    assert zone_sensors() == [f"{SLAVE}_zone_operating_mode"]

    late = "LATE00000001"
    coordinator.data.devices[late] = AmbientikaDeviceData(
        device=AmbientikaDevice(serial_number=late, name="Late", role="Master"),
        status=AmbientikaStatus(serial_number=late, device_role="SlaveEqualMaster"),
    )
    listener = coordinator.async_add_topology_listener.call_args.args[0]
    listener()
    listener()
    assert zone_sensors() == [
        f"{SLAVE}_zone_operating_mode",
        f"{late}_zone_operating_mode",
    ]


# --- light sensor select creation ---------------------------------------------


def light_selects(added: list[object]) -> list[str]:
    return [
        item.unique_id
        for item in added
        if item.unique_id.endswith("light_sensor_level")
    ]


async def test_light_select_appears_when_the_level_becomes_available(hass) -> None:
    """A unit that reports NotAvailable only for a while still gets its select."""
    coordinator = coordinator_with_status()
    set_status(coordinator, light_sensor_level="NotAvailable")
    entry = fake_entry(coordinator)
    added: list[object] = []

    await async_setup_selects(hass, entry, added.extend)
    assert light_selects(added) == []

    listener = coordinator.async_add_topology_listener.call_args.args[0]
    listener()
    assert light_selects(added) == []

    set_status(coordinator, light_sensor_level="Medium")
    listener()
    listener()
    assert light_selects(added) == [f"{SERIAL}_light_sensor_level"]

    set_status(coordinator, light_sensor_level="NotAvailable")
    listener()
    assert light_selects(added) == [f"{SERIAL}_light_sensor_level"]


async def test_units_without_a_light_sensor_never_get_the_select(hass) -> None:
    """The level stays NotAvailable: no select, however often the topology runs."""
    coordinator = coordinator_with_status()
    set_status(coordinator, light_sensor_level="NotAvailable")
    entry = fake_entry(coordinator)
    added: list[object] = []
    await async_setup_selects(hass, entry, added.extend)
    listener = coordinator.async_add_topology_listener.call_args.args[0]
    for _ in range(3):
        listener()

    assert light_selects(added) == []
    assert len(added) == 2
    assert SELECTS[2].supported_fn(None) is False


def test_topology_signature_tracks_the_light_sensor() -> None:
    """The coordinator calls the platforms when the light sensor shows up."""
    from custom_components.ambientika_ventilation.coordinator import (
        AmbientikaCoordinator,
    )

    coordinator = coordinator_with_status()
    set_status(coordinator, light_sensor_level="NotAvailable")
    signature = AmbientikaCoordinator._topology_signature
    before = signature(coordinator)
    set_status(coordinator, light_sensor_level="Low")
    assert signature(coordinator) != before


# --- texts --------------------------------------------------------------------


def _load(name: str) -> dict:
    return json.loads((ROOT / name).read_text("utf-8"))


def test_air_quality_labels_use_the_app_words() -> None:
    """The app prints the API value as text; keys stay very_good ... bad."""
    english = _load("translations/en.json")["entity"]["sensor"]["air_quality"]
    german = _load("translations/de.json")["entity"]["sensor"]["air_quality"]
    assert english["state"] == {
        "very_good": "Very good",
        "good": "Good",
        "medium": "Medium",
        "poor": "Poor",
        "bad": "Bad",
    }
    assert german["state"] == {
        "very_good": "Sehr gut",
        "good": "Gut",
        "medium": "Mittelmäßig",
        "poor": "Wenig",
        "bad": "Schlecht",
    }


def test_twilight_sensor_names_use_the_app_words() -> None:
    """Display names only; the translation keys stay light_sensor_level*."""
    for name, select_name, reported_name in (
        ("strings.json", "Twilight sensor", "Twilight sensor (reported)"),
        ("translations/en.json", "Twilight sensor", "Twilight sensor (reported)"),
        ("translations/de.json", "Dämmerungssensor", "Dämmerungssensor (gemeldet)"),
    ):
        entity = _load(name)["entity"]
        assert entity["select"]["light_sensor_level"]["name"] == select_name
        sensor = entity["sensor"]["light_sensor_level_reported"]
        assert sensor["name"] == reported_name


def test_humidity_labels_carry_the_thresholds() -> None:
    """Texts only (wording of the official app): the keys stay dry, normal, moist."""
    english = _load("translations/en.json")["entity"]["select"]["humidity_level"]
    german = _load("translations/de.json")["entity"]["select"]["humidity_level"]

    assert english["state"] == {
        "dry": "Low (40 %)",
        "normal": "Medium (60 %)",
        "moist": "High (75 %)",
    }
    assert german["state"] == {
        "dry": "Niedrig (40 %)",
        "normal": "Mittel (60 %)",
        "moist": "Hoch (75 %)",
    }


def test_climate_and_new_sensors_are_translated_in_both_languages() -> None:
    """Preset, fan mode and sensor states are named in English and German."""
    for language in ("en", "de"):
        entity = _load(f"translations/{language}.json")["entity"]
        attributes = entity["climate"]["ventilation"]["state_attributes"]
        assert set(attributes["fan_mode"]["state"]) == {
            "low",
            "medium",
            "high",
            "night",
            "turbo",
        }
        assert "off" not in attributes["preset_mode"]["state"]
        assert len(attributes["preset_mode"]["state"]) == 11
        for key in (
            "fan_speed",
            "signal_strength_dbm",
            "operating_mode_num",
            "fan_speed_num",
            "humidity_level_num",
            "filter_status_num",
            "zone_operating_mode",
        ):
            assert entity["sensor"][key]["name"], (language, key)


# --- entities after the entry was deleted and set up again --------------------


@pytest.fixture
def one_zone(houses_payload, status_payload):
    from .wiring_helpers import fake_listeners, mock_api, patch_session

    api = mock_api(houses_payload, status_payload)
    with patch_session(api), fake_listeners():
        yield api


async def test_deleted_entities_come_back_after_a_new_setup(hass, one_zone) -> None:
    """Home Assistant restores entity id, name and area by the unique id.

    The deleted entries are keyed by domain, platform and unique id, not by
    config entry, so a re-created entry needs no takeover code of its own.
    """
    from custom_components.ambientika_ventilation.const import DOMAIN
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import entity_registry as er

    from .test_local_wiring import setup_entry

    registry = er.async_get(hass)
    area = ar.async_get(hass).async_create("Wohnzimmer")
    entry = await setup_entry(hass)
    climate_uid = f"{SERIAL}_climate"
    fan_uid = f"{SERIAL}_ventilation"
    climate_id = registry.async_get_entity_id("climate", DOMAIN, climate_uid)
    fan_id = registry.async_get_entity_id("fan", DOMAIN, fan_uid)
    assert climate_id and fan_id
    registry.async_update_entity(
        climate_id, new_entity_id="climate.lueftung_wohnzimmer", name="Lueftung"
    )
    registry.async_update_entity(fan_id, area_id=area.id, icon="mdi:fan-alert")
    old_entry_id = entry.entry_id

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get_entity_id("climate", DOMAIN, climate_uid) is None
    assert ("climate", DOMAIN, climate_uid) in registry.deleted_entities

    new_entry = await setup_entry(hass)
    assert new_entry.entry_id != old_entry_id

    restored = registry.async_get_entity_id("climate", DOMAIN, climate_uid)
    assert restored == "climate.lueftung_wohnzimmer"
    assert registry.async_get(restored).name == "Lueftung"
    assert registry.async_get(restored).config_entry_id == new_entry.entry_id
    fan = registry.async_get(registry.async_get_entity_id("fan", DOMAIN, fan_uid))
    assert fan.entity_id == fan_id
    assert fan.area_id == area.id
    assert fan.icon == "mdi:fan-alert"


# --- Home Assistant version compatibility ---------------------------------------


def test_climate_uses_the_classic_temperature_api_before_2026_11(monkeypatch) -> None:
    """Without native_* on ClimateEntity only the classic names are provided."""
    from custom_components.ambientika_ventilation import climate as module
    from homeassistant.components.climate import ClimateEntity

    monkeypatch.delattr(ClimateEntity, "native_current_temperature", raising=False)
    reloaded = importlib.reload(module)
    try:
        assert reloaded.NATIVE_TEMPERATURE_API is False
        members = vars(reloaded.AmbientikaClimate)
        assert "current_temperature" in members
        # Newer Home Assistant versions add generated properties of the native
        # names to subclasses; only values set by the integration count.
        provided = getattr(members.get("native_current_temperature"), "fget", None)
        assert getattr(provided, "__module__", None) != module.__name__
        assert "_attr_temperature_unit" in members
        assert members.get("_attr_native_temperature_unit") != "°C"
    finally:
        monkeypatch.undo()
        importlib.reload(module)


def test_climate_uses_the_native_temperature_api_from_2026_11(
    monkeypatch, caplog
) -> None:
    """With native_* on ClimateEntity only the native names are provided."""
    from custom_components.ambientika_ventilation import climate as module
    from homeassistant.components.climate import ClimateEntity

    monkeypatch.setattr(
        ClimateEntity, "native_current_temperature", None, raising=False
    )
    reloaded = importlib.reload(module)
    try:
        assert reloaded.NATIVE_TEMPERATURE_API is True
        members = vars(reloaded.AmbientikaClimate)
        assert "native_current_temperature" in members
        assert "current_temperature" not in members
        assert "_attr_native_temperature_unit" in members
        assert "_attr_temperature_unit" not in members
        coordinator = coordinator_with_status()
        entity = reloaded.AmbientikaClimate(
            coordinator,
            MagicMock(values=MagicMock(return_value={"room_temperature": 21.5})),
            SERIAL,
        )
        assert entity.native_current_temperature == 21.5
        assert entity._attr_native_temperature_unit == "\u00b0C"
        assert "deprecated" not in caplog.text
    finally:
        monkeypatch.undo()
        importlib.reload(module)


# --- raw value of unknown modes -----------------------------------------------


def test_unknown_modes_keep_their_raw_value_on_selects_climate_and_zone_mode() -> None:
    """Every entity that shows "unknown" for a mode keeps the cloud's text."""
    from custom_components.ambientika_ventilation.select import (
        SELECTS,
        AmbientikaSelect,
    )

    coordinator = zone_coordinator()
    climate = make_climate(coordinator)
    select = AmbientikaSelect(coordinator, SERIAL, SELECTS[0])
    zone_mode = AmbientikaZoneModeSensor(coordinator, SLAVE)

    def set_modes(mode: str | None) -> None:
        for serial in (SERIAL, SLAVE):
            item = coordinator.data.devices[serial]
            coordinator.data.devices[serial] = replace(
                item, status=replace(item.status, operating_mode=mode)
            )

    set_modes("Mystery")
    assert climate.preset_mode is None
    assert select.current_option is None
    assert zone_mode.native_value is None
    for entity in (climate, select, zone_mode):
        assert entity.extra_state_attributes == {"raw_value": "Mystery"}

    # Known modes, Off and a missing value carry no raw value.
    for mode in ("Night", "Off", None):
        set_modes(mode)
        for entity in (climate, select, zone_mode):
            assert not entity.extra_state_attributes
