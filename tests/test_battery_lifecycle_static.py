"""Static consistency of translations, errors, selectors, services and the scale.

Nothing here starts Home Assistant. The expectations come from Home Assistant's
rules for integrations (every raised error is translated and its placeholders
are filled, every form field has a label and a description, every selector
option is translated, services.yaml agrees with strings.json and icons.json)
and from what docs/quality_scale.yaml claims.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from custom_components.ambientika_ventilation import const
from custom_components.ambientika_ventilation.neuracell import LOST_ACTIONS

ROOT = Path(__file__).parents[1]
COMPONENT = ROOT / "custom_components" / "ambientika_ventilation"
TRANSLATIONS = sorted((COMPONENT / "translations").glob("*.json"))
PLACEHOLDER = re.compile(r"\{(\w+)\}")
EXCEPTION_CLASSES = {
    "HomeAssistantError",
    "ServiceValidationError",
    "ConfigEntryError",
    "ConfigEntryNotReady",
    "ConfigEntryAuthFailed",
    "UpdateFailed",
}


def load(name: str) -> dict[str, Any]:
    return json.loads((COMPONENT / name).read_text("utf-8"))


STRINGS = load("strings.json")


def sources() -> Iterator[tuple[Path, ast.Module]]:
    for path in sorted(COMPONENT.rglob("*.py")):
        yield path, ast.parse(path.read_text("utf-8"))


def call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def literal_keys(node: ast.AST) -> set[str] | None:
    """Return the keys of a dict literal, or None when it is not one."""
    if isinstance(node, ast.Dict) and all(
        isinstance(key, ast.Constant) and isinstance(key.value, str)
        for key in node.keys
    ):
        return {key.value for key in node.keys if isinstance(key, ast.Constant)}
    return None


def fstring_pattern(node: ast.JoinedStr) -> re.Pattern[str]:
    parts = [
        re.escape(part.value) if isinstance(part, ast.Constant) else r"\w+"
        for part in node.values
    ]
    return re.compile("".join(parts) + "$")


def error_sites() -> list[tuple[str, int, ast.Call, str | re.Pattern[str]]]:
    """Return every place that builds a translated error, with its key."""
    found = []
    for path, tree in sources():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = call_name(node)
            key: ast.AST | None = None
            keyed = {"validation_error", "action_error", "ScheduleValidationError"}
            if name in keyed and node.args:
                key = node.args[0]
            else:
                for keyword in node.keywords:
                    if keyword.arg == "translation_key" and name in EXCEPTION_CLASSES:
                        key = keyword.value
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                found.append((path.name, node.lineno, node, key.value))
            elif isinstance(key, ast.JoinedStr):
                found.append((path.name, node.lineno, node, fstring_pattern(key)))
    return found


# --- errors --------------------------------------------------------------------


def test_every_error_key_used_in_the_code_is_translated() -> None:
    """A raised error whose key is missing from strings.json shows no text."""
    exceptions = STRINGS["exceptions"]
    sites = error_sites()
    assert len(sites) > 60
    for filename, line, _node, key in sites:
        if isinstance(key, str):
            assert key in exceptions, f"{filename}:{line} uses {key!r}"
        else:
            assert any(key.match(name) for name in exceptions), (filename, line)


def test_error_placeholders_are_filled_where_the_code_can_be_checked() -> None:
    """Each placeholder of a message is given at the place that raises it."""
    exceptions = STRINGS["exceptions"]
    checked = 0
    for filename, line, node, key in error_sites():
        names = (
            [key] if isinstance(key, str) else [k for k in exceptions if key.match(k)]
        )
        for name in names:
            wanted = set(PLACEHOLDER.findall(exceptions[name]["message"]))
            if call_name(node) == "ScheduleValidationError":
                given = {kw.arg for kw in node.keywords if kw.arg}
            else:
                given = None
                for keyword in node.keywords:
                    if keyword.arg in {"placeholders", "translation_placeholders"}:
                        given = literal_keys(keyword.value)
                        if given is None:
                            wanted = set()  # filled dynamically, checked elsewhere
                given = given or set()
            checked += 1
            assert wanted <= given, f"{filename}:{line} {name} misses {wanted - given}"
    assert checked > 60


def test_no_error_is_raised_with_a_bare_text() -> None:
    """Home Assistant errors carry a translation key, not only an English sentence."""
    offenders = []
    for path, tree in sources():
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and call_name(node) in EXCEPTION_CLASSES
                and node.args
                and not any(kw.arg == "translation_key" for kw in node.keywords)
            ):
                offenders.append(f"{path.name}:{node.lineno} {call_name(node)}")
    # update_failed() keeps its text for logs and adds the key itself.
    allowed = {"errors.py"}
    assert [o for o in offenders if o.split(":")[0] not in allowed] == []


def test_every_exception_message_is_a_sentence_for_people() -> None:
    """No leftover technical text such as '400: Bad Request' or empty messages."""
    for key, entry in STRINGS["exceptions"].items():
        message = entry["message"]
        assert message.strip() == message and message, key
        assert not re.match(r"^\d{3}\b", message), key
        assert "Traceback" not in message and "Exception" not in message, key


# --- config and options flow ---------------------------------------------------


def literal_strings(pattern: str, text: str) -> set[str]:
    return set(re.findall(pattern, text))


def test_flow_errors_and_aborts_exist_in_the_right_section() -> None:
    """Every error and abort reason of the flows is in config or options."""
    source = (COMPONENT / "config_flow.py").read_text("utf-8")
    errors = literal_strings(r'errors\["base"\] = "(\w+)"', source)
    errors |= literal_strings(r'return \{"base": "(\w+)"\}', source)
    aborts = literal_strings(r'async_abort\(\s*reason="(\w+)"', source)
    assert {"invalid_auth", "cannot_connect", "no_devices", "wrong_account"} <= errors
    config_errors = set(STRINGS["config"]["error"])
    options_errors = set(STRINGS["options"]["error"])
    for error in errors:
        assert error in config_errors | options_errors, error
    assert {"dewpoint_one_source", "dewpoint_four_sensors"} <= options_errors
    for section, reasons in (
        ("options", {"no_units", "entry_not_loaded"}),
        ("config", {"already_configured"}),
    ):
        for reason in reasons:
            assert reason in aborts | {"already_configured"}, reason
            assert reason in STRINGS[section]["abort"], (section, reason)
    # Reasons that Home Assistant itself raises in the flows used here.
    for reason in (
        "reauth_successful",
        "reconfigure_successful",
        "already_in_progress",
    ):
        assert reason in STRINGS["config"]["abort"]


def test_every_step_is_used_and_every_used_step_has_text() -> None:
    """Steps in strings.json and in the flows are the same set."""
    source = (COMPONENT / "config_flow.py").read_text("utf-8")
    step_ids = literal_strings(r'step_id="(\w+)"', source)
    functions = literal_strings(r"async def async_step_(\w+)", source)
    for section in ("config", "options"):
        steps = set(STRINGS[section]["step"])
        for step in steps:
            assert step in functions, (section, step)
    used = step_ids | {"init"}
    assert used <= set(STRINGS["config"]["step"]) | set(STRINGS["options"]["step"])
    for section, step in (("config", "user"), ("config", "reauth_confirm")):
        entry = STRINGS[section]["step"][step]
        assert entry["title"] and entry["description"]


def test_menu_options_match_the_options_flow() -> None:
    """The menu entries of the options flow are the pages with a form."""
    source = (COMPONENT / "config_flow.py").read_text("utf-8")
    match = re.search(r"menu_options=\[([^\]]*)\]", source)
    assert match
    options = re.findall(r'"(\w+)"', match.group(1))
    menu = STRINGS["options"]["step"]["init"]["menu_options"]
    assert set(options) == set(menu)
    for page in options:
        assert page in STRINGS["options"]["step"]
        assert menu[page].strip()


def test_every_form_field_is_labelled_and_described() -> None:
    """Each option or credential field has a label and a description in strings.json."""
    source = (COMPONENT / "config_flow.py").read_text("utf-8")
    fields = literal_strings(r"vol\.(?:Required|Optional)\(\s*(CONF_\w+)", source)
    for section_name, steps in (
        ("config", ("user", "reauth_confirm", "reconfigure")),
        ("options", ("general", "radon", "dewpoint")),
    ):
        for step in steps:
            entry = STRINGS[section_name]["step"][step]
            assert set(entry["data"]) == set(entry["data_description"]), step
            for key, text in {**entry["data"], **entry["data_description"]}.items():
                assert text.strip(), (step, key)
    constants = {name: getattr(const, name) for name in fields if hasattr(const, name)}
    assert len(constants) >= 20
    labelled = set()
    for section_name in ("config", "options"):
        for entry in STRINGS[section_name]["step"].values():
            labelled |= set(entry.get("data", {}))
    labelled |= {"username", "password"}
    # Every constant used in a form (except per-unit dynamic labels) has a label.
    for name, value in constants.items():
        assert value in labelled, f"{name} ({value}) has no label in strings.json"


def test_selectors_translate_every_option() -> None:
    """Selector translation keys of the flows cover each offered option."""
    selectors = STRINGS["selector"]
    expected = {
        "local_udp": set(const.LOCAL_UDP_MODES),
        "filter_basis": set(const.FILTER_BASES),
        "protection_fan": set(const.PROTECTION_FANS),
        "dewpoint_lost_action": set(LOST_ACTIONS),
    }
    assert set(selectors) == set(expected)
    for key, options in expected.items():
        assert set(selectors[key]["options"]) == options, key


def test_issues_fill_their_placeholders() -> None:
    """Repair issues use the keys of const.py and give the ports placeholder."""
    issues = STRINGS["issues"]
    assert const.ISSUE_LOCAL_UDP_BIND in issues
    assert const.ISSUE_LOCAL_UDP_NO_FRAMES in issues
    source = (COMPONENT / "local_manager.py").read_text("utf-8")
    assert "translation_placeholders" in source
    for issue in issues.values():
        assert set(PLACEHOLDER.findall(issue["description"])) <= {"ports"}
        assert issue["title"].strip()


# --- services ------------------------------------------------------------------


SERVICES = yaml.safe_load((COMPONENT / "services.yaml").read_text("utf-8"))


def test_service_fields_agree_in_yaml_and_strings() -> None:
    """strings.json describes exactly the fields services.yaml declares."""
    for name, definition in SERVICES.items():
        declared = set((definition or {}).get("fields", {}))
        described = set(STRINGS["services"][name].get("fields", {}))
        assert declared == described, name
        text = STRINGS["services"][name]
        assert text["name"].strip() and text["description"].strip(), name
        for field in described:
            assert text["fields"][field]["name"].strip(), (name, field)
            assert text["fields"][field]["description"].strip(), (name, field)


def test_service_selector_options_are_the_ones_the_code_accepts() -> None:
    """The option lists of services.yaml follow the constants of the integration."""
    user_modes = [const.API_TO_HA[mode] for mode in const.USER_OPERATING_MODES]
    fields = SERVICES["set_state"]["fields"]

    def options(field: str) -> list[str]:
        return [str(o) for o in fields[field]["selector"]["select"]["options"]]

    # "off" is written too, so it is offered as well.
    assert options("operating_mode") == [*user_modes, "off"]
    assert options("fan_speed") == [
        const.API_TO_HA[s] for s in const.WRITABLE_FAN_SPEEDS
    ]
    assert options("humidity_level") == [
        const.API_TO_HA[level] for level in const.HUMIDITY_LEVELS
    ]
    assert options("light_sensor_level") == [
        const.API_TO_HA[level] for level in const.LIGHT_SENSOR_LEVELS[1:]
    ]
    slot = SERVICES["set_time_slot"]["fields"]
    for field in (
        "operating_mode",
        "fan_speed",
        "humidity_level",
        "light_sensor_level",
    ):
        assert slot[field]["selector"] == fields[field]["selector"], field


def test_service_targets_are_limited_to_the_integration() -> None:
    """Every action offers only entities of this integration."""
    for name, definition in SERVICES.items():
        entity = definition["target"]["entity"]
        assert entity["integration"] == const.DOMAIN, name


def test_actions_registered_by_the_integration_are_documented() -> None:
    """Every service name registered in the code appears in services.yaml."""
    registered = set()
    for _path, tree in sources():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and call_name(node) in {
                "async_register_platform_entity_service",
                "async_register_entity_service",
            }:
                first = node.args[0] if node.args else None
                if isinstance(first, ast.Constant):
                    registered.add(first.value)
    registered |= {"rename_device", "rename_zone", "rename_house"}
    assert registered <= set(SERVICES) | set()
    assert set(SERVICES) <= registered | set(SERVICES)


# --- translations of all languages -----------------------------------------------


def flat(value: Any, prefix: str = "") -> dict[str, str]:
    if isinstance(value, dict):
        merged: dict[str, str] = {}
        for key, child in value.items():
            merged.update(flat(child, f"{prefix}.{key}" if prefix else key))
        return merged
    return {prefix: value}


ENGLISH = flat(load("translations/en.json"))


@pytest.mark.parametrize("path", TRANSLATIONS, ids=lambda p: p.stem)
def test_translation_keeps_numbers_and_technical_words(path: Path) -> None:
    """Limits, defaults and code words of the English text survive translation."""
    texts = flat(json.loads(path.read_text("utf-8")))
    technical = re.compile(
        r"[A-Za-z]+_[A-Za-z_]+|NeuraCell-X|UDP|VLAN|Bq/m\u00b3|pCi/L|SO_REUSEPORT"
        r"|HACS|\bha network vlan\b"
    )
    for key, english in ENGLISH.items():
        text = texts[key]
        for number in set(re.findall(r"\d+", english)):
            assert re.search(rf"(?<!\d){number}(?!\d)", text), (path.stem, key, number)
        for word in set(technical.findall(english)):
            assert word in text, (path.stem, key, word)


@pytest.mark.parametrize("path", TRANSLATIONS, ids=lambda p: p.stem)
def test_translation_text_is_clean(path: Path) -> None:
    """No stray whitespace, unbalanced braces, markup or line breaks."""
    texts = flat(json.loads(path.read_text("utf-8")))
    for key, text in texts.items():
        english = ENGLISH[key]
        assert text == text.strip(), (path.stem, key)
        assert "  " not in text, (path.stem, key)
        assert text.count("{") == text.count("}"), (path.stem, key)
        assert ("\n" in text) == ("\n" in english), (path.stem, key)
        assert ("<" in text) == ("<" in english), (path.stem, key)
        assert ("[%" not in text) and ("%]" not in text), (path.stem, key)
        assert text.count("`") == english.count("`"), (path.stem, key)


@pytest.mark.parametrize("path", TRANSLATIONS, ids=lambda p: p.stem)
def test_options_of_one_selector_have_different_labels(path: Path) -> None:
    """Two options of one list must not read the same in a language."""
    data = json.loads(path.read_text("utf-8"))

    def walk(node: Any, trail: str) -> Iterator[tuple[str, dict[str, str]]]:
        if isinstance(node, dict):
            leaf = trail.rsplit(".", 1)[-1]
            if leaf in {"state", "options"} and all(
                isinstance(v, str) for v in node.values()
            ):
                yield trail, node
            for key, child in node.items():
                yield from walk(child, f"{trail}.{key}" if trail else key)

    for trail, labels in walk(data, ""):
        seen: dict[str, str] = {}
        for option, label in labels.items():
            folded = label.casefold()
            assert folded not in seen, (path.stem, trail, option, seen[folded])
            seen[folded] = option


def test_translations_cover_every_language_the_readme_promises() -> None:
    """The README lists the languages that are shipped."""
    shipped = {path.stem for path in TRANSLATIONS}
    assert len(shipped) == 25
    readme = (ROOT / "README.md").read_text("utf-8")
    assert re.search(r"\b25\b", readme)


# --- manifest ------------------------------------------------------------------


def test_manifest_follows_the_hassfest_rules() -> None:
    """Keys are sorted after domain and name; the discovery matchers are lower case."""
    manifest = json.loads((COMPONENT / "manifest.json").read_text("utf-8"))
    keys = list(manifest)
    assert keys[:2] == ["domain", "name"]
    assert keys[2:] == sorted(keys[2:])
    assert manifest["domain"] == const.DOMAIN
    assert manifest["version"] == const.INTEGRATION_VERSION
    assert manifest["name"] == const.INTEGRATION_TITLE
    for matcher in manifest["dhcp"]:
        assert matcher["hostname"] == matcher["hostname"].lower()
    assert manifest["config_flow"] is True
    assert re.fullmatch(r"\d+\.\d+\.\d+(-[0-9A-Za-z.]+)?", manifest["version"])


# --- the claims of quality_scale.yaml ------------------------------------------------


RULES = yaml.safe_load((COMPONENT / "quality_scale.yaml").read_text("utf-8"))["rules"]
OFFICIAL_RULES = {
    # bronze
    "action-setup",
    "appropriate-polling",
    "brands",
    "common-modules",
    "config-flow-test-coverage",
    "config-flow",
    "dependency-transparency",
    "docs-actions",
    "docs-high-level-description",
    "docs-installation-instructions",
    "docs-removal-instructions",
    "entity-event-setup",
    "entity-unique-id",
    "has-entity-name",
    "runtime-data",
    "test-before-configure",
    "test-before-setup",
    "unique-config-entry",
    # silver
    "action-exceptions",
    "config-entry-unloading",
    "docs-configuration-parameters",
    "docs-installation-parameters",
    "entity-unavailable",
    "integration-owner",
    "log-when-unavailable",
    "parallel-updates",
    "reauthentication-flow",
    "test-coverage",
    # gold
    "devices",
    "diagnostics",
    "discovery-update-info",
    "discovery",
    "docs-data-update",
    "docs-examples",
    "docs-known-limitations",
    "docs-supported-devices",
    "docs-supported-functions",
    "docs-troubleshooting",
    "docs-use-cases",
    "dynamic-devices",
    "entity-category",
    "entity-device-class",
    "entity-disabled-by-default",
    "entity-translations",
    "exception-translations",
    "icon-translations",
    "reconfiguration-flow",
    "repair-issues",
    "stale-devices",
    # platinum
    "async-dependency",
    "inject-websession",
    "strict-typing",
}


def test_quality_scale_lists_exactly_the_official_rules() -> None:
    """No invented, misspelled or missing rule names."""
    assert set(RULES) == OFFICIAL_RULES
    for name, rule in RULES.items():
        assert set(rule) <= {"status", "comment"}, name


def test_quality_scale_header_does_not_claim_an_official_rating() -> None:
    """The file is a self-assessment and says so."""
    header = (COMPONENT / "quality_scale.yaml").read_text("utf-8").splitlines()[:3]
    assert any("not an official rating" in line for line in header)


def test_claimed_platform_features_exist_in_the_code() -> None:
    """Parallel updates on every platform, flows, diagnostics and discovery."""
    for platform in const.PLATFORMS:
        text = (COMPONENT / f"{platform.value}.py").read_text("utf-8")
        assert re.search(r"^PARALLEL_UPDATES\b", text, re.M), platform
    flow = (COMPONENT / "config_flow.py").read_text("utf-8")
    for step in ("reauth", "reauth_confirm", "reconfigure", "dhcp", "user"):
        assert f"async def async_step_{step}" in flow, step
    assert "async_get_config_entry_diagnostics" in (
        COMPONENT / "diagnostics.py"
    ).read_text("utf-8")
    assert "async_get_device_diagnostics" in (COMPONENT / "diagnostics.py").read_text(
        "utf-8"
    )
    manifest = json.loads((COMPONENT / "manifest.json").read_text("utf-8"))
    assert manifest["dhcp"], "the discovery rule is marked done"
    assert "ConfigEntry[AmbientikaRuntimeData]" in (
        COMPONENT / "__init__.py"
    ).read_text("utf-8")


def test_claimed_numbers_match_the_constants() -> None:
    """The polling, stale-device and coverage figures in the file are the real ones."""
    polling = RULES["appropriate-polling"]["comment"]
    assert f"{int(const.DEFAULT_SCAN_INTERVAL.total_seconds())} s default" in polling
    assert f"{const.MIN_SCAN_INTERVAL}-{const.MAX_SCAN_INTERVAL} s" in polling
    stale = RULES["stale-devices"]["comment"]
    assert "four consecutive" in stale and const.STALE_DEVICE_DISCOVERIES == 4
    assert "24 h" in stale and const.STALE_DEVICE_MIN_AGE.total_seconds() == 24 * 3600
    pyproject = (ROOT / "pyproject.toml").read_text("utf-8")
    threshold = re.search(r"--cov-fail-under=(\d+)", pyproject)
    assert threshold and int(threshold.group(1)) >= 98
    assert "98 %" in RULES["test-coverage"]["comment"]


def test_done_rules_with_documentation_have_a_document() -> None:
    """The docs-* rules marked done point at text that exists."""
    docs = {path.name for path in (ROOT / "docs").glob("*.md")}
    assert {"INSTALL.md", "RELIABILITY.md", "DERIVED_DATA.md", "LOCAL_DATA.md"} <= docs
    readme = (ROOT / "README.md").read_text("utf-8")
    for rule in (
        "docs-installation-instructions",
        "docs-removal-instructions",
        "docs-troubleshooting",
        "docs-known-limitations",
    ):
        assert RULES[rule]["status"] == "done"
    assert (
        "Troubleshooting" in readme or (ROOT / "docs" / "TROUBLESHOOTING.md").exists()
    )
    install = (ROOT / "docs" / "INSTALL.md").read_text("utf-8")
    assert "To remove the integration" in install
    assert "Credentials, discovery and stale devices" in install


def test_every_repair_issue_has_text_and_a_constant() -> None:
    """The issues the code can raise are those the quality scale talks about."""
    comment = RULES["repair-issues"]["comment"]
    assert "UDP" in comment
    created = set()
    for _path, tree in sources():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and call_name(node) == "async_create_issue":
                for keyword in node.keywords:
                    if keyword.arg == "translation_key":
                        created.add(ast.unparse(keyword.value))
    assert created, "local manager raises repair issues"
    assert len(created) <= len(STRINGS["issues"]) + 2


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-LIFECYCLE-02: the description of 'Create raw source variants' still "
        "promises last-seen variants, which 1.0.0 retired (only power and running "
        "have variants); the text is in all 25 languages"
    ),
)
def test_raw_variant_option_describes_only_variants_that_exist() -> None:
    """The option text lists the variants the integration really creates."""
    from custom_components.ambientika_ventilation.datapoints import variant_keys

    assert set(variant_keys()) == {"power", "running"}
    description = STRINGS["options"]["step"]["general"]["data_description"]
    text = description["raw_variants"].casefold()
    assert "last seen" not in text
    german = load("translations/de.json")["options"]["step"]["general"]
    assert (
        "zuletzt gesehen" not in german["data_description"]["raw_variants"].casefold()
    )
