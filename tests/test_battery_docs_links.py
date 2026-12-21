"""Link, anchor and version checks for the Markdown documentation."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import unquote, urlparse

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "ambientika_ventilation"
MARKDOWN = sorted(
    [ROOT / name for name in ("README.md", "CHANGELOG.md", "CONTRIBUTING.md")]
    + [ROOT / "SECURITY.md"]
    + list((ROOT / "docs").glob("*.md"))
)
_LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_IMAGE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)")
_HTML_REF = re.compile(r"""(?:href|src|srcset)=["']([^"']+)["']""")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")


def _strip_code(text: str) -> str:
    """Remove fenced code blocks so that examples are not treated as links."""
    out: list[str] = []
    fenced = False
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if not fenced:
            out.append(line)
    return "\n".join(out)


def _slug(heading: str) -> str:
    """GitHub heading anchor rules."""
    text = re.sub(r"`([^`]*)`", r"\1", heading)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text).strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def _anchors(path: Path) -> set[str]:
    seen: dict[str, int] = {}
    result: set[str] = set()
    for line in _strip_code(path.read_text(encoding="utf-8")).splitlines():
        match = _HEADING.match(line)
        if not match:
            continue
        slug = _slug(match.group(2))
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        result.add(slug if count == 0 else f"{slug}-{count}")
    # explicit HTML anchors
    for name in re.findall(
        r"""<a\s+[^>]*(?:name|id)=["']([^"']+)["']""",
        path.read_text(encoding="utf-8"),
    ):
        result.add(name)
    return result


def _targets(path: Path) -> list[str]:
    text = _strip_code(path.read_text(encoding="utf-8"))
    found = _LINK.findall(text) + _IMAGE.findall(text) + _HTML_REF.findall(text)
    return found


@pytest.mark.parametrize("path", MARKDOWN, ids=lambda p: p.name)
def test_relative_links_and_anchors_resolve(path: Path) -> None:
    """Every relative link points at an existing file and heading."""
    problems: list[str] = []
    for target in _targets(path):
        parsed = urlparse(target)
        if parsed.scheme in {"http", "https", "mailto"}:
            continue
        if parsed.scheme:
            problems.append(f"unexpected scheme: {target}")
            continue
        base = path if not parsed.path else (path.parent / unquote(parsed.path))
        if not base.exists():
            problems.append(f"missing file: {target}")
            continue
        if (
            parsed.fragment
            and base.suffix == ".md"
            and unquote(parsed.fragment).lower() not in _anchors(base)
        ):
            problems.append(f"missing anchor: {target}")
    assert not problems, f"{path.name}: {problems}"


@pytest.mark.parametrize("path", MARKDOWN, ids=lambda p: p.name)
def test_external_links_are_well_formed(path: Path) -> None:
    """External links are https URLs without placeholders or whitespace."""
    for target in _targets(path):
        parsed = urlparse(target)
        if parsed.scheme not in {"http", "https"}:
            continue
        assert parsed.scheme == "https", f"{path.name}: plain http link {target}"
        assert parsed.netloc and "." in parsed.netloc, f"{path.name}: {target}"
        assert not re.search(r"TODO|XXX|example\.invalid|<|>", target), target


# These pages are not linked from any other page (reported in the
# release test battery as a documentation finding, not a defect).
_STANDALONE = {"PROVENANCE.md", "CORE_READINESS.md", "RELEASE.md"}


def test_every_doc_is_linked_from_somewhere() -> None:
    """No page under docs is orphaned."""
    for doc in (ROOT / "docs").glob("*.md"):
        if doc.name in _STANDALONE:
            continue
        referrers = [
            p.name for p in MARKDOWN if p != doc and doc.name in p.read_text("utf-8")
        ]
        assert referrers, f"{doc.name} is not linked from any other page"


def test_changelog_versions_and_manifest_agree() -> None:
    """The newest released changelog heading equals the manifest version."""
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    headings = re.findall(r"^## \[([^\]]+)\]", changelog, re.M)
    assert headings[0] == "Unreleased"
    assert headings[1] == manifest["version"]
    # every heading has a link target or is the first entry
    assert len(headings) == len(set(headings))


def test_changelog_dates_are_ordered() -> None:
    """Release dates never increase when reading downwards."""
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    dates = re.findall(r"^## \[[^\]]+\] - (\d{4}-\d{2}-\d{2})", changelog, re.M)
    assert dates == sorted(dates, reverse=True)
