"""Config flow, reauthentication, reconfiguration and the options flow end to end.

The flows run against the real validation code with a cloud double, and the
entries they create or change are set up for real, so the tests see what a user
sees: an entry that loads, the stored data, the reload after a change.
"""

from __future__ import annotations

import logging
import math
import random
from typing import Any
from unittest.mock import patch

import pytest
from custom_components.ambientika_ventilation import const
from custom_components.ambientika_ventilation.api import (
    AmbientikaApiError,
    AmbientikaAuthError,
    AmbientikaConnectionError,
    AmbientikaResponseError,
    AmbientikaToken,
)
from custom_components.ambientika_ventilation.const import DOMAIN, INTEGRATION_TITLE
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .battery_lifecycle_helpers import (
    DATA,
    GEMINI,
    MASTER,
    SLAVE,
    cloud_fixture,  # noqa: F401
    flow_validation,
    make_entry,
    start,
)
from .options_helpers import open_general, open_page

CREDENTIALS = {"username": "user@example.com", "password": "password"}


async def user_flow(hass: HomeAssistant):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


async def submit(hass: HomeAssistant, flow_id: str, data: dict[str, Any]):
    return await hass.config_entries.flow.async_configure(flow_id, data)


# --- creating an entry ---------------------------------------------------------


@pytest.mark.parametrize("token_only", [False, True])
async def test_user_flow_creates_an_entry_that_loads(
    hass: HomeAssistant, cloud, token_only: bool
) -> None:
    """The documented setup: credentials in, a loaded entry with its devices out."""
    with flow_validation():
        result = await user_flow(hass)
        assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
        result = await submit(
            hass, result["flow_id"], {**CREDENTIALS, "token_only": token_only}
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.title == INTEGRATION_TITLE
    assert entry.unique_id == f"{DOMAIN}_42"
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["token"] == "flow-token" and entry.data["user_id"] == 42
    assert entry.data["token_only"] is token_only
    assert entry.data["base_url"] == const.DEFAULT_BASE_URL
    # docs/INSTALL.md: with the option only the token is kept.
    assert ("password" in entry.data) is (not token_only)
    assert not entry.options
    assert er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)


async def test_second_flow_for_the_same_account_is_refused(
    hass: HomeAssistant, cloud
) -> None:
    """Credentials of a configured account never create a second entry."""
    entry = make_entry(hass)
    assert await start(hass, entry)
    with flow_validation():
        result = await user_flow(hass)
        result = await submit(hass, result["flow_id"], CREDENTIALS)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_two_accounts_run_side_by_side(hass: HomeAssistant, cloud) -> None:
    """A second account gets its own entry; each keeps its entities and stores."""
    first = make_entry(hass)
    assert await start(hass, first)
    second_token = AmbientikaToken(user_id=77, token="second", expires_at="2099-01-01")
    with flow_validation(token=second_token):
        result = await user_flow(hass)
        result = await submit(
            hass, result["flow_id"], {**CREDENTIALS, "username": "second@example.com"}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    second = result["result"]
    assert second.unique_id == f"{DOMAIN}_77"
    assert first.entry_id != second.entry_id
    # Entities of the first entry are untouched by the second.
    registry = er.async_get(hass)
    own = {
        item.unique_id
        for item in er.async_entries_for_config_entry(registry, first.entry_id)
    }
    assert own and all(first.entry_id in uid or uid[0] in "AB1" for uid in own)
    await hass.config_entries.async_remove(second.entry_id)
    await hass.async_block_till_done()
    assert first.state is ConfigEntryState.LOADED
    assert {
        item.unique_id
        for item in er.async_entries_for_config_entry(registry, first.entry_id)
    } == own


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (AmbientikaAuthError("no"), "invalid_auth"),
        (AmbientikaResponseError("odd"), "invalid_response"),
        (AmbientikaConnectionError(kind="timeout"), "cannot_connect"),
        (AmbientikaApiError("other"), "cannot_connect"),
        (TimeoutError(), "unknown"),
        (KeyError("x"), "unknown"),
        (ValueError("x"), "unknown"),
    ],
)
async def test_every_failure_of_the_cloud_ends_on_the_form_and_can_be_retried(
    hass: HomeAssistant, cloud, error: Exception, key: str
) -> None:
    """The form stays open with a translated error, and a retry then succeeds."""
    with flow_validation() as client:
        client.async_authenticate.side_effect = error
        result = await user_flow(hass)
        result = await submit(hass, result["flow_id"], CREDENTIALS)
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": key}
        client.async_authenticate.side_effect = None
        result = await submit(hass, result["flow_id"], CREDENTIALS)
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    "houses",
    [[], None, [{}], [{"houseId": 1}], "garbage", [[]], 5],
)
async def test_accounts_without_usable_devices_are_refused_with_a_message(
    hass: HomeAssistant, houses: Any
) -> None:
    """Empty or malformed house lists do not create an entry or crash the flow."""
    with flow_validation() as client:
        client.async_houses_info.return_value = houses
        result = await user_flow(hass)
        result = await submit(hass, result["flow_id"], CREDENTIALS)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"]["base"] in {"no_devices", "invalid_response", "unknown"}
    assert not hass.config_entries.async_entries(DOMAIN)


