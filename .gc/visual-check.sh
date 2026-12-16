#!/usr/bin/env bash
set -euo pipefail

OUT_DIR="${1:-${GC_VISUAL_OUT_DIR:-}}"
if [ -z "$OUT_DIR" ]; then
  echo "usage: $0 <out_dir>" >&2
  exit 2
fi
mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PW_MODULES="${GC_VISUAL_NODE_MODULES:-}"
if [ -z "$PW_MODULES" ] || [ ! -d "$PW_MODULES/playwright" ]; then
  for cand in /home/dev/.local/share/gc-visual-pw/node_modules "$HOME/.local/share/gc-visual-pw/node_modules"; do
    if [ -d "$cand/playwright" ] && [ -d "$cand/@axe-core/playwright" ]; then
      PW_MODULES="$cand"
      break
    fi
  done
fi
if [ -z "$PW_MODULES" ]; then
  echo "visual-check: playwright and @axe-core/playwright node_modules not found" >&2
  exit 1
fi
export NODE_PATH="$PW_MODULES${NODE_PATH:+:$NODE_PATH}"
if [ -z "${PLAYWRIGHT_BROWSERS_PATH:-}" ] && [ -d /home/dev/.cache/ms-playwright ]; then
  export PLAYWRIGHT_BROWSERS_PATH=/home/dev/.cache/ms-playwright
