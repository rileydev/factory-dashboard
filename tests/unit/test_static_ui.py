"""Verification tests for the zero-build static Web UI bundle."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse

import pytest

STATIC = Path(__file__).resolve().parents[2] / "src" / "factory_dashboard" / "static"
ASSETS = ("index.html", "styles.css", "app.js")
UNSAFE_SINKS = ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(")


def _read(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ASSETS)
def test_asset_exists_and_non_empty(name: str) -> None:
    path = STATIC / name
    assert path.is_file()
    assert path.stat().st_size > 0


def test_index_base_path_marker_and_relative_refs() -> None:
    html = _read("index.html")
    assert 'window.__BASE_PATH__ = "{{BASE_PATH}}";' in html
    assert 'href="./static/styles.css"' in html
    assert 'src="./static/app.js"' in html
    assert html.index("__BASE_PATH__") < html.index("./static/app.js")


class _RefParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        d = {k.lower(): v for k, v in attrs}
        if tag == "script" and "src" in d:
            self.refs.append(d["src"] or "")
        elif tag == "link" and "href" in d:
            self.refs.append(d["href"] or "")


def test_html_asset_refs_resolve_locally() -> None:
    parser = _RefParser()
    parser.feed(_read("index.html"))
    assert parser.refs
    for ref in parser.refs:
        parsed = urlparse(ref.strip())
        assert not parsed.scheme and not parsed.netloc, ref
        assert not ref.strip().startswith("//"), ref
        target = (STATIC.parent / parsed.path).resolve()
        assert target.is_file(), ref
        assert STATIC.resolve() in target.parents, ref


@pytest.mark.parametrize("name", ASSETS)
def test_no_external_urls_in_tags(name: str) -> None:
    text = _read(name)
    assert not re.search(r"@import\s+(?:url\()?[\"']?https?://", text, re.I)
    if name != "app.js":
        assert "//cdn" not in text


@pytest.mark.parametrize("name", ASSETS)
def test_no_unsafe_dom_sinks(name: str) -> None:
    text = _read(name)
    for sink in UNSAFE_SINKS:
        assert sink not in text, f"{sink} found in {name}"


def test_app_subpath_fallback_regex() -> None:
    js = _read("app.js")
    assert r"/^(\/@[^/]+\/[^/]+\/apps\/[^/]+)(?:\/|$)/" in js
    assert '"{{BASE_PATH}}"' in js
    assert '?.[1] ?? ""' in js


@pytest.mark.parametrize(
    "endpoint", ["/api/snapshot", "/api/events", "/api/logs/stream", "/api/reviews/"]
)
def test_app_references_endpoints(endpoint: str) -> None:
    js = _read("app.js")
    assert endpoint in js
    assert "basePath" in js


def test_app_uses_safe_dom_and_sse() -> None:
    js = _read("app.js")
    assert "textContent" in js
    assert "createElement" in js
    assert "EventSource" in js
    assert "encodeURIComponent" in js
    assert "5000" in js


@pytest.mark.parametrize("panel", ["panel-1", "panel-2", "panel-3", "panel-4"])
def test_index_panel_containers(panel: str) -> None:
    assert f'id="{panel}"' in _read("index.html")


def test_index_panel5_link_and_controls() -> None:
    html = _read("index.html")
    assert 'id="snapshot-link"' in html
    assert "/api/snapshot" in html
    for level in ("ALL", "INFO", "WARN", "ERROR"):
        assert f'<option value="{level}">' in html
    assert 'id="log-container"' in html
    assert 'id="review-drawer"' in html


def test_app_js_sampling_fallback_and_hostname_header() -> None:
    js = _read("app.js")
    assert "sampling…" in js
    assert "t.cpu_pct === null || t.cpu_pct === undefined" in js
    assert 'ws.workspace_name || ws.hostname || "?"' in js
    for sink in UNSAFE_SINKS:
        assert sink not in js


def test_v03_4_panels_and_ids() -> None:
    html = _read("index.html")
    for ident in (
        "tasks", "runs-raw-toggle", "disks", "sparklines",
        "panel-analytics", "analytics-tabs", "analytics-chart", "analytics-csv",
    ):  # fmt: skip
        assert f'id="{ident}"' in html


def test_v03_4_app_features() -> None:
    js = _read("app.js")
    for token in ("MERGED", "CLOSED", "IN PROGRESS", "DRAFT", "/api/analytics.csv?view=",
                  "createElementNS", "polyline", "low disk", "By Task", "By Epic",
                  "Hourly", "Daily", "Monthly"):  # fmt: skip
        assert token in js
    assert 'basePath + "/api/analytics.csv' in js


@pytest.mark.parametrize("name", ASSETS)
def test_v03_4_no_cdn_or_absolute_urls(name: str) -> None:
    text = _read(name)
    assert not re.search(r"https?://(?!www\.w3\.org/2000/svg)", text)


def test_status_label_requires_merge_evidence() -> None:
    js = _read("app.js")
    body = js.split("function statusLabel(t)", 1)[1].split("function usd", 1)[0]
    assert "t.merged" not in body
    assert body.index("t.has_merge_evidence") < body.index('"closed"')
    assert body.index("t.merge_sha") < body.index('"closed"')
    assert 'return "CLOSED"' in body
