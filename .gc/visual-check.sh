#!/usr/bin/env bash
set -euo pipefail

OUT_DIR="${1:-${GC_VISUAL_OUT_DIR:-}}"
if [ -z "$OUT_DIR" ]; then
  echo "usage: $0 <out_dir>" >&2
  exit 2
fi
mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"

if [ -d "$PWD/src/factory_dashboard" ]; then
  REPO_DIR="$PWD"
elif git rev-parse --show-toplevel >/dev/null 2>&1; then
  REPO_DIR="$(git rev-parse --show-toplevel)"
else
  REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
fi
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
  for pid in "$DASH_PID" "$STUB_PID" "${FLEET_PID:-}"; do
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

FLEET_PORT=""
FLEET_PID=""
if [ -f "$REPO_DIR/src/factory_dashboard/static/fleet.html" ]; then
  FLEET_PORT=$(python3 - <<'PY'
import socket
s = socket.socket(); s.bind(("127.0.0.1", 0))
print(s.getsockname()[1]); s.close()
PY
)
  python3 -B - "$FLEET_PORT" "$REPO_DIR/src/factory_dashboard/static" >"$TMP_DIR/fleet-stub.log" 2>&1 <<'PY' &
import datetime as dt, http.server, json, pathlib, sys
port = int(sys.argv[1])
static_dir = pathlib.Path(sys.argv[2])
now = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
SNAPSHOT = {
    "schema_version": "factory-dashboard.fleet.v1",
    "generated_utc": now,
    "coder_url": "https://personal-coder.tail45687c.ts.net",
    "discovery_source": "static",
    "discovery_error": "",
    "aggregates": {
        "total_factories": 3, "running_factories": 2, "paused_factories": 0,
        "stopped_factories": 1, "unavailable_factories": 0, "total_active_builders": 5,
        "total_open_prs": 3, "total_blocker_alerts": 1, "total_beads_factory_ready": 4,
        "total_beads_in_progress": 5, "total_beads_blocked": 1,
        "combined_spend_usd": 78.05, "combined_max_budget_usd": 150.0,
        "combined_remaining_usd": 71.95, "combined_utilization_pct": 52.0,
        "hotspots": ["countyzoning: swap 62%"],
    },
    "alerts": [{
        "workspace_slug": "countyzoning", "repo_slug": "rileydev/countyzoning",
        "pr_number": 340, "bead_id": "mzai-9a1", "title": "Rehearse staging snapshot import",
        "pr_url": "https://github.com/rileydev/countyzoning/pull/340",
        "app_url": "https://personal-coder.tail45687c.ts.net/@harold/countyzoning.main/apps/factory-dashboard/",
        "has_external_blocker": True, "has_needs_owner": True,
        "mergify_state": "none", "ci_state": "passed", "updated_at": now,
    }],
    "host": {
        "available": True, "hostname": "personal-coder", "cpu_pct": 18.4,
        "mem_used_mb": 6144.0, "mem_limit_mb": 32768.0, "mem_pct": 18.75, "swap_pct": 2.1,
        "disks": [{"mount": "/", "used_gb": 48.2, "free_gb": 142.8, "total_gb": 191.0, "used_pct": 25.2, "low_disk": False}],
        "disk_pressure": False,
        "history": [
            {"ts_utc": now, "cpu_pct": 14.0, "mem_pct": 18.0, "swap_pct": 2.0, "disk_used_pct": 25.1},
            {"ts_utc": now, "cpu_pct": 18.4, "mem_pct": 18.75, "swap_pct": 2.1, "disk_used_pct": 25.2},
        ],
        "checked_utc": now, "error": "",
    },
    "analytics": {
        "schema_version": "factory-dashboard.fleet-analytics.v1", "generated_utc": now,
        "projects": [
            {"slug": "factory-dashboard", "repo_slug": "rileydev/factory-dashboard", "total_tasks": 8, "merged_tasks": 8, "total_wall_s": 5400.0, "raw_cost_usd": 42.10, "attributed_cost_usd": 36.65, "litellm_spend_usd": 36.65, "cost_per_merged_task_usd": 4.58},
            {"slug": "countyzoning", "repo_slug": "rileydev/countyzoning", "total_tasks": 12, "merged_tasks": 10, "total_wall_s": 7200.0, "raw_cost_usd": 49.00, "attributed_cost_usd": 41.40, "litellm_spend_usd": 41.40, "cost_per_merged_task_usd": 4.14},
        ],
        "tasks": [
            {"bead_id": "fd-102", "title": "Analytics engine", "live_status": "closed", "epic_id": "fd-bhg", "epic_title": "v0.3.0 Analytics", "lane": "thorough", "attempts": 2, "merged": True, "first_try_merged": False, "total_wall_s": 720.0, "raw_cost_usd": 4.30, "attributed_cost_usd": 3.80, "pr_url": "https://github.com/rileydev/factory-dashboard/pull/102", "merge_sha": "def5678", "first_ts_utc": now, "last_ts_utc": now, "runs": [], "project_slug": "factory-dashboard"},
        ],
        "epics": [
            {"epic_id": "fd-bhg", "title": "v0.3.0 Analytics", "status": "in_progress", "total_tasks": 7, "merged_tasks": 4, "total_attempts": 11, "total_wall_s": 3600.0, "raw_cost_usd": 18.50, "attributed_cost_usd": 15.20, "cost_per_merged_task_usd": 3.80, "project_slug": "factory-dashboard"},
        ],
        "hourly": [{"bucket": now[:13] + ":00Z", "runs": 4, "merged_runs": 3, "wall_s": 1400.0, "raw_cost_usd": 8.40, "attributed_cost_usd": 6.90}],
        "daily": [{"bucket": now[:10], "runs": 14, "merged_runs": 10, "wall_s": 5400.0, "raw_cost_usd": 36.65, "attributed_cost_usd": 31.20}],
        "monthly": [{"bucket": now[:7], "runs": 40, "merged_runs": 28, "wall_s": 18200.0, "raw_cost_usd": 91.10, "attributed_cost_usd": 78.05}],
    },
    "workspaces": [
        {
            "slug": "factory-dashboard", "owner": "harold", "workspace_name": "factory-dashboard",
            "workspace_id": "ws-fd", "repo_slug": "rileydev/factory-dashboard",
            "app_url": "https://personal-coder.tail45687c.ts.net/@harold/factory-dashboard.main/apps/factory-dashboard/",
            "source": "coder", "reachable": True, "status": "running", "drain_state": "running",
            "stale": False, "paused": False, "active_builders": 3, "workers_configured": 3,
            "open_prs": 2, "blocker_prs": 0, "beads_ready": 2, "beads_factory_ready": 2,
            "beads_in_progress": 3, "beads_blocked": 0, "beads_closed": 9, "beads_total": 14,
            "beads_merged_session": 6, "spend_usd": 36.65, "max_budget_usd": 100.0,
            "remaining_usd": 63.35, "utilization_pct": 36.65, "key_alias": "personal-factory-dashboard",
            "cpu_pct": 24.5, "mem_used_mb": 3410.0, "mem_limit_mb": 16384.0, "mem_avail_mb": 12974.0,
            "mem_pct": 20.8, "swap_used_mb": 512.0, "swap_limit_mb": 8192.0, "swap_pct": 6.25,
            "memory_pressure": False, "disk_used_pct": 34.2, "disk_free_gb": 52.4, "disk_pressure": False,
            "active_worker_details": [{"slot": "builder-1", "bead_id": "fd-102", "lane": "thorough", "state": "review_1", "elapsed_s": 145.0}],
            "open_pr_details": [{"number": 102, "title": "Analytics engine", "bead_id": "fd-102", "is_draft": False, "ci_status": "passed", "has_blocker": False, "url": "https://github.com/rileydev/factory-dashboard/pull/102"}],
            "total_attributed_cost_usd": 36.65, "total_wall_s": 5400.0, "tasks_merged": 8, "cost_per_merged_task_usd": 4.58,
            "generated_utc": now, "checked_utc": now, "error": "",
        },
        {
            "slug": "countyzoning", "owner": "harold", "workspace_name": "countyzoning",
            "workspace_id": "ws-cz", "repo_slug": "rileydev/countyzoning",
            "app_url": "https://personal-coder.tail45687c.ts.net/@harold/countyzoning.main/apps/factory-dashboard/",
            "source": "coder", "reachable": True, "status": "running", "drain_state": "running",
            "stale": False, "paused": False, "active_builders": 2, "workers_configured": 3,
            "open_prs": 1, "blocker_prs": 1, "beads_ready": 2, "beads_factory_ready": 2,
            "beads_in_progress": 2, "beads_blocked": 1, "beads_closed": 12, "beads_total": 17,
            "beads_merged_session": 4, "spend_usd": 41.40, "max_budget_usd": 50.0,
            "remaining_usd": 8.60, "utilization_pct": 82.8, "key_alias": "personal-countyzoning",
            "cpu_pct": 61.2, "mem_used_mb": 11200.0, "mem_limit_mb": 16384.0, "mem_avail_mb": 5184.0,
            "mem_pct": 68.4, "swap_used_mb": 5080.0, "swap_limit_mb": 8192.0, "swap_pct": 62.0,
            "memory_pressure": True, "disk_used_pct": 88.4, "disk_free_gb": 4.1, "disk_pressure": True,
            "active_worker_details": [{"slot": "builder-1", "bead_id": "mzai-9a1", "lane": "thorough", "state": "building", "elapsed_s": 320.0}],
            "open_pr_details": [{"number": 340, "title": "Rehearse staging snapshot import", "bead_id": "mzai-9a1", "is_draft": True, "ci_status": "passed", "has_blocker": True, "url": "https://github.com/rileydev/countyzoning/pull/340"}],
            "total_attributed_cost_usd": 41.40, "total_wall_s": 7200.0, "tasks_merged": 10, "cost_per_merged_task_usd": 4.14,
            "generated_utc": now, "checked_utc": now, "error": "",
        },
        {
            "slug": "hta-eval-workbench", "owner": "harold", "workspace_name": "hta-eval-workbench",
            "workspace_id": "ws-ew", "repo_slug": "rileydev/hta-eval-workbench",
            "app_url": "https://personal-coder.tail45687c.ts.net/@harold/hta-eval-workbench.main/apps/factory-dashboard/",
            "source": "coder", "reachable": False, "status": "stopped", "drain_state": "stopped",
            "stale": False, "paused": False, "active_builders": 0, "workers_configured": 0,
            "open_prs": 0, "blocker_prs": 0, "beads_ready": 0, "beads_factory_ready": 0,
            "beads_in_progress": 0, "beads_blocked": 0, "beads_closed": 0, "beads_total": 0,
            "beads_merged_session": 0, "spend_usd": None, "max_budget_usd": None,
            "remaining_usd": None, "utilization_pct": None, "key_alias": "",
            "cpu_pct": None, "mem_used_mb": None, "mem_limit_mb": None, "mem_avail_mb": None,
            "mem_pct": None, "swap_used_mb": None, "swap_limit_mb": None, "swap_pct": None,
            "memory_pressure": False, "generated_utc": "", "checked_utc": now, "error": "workspace stopped",
        },
    ],
}
REVIEWS = {"reviews": [{"bead_id": "fd-102", "round_num": 1, "chair": "chair1-astra", "verdict": "APPROVE", "ts_utc": now, "p0_count": 0, "p1_count": 0, "p2_count": 0, "filename": "round-1-chair1-astra.md"}]}
LOGS = {"available": True, "entries": [{"ts_utc": now, "level": "INFO", "bead_id": "fd-101", "message": "Claimed builder-1", "raw": f"[{now}] [fd-101] Claimed builder-1"}], "next_offset": 40, "truncated": False, "error": ""}

