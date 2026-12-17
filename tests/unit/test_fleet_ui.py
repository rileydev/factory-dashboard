"""Offline verification tests for the Fleet Mission Control static UI."""

from __future__ import annotations

import os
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
    "fleet-host",
    "fleet-analytics",
    "fleet-discovery",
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
    constructor(tagName, namespaceURI) {
      this.tagName = tagName;
      this.namespaceURI = namespaceURI;
      this.attributes = {};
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
    setAttribute(name, value) { this.attributes[name] = String(value); }
    click() { this.listeners.click(); }
  }

  const elements = new Map(), streams = [], requests = [], timers = new Map();
  let nextTimer = 0;
  function get(id) {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  }
  let ready;
  const document = {
    getElementById: get,
    createElement: (tagName) => new Element(tagName),
    createElementNS: (namespaceURI, tagName) => new Element(tagName, namespaceURI),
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
    setInterval: (callback, delay) => {
      assert.equal(delay, 10000);
      timers.set(++nextTimer, callback);
      return nextTimer;
    },
    clearInterval: (id) => timers.delete(id),
    fetch: (url) => new Promise((resolve) => requests.push({ url, resolve })),
  });
  ready();
  return {
    get, streams, requests,
    tickPolling: () => timers.forEach((callback) => callback()),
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


def test_slow_automatic_polls_can_complete_without_being_superseded() -> None:
    _run_fleet_js("""
(async () => {
  const { get, streams, requests, tickPolling, publish, respond } = startFleet();
  const updated = get('fleet-updated');

  streams[0].onerror();
  tickPolling();
  tickPolling();
  assert.equal(requests.length, 1);
  await respond(0, { generated_utc: 'slow fallback' });
  assert.equal(updated.textContent, 'updated slow fallback');

  tickPolling();
  assert.equal(requests.length, 2);
  await respond(1, null, 503);
  tickPolling();
  assert.equal(requests.length, 3);

  publish({ generated_utc: 'newer live snapshot' });
  await respond(2, { generated_utc: 'stale fallback' });
  assert.equal(updated.textContent, 'updated newer live snapshot');
  tickPolling();
  assert.equal(requests.length, 3);
})().catch((error) => { console.error(error); process.exitCode = 1; });
""")


def test_discovery_error_distinguishes_unavailable_counts_from_zeroes() -> None:
    _run_fleet_js("""
const { get, publish } = startFleet();
const discovery = get('fleet-discovery');
const kpis = get('fleet-kpis'), factories = get('fleet-workspaces');
const hotspots = get('fleet-hotspots'), alerts = get('fleet-alerts');
const aggregates = {
  total_factories: 0, running_factories: 0, paused_factories: 0,
  unavailable_factories: 0, total_active_builders: 0, total_open_prs: 0,
  total_blocker_alerts: 0, hotspots: [], combined_spend_usd: 0,
};
const empty = { aggregates, workspaces: [], alerts: [], discovery_error: '' };
const counts = () => kpis.children.slice(0, 8).map((kpi) => kpi.firstChild.textContent);
const error = '<upstream> unavailable';

publish({ ...empty, discovery_error: error });
assert.equal(discovery.hidden, false);
assert.equal(discovery.firstChild.textContent, 'Fleet discovery unavailable');
assert.equal(discovery.children[1].textContent, error);
assert.deepEqual(counts(), Array(8).fill('—'));
assert.equal(kpis.children[8].children[1].textContent, 'Spend — / —');
assert.equal(factories.children[1].textContent, 'Factory list unavailable.');
assert.equal(hotspots.children[1].textContent, 'Memory-pressure hotspots unavailable.');

publish({
  ...empty,
  discovery_error: 'workspace skipped',
  aggregates: { ...aggregates, total_factories: 1 },
  workspaces: [{ slug: 'factory' }],
  alerts: [{ workspace_slug: 'factory', bead_id: 'fd-1', has_external_blocker: true }],
});
assert.equal(discovery.firstChild.textContent, 'Fleet discovery incomplete');
assert.equal(counts()[0], '1');
assert.equal(factories.children[1].children.length, 1);
assert.equal(alerts.hidden, false);

publish(empty);
assert.equal(discovery.hidden, true);
assert.deepEqual(counts(), Array(8).fill('0'));
assert.equal(factories.children[1].textContent, 'No factories discovered.');
assert.equal(hotspots.children[1].textContent, 'No memory-pressure hotspots.');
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


def test_host_strip_disk_detail_and_analytics_render() -> None:
    _run_fleet_js("""
const { get, publish } = startFleet('/@o/w/apps/fleet/', '');
const ws = {
  slug: 'a', workspace_name: 'A', disk_used_pct: 91, disk_free_gb: 3.2, disk_pressure: true,
  active_worker_details: [
    { slot: 'builder-1', bead_id: 'fd-1', lane: 'thorough', state: 'building', elapsed_s: 120 },
  ],
  open_pr_details: [
    { number: 7, title: 'Add health data', is_draft: true, ci_status: 'passed' },
    { number: 8, title: 'Fix disk sampling', has_blocker: true, ci_status: 'failed' },
  ],
  tasks_merged: 2, total_attributed_cost_usd: 1.5, total_wall_s: 7200,
  cost_per_merged_task_usd: 0.75,
};
const host = {
  available: true, hostname: 'h', cpu_pct: 10, mem_pct: 20, swap_pct: 0,
  disks: [{ mount: '/', used_pct: 90, free_gb: 2, low_disk: true }], disk_pressure: true,
  history: [
    { cpu_pct: 1, mem_pct: 2, swap_pct: 3, disk_used_pct: 4 },
    { cpu_pct: 5, mem_pct: 6, swap_pct: 7, disk_used_pct: 8 },
  ],
};
const analytics = {
  projects: [
    { slug: 'a', attributed_cost_usd: 8, total_wall_s: 3600 },
    { slug: 'b', attributed_cost_usd: 4, total_wall_s: 7200 },
  ],
  hourly: [
    { bucket: '2026-12-16T18:00Z', attributed_cost_usd: 2, wall_s: 900 },
    { bucket: '2026-12-16T19:00Z', attributed_cost_usd: 8, wall_s: 2700 },
  ],
};
publish({ workspaces: [ws], host, analytics });
const hostBox = get('fleet-host');
assert.equal(hostBox.children[0].textContent, 'Host VM health — h');
assert.equal(hostBox.children.at(-1).textContent, 'Low disk');
const card = get('fleet-workspaces').children[1].firstChild;
const detail = card.children.at(-2), acts = card.children.at(-1);
assert.equal(detail.hidden, true);
const toggle = acts.children.at(-1);
toggle.click();
assert.equal(detail.hidden, false);
assert.equal(toggle.textContent, 'Hide details');
assert.equal(acts.children[0].textContent, 'Open Dashboard');

const text = (element) => element.children.map((child) => child.textContent);
const [builders, prs, summary] = detail.children;
assert.equal(builders.firstChild.textContent, 'Active builders');
assert.deepEqual(builders.children.slice(1).map(text), [
  ['builder-1', 'fd-1', 'thorough', 'building', '2 min'],
]);
assert.equal(prs.firstChild.textContent, 'Open PRs');
assert.deepEqual(prs.children.slice(1).map(text), [
  ['#7', 'Add health data', 'draft', 'ci: passed'],
  ['#8', 'Fix disk sampling', 'blocker', 'ci: failed'],
]);
assert.equal(summary.firstChild.textContent, 'Tasks & cost');
assert.deepEqual(summary.children.slice(1).map(text), [
  ['Merged tasks', '2'],
  ['Attributed cost', '$1.50'],
  ['Wall clock', '2.0 h'],
  ['Cost / merged task', '$0.75'],
]);

const an = get('fleet-analytics');
function assertChart(labels, relativeHeights) {
  const chart = an.children.find((child) => child.attributes.class === 'bars');
  assert.ok(chart, 'analytics chart is missing');
  assert.equal(chart.tagName, 'svg');
  assert.equal(chart.namespaceURI, 'http://www.w3.org/2000/svg');
  const bars = chart.children.filter((child) => child.tagName === 'rect');
  assert.deepEqual(bars.map((bar) => {
    assert.equal(bar.firstChild.tagName, 'title');
    return bar.firstChild.textContent;
  }), labels);
  const heights = bars.map((bar) => Number(bar.attributes.height));
  assert.ok(heights.every((height) => height > 0));
  assert.deepEqual(heights.map((height) => height / Math.max(...heights)), relativeHeights);
}
const tabs = an.children[1];
const csvUrl = '/@o/w/apps/fleet/api/fleet/analytics.csv';
assert.deepEqual(text(tabs), [
  'By Project', 'By Epic', 'By Task', 'Hourly', 'Daily', 'Monthly', 'Export CSV',
]);
assert.equal(tabs.children.at(-1).href, csvUrl + '?view=projects');
assertChart(['a: $8.00', 'b: $4.00'], [1, 0.5]);
tabs.children[3].click();
assert.equal(an.children[1].children.at(-1).href, csvUrl + '?view=hourly');
assertChart(['2026-12-16T18:00Z: $2.00', '2026-12-16T19:00Z: $8.00'], [0.25, 1]);
publish({ workspaces: [], host: { available: false, error: 'x' } });
assert.equal(get('fleet-host').children[1].textContent, 'Host telemetry unavailable: x');
""")


def test_workspace_disk_meters_are_bound_to_each_card() -> None:
    _run_fleet_js("""
const { get, publish } = startFleet();
publish({ workspaces: [
  { slug: 'hot', disk_used_pct: 92, disk_free_gb: 3.2, disk_pressure: true },
  { slug: 'empty', disk_used_pct: 0, disk_free_gb: 80, disk_pressure: false },
  { slug: 'missing', disk_used_pct: null, disk_free_gb: null },
] });
const [hot, empty, missing] = get('fleet-workspaces').children[1].children;
const hotLabel = hot.children.find((e) => e.textContent?.startsWith('Disk 92.0% · 3.2 GB free'));
assert.equal(hotLabel.firstChild.textContent, 'Low disk');
const meters = (card) => card.children.filter((e) => e.className?.split(' ')[0] === 'meter');
assert.equal(meters(hot).at(-1).firstChild.style.width, '92%');
const emptyLabel = empty.children.find((e) => e.textContent === 'Disk 0.0% · 80.0 GB free');
assert.equal(emptyLabel.children.length, 0);
assert.equal(meters(empty).at(-1).firstChild.style.width, '0%');
assert.equal(missing.children.some((e) => e.textContent === 'Disk data unavailable'), true);
assert.equal(meters(missing).length, 3);
""")


def test_outcomes_mission_control_in_browser(tmp_path: Path) -> None:
    if not (node := shutil.which("node")):
        pytest.skip("Node.js unavailable")
    env = os.environ.copy()
    modules = Path(
        env.get("GC_VISUAL_NODE_MODULES", "/home/dev/.local/share/gc-visual-pw/node_modules")
    )
    if modules.is_dir():
        env["NODE_PATH"] = str(modules) + os.pathsep + env.get("NODE_PATH", "")
    browsers = Path("/home/dev/.cache/ms-playwright")
    if browsers.is_dir():
        env.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(browsers))
    available = subprocess.run(
        [node, "-e", "require.resolve('playwright'); require.resolve('@axe-core/playwright')"],
        env=env,
        capture_output=True,
        check=False,
    )
    if available.returncode:
        pytest.skip("Playwright and axe browser packages unavailable")

    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const { chromium } = require("playwright");
const AxeBuilder = require("@axe-core/playwright").default;
const [staticDir, outputDir] = process.argv.slice(1);
const stamp = "2026-12-16T19:00:00Z";
const scorecard = {
  speed: { bead_lead_p50_s: 600, bead_lead_p90_s: 5400, flow_efficiency_pct: 40 },
  quality: { matured_n: 0, draft_bounce_pct: 20 },
  autonomy: { tar_pct: 50, manual_line_share_pct: 10, gate_relaxed: true,
    ladder: { L0: 2, L1: 1, L2: 1, L3: 1, L4: 1 } },
  economics: { c_direct_per_outcome_usd: 5, c_direct_per_convoy_usd: 40,
    h_proxy_min_per_outcome: 12, hours_saved_band: { p20: 2, p50: 5, p80: 8 },
    rework_multiplier: 1.5, unattributed_spend_pct: 10 },
  investment: { features_pct: 50, bugs_pct: 10, debt_pct: 10, ktlo_pct: 20, unclassified_pct: 10 },
  capacity: { convoy_say_do_pct: 80, scope_creep_pct: 20,
    binding_constraint: "HUMAN_BANDWIDTH_BOUND" },
  governance: { a4_config_pct: 100, retired_model_calls: 2, gh_hosted_minutes: 5, chair_skew: 0.75,
    chair_disagreement_pct: 30 },
};
const data = {
  schema_version: "factory-outcomes.v1", window_days: 30, scorecard,
  workspaces: [{ slug: "alpha", status: "available", scorecard },
    { slug: "legacy", status: "unsupported" }],
  stage_funnel: [{ stage_name: "ready_to_claim_queue_wait", p50_s: 120, p90_s: 240 },
    { stage_name: "active_delivery_cycle", p50_s: 400, p90_s: 600 }],
  queue_aging: [{ queue: "draft_hold", depth: 2, oldest_age_s: 300,
    pr_urls: ["javascript:globalThis.outcomesPayloadRan=true",
      "https://example.test/owner/project/pull/12"] },
    { queue: "auto_polishing", depth: 1 }, { queue: "exhausted_or_blocked", depth: 1 }],
  convoys: [{ title: "Convoy release", planned_original: 5, shipped: 4, descoped: 1,
    say_do_pct: 80, scope_creep_pct: 20, eta_utc: stamp }],
  utilization_history: [
    { ts_utc: "2026-12-16T18:59:55Z", busy_util_pct: 40, starvation_pct: 10, ready_backlog: 30 },
    { ts_utc: stamp, busy_util_pct: 45, starvation_pct: 12, ready_backlog: 20 }],
  outcomes: [{ title: "<img src=x onerror=globalThis.outcomesPayloadRan=true>",
    autonomy_level: "L0", cohort: "agent_gc", pr_url: "javascript:alert(1)" },
    { title: "Manual merge", autonomy_level: "L3", cohort: "human" }],
  wave_babysitting: { pauses: 1, budget_stops: 2, circuit_breakers: 3 },
  economics: { spend_yield: { y_first_pass_usd: 8, y_rework_usd: 4, y_zerodiff_usd: 3,
    y_harness_usd: 2, y_abandoned_usd: 1 },
    investment: { human_pct: { feature: 10, bug: 25, debt: 30, ktlo: 35, unclassified: 0 } } },
};

(async () => {
  const browser = await chromium.launch({ headless: true });
  const captures = [];
  try {
    for (const [kind, prefix, endpoint] of [
      ["fleet", "/fleet", "/api/fleet/outcomes"],
      ["workspace", "/@owner/workspace/apps/factory-dashboard", "/api/outcomes"],
    ]) {
      for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
        const context = await browser.newContext({ viewport });
        const page = await context.newPage();
        const errors = [];
        const requests = [];
        page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });
        page.on("pageerror", (e) => errors.push(e.message));
        await page.route("**/*", async (route) => {
          const url = new URL(route.request().url());
          requests.push(url.pathname);
          assert.equal(url.hostname, "dashboard.test");
          if (url.pathname === prefix + "/") {
            const source = kind === "fleet" ? "fleet.html" : "index.html";
            const html = fs.readFileSync(staticDir + "/" + source, "utf8");
            await route.fulfill({ contentType: "text/html",
              body: html.replace("{{BASE_PATH}}", prefix) });
          } else if (url.pathname.startsWith(prefix + "/static/")) {
            await route.fulfill({ path: staticDir + "/" + url.pathname.split("/").at(-1) });
          } else if (url.pathname === prefix + endpoint) {
            const governance = { ...scorecard.governance, retired_model_calls: null };
            const json = kind === "fleet" ? {
              ...data, scorecard: { ...scorecard, governance: { ...governance, a4_config_pct: 0 } },
              autonomy_trajectory: [
                { repo_slug: "owner/repo", wave: "Wave 1", end_utc: "2026-11-06",
                  tar_pct: 43, survival_pct: 84, n: 12, matured_n: 12, hspao: 1.7 },
                { repo_slug: "owner/repo", wave: "Wave 2", end_utc: "2026-11-13",
                  tar_pct: 72, survival_pct: 96, n: 15, matured_n: 17, hspao: 0.4 },
              ],
              erosion: { trend: [
                { end_utc: "2026-12-09", prod_maint_pct: 38, factory_tax_pct: 20 },
                { end_utc: "2026-12-16", prod_maint_pct: 55, factory_tax_pct: 26 },
              ], n: 15, priced_n: 14, treadmill_alert: true, severity: "critical",
                prod_maint_pct: 55, factory_tax_pct: 26, treadmill_ratio: 0.83 },
              insights: [{ title: "Harness exceptions", monthly_recoverable_usd: 84, n: 2,
                examples: [{ repo_slug: "owner/repo", pr_number: 12, bead_id: "fd-12" }],
                b2_uris: ["b2://sample/EXP-01/transcript", "javascript:alert(1)"],
                linked_beads: ["ct-33h", "fd-9z"],
                linked_bead_refs: [{ repo_slug: "owner/repo", bead_id: "ct-33h" },
                  { repo_slug: "owner/other", bead_id: "fd-9z" }] }],
              interventions: [{ repo_scope: "*", category: "R_lean",
                n_pre: 10, n_post: 12, verdict: "ACCEPTED", quality_non_regression_ok: true,
                verified_savings_usd_mo: 910, current_savings_usd_mo: 600, delta_h_proxy_pct: -10,
                repo_rollbacks: {
                  "owner/repo": { deployed_ts: stamp, intervention_id: "rollback" },
                } }],
              verified_savings_usd_mo: 600,
              governance_matrix: [{ repo_slug: "owner/repo", runson: true,
                secrets: false, test_integrity: false, github_hosted_minutes: 0 }],
              roi_human_hourly_rate_usd: 150,
            } : {
              ...data, workspaces: undefined, scorecard: { ...scorecard, governance },
            };
            await route.fulfill({ json });
          } else if (url.pathname.endsWith("/events") || url.pathname.endsWith("/stream")) {
            await route.fulfill({ contentType: "text/event-stream", body: ": heartbeat\n\n" });
          } else {
            const json = { workspaces: [], aggregates: {}, drain: {}, workspace: {} };
            await route.fulfill({ json });
          }
        });
        await page.goto("http://dashboard.test" + prefix + "/");
        await page.getByRole("button", { name: "Outcomes", exact: true }).click();
        const root = page.locator("#outcomes-control");
        await root.getByRole("heading", { name: "Executive Outcome Scorecard" }).waitFor();
        assert.equal(await root.locator(".outcomes-kpi").count(), 6);
        const executiveText = await root.locator("#outcomes-scorecard").innerText();
        assert.match(executiveText, /HUMAN_BANDWIDTH_BOUND/);
        assert.match(executiveText,
          kind === "fleet" ? /A4 policy 0\.0% · Breach/ : /A4 policy — · Unavailable/);
        assert.match(await root.locator(".outcomes-guardrail").innerText(), /GATE_RELAXED/);
        assert.ok(requests.includes(prefix + endpoint));
        const panels = ["Outcomes & Flow", "Autonomy & Quality", "Economics & Mix",
          kind === "fleet" ? "Insights & Governance" : "Governance"];
        for (const panel of panels) {
          const tab = root.getByRole("tab", { name: panel, exact: true });
          await tab.click();
          assert.equal(await tab.getAttribute("aria-selected"), "true");
          const view = root.getByRole("tabpanel");
          if (panel === panels[0]) {
            assert.ok(await view.getByRole("img", { name: /stage duration shares/ }).count() === 2);
            assert.ok(await view.getByRole("link", { name: "PR #12" }).isVisible());
            assert.equal(await view.locator('a[href^="javascript:"]').count(), 0);
          } else if (panel === panels[1]) {
            if (kind === "fleet") {
              assert.ok(await view.getByRole("img", { name: /30-day PR survival/ }).isVisible());
              assert.equal(await view.locator(".trajectory-line").count(), 1);
              assert.equal(await view.locator(".silent").count(), 1);
            }
            assert.ok(await view.getByText(data.outcomes[0].title, { exact: true }).isVisible());
            assert.equal(await view.locator("img").count(), 0);
            assert.equal(await page.evaluate(() => globalThis.outcomesPayloadRan), undefined);
            await view.getByRole("button", { name: "L0 2" }).click();
            assert.equal(await view.getByText("Manual merge", { exact: true }).count(), 0);
            await view.getByRole("button", { name: "All autonomy levels" }).click();
            assert.ok(await view.getByText("Manual merge", { exact: true }).isVisible());
          } else if (panel === panels[2]) {
            if (kind === "fleet") {
              assert.ok(await view.getByText("Treadmill Alert · critical").isVisible());
              assert.equal(await view.locator(".erosion-threshold").count(), 1);
            }
            const slider = view.getByRole("slider");
            assert.equal(await slider.inputValue(), "150");
            await slider.fill("200");
            assert.ok(await view.getByText("$45.00", { exact: true }).isVisible());
            await view.getByText("Assumptions", { exact: true }).click();
            assert.ok(await view.getByText(/manual-effort priors/).isVisible());
            await view.getByRole("combobox", { name: "Investment cohort" }).selectOption("human");
            assert.ok(await view.getByText("Unclassified 0.0%", { exact: true }).isVisible());
          } else {
            const csv = view.getByRole("link", { name: "Scorecard CSV" });
            assert.equal(await csv.getAttribute("href"), prefix + endpoint + ".csv?view=scorecard");
            if (kind === "fleet") {
              assert.ok(await view.getByText("Older workspace").isVisible());
              assert.equal(await view.getByRole("link", { name: "EXP-01 transcript 1" })
                .getAttribute("href"), "b2://sample/EXP-01/transcript");
              assert.equal(await view.locator('a[href^="javascript:"]').count(), 0);
              assert.ok(await view.getByRole("link", { name: "ct-33h" }).isVisible());
              assert.match(await view.getByRole("link", { name: "fd-9z" }).getAttribute("href"),
                /github\.com\/owner\/other\/issues\?q=fd-9z$/);
              assert.ok(await view.getByText("Verified Monthly Savings").isVisible());
              const savings = view.getByText("$910.00 · $600.00 active", { exact: true });
              assert.ok(await savings.isVisible());
              await view.getByText("* · R_lean", { exact: true }).click();
              assert.ok(await view.getByText(/^owner\/repo rolled back /).isVisible());
              assert.ok(await view.getByRole("region", { name: "Repository policy compliance" })
                .getByText("Breach").first().isVisible());
            }
          }
          const overflow = await page.evaluate(() =>
            document.documentElement.scrollWidth > innerWidth + 1);
          assert.equal(overflow, false, panel + " overflow at width " + viewport.width);
          const axe = await new AxeBuilder({ page }).analyze();
          assert.deepEqual(axe.violations.map((v) => [v.id, v.nodes.map((n) => n.target)]), []);
          const filename = kind + "-" + viewport.width + "-" + panels.indexOf(panel) + ".png";
          const file = outputDir + "/" + filename;
          await page.screenshot({ path: file, fullPage: true });
          captures.push({ file, panel, viewport, kind });
        }
        await root.getByRole("link", { name: "GATE_RELAXED" }).click();
        assert.ok(await root.getByRole("tab", { name: "Autonomy & Quality", selected: true })
          .isVisible());
        await page.keyboard.press("ArrowRight");
        assert.ok(await root.getByRole("tab", { name: "Economics & Mix", selected: true })
          .isVisible());
        assert.deepEqual(errors, []);
        await context.close();
      }
    }
  } finally {
    await browser.close();
  }
  fs.writeFileSync(outputDir + "/outcomes-manifest.json", JSON.stringify(captures, null, 2));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    captured = Path(env.get("FD_OUTCOMES_SCREENSHOTS", str(tmp_path)))
    captured.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [node, "-e", script, str(STATIC), str(captured)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if "Executable doesn't exist" in result.stderr:
        pytest.skip("Playwright Chromium unavailable")
    assert result.returncode == 0, result.stdout + result.stderr
