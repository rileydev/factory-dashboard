"""Offline verification tests for the Fleet Mission Control static UI."""

from __future__ import annotations

import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse

import pytest

STATIC = Path(__file__).resolve().parents[2] / "src" / "factory_dashboard" / "static"
ASSETS = ("fleet.html", "fleet.css", "fleet.js")
UNSAFE_SINKS = ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(")
DOM_IDS = (
    "fleet-header",
    "fleet-kpis",
    "fleet-alerts",
    "fleet-hotspots",
    "fleet-workspaces",
    "fleet-drawer",
    "drawer-title",
    "drawer-tabs",
    "drawer-logs",
    "drawer-reviews",
    "drawer-snapshot",
    "drawer-close",
    "fleet-overview-link",
)


def _read(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


class _RefParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[str] = []
        self.ids: set[str] = set()
        self.metas: list[dict[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        d = {k.lower(): v for k, v in attrs}
        if d.get("id"):
            self.ids.add(d["id"] or "")
        if tag == "meta":
            self.metas.append(d)
        if tag == "script" and "src" in d:
            self.refs.append(d["src"] or "")
        elif tag == "link" and "href" in d:
            self.refs.append(d["href"] or "")


def _parse() -> _RefParser:
    parser = _RefParser()
    parser.feed(_read("fleet.html"))
    return parser


@pytest.mark.parametrize("name", ASSETS)
def test_asset_exists_and_non_empty(name: str) -> None:
    path = STATIC / name
    assert path.is_file()
    assert path.stat().st_size > 0


def test_html_base_path_marker_and_relative_refs() -> None:
    html = _read("fleet.html")
    assert 'window.__BASE_PATH__ = "{{BASE_PATH}}";' in html
    assert 'href="./static/fleet.css"' in html
    assert 'src="./static/fleet.js"' in html
    assert html.index("{{BASE_PATH}}") < html.index("./static/fleet.js")


def test_html_dark_color_scheme() -> None:
    metas = _parse().metas
    assert any(m.get("name") == "color-scheme" and m.get("content") == "dark" for m in metas)


def test_html_asset_refs_resolve_locally() -> None:
    refs = _parse().refs
    assert sorted(refs) == ["./static/fleet.css", "./static/fleet.js"]
    for ref in refs:
        parsed = urlparse(ref.strip())
        assert not parsed.scheme and not parsed.netloc, ref
        target = (STATIC.parent / parsed.path).resolve()
        assert target.is_file(), ref
        assert STATIC.resolve() in target.parents, ref


@pytest.mark.parametrize("name", ASSETS)
def test_no_external_urls(name: str) -> None:
    text = _read(name)
    assert not re.search(r"@import\s+(?:url\()?[\"']?(?:https?:)?//", text, re.I)
    assert not re.search(r"""(?:src|href)\s*=\s*["'](?:https?:)?//""", text, re.I)
    assert "//cdn" not in text
    assert "http://" not in text


@pytest.mark.parametrize("name", ASSETS)
def test_no_unsafe_dom_sinks(name: str) -> None:
    text = _read(name)
    for sink in UNSAFE_SINKS:
        assert sink not in text, f"{sink} found in {name}"


@pytest.mark.parametrize("dom_id", DOM_IDS)
def test_required_dom_ids(dom_id: str) -> None:
    assert dom_id in _parse().ids


def test_overview_link_and_hidden_alerts() -> None:
    html = _read("fleet.html")
    assert 'href="./api/fleet/overview"' in html
    assert re.search(r'id="fleet-alerts"[^>]*\bhidden\b', html)


@pytest.mark.parametrize(
    "endpoint",
    ["/api/fleet/overview", "/api/fleet/events", "/logs/stream", "/reviews", "/snapshot"],
)
def test_js_references_endpoints(endpoint: str) -> None:
    js = _read("fleet.js")
    assert endpoint in js
    assert "basePath" in js


def test_js_base_path_resolution_and_transport() -> None:
    js = _read("fleet.js")
    assert "window.__BASE_PATH__" in js
    assert '"{{BASE_PATH}}"' in js
    assert "EventSource" in js
    assert '"fleet"' in js
    assert "10000" in js
    assert "fleet-refresh" in _read("fleet.html")


def _run_fleet_js(script: str, *args: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for browserless Fleet JavaScript tests")
    harness = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function startFleet(pathname = '/', basePath = '') {
  class Element {
    constructor() {
      this.children = [];
      this.dataset = {};
      this.style = {};
      this.value = '';
      this.listeners = {};
    }
    get firstChild() { return this.children[0]; }
    appendChild(child) { this.children.push(child); }
    removeChild(child) { this.children.splice(this.children.indexOf(child), 1); }
    addEventListener(name, callback) { this.listeners[name] = callback; }
    setAttribute() {}
    click() { this.listeners.click(); }
  }

  const elements = new Map(), streams = [], requests = [];
  function get(id) {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  }
  let ready;
  const document = {
    getElementById: get,
    createElement: () => new Element(),
    addEventListener: (name, callback) => {
      assert.equal(name, 'DOMContentLoaded');
      ready = callback;
    },
  };
  class EventSource {
    static OPEN = 1;
    constructor(url) { this.url = url; this.listeners = {}; streams.push(this); }
    addEventListener(name, callback) { this.listeners[name] = callback; }
    close() {}
  }
  vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), {
    window: { location: { pathname }, __BASE_PATH__: basePath },
    document, EventSource,
    setInterval: () => 1,
    clearInterval: () => {},
    fetch: (url) => new Promise((resolve) => requests.push({ url, resolve })),
  });
  ready();
  return {
    get, streams, requests,
    publish: (snapshot) => streams[0].listeners.fleet({ data: JSON.stringify(snapshot) }),
    respond: async (index, snapshot, status = 200) => {
      requests[index].resolve({ ok: status === 200, status, json: async () => snapshot });
      await new Promise(setImmediate);
    },
  };
}
"""
    result = subprocess.run(
        [node, "-e", harness + script, str(STATIC / "fleet.js"), *args],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("pathname", "base_path", "prefix"),
    [
        ("/@owner/pilot.main/apps/fleet/", "", "/@owner/pilot.main/apps/fleet"),
        ("/@owner/pilot.main/apps/fleet/", "{{BASE_PATH}}", "/@owner/pilot.main/apps/fleet"),
        ("/@owner/pilot.main/apps/fleet/", "/proxy/fleet/", "/proxy/fleet"),
        ("/", "{{BASE_PATH}}", ""),
    ],
)
def test_fleet_requests_use_the_app_prefix(pathname: str, base_path: str, prefix: str) -> None:
    _run_fleet_js(
        """
const [pathname, basePath, prefix] = process.argv.slice(2);
const { get, streams, requests, publish } = startFleet(pathname, basePath);
const api = prefix + '/api/fleet';
assert.equal(streams[0].url, api + '/events');
streams[0].onerror();
get('fleet-refresh').click();
publish({ workspaces: [{ slug: 'factory one' }] });
const card = get('fleet-workspaces').children[1].firstChild;
const [, logs, reviews, snapshot] = card.children.at(-1).children;
logs.click();
reviews.click();
snapshot.click();
assert.equal(streams[1].url, api + '/factory%20one/logs/stream?lines=100&bead=&level=');
assert.deepEqual(requests.map(({ url }) => url), [
  api + '/overview',
  api + '/overview',
  api + '/factory%20one/reviews',
  api + '/factory%20one/snapshot',
]);
""",
        pathname,
        base_path,
        prefix,
    )


def test_superseded_overview_responses_do_not_change_the_page() -> None:
    _run_fleet_js("""
(async () => {
  const { get, streams, publish, respond } = startFleet();
  const refresh = () => get('fleet-refresh').click();
  const alerts = get('fleet-alerts'), updated = get('fleet-updated'), conn = get('fleet-conn');
  const blocker = { workspace_slug: 'factory', bead_id: 'fd-new', has_external_blocker: true };

  streams[0].onerror();
  refresh();
  publish({ generated_utc: 'stream timestamp', alerts: [blocker] });
  await respond(0, { generated_utc: 'stale poll', alerts: [] });
  await respond(1, { generated_utc: 'stale refresh', alerts: [] });
  assert.equal(updated.textContent, 'updated stream timestamp');
  assert.equal(alerts.hidden, false);

  refresh();
  publish({ generated_utc: 'second stream timestamp', alerts: [blocker] });
  await respond(2, null, 503);
  assert.equal(conn.textContent, 'live');

  refresh();
  refresh();
  await respond(4, { generated_utc: 'latest refresh', alerts: [blocker] });
  await respond(3, { generated_utc: 'older refresh', alerts: [] });
  assert.equal(updated.textContent, 'updated latest refresh');
  assert.equal(alerts.hidden, false);
})().catch((error) => { console.error(error); process.exitCode = 1; });
""")


def test_js_safe_dom_and_validation() -> None:
    js = _read("fleet.js")
    assert "textContent" in js
    assert "createElement" in js
    assert "encodeURIComponent" in js
    assert "https:" in js
    assert "500" in js
    assert "memory_pressure" in js
    for label in ("Logs", "Reviews", "Snapshot"):
        assert f'"{label}"' in js


def test_css_palette_and_components() -> None:
    css = _read("fleet.css")
    assert "color-scheme: dark" in css
    for token in (
        "#0d1117",
        "#161b22",
        ".kpis",
        ".alert-banner",
        ".hotspot",
        ".meter",
        ".drawer",
        ".log",
    ):
        assert token in css