fi

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/fd-vis-XXXXXX")"
STUB_PID=""
DASH_PID=""
cleanup() {
  local pid
  for pid in "$DASH_PID" "$STUB_PID"; do
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null || true
    fi
  done
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT INT TERM

mkdir -p "$TMP_DIR/state/reviews/fd-102" "$TMP_DIR/repo" "$TMP_DIR/bin"
printf '[supervisor]\nallowed_hosts = ["127.0.0.1", "localhost"]\n' > "$TMP_DIR/sup.toml"

python3 -B - "$TMP_DIR/state" <<'PY'
import datetime as dt, json, pathlib, sys
state = pathlib.Path(sys.argv[1])
now = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
(state / "drain-status.json").write_text(json.dumps({
    "state": "running",
    "repo_slug": "rileydev/factory-dashboard",
    "workers_configured": 3,
    "shepherd_workers": 4,
    "min_avail_mem_mb": 1500,
    "beads_claimed": 8,
    "beads_merged": 5,
    "beads_drafted": 1,
    "beads_failed": 0,
    "beads_abstained": 2,
    "consecutive_failures": 0,
    "active_beads": ["fd-101", "fd-102"],
    "active_migrations": [],
    "active_workers": {
        "builder-1": {"state": "building", "bead_id": "fd-101", "lane": "thorough", "ts_utc": now, "avail_mem_mb": 6400},
        "builder-2": {"state": "review_1", "bead_id": "fd-102", "lane": "thorough", "ts_utc": now, "avail_mem_mb": 6120},
        "builder-3": {"state": "idle_waiting", "ts_utc": now, "avail_mem_mb": 6400},
    },
    "active_shepherd_prs": {
        "fd-98": {"state": "ci_wait_1", "pr_number": 42, "pr_url": "https://github.com/rileydev/factory-dashboard/pull/42", "head_sha": "abc1234def", "lane": "quick", "adopted": True, "ts_utc": now},
    },
    "updated_utc": now,
}, indent=2))
(state / "draft-polish-state.json").write_text(json.dumps({
    "rileydev/factory-dashboard#41": {
        "bead_id": "fd-99",
        "passes": 1,
        "last_status": "polished",
        "last_polish_utc": now,
        "head_sha": "9988776655",
        "updated_utc": now,
    }
}, indent=2))
(state / "drain-attempted.json").write_text("{}\n")
runs = [
    {"ts_utc": now, "bead_id": "fd-95", "title": "Panel 1 drain telemetry reader", "status": "closed", "outcome": "merged", "lane": "thorough", "cost_usd": 1.85, "wall_s": 184.0, "pr_url": "https://github.com/rileydev/factory-dashboard/pull/38"},
    {"ts_utc": now, "bead_id": "fd-96", "title": "Panel 2 PR & R_lean drawer feed", "status": "closed", "outcome": "merged", "lane": "quick", "cost_usd": 1.12, "wall_s": 119.0, "pr_url": "https://github.com/rileydev/factory-dashboard/pull/39"},
    {"ts_utc": now, "bead_id": "fd-97", "title": "Panel 4 bounded SSE log stream", "status": "open", "outcome": "draft", "lane": "thorough", "cost_usd": 2.40, "wall_s": 241.0, "pr_url": "https://github.com/rileydev/factory-dashboard/pull/40"},
]
(state / "drain-runs.jsonl").write_text("\n".join(json.dumps(r) for r in runs) + "\n")
(state / "drain.log").write_text("\n".join([
    f"[{now}] START v4 repo=rileydev/factory-dashboard w=3 polish=True:2",
    f"[{now}] [fd-101] Claimed builder-1 (thorough)",
    f"[{now}] [fd-102] R_lean chair1-astra r1: APPROVE",
    f"[{now}] [fd-102] R_lean chair2-opus r1: APPROVE",
    f"[{now}] [fd-98] Enqueued PR #42",
    f"[{now}] [fd-99] Draft polish r1 clean",
    f"[{now}] WARN [fd-97] Held draft after review timeout",
]) + "\n")
(state / "reviews/fd-102/round-1-chair1-astra.md").write_text(f"# Review\n- Timestamp: {now}\n- Verdict: APPROVE\n\nLooks clean.\n")
(state / "reviews/fd-102/round-1-chair2-opus.md").write_text(f"# Review\n- Timestamp: {now}\n- Verdict: APPROVE\n\nAll tests verified.\n")
PY

cat > "$TMP_DIR/bin/bd" <<'STUB'
#!/usr/bin/env bash
if [ "${1:-}" = "ready" ]; then
  printf '[{"id":"fd-103","status":"open","issue_type":"task","labels":["factory-ready"]},{"id":"fd-104","status":"open","issue_type":"bug","labels":["factory-ready"]}]\n'
else
  printf '[{"id":"fd-95","status":"closed","issue_type":"task","labels":["factory-ready"]},{"id":"fd-96","status":"closed","issue_type":"task","labels":["factory-ready"]},{"id":"fd-101","status":"in_progress","assignee":"gascity","issue_type":"task","labels":["factory-ready"]},{"id":"fd-102","status":"in_progress","assignee":"gascity","issue_type":"task","labels":["factory-ready"]},{"id":"fd-103","status":"open","issue_type":"task","labels":["factory-ready"]},{"id":"fd-104","status":"open","issue_type":"bug","labels":["factory-ready"]}]\n'
fi
STUB

cat > "$TMP_DIR/bin/gh" <<'STUB'
#!/usr/bin/env bash
cat <<'JSON'
[
  {"number":42,"title":"Add KPI summary metrics","url":"https://github.com/rileydev/factory-dashboard/pull/42","headRefName":"hta/gc/fd-98","headRefOid":"abc1234def567890","isDraft":false,"labels":[{"name":"merge-queue-checking"}],"statusCheckRollup":[{"name":"python-ci","status":"COMPLETED","conclusion":"SUCCESS"}],"mergeStateStatus":"CLEAN","updatedAt":"2026-12-16T04:00:00Z"},
  {"number":41,"title":"Tighten SSE reconnect badge","url":"https://github.com/rileydev/factory-dashboard/pull/41","headRefName":"hta/gc/fd-99","headRefOid":"9988776655443322","isDraft":true,"labels":[{"name":"external-blocker"}],"statusCheckRollup":[{"name":"python-ci","status":"COMPLETED","conclusion":"SUCCESS"}],"mergeStateStatus":"BLOCKED","updatedAt":"2026-12-16T03:55:00Z"}
]
JSON
STUB
chmod 0755 "$TMP_DIR/bin/bd" "$TMP_DIR/bin/gh"

read -r STUB_PORT DASH_PORT < <(python3 - <<'PY'
import socket
s1 = socket.socket(); s1.bind(("127.0.0.1", 0))
s2 = socket.socket(); s2.bind(("127.0.0.1", 0))
print(s1.getsockname()[1], s2.getsockname()[1])
s1.close(); s2.close()
PY
)

python3 -B - "$STUB_PORT" >"$TMP_DIR/stub.log" 2>&1 <<'PY' &
import http.server, json, sys
BODY = json.dumps({"info": {"key_alias": "fd-visual-preview", "spend": 42.5, "max_budget": 200.0, "budget_reset_at": "2027-01-01T00:00:00Z"}}).encode()
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(BODY))); self.end_headers(); self.wfile.write(BODY)
    def log_message(self, *a): pass
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
PY
STUB_PID=$!

