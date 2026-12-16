# factory-dashboard v0.3.0 Implementation Plan — Cost & Wall-Clock Analytics, Disk/Host Telemetry, History Sparklines & In-Fleet Detail

## 1. Goals & Invariants
1. **Additive, backwards-compatible schemas:** `factory-dashboard.snapshot.v1` and `factory-dashboard.fleet.v1` remain backwards-compatible; every new field has a safe default (`None`, `()`, `0`, `False`, `""`) so v0.2.0 and v0.3.0 workspaces interoperate cleanly.
2. **Read-only & zero secret leakage:** All new endpoints (`GET /api/analytics`, `GET /api/analytics.csv`, `GET /api/fleet/analytics`, `GET /api/fleet/analytics.csv`) are strictly read-only (`GET`/`HEAD`/`OPTIONS` only, `405` otherwise), enforce `Host` allowlist (`421`) and `SECURITY_HEADERS`, neutralize CSV formula injection (`=`, `+`, `-`, `@`, `\t`, `\r` prefixed with `'`), and scrub all secrets (`CODER_API_TOKEN`, `LITELLM_API_KEY`, `GITHUB_TOKEN`).
3. **Zero external runtime dependencies & zero build step:** Pure Python 3.12+ stdlib + vanilla HTML/CSS/JS with inline SVG sparklines & bar charts (zero CDN links, zero external fonts/scripts).
4. **Fix stale "draft" UX:** Group runs by `bead_id` and cross-reference live Beads status (`closed`/`in_progress`/`open`/`blocked`) + `merge_sha` so merged/closed tasks NEVER display stale `draft` as their headline status, while keeping expandable attempt history underneath.
5. **Parallel-safe cost attribution:** Support exact per-run cost (`exact_cost_usd` from `ct-33h` when present) and concurrency-weighted overlap attribution for historical `drain-runs.jsonl` rows (`[end_ts - wall_s, end_ts]`), reconciled against LiteLLM `/key/info` total spend (`unattributed_spend_usd`).

## 2. Exact Shared DTO Contracts (`src/factory_dashboard/models.py` — V03-0)
All new DTOs are `@dataclass(frozen=True)` inheriting `_Serializable`:
- `DiskMountMetrics(mount: str, used_gb: float | None = None, free_gb: float | None = None, total_gb: float | None = None, used_pct: float | None = None, low_disk: bool = False)`
- `TelemetrySample(ts_utc: str, cpu_pct: float | None = None, mem_pct: float | None = None, swap_pct: float | None = None, disk_used_pct: float | None = None)`
- `SystemTelemetry` additive fields:
  - `disks: tuple[DiskMountMetrics, ...] = ()`
  - `disk_pressure: bool = False`
  - `history: tuple[TelemetrySample, ...] = ()`
- `HostTelemetrySnapshot(available: bool = False, hostname: str = "", cpu_pct: float | None = None, mem_used_mb: float | None = None, mem_limit_mb: float | None = None, mem_pct: float | None = None, swap_pct: float | None = None, disks: tuple[DiskMountMetrics, ...] = (), disk_pressure: bool = False, history: tuple[TelemetrySample, ...] = (), checked_utc: str = "", error: str = "")`
- `TaskAttemptSummary(ts_utc: str, outcome: str, status: str, lane: str, wall_s: float, raw_cost_usd: float, attributed_cost_usd: float, is_resume: bool = False, pr_url: str = "", merge_sha: str = "", failure_reason: str = "")`
- `TaskCostRollup(bead_id: str, title: str, live_status: str, epic_id: str = "", epic_title: str = "", lane: str = "", attempts: int = 0, merged: bool = False, first_try_merged: bool = False, total_wall_s: float = 0.0, raw_cost_usd: float = 0.0, attributed_cost_usd: float = 0.0, pr_url: str = "", merge_sha: str = "", first_ts_utc: str = "", last_ts_utc: str = "", runs: tuple[TaskAttemptSummary, ...] = (), project_slug: str = "")`
- `EpicCostRollup(epic_id: str, title: str, status: str = "", total_tasks: int = 0, merged_tasks: int = 0, total_attempts: int = 0, total_wall_s: float = 0.0, raw_cost_usd: float = 0.0, attributed_cost_usd: float = 0.0, cost_per_merged_task_usd: float | None = None, project_slug: str = "")`
- `TimeBucketMetrics(bucket: str, runs: int = 0, merged_runs: int = 0, wall_s: float = 0.0, raw_cost_usd: float = 0.0, attributed_cost_usd: float = 0.0)`
- `AnalyticsSnapshot(available: bool = False, attribution_mode: str = "empty", total_raw_cost_usd: float = 0.0, total_attributed_cost_usd: float = 0.0, unattributed_spend_usd: float | None = None, total_wall_s: float = 0.0, tasks: tuple[TaskCostRollup, ...] = (), epics: tuple[EpicCostRollup, ...] = (), hourly: tuple[TimeBucketMetrics, ...] = (), daily: tuple[TimeBucketMetrics, ...] = (), monthly: tuple[TimeBucketMetrics, ...] = (), generated_utc: str = "", error: str = "")`
- `FleetWorkerPreview(slot: str, bead_id: str, lane: str = "", state: str = "", elapsed_s: float | None = None)`
- `FleetPRPreview(number: int, title: str, bead_id: str = "", is_draft: bool = False, ci_status: str = "", has_blocker: bool = False, url: str = "")`
- `FleetWorkspaceSummary` additive fields:
  - `disk_used_pct: float | None = None`
  - `disk_free_gb: float | None = None`
  - `disk_pressure: bool = False`
  - `active_worker_details: tuple[FleetWorkerPreview, ...] = ()`
  - `open_pr_details: tuple[FleetPRPreview, ...] = ()`
  - `total_attributed_cost_usd: float | None = None`
  - `total_wall_s: float = 0.0`
  - `tasks_merged: int = 0`
  - `cost_per_merged_task_usd: float | None = None`