class H(http.server.BaseHTTPRequestHandler):
    def _send(self, code, ctype, data):
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/fleet", "/fleet/"):
            html = (static_dir / "fleet.html").read_text(encoding="utf-8").replace("{{BASE_PATH}}", "")
            self._send(200, "text/html; charset=utf-8", html.encode())
        elif path.startswith("/static/"):
            fn = path[len("/static/"):]
            f = static_dir / fn
            if f.is_file():
                ct = "text/css; charset=utf-8" if fn.endswith(".css") else ("application/javascript; charset=utf-8" if fn.endswith(".js") else "application/octet-stream")
                self._send(200, ct, f.read_bytes())
            else:
                self._send(404, "text/plain", b"not found")
        elif path == "/api/fleet/analytics":
            self._send(200, "application/json", json.dumps(SNAPSHOT["analytics"]).encode())
        elif path == "/api/fleet/analytics.csv":
            self._send(200, "text/csv; charset=utf-8", b"slug,repo_slug,total_tasks,merged_tasks\nfactory-dashboard,rileydev/factory-dashboard,8,8\n")
        elif path in ("/api/fleet/snapshot", "/api/fleet/overview"):
            self._send(200, "application/json", json.dumps(SNAPSHOT).encode())
        elif path.endswith("/reviews"):
            self._send(200, "application/json", json.dumps(REVIEWS).encode())
        elif path == "/api/fleet/events" or "/logs/stream" in path:
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.send_header("Cache-Control", "no-cache"); self.end_headers()
            if path == "/api/fleet/events":
                self.wfile.write(("event: overview\ndata: " + json.dumps(SNAPSHOT) + "\n\n").encode())
            else:
                self.wfile.write(b": keepalive\n\n")
        elif path.endswith("/logs"):
            self._send(200, "application/json", json.dumps(LOGS).encode())
        else:
            self._send(200, "application/json", b"{}")
    def log_message(self, *a): pass

