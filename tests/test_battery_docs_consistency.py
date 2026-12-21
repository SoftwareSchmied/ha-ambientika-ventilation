"""Consistency of documentation, metadata and workflows with the code."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest
from custom_components.ambientika_ventilation.api import (
    AmbientikaApiError,
    _http_error,
    describe_error,
)
from custom_components.ambientika_ventilation.sensor import NUMERIC_TWINS

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "ambientika_ventilation"
EN = json.loads((COMPONENT / "translations" / "en.json").read_text(encoding="utf-8"))


def _read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_hacs_minimum_matches_documented_and_tested_versions() -> None:
    """hacs.json, README badge text, README requirements and CI agree."""
    hacs = json.loads(_read("hacs.json"))
    minimum = hacs["homeassistant"]
    readme = _read("README.md")
    assert f"Home Assistant {minimum} or newer" in readme
    assert re.search(rf"Home%20Assistant-{re.escape(minimum[:-2])}%2B", readme)
    ci = _read(".github/workflows/ci.yml")
    assert re.search(rf"homeassistant=={re.escape(minimum[:-1])}\d+", ci)
    project = tomllib.loads(_read("pyproject.toml"))["project"]
    pinned = [
        dep
        for dep in project["optional-dependencies"]["test"]
        if "homeassistant" in dep
    ]
    versions = {dep.split("==")[1] for dep in pinned}
    assert len(versions) == 1, pinned
    assert f"pinned stack ({next(iter(versions))})" in readme


def test_manifest_has_the_required_keys_in_hassfest_order() -> None:
    """Required keys; hassfest wants domain, name, then the rest sorted."""
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
    required = {
        "domain",
        "name",
        "codeowners",
        "documentation",
        "issue_tracker",
        "version",
        "requirements",
        "config_flow",
        "integration_type",
        "iot_class",
    }
    assert required <= manifest.keys()
    keys = list(manifest)
    assert keys[:2] == ["domain", "name"]
    assert keys[2:] == sorted(keys[2:])
    assert re.fullmatch(r"\d+\.\d+\.\d+(-[0-9A-Za-z.]+)?", manifest["version"])
    assert manifest["documentation"].startswith("https://github.com/")
    assert manifest["issue_tracker"] == manifest["documentation"] + "/issues"


def test_release_workflow_handles_stable_and_prerelease_tags() -> None:
    """Only tags with a hyphen are prereleases; the tag drives the version check."""
    workflow = _read(".github/workflows/release.yml")
    assert 'tags: ["v*"]' in workflow
    assert "== *-*" in workflow and "--prerelease" in workflow
    assert '--expected-version "${RELEASE_VERSION#v}"' in workflow
    # the build step runs after every check and the publish job needs verify
    assert workflow.index("Verify source quality") < workflow.index(
        "Build release files"
    )
    assert "needs: verify" in workflow


def test_workflows_pin_actions_by_commit() -> None:
    """Every third-party action reference is a full commit hash."""
    for name in ("ci", "codeql", "release"):
        text = _read(f".github/workflows/{name}.yml")
        for ref in re.findall(r"uses:\s*([^\s#]+)", text):
            assert re.search(r"@[0-9a-f]{40}$", ref), f"{name}.yml: {ref}"


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-DOCS-01: the option help text of the raw source variants still "
        "mentions the retired 'last seen' variants"
    ),
)
def test_raw_variants_help_does_not_mention_retired_entities() -> None:
    text = EN["options"]["step"]["general"]["data_description"]["raw_variants"]
    assert "last seen" not in text.lower()


@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG-DOCS-02: the cloud trace id is copied unchanged (control characters "
        "included) into log lines, failure causes and update errors"
    ),
)
def test_trace_id_is_sanitised_before_it_reaches_logs() -> None:
    error = _http_error(
        500,
        {"traceId": "abc\r\nERROR forged line\x00"},
        "application/problem+json",
        authenticated=True,
        context=None,
    )
    assert isinstance(error, AmbientikaApiError)
    text = describe_error(error)
    assert "\n" not in text and "\r" not in text and "\x00" not in text


@pytest.mark.xfail(
    strict=True,
    reason=(
        "DOC-02: ENTITIES.md and INSTALL.md list four numeric twins and say the "
        "others do not exist; the code creates seven"
    ),
)
def test_numeric_twins_are_documented() -> None:
    entities = _read("docs/ENTITIES.md")
    install = _read("docs/INSTALL.md")
    for key, _field, _index in NUMERIC_TWINS:
        assert f"`{key}_num`" in entities, key
    for key in ("light_sensor_level_num", "last_operating_mode_num"):
        assert not re.search(rf"`{key}`[^\n]*\|\s*none\s*\|", install)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "DOC-03: the documentation names two options differently from the "
        "labels of the options dialog"
    ),
)
def test_documented_option_names_exist_in_the_dialog() -> None:
    labels = set(EN["options"]["step"]["general"]["data"].values())
    quoted = re.findall(r'option\s+"([^"]+)"', _read("docs/INSTALL.md"))
    quoted += re.findall(r'option\s+"([^"]+)"', _read("docs/ENTITIES.md"))
    quoted += re.findall(r"after \"([^\"]+)\" days", _read("docs/ENTITIES.md"))
    assert quoted
    missing = [n for n in (" ".join(q.split()) for q in quoted) if n not in labels]
    assert not missing, missing