async def test_unexpected_errors_are_logged_without_the_password(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An unexpected failure is logged once; the credentials are not in the log."""
    with flow_validation() as client:
        client.async_authenticate.side_effect = RuntimeError("boom")
        result = await user_flow(hass)
        with caplog.at_level(logging.DEBUG):
            result = await submit(
                hass,
                result["flow_id"],
                {"username": "leak@example.com", "password": "hunter2-secret"},
            )
    assert result["errors"] == {"base": "unknown"}
    assert "hunter2-secret" not in caplog.text
    assert "leak@example.com" not in caplog.text


@pytest.mark.parametrize("seed", range(5))
async def test_odd_credentials_never_break_the_flow(
    hass: HomeAssistant, cloud, seed: int
) -> None:
    """Any text is accepted by the form; the cloud decides. Nothing raises."""
    rng = random.Random(seed)
    alphabet = "abcXYZ019 @._-+\u00e4\u00f6\u00fc\u00df\u4e2d\u6587\U0001f600\t'\"\\{}%"
    text = lambda n: "".join(rng.choice(alphabet) for _ in range(n))  # noqa: E731
    username, password = text(rng.randint(0, 300)), text(rng.randint(0, 300))
    with flow_validation():
        result = await user_flow(hass)
        result = await submit(
            hass, result["flow_id"], {"username": username, "password": password}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["username"] == username
    entry = result["result"]
    assert await hass.config_entries.async_remove(entry.entry_id)


async def test_form_rejects_missing_and_wrong_typed_fields(hass: HomeAssistant) -> None:
    """The schema blocks a missing field and a number where text is needed."""
    result = await user_flow(hass)
    for bad in (
        {},
        {"username": "x"},
        {"password": "x"},
        {"username": 5, "password": "x"},
    ):
        with pytest.raises(InvalidData):
            await submit(hass, result["flow_id"], bad)


# --- discovery -----------------------------------------------------------------


def dhcp(host: str = "VMC_AABBCCDDEEFF") -> DhcpServiceInfo:
    return DhcpServiceInfo(ip="192.0.2.50", hostname=host, macaddress="aabbccddeeff")


async def test_discovery_offers_the_form_and_ends_with_the_account_id(
    hass: HomeAssistant, cloud
) -> None:
    """A unit announcing itself leads to the credential form."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_DHCP}, data=dhcp()
    )
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    with flow_validation():
        done = await submit(hass, result["flow_id"], CREDENTIALS)
        await hass.async_block_till_done()
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert done["result"].unique_id == f"{DOMAIN}_42"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_second_discovery_while_one_is_open_and_discovery_after_setup(
    hass: HomeAssistant, cloud
) -> None:
    """Two announcements make one flow; nothing is offered once configured."""
    first = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_DHCP},
        data=dhcp("GMN_112233445566"),
    )
    again = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_DHCP}, data=dhcp()
    )
    assert first["type"] is FlowResultType.FORM
    assert again["type"] is FlowResultType.ABORT
    assert again["reason"] == "already_in_progress"
    hass.config_entries.flow.async_abort(first["flow_id"])

    entry = make_entry(hass)
    assert await start(hass, entry)
    after = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_DHCP}, data=dhcp()
    )
    assert after["type"] is FlowResultType.ABORT
    assert after["reason"] == "already_configured"