http.server.ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
PY
  FLEET_PID=$!
  python3 - "$FLEET_PORT" <<'PY'
import sys, time, urllib.request
for _ in range(30):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/api/fleet/snapshot", timeout=1) as r:
            if r.status == 200: sys.exit(0)
    except Exception:
        time.sleep(0.1)
PY
fi

FLEET_URL="${FLEET_PORT:+http://127.0.0.1:$FLEET_PORT}" BASE_URL="http://127.0.0.1:$DASH_PORT" OUT_DIR="$OUT_DIR" node - <<'NODE'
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
    const fleetUrl = process.env.FLEET_URL || "";
    if (fleetUrl) {
      for (const vp of viewports) {
        const ctx = await browser.newContext({ viewport: { width: vp.width, height: vp.height } });
        const page = await ctx.newPage();
        const consoleErrors = [];
        const pageErrors = [];
        page.on("console", (m) => { if (m.type() === "error") consoleErrors.push(m.text()); });
        page.on("pageerror", (e) => pageErrors.push(String(e)));

        await page.goto(fleetUrl + "/", { waitUntil: "domcontentloaded", timeout: 15000 });
        await page.waitForFunction(() => (document.body.innerText || "").includes("factory-dashboard"), { timeout: 10000 }).catch(() => {});
        await page.waitForTimeout(400);

        const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
        if (overflow) consoleErrors.push(`horizontal_overflow:fleet_${vp.name}`);

        const axeRes = await new AxeBuilder({ page }).analyze();
        const axeViolations = (axeRes.violations || []).map((v) => ({
          id: v.id,
          impact: v.impact || "serious",
          description: v.description || v.help || v.id,
          nodes: (v.nodes || []).length,
        }));
        const shotPath = path.join(outDir, "fleet-" + vp.file);
        await page.screenshot({ path: shotPath, fullPage: true });
        await ctx.close();

        if (consoleErrors.length || pageErrors.length || axeViolations.some((v) => !v.impact || v.impact === "critical" || v.impact === "serious")) {
          hasFail = true;
        }
        captures.push({
          route: "/fleet",
          viewport: `${vp.width}x${vp.height}`,
          label: `Fleet ${vp.label}`,
          screenshot_path: shotPath,
          console_errors: consoleErrors,
          page_errors: pageErrors,
          axe_violations: axeViolations,
        });
      }
    }
  } finally {
    await browser.close();
  }

  fs.writeFileSync(path.join(outDir, "manifest.json"), JSON.stringify({ schema_version: 1, captures }, null, 2));
  if (hasFail) process.exit(1);
})();
NODE