- `ProjectCostRollup(slug: str, repo_slug: str = "", total_tasks: int = 0, merged_tasks: int = 0, total_wall_s: float = 0.0, raw_cost_usd: float = 0.0, attributed_cost_usd: float = 0.0, litellm_spend_usd: float | None = None, cost_per_merged_task_usd: float | None = None)`
- `FleetAnalyticsSnapshot(schema_version: str = "factory-dashboard.fleet-analytics.v1", generated_utc: str = "", projects: tuple[ProjectCostRollup, ...] = (), tasks: tuple[TaskCostRollup, ...] = (), epics: tuple[EpicCostRollup, ...] = (), hourly: tuple[TimeBucketMetrics, ...] = (), daily: tuple[TimeBucketMetrics, ...] = (), monthly: tuple[TimeBucketMetrics, ...] = ())`
- `DashboardSnapshot` additive field: `analytics: AnalyticsSnapshot | None = None`
- `FleetOverviewSnapshot` additive fields: `host: HostTelemetrySnapshot | None = None`, `analytics: FleetAnalyticsSnapshot | None = None`

## 3. Module Specifications & Wave Disjointness
- **Wave 0 (`V03-0`):** `src/factory_dashboard/models.py`, `tests/unit/test_models.py`
- **Wave 1 (3 parallel, strictly disjoint):**
  - `V03-1`: `src/factory_dashboard/telemetry.py`, `tests/unit/test_telemetry.py` — `os.statvfs` disk sampling (`/` + `/home` deduplicated by `st_dev`, configurable `disk_warn_pct=85.0` & `disk_warn_free_gb=5.0`), bounded rolling history ring buffer (`maxlen=360`, min sample interval `10s`), `HostTelemetrySampler`.
  - `V03-2`: `src/factory_dashboard/analytics.py`, `tests/unit/test_analytics.py` — full `drain-runs.jsonl` reader (bounded size cap e.g. 16 MiB), concurrency-weighted parallel cost attribution (`[end_ts - wall_s, end_ts]` sweep-line overlap weights, exact pass-through if `exact_cost_usd` present, reconciliation vs `litellm_spend_usd`), read-only Beads `bd list --all --json` epic/convoy (`tracks` & `parent`/`parent-child`) + live status join, per-task/per-epic/hourly(48h)/daily(30d)/monthly(12m) rollups, formula-safe CSV serializer (`analytics_to_csv`).
  - `V03-3`: `src/factory_dashboard/fleet_aggregator.py`, `tests/unit/test_fleet_aggregator.py` — extract workspace disk metrics & low-disk alerts, extract bounded `active_worker_details` (max 8) and `open_pr_details` (max 10) previews, aggregate `FleetAnalyticsSnapshot` across workspaces (with graceful fallback for v0.2.0 workspaces lacking `analytics`), attach optional `HostTelemetrySnapshot` from `host_sampler`.
- **Wave 2 (2 parallel, strictly disjoint):**
  - `V03-4`: `src/factory_dashboard/server.py`, `src/factory_dashboard/static/index.html`, `src/factory_dashboard/static/styles.css`, `src/factory_dashboard/static/app.js`, `tests/unit/test_server.py`, `tests/unit/test_static_ui.py` — wire `AnalyticsEngine` into `server.py`, serve `GET /api/analytics` + `GET /api/analytics.csv?view=...`, upgrade SPA with grouped Tasks table (live status + expandable pass history), By-Task / By-Epic / Hourly-Daily-Monthly analytics panel with SVG bar chart + CSV export, Disk meters + CPU/RAM/Swap/Disk inline SVG sparklines.
  - `V03-5`: `src/factory_dashboard/fleet_server.py`, `src/factory_dashboard/static/fleet.html`, `src/factory_dashboard/static/fleet.css`, `src/factory_dashboard/static/fleet.js`, `tests/unit/test_fleet_server.py`, `tests/unit/test_fleet_ui.py` — wire `HostTelemetrySampler` into `fleet_server.py`, serve `GET /api/fleet/analytics` + `GET /api/fleet/analytics.csv?view=...` (subpath-safe), upgrade Fleet UI with Host VM Health Strip, per-card Disk bar + low-disk badge, inline expandable workspace detail (active builders + open PRs + task/cost metrics), and Fleet Cost & Wall-Clock Analytics tabs (By Project / By Epic / By Task / Hourly-Daily-Monthly + SVG chart + CSV export).
- **Wave 3 (`V03-6`):** `src/factory_dashboard/cli.py`, `tests/unit/test_cli.py` — add `--disk-warn-pct`, `--history-max-samples`, `--analytics-cache-ttl-s`, `--no-host-telemetry` flags + env vars + systemd unit wiring.