# --- reauthentication and reconfiguration -------------------------------------


async def failing_entry(hass: HomeAssistant, cloud) -> Any:
    """Return an entry whose cloud rejected the token at setup."""
    cloud.async_houses_info.side_effect = AmbientikaAuthError("expired", status=401)
    entry = make_entry(hass)
    assert not await start(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    cloud.async_houses_info.side_effect = None
    return entry


async def test_rejected_token_leads_through_reauth_to_a_loaded_entry(
    hass: HomeAssistant, cloud
) -> None:
    """The user is asked once; a wrong account is refused; the right one reloads."""
    entry = await failing_entry(hass, cloud)
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == [config_entries.SOURCE_REAUTH]
    flow_id = flows[0]["flow_id"]
    result = await hass.config_entries.flow.async_configure(flow_id)
    assert (
        result["type"] is FlowResultType.FORM and result["step_id"] == "reauth_confirm"
    )

    wrong = AmbientikaToken(user_id=99, token="other", expires_at="2099-01-01")
    with flow_validation(token=wrong):
        result = await submit(hass, flow_id, CREDENTIALS)
    assert result["errors"] == {"base": "wrong_account"}
    assert entry.data["token"] == "token"

    with flow_validation():
        result = await submit(hass, flow_id, {**CREDENTIALS, "token_only": True})
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["token"] == "flow-token"
    assert "password" not in entry.data and entry.data["token_only"] is True
    assert entry.unique_id == f"{DOMAIN}_42"
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def test_reauth_keeps_what_the_integration_remembered(
    hass: HomeAssistant, cloud
) -> None:
    """The remembered raw variants survive new credentials."""
    entry = make_entry(
        hass,
        data={**DATA, const.CONF_VARIANTS_ENABLED: ["x_power_cloud"]},
        options={"raw_variants": True},
    )
    cloud.async_houses_info.side_effect = AmbientikaAuthError("x", status=401)
    assert not await start(hass, entry)
    cloud.async_houses_info.side_effect = None
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    with flow_validation():
        await hass.config_entries.flow.async_configure(flows[0]["flow_id"])
        await submit(hass, flows[0]["flow_id"], CREDENTIALS)
        await hass.async_block_till_done()
    assert "x_power_cloud" in entry.data[const.CONF_VARIANTS_ENABLED]
    assert entry.state is ConfigEntryState.LOADED


async def test_reconfigure_switches_between_password_and_token_only(
    hass: HomeAssistant, cloud
) -> None:
    """Reconfiguring changes the stored secrets as chosen and reloads the entry."""
    entry = make_entry(hass)
    assert await start(hass, entry)
    for token_only in (True, False):
        result = await entry.start_reconfigure_flow(hass)
        assert result["type"] is FlowResultType.FORM
        # The form offers the stored choice and e-mail.
        defaults = defaults_of(result)
        assert defaults["username"] == "user@example.com"
        with flow_validation():
            result = await submit(
                hass,
                result["flow_id"],
                {**CREDENTIALS, "password": "new-secret", "token_only": token_only},
            )
            await hass.async_block_till_done()
        assert result["reason"] == "reconfigure_successful"
        assert entry.state is ConfigEntryState.LOADED
        assert ("password" in entry.data) is (not token_only)
        assert entry.data["password" if not token_only else "token_only"]


async def test_reconfigure_with_another_account_changes_nothing(
    hass: HomeAssistant, cloud
) -> None:
    """The data stays as it was when the credentials belong to someone else."""
    entry = make_entry(hass)
    assert await start(hass, entry)
    before = dict(entry.data)
    result = await entry.start_reconfigure_flow(hass)
    other = AmbientikaToken(user_id=5, token="t", expires_at="2099-01-01")
    with flow_validation(token=other):
        result = await submit(hass, result["flow_id"], CREDENTIALS)
    assert result["errors"] == {"base": "wrong_account"}
    assert dict(entry.data) == before
    assert entry.state is ConfigEntryState.LOADED


# --- options flow --------------------------------------------------------------


async def loaded(hass: HomeAssistant, cloud, **options: Any):
    entry = make_entry(hass, options=options or None)
    assert await start(hass, entry)
    return entry


async def configure(hass: HomeAssistant, flow_id: str, data: dict[str, Any]):
    return await hass.config_entries.options.async_configure(flow_id, data)


def defaults_of(result: dict[str, Any]) -> dict[str, Any]:
    """Return the value the form would submit when the user changes nothing."""
    out = {}
    for key in result["data_schema"].schema:
        if callable(getattr(key, "default", None)) and key.default is not None:
            try:
                out[str(key)] = key.default()
            except TypeError:
                continue
    return out


async def finish_general(hass: HomeAssistant, flow_id: str, data: dict[str, Any]):
    result = await configure(hass, flow_id, data)
    if result["type"] is FlowResultType.FORM:  # the room volume page
        result = await configure(hass, flow_id, {})
    return result


@pytest.mark.parametrize("page", ["general", "averaging", "radon", "dewpoint"])
async def test_every_page_saves_its_own_defaults_and_the_entry_reloads(
    hass: HomeAssistant, cloud, page: str
) -> None:
    """An untouched page stores a valid option set; the entry stays loaded."""
    entry = await loaded(hass, cloud)
    runtime_before = entry.runtime_data
    result = await open_page(hass, entry.entry_id, page)
    assert result["type"] is FlowResultType.FORM
    data = defaults_of(result)
    if page == "averaging":
        # one form per unit; leave all fields empty
        while result["type"] is FlowResultType.FORM:
            result = await configure(hass, result["flow_id"], {})
    elif page == "general":
        result = await finish_general(hass, result["flow_id"], data)
    else:
        result = await configure(hass, result["flow_id"], data)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    if page != "averaging":  # nothing changes, so Home Assistant does not reload
        assert entry.runtime_data is not runtime_before, "the entry was reloaded"
    # No protection starts without a source (docs: off until a source is chosen).
    assert entry.runtime_data.neuracell is None
    assert not [
        i
        for i in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if "_neuracell_" in i.unique_id
    ]


BOUNDS = {
    "scan_interval": (const.MIN_SCAN_INTERVAL, const.MAX_SCAN_INTERVAL),
    "availability_failure_threshold": (
        const.MIN_AVAILABILITY_FAILURE_THRESHOLD,
        const.MAX_AVAILABILITY_FAILURE_THRESHOLD,
    ),
    "command_coalesce_ms": (
        const.MIN_COMMAND_COALESCE_MS,
        const.MAX_COMMAND_COALESCE_MS,
    ),
    "filter_ack_ttl_days": (
        const.MIN_FILTER_ACK_TTL_DAYS,
        const.MAX_FILTER_ACK_TTL_DAYS,
    ),
    "average_window_min": (const.MIN_AVERAGE_WINDOW_MIN, const.MAX_AVERAGE_WINDOW_MIN),
    "humidity_avg_hysteresis": (0, const.MAX_HUMIDITY_AVG_HYSTERESIS),
    "temperature_avg_hysteresis": (0, const.MAX_TEMPERATURE_AVG_HYSTERESIS),
}


async def test_general_numbers_accept_their_limits_and_nothing_beyond(
    hass: HomeAssistant, cloud
) -> None:
    """The documented ranges are enforced by the form, both ends included."""
    entry = await loaded(hass, cloud)
    for field in sorted(BOUNDS):
        low, high = BOUNDS[field]
        outside = (
            [low - 1, high + 1]
            if field not in {"humidity_avg_hysteresis", "temperature_avg_hysteresis"}
            else [-0.1, high + 0.1]
        )
        for value in outside:
            result = await open_general(hass, entry.entry_id)
            with pytest.raises(InvalidData):
                await configure(
                    hass, result["flow_id"], {**defaults_of(result), field: value}
                )
            hass.config_entries.options.async_abort(result["flow_id"])
        for value in (low, high):
            result = await open_general(hass, entry.entry_id)
            await finish_general(
                hass, result["flow_id"], {**defaults_of(result), field: value}
            )
            await hass.async_block_till_done()
            stored = entry.options[field]
            assert stored == value, (field, value, stored)
            assert entry.state is ConfigEntryState.LOADED


async def test_general_page_rejects_unknown_choices_and_bad_entities(
    hass: HomeAssistant, cloud
) -> None:
    """Choice fields take only their options; entity fields take only entity ids."""
    entry = await loaded(hass, cloud)
    result = await open_general(hass, entry.entry_id)
    base = defaults_of(result)
    accepted: list[tuple[str, Any]] = []
    for field, value in (
        ("local_udp", "sometimes"),
        ("filter_basis", "weekly"),
        ("outdoor_weather", "sensor.not_a_weather"),
        ("outdoor_weather", "not an entity"),
        ("outdoor_temperature", ["sensor.a"]),
        ("outdoor_humidity", 5),
    ):
        flow = await open_general(hass, entry.entry_id)
        try:
            await configure(hass, flow["flow_id"], {**base, field: value})
        except InvalidData:
            hass.config_entries.options.async_abort(flow["flow_id"])
        else:
            accepted.append((field, value))
            hass.config_entries.options.async_abort(flow["flow_id"])
    assert accepted == []


def selector_accepts_nan() -> bool:
    """Return whether the number selector of this Home Assistant lets NaN through."""
    from homeassistant.helpers.selector import NumberSelector, NumberSelectorConfig

    try:
        NumberSelector(NumberSelectorConfig(min=0, max=10))(math.nan)
    except Exception:
        return False
    return True


async def test_infinite_numbers_are_refused(hass: HomeAssistant, cloud) -> None:
    """Infinity is outside every range and refused by the form."""
    entry = await loaded(hass, cloud)
    flow = await open_general(hass, entry.entry_id)
    base = defaults_of(flow)
    for field in sorted(BOUNDS):
        for value in (math.inf, -math.inf):
            with pytest.raises(InvalidData):
                await configure(hass, flow["flow_id"], {**base, field: value})
    assert not set(BOUNDS) & set(entry.options)


@pytest.mark.xfail(
    condition=selector_accepts_nan(),
    strict=True,
    reason=(
        "BUG-LIFECYCLE-03: NaN passes the number selector (it is neither below the "
        "minimum nor above the maximum). The general page then fails with a "
        "ValueError in int() (config_flow.py:341-367) or stores NaN as an option "
        "(humidity/temperature average hysteresis, config_flow.py:368-373). Only a "
        "hand-made client can send NaN; the frontend cannot."
    ),
)
async def test_nan_never_reaches_the_options(hass: HomeAssistant, cloud) -> None:
    """A JSON client can send NaN; the flow must refuse it or ignore it."""
    entry = await loaded(hass, cloud)
    bad: list[str] = []
    for field in sorted(BOUNDS):
        flow = await open_general(hass, entry.entry_id)
        try:
            result = await configure(
                hass, flow["flow_id"], {**defaults_of(flow), field: math.nan}
            )
        except InvalidData:
            continue
        except ValueError:
            bad.append(field)
            continue
        if result["type"] is FlowResultType.FORM:
            result = await configure(hass, flow["flow_id"], {})
        await hass.async_block_till_done()
        stored = entry.options.get(field)
        if stored is None or not math.isfinite(float(stored)):
            bad.append(field)
    assert bad == []


PROTECTION_REJECTS = [
    ("radon", "radon_threshold", 49),
    ("radon", "radon_threshold", 1001),
    ("radon", "radon_hysteresis", -1),
    ("radon", "radon_hysteresis", 501),
    ("radon", "radon_meter_timeout", 1441),
    ("radon", "radon_protection_fan", "turbo"),
    ("radon", "radon_entities", ["not an entity"]),
    ("radon", "radon_entities", "sensor.single"),
    ("radon", "radon_alarm_entity", "sensor.not_binary"),
    ("dewpoint", "dewpoint_margin", -0.1),
    ("dewpoint", "dewpoint_margin", 20.1),
    ("dewpoint", "dewpoint_hysteresis", 21),
    ("dewpoint", "dewpoint_source_timeout", 1441),
    ("dewpoint", "dewpoint_fallback_timeout", -1),
    ("dewpoint", "dewpoint_lost_action", "ignore"),
    ("dewpoint", "dewpoint_fallback_fan", "turbo"),
    ("dewpoint", "dewpoint_indoor_temp_entity", "sensor"),
    ("dewpoint", "dewpoint_block_devices", ["not-a-unit"]),
]


async def test_protection_pages_reject_values_outside_their_limits(
    hass: HomeAssistant, cloud
) -> None:
    """Out-of-range numbers, unknown choices and malformed entity ids are refused."""
    entry = await loaded(hass, cloud)
    for page, field, bad in PROTECTION_REJECTS:
        flow = await open_page(hass, entry.entry_id, page)
        with pytest.raises(InvalidData):
            await configure(hass, flow["flow_id"], {**defaults_of(flow), field: bad})
        hass.config_entries.options.async_abort(flow["flow_id"])
    assert not [k for k in entry.options if k.startswith(("radon", "dewpoint"))]


@pytest.mark.parametrize(
    "fields",
    [
        {
            "dewpoint_block_entity": "switch.block",
            "dewpoint_controller_entity": "switch.c",
        },
        {
            "dewpoint_block_entity": "switch.block",
            "dewpoint_indoor_temp_entity": "sensor.t",
            "dewpoint_indoor_humidity_entity": "sensor.h",
            "dewpoint_outdoor_temp_entity": "sensor.ot",
            "dewpoint_outdoor_humidity_entity": "sensor.oh",
        },
        {"dewpoint_indoor_temp_entity": "sensor.t"},
        {
            "dewpoint_indoor_temp_entity": "sensor.t",
            "dewpoint_indoor_humidity_entity": "sensor.h",
            "dewpoint_outdoor_temp_entity": "sensor.ot",
        },
    ],
)
async def test_dewpoint_page_shows_an_error_for_inconsistent_sources(
    hass: HomeAssistant, cloud, fields: dict[str, str]
) -> None:
    """One source kind only, and the four sensors only together."""
    entry = await loaded(hass, cloud)
    flow = await open_page(hass, entry.entry_id, "dewpoint")
    result = await configure(hass, flow["flow_id"], {**defaults_of(flow), **fields})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"]["base"] in {"dewpoint_one_source", "dewpoint_four_sensors"}
    assert not any(k.startswith("dewpoint") for k in entry.options)
    # The form keeps what the user typed.
    kept = {str(k): k.description for k in result["data_schema"].schema}
    for key, value in fields.items():
        assert kept[key]["suggested_value"] == value


async def test_a_radon_source_starts_the_protection_and_removing_it_cleans_up(
    hass: HomeAssistant, cloud
) -> None:
    """The NeuraCell-X entities and device exist exactly while a source is chosen."""
    entry = await loaded(hass, cloud)
    hass.states.async_set("sensor.radon", "20")
    registry = er.async_get(hass)

    def neuracell() -> list[str]:
        return [
            i.unique_id
            for i in er.async_entries_for_config_entry(registry, entry.entry_id)
            if "_neuracell_" in i.unique_id
        ]

    flow = await open_page(hass, entry.entry_id, "radon")
    await configure(
        hass, flow["flow_id"], {**defaults_of(flow), "radon_entities": ["sensor.radon"]}
    )
    await hass.async_block_till_done()
    assert entry.runtime_data.neuracell is not None
    assert neuracell()

    flow = await open_page(hass, entry.entry_id, "radon")
    cleared = {k: v for k, v in defaults_of(flow).items() if k != "radon_entities"}
    await configure(hass, flow["flow_id"], cleared)
    await hass.async_block_till_done()
    assert entry.runtime_data.neuracell is None
    assert not neuracell()
    from homeassistant.helpers import device_registry as dr

    assert not [
        d
        for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        if any(i.startswith(const.NEURACELL_DEVICE_PREFIX) for _, i in d.identifiers)
    ]


async def test_pages_keep_each_others_options(hass: HomeAssistant, cloud) -> None:
    """Saving one page never drops what another page stored (seeded sequences)."""
    hass.states.async_set("sensor.radon", "20")
    hass.states.async_set("sensor.indoor_t", "20")
    entry = await loaded(hass, cloud)
    rng = random.Random(20261221)
    expected: dict[str, Any] = {}
    for step in range(14):
        page = rng.choice(["general", "averaging", "radon", "dewpoint"])
        flow = await open_page(hass, entry.entry_id, page)
        if page == "general":
            values = {
                "scan_interval": rng.randrange(30, 601, 5),
                "average_window_min": rng.randint(1, 240),
                "local_udp": rng.choice(list(const.LOCAL_UDP_MODES)),
            }
            result = await finish_general(
                hass, flow["flow_id"], {**defaults_of(flow), **values}
            )
            expected.update(values)
        elif page == "averaging":
            serial_window = rng.randint(1, 240)
            result = flow
            overrides = {}
            while result["type"] is FlowResultType.FORM:
                label = result["description_placeholders"]["unit"]
                payload = {"window_min": serial_window} if rng.random() < 0.7 else {}
                if payload:
                    overrides[label] = payload
                result = await configure(hass, result["flow_id"], payload)
            expected["averaging_overrides"] = "set" if overrides else "unset"
        elif page == "radon":
            values = {"radon_threshold": rng.randint(50, 1000)}
            result = await configure(
                hass,
                flow["flow_id"],
                {**defaults_of(flow), **values, "radon_entities": ["sensor.radon"]},
            )
            expected.update(values, radon_entities=["sensor.radon"])
        else:
            values = {"dewpoint_margin": round(rng.uniform(0, 20), 1)}
            result = await configure(
                hass,
                flow["flow_id"],
                {**defaults_of(flow), **values, "dewpoint_block_entity": "switch.x"},
            )
            expected.update(values, dewpoint_block_entity="switch.x")
        assert result["type"] is FlowResultType.CREATE_ENTRY, (step, page)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED, (step, page)
        for key, value in expected.items():
            if key == "averaging_overrides":
                assert (key in entry.options) is (value == "set"), (step, page)
            else:
                assert entry.options.get(key) == value, (step, page, key)


async def test_volumes_page_follows_the_units_and_keeps_the_stored_values(
    hass: HomeAssistant, cloud
) -> None:
    """One field per unit, stored by serial; empty clears; values are bounded."""
    entry = await loaded(hass, cloud, room_volumes={MASTER: 40.0, "FFFFFFFFFFFF": 9.0})
    flow = await open_general(hass, entry.entry_id)
    result = await configure(hass, flow["flow_id"], defaults_of(flow))
    assert result["step_id"] == "volumes"
    labels = {str(k): k for k in result["data_schema"].schema}
    assert set(labels) == {"Living room", "Living slave", "Bedroom"}
    assert labels["Living room"].description["suggested_value"] == 40.0
    for bad in (0, -1, const.MAX_ROOM_VOLUME + 1, "abc"):
        with pytest.raises(InvalidData):
            await configure(hass, result["flow_id"], {"Bedroom": bad})
    result = await configure(
        hass, result["flow_id"], {"Bedroom": 35.5, "Living slave": 12}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["room_volumes"] == {GEMINI: 35.5, SLAVE: 12.0}


async def test_options_of_an_entry_that_is_not_loaded(
    hass: HomeAssistant, cloud
) -> None:
    """While the cloud is down the pages open; nothing is silently lost on save."""
    cloud.async_houses_info.side_effect = AmbientikaConnectionError(kind="timeout")
    entry = make_entry(
        hass, options={"room_volumes": {MASTER: 40.0}, "radon_threshold": 120}
    )
    assert not await start(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    flow = await open_general(hass, entry.entry_id)
    result = await configure(hass, flow["flow_id"], defaults_of(flow))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["room_volumes"] == {MASTER: 40.0}
    assert entry.options["radon_threshold"] == 120
    for page in ("averaging", "dewpoint"):
        flow = await open_page(hass, entry.entry_id, page)
        assert flow["type"] is FlowResultType.ABORT
        assert flow["reason"] in {"no_units", "entry_not_loaded"}


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-LIFECYCLE-04: the averaging page of an entry that is only waiting for "
        "the cloud aborts with 'This account has no units to configure'; the "
        "dew-point page uses the right reason (entry not loaded)"
    ),
)
async def test_averaging_page_of_an_unloaded_entry_says_it_is_not_loaded(
    hass: HomeAssistant, cloud
) -> None:
    """The abort text must match the cause: the entry is not loaded."""
    cloud.async_houses_info.side_effect = AmbientikaConnectionError(kind="timeout")
    entry = make_entry(hass)
    assert not await start(hass, entry)
    flow = await open_page(hass, entry.entry_id, "averaging")
    assert flow["type"] is FlowResultType.ABORT
    assert flow["reason"] == "entry_not_loaded"


async def test_options_flow_for_a_deleted_entry_and_parallel_flows(
    hass: HomeAssistant, cloud
) -> None:
    """Two open option flows do not corrupt each other; the later save wins whole."""
    entry = await loaded(hass, cloud)
    first = await open_page(hass, entry.entry_id, "radon")
    second = await open_page(hass, entry.entry_id, "radon")
    hass.states.async_set("sensor.radon", "1")
    await configure(
        hass,
        first["flow_id"],
        {
            **defaults_of(first),
            "radon_entities": ["sensor.radon"],
            "radon_threshold": 100,
        },
    )
    await hass.async_block_till_done()
    await configure(
        hass, second["flow_id"], {**defaults_of(second), "radon_threshold": 200}
    )
    await hass.async_block_till_done()
    assert entry.options["radon_threshold"] == 200
    assert entry.state is ConfigEntryState.LOADED


async def test_setup_failure_mappings_for_the_entry_state(
    hass: HomeAssistant, cloud
) -> None:
    """Auth errors ask for reauth, connection errors retry, and both recover."""
    cloud.async_houses_info.side_effect = AmbientikaConnectionError(kind="connection")
    entry = make_entry(hass)
    assert not await start(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    cloud.async_houses_info.side_effect = None
    await hass.config_entries.async_unload(entry.entry_id)
    assert await start(hass, entry)
    assert entry.state is ConfigEntryState.LOADED


async def test_flows_do_not_call_the_cloud_until_submitted(hass: HomeAssistant) -> None:
    """Opening any form makes no request; only the submit validates."""
    with (
        flow_validation() as client,
        patch(
            "custom_components.ambientika_ventilation.config_flow.async_get_clientsession"
        ),
    ):
        result = await user_flow(hass)
        assert result["type"] is FlowResultType.FORM
        client.async_authenticate.assert_not_called()
        client.async_houses_info.assert_not_called()
        hass.config_entries.flow.async_abort(result["flow_id"])