PYTHONPATH="$REPO_DIR/src" PATH="$TMP_DIR/bin:$PATH" LITELLM_BASE_URL="http://127.0.0.1:$STUB_PORT" LITELLM_API_KEY="fd-visual-stub" \
  python3 -B -m factory_dashboard \
  --host 127.0.0.1 \
  --port "$DASH_PORT" \
  --state-dir "$TMP_DIR/state" \
  --repo-dir "$TMP_DIR/repo" \
  --repo-slug "rileydev/factory-dashboard" \
  --supervisor-toml "$TMP_DIR/sup.toml" >"$TMP_DIR/dash.log" 2>&1 &
DASH_PID=$!

python3 - "$DASH_PORT" <<'PY'
import sys, time, urllib.request
url = f"http://127.0.0.1:{sys.argv[1]}/api/snapshot"
for _ in range(50):
    try:
        with urllib.request.urlopen(url, timeout=1) as r:
            if r.status == 200:
                sys.exit(0)
    except Exception:
        time.sleep(0.1)
raise SystemExit("factory_dashboard failed to become ready")
PY

BASE_URL="http://127.0.0.1:$DASH_PORT" OUT_DIR="$OUT_DIR" node - <<'NODE'
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright");
const AxeBuilder = require("@axe-core/playwright").default;

(async () => {
  const baseUrl = process.env.BASE_URL;
  const outDir = process.env.OUT_DIR;
  const viewports = [
    { name: "desktop", label: "Desktop", width: 1440, height: 900, file: "desktop.png" },
    { name: "mobile", label: "Mobile", width: 390, height: 844, file: "mobile.png" },
  ];
  const browser = await chromium.launch({ headless: true });
  const captures = [];
  let hasFail = false;

  try {
    for (const vp of viewports) {
      const ctx = await browser.newContext({ viewport: { width: vp.width, height: vp.height } });
      const page = await ctx.newPage();
      const consoleErrors = [];
      const pageErrors = [];
      page.on("console", (m) => { if (m.type() === "error") consoleErrors.push(m.text()); });
      page.on("pageerror", (e) => pageErrors.push(String(e)));

      await page.goto(baseUrl + "/", { waitUntil: "domcontentloaded", timeout: 15000 });
      await page.waitForFunction(() => {
        const b = document.getElementById("drain-badge");
        const k = document.querySelectorAll("#kpis .kpi");
        const l = document.querySelectorAll("#log-container div");
        return b && b.textContent.trim() === "running" && k.length >= 4 && l.length >= 1;
      }, { timeout: 10000 });
      await page.waitForTimeout(200);

      const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
      if (overflow) consoleErrors.push(`horizontal_overflow:${vp.name}`);

      const axeRes = await new AxeBuilder({ page }).analyze();
      const axeViolations = (axeRes.violations || []).map((v) => ({
        id: v.id,
        impact: v.impact || "serious",
        description: v.description || v.help || v.id,
        nodes: (v.nodes || []).length,
      }));
      const shotPath = path.join(outDir, vp.file);
      await page.screenshot({ path: shotPath, fullPage: true });
      await ctx.close();

      if (consoleErrors.length || pageErrors.length || axeViolations.some((v) => !v.impact || v.impact === "critical" || v.impact === "serious")) {
        hasFail = true;
      }
      captures.push({
        route: "/",
        viewport: `${vp.width}x${vp.height}`,
        label: vp.label,
        screenshot_path: shotPath,
        console_errors: consoleErrors,
        page_errors: pageErrors,
        axe_violations: axeViolations,
      });
    }
  } finally {
    await browser.close();
  }

  fs.writeFileSync(path.join(outDir, "manifest.json"), JSON.stringify({ schema_version: 1, captures }, null, 2));
  if (hasFail) process.exit(1);
})();
NODE
