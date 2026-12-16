---
schema: gc.build.plan.v1
workflow:
  id: v0.2-fleet-and-polish
  formula: build-full-factory
methodology:
  pack: gc
  name: factory-v4
producer:
  formula: build-full-factory
  stage: plan
  attempt: 1
status: approved
trace:
  upstream:
    - path: plans/v0.2-fleet-and-polish/requirements.md
      hash: sha256:d173813dc626034a896c9d38a93e3ac196f2ea6125ba94e3f063ccd2fec7ccc1
      ids:
        - REQ-UX-01
        - REQ-UX-02
        - REQ-UX-03
        - REQ-FL-01
        - REQ-FL-02
        - REQ-FL-03
        - REQ-FL-04
        - REQ-FL-05
        - REQ-FL-06
        - REQ-FL-07
        - REQ-OPS-01
  coverage:
    - id: REQ-UX-01
      status: covered
    - id: REQ-UX-02
      status: covered
    - id: REQ-UX-03
      status: covered
    - id: REQ-FL-01
      status: covered
    - id: REQ-FL-02
      status: covered
    - id: REQ-FL-03
      status: covered
    - id: REQ-FL-04
      status: covered
    - id: REQ-FL-05
      status: covered
    - id: REQ-FL-06
      status: covered
    - id: REQ-FL-07
      status: covered
    - id: REQ-OPS-01
      status: covered
---

# factory-dashboard v0.2.0 Implementation Plan — UX Polish & Always-On Fleet Mode

## Summary

This plan delivers v0.2.0 of `rileydev/factory-dashboard` on top of the hardened v0.1.0 single-workspace dashboard (`feced39`, 402 passing unit tests, stdlib-only Python 3.12+). It consists of:

1. **Shared Baseline DTOs (`BASE-0`, Wave 0 work item):** Add frozen v0.2 Fleet DTOs (`FleetTarget`, `FleetBlockerAlert`, `FleetWorkspaceSummary`, `FleetAggregateMetrics`, `FleetOverviewSnapshot`, `FLEET_SCHEMA_VERSION = "factory-dashboard.fleet.v1"`), shared validators (`WORKSPACE_SLUG_RE`, `validate_workspace_slug`, `parse_coder_base_path`), and backward-compatible fleet fields on `DashboardConfig` in `src/factory_dashboard/models.py` + `tests/unit/test_models.py`.
2. **9 Disjoint, 100% Offline-Testable Code Work Items (4 Waves, 5 Parallel in Wave 1):**
   - **Wave 0 (1 item):** `BASE-0` shared baseline DTOs/validators (schedulable work item; dependency of all FLEET-*, UX-2 and CLI-1).
   - **Wave 1 (5 parallel, after BASE-0):** Telemetry warm-prime + UI `"sampling…"` fallback (`UX-1`), Fleet discovery & `0600` token loader (`FLEET-1`), Parallel fleet snapshot aggregator (`FLEET-2`), Hardened read-only fleet drill-down proxy (`FLEET-3`, `risk: high`), Fleet Mission Control Web UI SPA (`FLEET-4`).
   - **Wave 2 (2 parallel):** Single-workspace server startup warm-prime & identity fallback (`UX-2`), Fleet HTTP/SSE server (`FLEET-5`, `risk: high`).
   - **Wave 3 (1 integration item):** CLI v0.2 UX polish (`repo_slug` auto-inference, workspace identity forwarding) + `--fleet` & `--install-fleet-systemd` integration (`CLI-1`).
3. **1 Non-Blocking Downstream `ops-manual` Work Item (`OPS-1`):** Deploy `factory-fleet-dashboard.service` + `tailscale serve` on `personal-coder` VM, bump/tag `v0.2.0`, and verify live multi-factory fleet view.

### Requirements Coverage Matrix

| ID | Status | Plan Component(s) |
|---|---|---|
| `REQ-UX-01` | covered | `UX-2` (`server.py` fallback), `CLI-1` (`cli.py` `drain-status.json` & `git remote` inference) |
| `REQ-UX-02` | covered | `BASE-0` (`models.py` `parse_coder_base_path`), `UX-2` (`server.py`), `CLI-1` (`cli.py` flags & unit rendering) |
| `REQ-UX-03` | covered | `UX-1` (`telemetry.py` warm-prime + `static/app.js` `"sampling…"`), `UX-2` (`server.py` startup warm-prime) |
| `REQ-FL-01` | covered | `BASE-0` (`models.py` + `tests/unit/test_models.py`) |
| `REQ-FL-02` | covered | `FLEET-1` (`fleet_discovery.py` + `tests/unit/test_fleet_discovery.py`) |
| `REQ-FL-03` | covered | `FLEET-2` (`fleet_aggregator.py` + `tests/unit/test_fleet_aggregator.py`) |
| `REQ-FL-04` | covered | `FLEET-3` (`fleet_proxy.py` + `tests/unit/test_fleet_proxy.py`) |
| `REQ-FL-05` | covered | `FLEET-4` (`static/fleet.{html,css,js}` + `tests/unit/test_fleet_ui.py`) |
| `REQ-FL-06` | covered | `FLEET-5` (`fleet_server.py` + `tests/unit/test_fleet_server.py`) |
| `REQ-FL-07` | covered | `CLI-1` (`cli.py` + `tests/unit/test_cli.py`) |
| `REQ-OPS-01` | covered | `OPS-1` (non-blocking downstream `ops-manual` bead) |

## Current System

- **Modules (`src/factory_dashboard/`):**
  - `models.py`: Frozen dataclasses (`DashboardConfig`, `HttpSecurityPolicy`, Panel 1–4 DTOs, `WorkspaceIdentity`, `FleetSnapshot`, `SNAPSHOT_SCHEMA_VERSION = "factory-dashboard.snapshot.v1"`), `to_plain`, `utc_now`.
  - `security.py`: `SECURITY_HEADERS`, `canonical_host`, `is_loopback_host`, `sanitize_base_path`, `parse_external_access_url`, `load_supervisor_allowlist`, `build_security_policy`, `validate_host_headers` (`400` duplicate Host, `421` disallowed Host), `resolve_base_path`, `rewrite_location_header`.
  - `drain_reader.py`: Symlink-safe Panel 1 state & JSONL metrics reader.
  - `pr_reviews.py`: Panel 2 `gh pr list` & `reviews/<bead>/` reader + `validate_bead_id`.
  - `telemetry.py`: Panel 3 `scrub_secret`, `read_beads_backlog`, `read_litellm_budget`, `CgroupTelemetrySampler`, `TelemetryService`. First `CgroupTelemetrySampler.sample()` returns `cpu_pct=None` (asserted in `test_telemetry.py`).
  - `log_stream.py`: Panel 4 `drain.log` parser, tail/delta reader, `format_sse_event`, `SSE_KEEPALIVE`.
  - `server.py`: `DashboardApp`, `FactoryDashboardServer`, `create_server` serving `/`, `/static/<name>`, `/api/health`, `/api/snapshot`, `/api/reviews`, `/api/reviews/<bid>`, `/api/logs`, `/api/logs/stream`, `/api/events`.
  - `cli.py`: `build_parser`, `resolve_config`, `render_systemd_unit` (existing test asserts 12 lines & no `Environment` line when optional fields are empty), `install_systemd_unit`, `main`.
  - `static/{index.html,styles.css,app.js}`: Zero-CDN dark-mode single-workspace SPA (`textContent`-only).
- **Tooling & CI:** Stdlib-only (`dependencies = []` in `pyproject.toml`), Python 3.12+, `ruff`, `pyright` (standard mode), `pytest --cov=factory_dashboard --cov-fail-under=80` (currently 402 passed). CI runs exclusively on AWS RunsOn (`.github/workflows/ci.yml`); `pyproject.toml`, `.github/`, `.mergify.yml`, and `.beads/` are protected paths.

## Proposed Implementation

### Shared Baseline (`BASE-0`, Wave 0)

The baseline is NOT yet merged (`models.py` at `9300729` contains no fleet DTOs); it is scheduled as work item `BASE-0` and is a dependency of every `FLEET-*` item, `UX-2` and `CLI-1`.

**Files:** `src/factory_dashboard/models.py`, `tests/unit/test_models.py`

1. Add constants and pure validators:
   - `FLEET_SCHEMA_VERSION = "factory-dashboard.fleet.v1"`
   - `WORKSPACE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")`
   - `validate_workspace_slug(slug: str) -> str`: strips nothing; raises `ValueError` if `not isinstance(slug, str)` or `WORKSPACE_SLUG_RE.fullmatch(slug) is None`; returns `slug`.
   - `parse_coder_base_path(base_path: str) -> tuple[str, str]`: matches `^/@([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+?)(?:\.[A-Za-z0-9._-]+)?/apps/[^/?#]+/?$` and returns `(owner, workspace_name)` or `("", "")`.
2. Add optional backward-compatible fields to `DashboardConfig` (all defaulted, zero impact on existing v0.1.0 callers):
   - `fleet_mode: bool = False`
   - `coder_url: str = ""`
   - `coder_token_file: Path | None = None`
   - `coder_workspace_query: str = ""` (empty = no `q` param; stopped workspaces are discovered and filtered client-side)
   - `coder_app_slug: str = "factory-dashboard"`
   - `fleet_targets_file: Path | None = None`
   - `fleet_cache_ttl_s: float = 8.0`
   - `fleet_request_timeout_s: float = 5.0`
   - `fleet_max_workers: int = 8`
3. Add frozen `_Serializable` dataclasses:
   - `FleetTarget(slug, owner="", workspace_name="", workspace_id="", agent_name="main", status="running", app_url="", api_base_url="", repo_slug="", source="coder")`
   - `FleetBlockerAlert(workspace_slug, repo_slug, pr_number, bead_id, title, pr_url="", app_url="", has_external_blocker=False, has_needs_owner=False, mergify_state="none", ci_state="none", updated_at="")`
   - `FleetWorkspaceSummary(slug, owner="", workspace_name="", workspace_id="", repo_slug="", app_url="", source="coder", reachable=False, status="unavailable", drain_state="missing", stale=False, paused=False, active_builders=0, workers_configured=0, open_prs=0, blocker_prs=0, beads_ready=0, beads_factory_ready=0, beads_in_progress=0, beads_blocked=0, beads_closed=0, beads_total=0, beads_merged_session=0, spend_usd=None, max_budget_usd=None, remaining_usd=None, utilization_pct=None, key_alias="", cpu_pct=None, mem_used_mb=None, mem_limit_mb=None, mem_avail_mb=None, mem_pct=None, swap_used_mb=None, swap_limit_mb=None, swap_pct=None, memory_pressure=False, generated_utc="", checked_utc="", error="")`
   - `FleetAggregateMetrics(total_factories=0, running_factories=0, paused_factories=0, stopped_factories=0, unavailable_factories=0, total_active_builders=0, total_open_prs=0, total_blocker_alerts=0, total_beads_factory_ready=0, total_beads_in_progress=0, total_beads_blocked=0, combined_spend_usd=0.0, combined_max_budget_usd=None, combined_remaining_usd=None, combined_utilization_pct=None, hotspots=())`
   - `FleetOverviewSnapshot(schema_version=FLEET_SCHEMA_VERSION, generated_utc="", coder_url="", discovery_source="none", discovery_error="", aggregates=field(default_factory=FleetAggregateMetrics), alerts=(), workspaces=())`
4. Non-blocking: `FleetOverviewSnapshot.aggregates` uses `field(default_factory=FleetAggregateMetrics)` (not a shared instance default).
5. **Tests (`tests/unit/test_models.py`):** slug regex accepts/rejects (`""`, `-a`, 65 chars, uppercase, non-str); `parse_coder_base_path` with and without `.agent`, trailing slash, and a non-matching path; frozen-dataclass `to_dict` round-trip; `DashboardConfig()` defaults unchanged.
6. Keep `SNAPSHOT_SCHEMA_VERSION = "factory-dashboard.snapshot.v1"` and `__version__ = "0.1.0"` unchanged on `main` during the build drain so all 402 existing tests stay green.

### Disjoint Work Items & Wave Schedule

| Work Key | Wave | Risk / Lane | Dependencies | Disjoint Proposed Paths |
|---|---|---|---|---|
| `BASE-0` | 0 | `low` / `quick` | None | `src/factory_dashboard/models.py`, `tests/unit/test_models.py` |
| `UX-1` | 1 | `low` / `quick` | None | `src/factory_dashboard/telemetry.py`, `src/factory_dashboard/static/app.js`, `tests/unit/test_telemetry.py`, `tests/unit/test_static_ui.py` |
| `FLEET-1` | 1 | `low` / `quick` | `BASE-0` | `src/factory_dashboard/fleet_discovery.py`, `tests/unit/test_fleet_discovery.py` |
| `FLEET-2` | 1 | `low` / `quick` | `BASE-0` | `src/factory_dashboard/fleet_aggregator.py`, `tests/unit/test_fleet_aggregator.py` |
| `FLEET-3` | 1 | `high` / `thorough` | `BASE-0` | `src/factory_dashboard/fleet_proxy.py`, `tests/unit/test_fleet_proxy.py` |
| `FLEET-4` | 1 | `low` / `quick` | `BASE-0` | `src/factory_dashboard/static/fleet.html`, `src/factory_dashboard/static/fleet.css`, `src/factory_dashboard/static/fleet.js`, `tests/unit/test_fleet_ui.py` |
| `UX-2` | 2 | `low` / `quick` | `BASE-0`, `UX-1` | `src/factory_dashboard/server.py`, `src/factory_dashboard/pr_reviews.py`, `tests/unit/test_server.py`, `tests/unit/test_pr_reviews.py` |
| `FLEET-5` | 2 | `high` / `thorough` | `BASE-0`, `FLEET-1`, `FLEET-2`, `FLEET-3`, `FLEET-4` | `src/factory_dashboard/fleet_server.py`, `tests/unit/test_fleet_server.py` |
| `CLI-1` | 3 | `low` / `quick` | `BASE-0`, `UX-2`, `FLEET-5` | `src/factory_dashboard/cli.py`, `tests/unit/test_cli.py` |
| `OPS-1` | Post | `ops-manual` | `CLI-1` (non-blocking) | Manual host deployment & `v0.2.0` release verification |

### Detailed Module Specifications

#### 1. `UX-1` — Telemetry Warm-Prime & Single-Workspace UI `"sampling…"` Fallback
- **Files:** `src/factory_dashboard/telemetry.py`, `src/factory_dashboard/static/app.js`, `tests/unit/test_telemetry.py`, `tests/unit/test_static_ui.py`
- **`CgroupTelemetrySampler` additions (`telemetry.py`):**
  - Guard `_prev` and `_warm_snapshot: SystemTelemetry | None` with a `threading.Lock` so concurrent HTTP requests and background warm-priming never race.
  - Preserve existing contract: calling `CgroupTelemetrySampler(...).sample()` directly without priming still returns `cpu_pct=None` on the first sample.
  - Add `prime(self) -> None`: executes one baseline `_cpu()` sample under lock without raising (recording initial `(now, usage_usec)`).
  - Add `warm_prime(self, *, delay_s: float = 0.25, stop_event: threading.Event | None = None) -> threading.Thread | None`: calls `self.prime()` synchronously, then starts a single daemon `threading.Thread` that waits `delay_s` (interruptible via `stop_event.wait(delay_s)` if supplied) and performs one follow-up `self.sample()` so `_prev` is warmed and the cached warm `cpu_pct` is available immediately; never raises. Calling `warm_prime` twice is idempotent (at most one background prime thread).
  - Update `sample(self) -> SystemTelemetry`: if `cpu_pct is None` on a rapid back-to-back call where `dt_s <= 0` after a warm sample already succeeded, fall back to the most recent finite `cpu_pct` only when `dt_s == 0` (otherwise compute fresh delta normally so advancing clock tests behave identically).
- **`TelemetryService` additions (`telemetry.py`):**
  - Add `warm_prime(self, *, delay_s: float = 0.25, stop_event: threading.Event | None = None) -> threading.Thread | None`: delegates to `self._sampler.warm_prime(delay_s=delay_s, stop_event=stop_event)`.
- **Single-workspace UI (`src/factory_dashboard/static/app.js`):**
  - In `renderPanel3`: when `t.cpu_pct === null || t.cpu_pct === undefined`, render CPU label text as `"sampling…"` (e.g. `"sampling… (of " + fmt(t.cpu_quota_cores) + " cores, throttled " + fmt(t.cpu_nr_throttled) + ")"`) with meter bar width `0%` instead of `"—% of ..."`.
  - In `renderHeader`: display `(ws.workspace_name || ws.hostname || "?") + " · " + (ws.repo_slug || d.repo_slug || "?")`.
  - Maintain 100% XSS safety (`textContent` only) and preserve all existing assertions in `tests/unit/test_static_ui.py`.

- **Tests:** standalone `sample()` first call is `cpu_pct is None`; `prime()` then advancing clock gives a numeric value; `warm_prime` twice starts one thread; `stop_event` set cancels the thread; concurrent `sample()` race test; `app.js` renders `sampling…` for null and undefined `cpu_pct`.

#### 2. `FLEET-1` — Coder Discovery & Static Targets (`fleet_discovery.py`)
- **Files:** `src/factory_dashboard/fleet_discovery.py`, `tests/unit/test_fleet_discovery.py`
- **Imports:** `FleetTarget`, `validate_workspace_slug` from `factory_dashboard.models`; `scrub_secret` from `factory_dashboard.telemetry`.
- **Public API:**
  - `class _NoRedirectHandler(urllib.request.HTTPRedirectHandler)`: overrides `redirect_request` to raise `urllib.error.HTTPError(..., 302, "redirects refused", ...)` so `Coder-Session-Token` is NEVER forwarded across redirects.
  - `load_coder_token(env: Mapping[str, str] | None = None, token_file: Path | None = None) -> tuple[str, str]`:
    - Returns `(token, error)`. Never logs or embeds `token` in `error`.
    - When `token_file` is provided: opens with `os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK`, verifies `stat.S_ISREG(st.st_mode)`, verifies strict permissions `(st.st_mode & 0o077) == 0` (refuses group/world readable files with non-secret error `"coder token file must be mode 0600 or stricter"`), reads UTF-8 stripped non-empty single-line token (rejecting control characters).
    - Otherwise reads `CODER_API_TOKEN` from `env` (or `os.environ` if `env is None`), rejecting control chars.
  - `normalize_coder_url(raw: str) -> str`: validates `http://` or `https://` URL without credentials/whitespace/control chars, strips trailing `/`, returns `""` on invalid input.
  - `build_coder_app_url(coder_url: str, owner: str, workspace_name: str, *, agent_name: str = "main", app_slug: str = "factory-dashboard") -> str`: validates `coder_url`, `owner`, `workspace_name` (via `validate_workspace_slug`), `agent_name`, `app_slug` and returns `f"{base}/@{owner}/{workspace_name}.{agent_name}/apps/{app_slug}"`.
  - `discover_coder_workspaces(coder_url: str, token: str, *, query: str = "", app_slug: str = "factory-dashboard", include_non_running: bool = True, opener: Callable[..., Any] | None = None, timeout_s: float = 5.0) -> tuple[tuple[FleetTarget, ...], str]`:
    - Calls `GET <coder_url>/api/v2/workspaces` (adding `?q=<urlencode(query)>` ONLY when `query` is non-empty; the default is no `q` param so stopped workspaces are returned and filtered client-side, satisfying REQ-FL-03) with `Accept: application/json` and `add_unredirected_header("Coder-Session-Token", token)` using a no-redirect opener by default.
    - Parses Coder v2 JSON (`{"workspaces": [...]}` or `[...]`). Extracts `id`, `name`, `owner_name`, `latest_build.status` (`running`/`stopped`/`starting`/`stopping`/`failed`), primary agent name from `latest_build.resources[*].agents[*].name` (default `"main"`), and checks agent `status`/`lifecycle_state` when available.
    - **Slug derivation & collisions:** `slug = workspace_name` when unique among discovered workspaces; if two owners share a workspace name, every colliding entry uses `f"{owner}-{workspace_name}"`. If the derived slug still collides, fails `validate_workspace_slug`, or exceeds 64 characters, the entry is skipped and a non-secret note is recorded in the returned `discovery_error` (e.g. `"skipped <name>: slug collision"`). Slugs equal to reserved names (`overview`, `events`) are skipped the same way.
    - Skips entries whose workspace name fails `validate_workspace_slug`; if `not include_non_running`, filters strictly to `status == "running"`.
    - Builds `app_url` & `api_base_url` via `build_coder_app_url`.
    - Sorts targets by `slug`. On any network/HTTP/JSON error, catches and returns `((), scrub_secret(f"{type(exc).__name__}: {exc}", token)[:300])`.
  - `load_static_fleet_targets(path: Path) -> tuple[tuple[FleetTarget, ...], str]`:
    - Opens `path` with `O_NOFOLLOW | O_NONBLOCK` regular-file check. Parses JSON list or `{"targets": [...]}`.
    - Validates each entry's `slug` (`validate_workspace_slug`), `api_base_url` (valid `http://` or `https://` URL), optional `app_url` (defaults to `api_base_url`), `owner`, `workspace_name` (defaults to `slug`), `workspace_id`, `repo_slug`, `status` (defaults to `"running"`), `source="static"`.
    - Returns `(tuple(targets), "")` or `((), error)` without raising.
  - `class FleetDiscoveryService`:
    - `__init__(self, *, coder_url="", token="", token_file=None, query="", app_slug="factory-dashboard", static_targets_file=None, cache_ttl_s=10.0, timeout_s=5.0, env=None, opener=None, clock=None)`
    - `get_targets(self) -> tuple[tuple[FleetTarget, ...], str, str]`: TTL-cached `(targets, discovery_source, error)` where `discovery_source` is `"coder"`, `"static"`, `"hybrid"`, or `"none"`. Static targets overlay/augment Coder targets deterministically by `slug` (sorted by `slug`). Exposes `get_token(self) -> str` (internal only, never serialized) and `get_target_map(self) -> dict[str, FleetTarget]`.
- **Tests:** token file with mode 0644, symlink, FIFO/non-regular file, empty file, multi-line, control chars; env fallback; token never appears in any error; redirect (302) refused; Coder JSON in both dict and list shapes; mocked Coder response containing a stopped workspace is discovered with `status="stopped"` under the default query and is dropped when `include_non_running=False`; invalid workspace name skipped; duplicate workspace names across owners yield `<owner>-<name>` slugs; unresolvable collision / >64 chars skipped with `discovery_error`; static targets with bad URL or slug; TTL cache hit and expiry with a fake clock; hybrid overlay precedence.

#### 3. `FLEET-2` — Parallel Fleet Snapshot Aggregator (`fleet_aggregator.py`)
- **Files:** `src/factory_dashboard/fleet_aggregator.py`, `tests/unit/test_fleet_aggregator.py`
- **Imports:** `FLEET_SCHEMA_VERSION`, `FleetAggregateMetrics`, `FleetBlockerAlert`, `FleetOverviewSnapshot`, `FleetTarget`, `FleetWorkspaceSummary`, `utc_now` from `factory_dashboard.models`; `scrub_secret` from `factory_dashboard.telemetry`.
- **Public API:**
  - `MEMORY_PRESSURE_RAM_PCT = 80.0`, `MEMORY_PRESSURE_SWAP_PCT = 50.0`, `MEMORY_PRESSURE_MIN_AVAIL_MB = 1500.0`
  - `is_memory_pressure(mem_pct: float | None, swap_pct: float | None, mem_avail_mb: float | None) -> bool`
  - `parse_workspace_snapshot(target: FleetTarget, payload: dict[str, Any], *, checked_utc: str) -> tuple[FleetWorkspaceSummary, tuple[FleetBlockerAlert, ...]]`:
    - Defensively extracts `workspace`, `drain`, `prs`, `beads`, `budget`, `telemetry` from `factory-dashboard.snapshot.v1` JSON (tolerating missing/partial sections).
    - Computes `active_builders` = count of `drain.active_workers` whose `state` is not in `{"", "idle", "idle_waiting", "stopped"}`.
    - Derives workspace `status`: `"paused"` if `drain.paused` or `drain.state == "paused"`; `"running"` if `drain.available and drain.state == "running"`; `"stopped"` if `drain.state in {"stopped", "idle"}`; `"error"` if `drain.state == "error"`; else `"idle"` when reachable with missing drain.
    - Extracts a `FleetBlockerAlert` for every PR in `prs.prs` where `has_external_blocker` or `has_needs_owner` is truthy.
    - Computes `memory_pressure = is_memory_pressure(mem_pct, swap_pct, mem_avail_mb)`.
  - `aggregate_fleet(summaries: Sequence[FleetWorkspaceSummary], alerts: Sequence[FleetBlockerAlert], *, coder_url: str = "", discovery_source: str = "none", discovery_error: str = "", generated_utc: str | None = None) -> FleetOverviewSnapshot`:
    - Counts `total_factories`, `running_factories` (`status in {"running", "idle"}` and `reachable`), `paused_factories` (`status == "paused"`), `stopped_factories` (`status == "stopped"`), `unavailable_factories` (`not reachable and status != "stopped"`, PLUS any reachable workspace with `status == "error"`, which is counted as unavailable). Invariant: `running + paused + stopped + unavailable == total_factories` for every input.
    - Sums `total_active_builders`, `total_open_prs`, `total_blocker_alerts`, `total_beads_factory_ready`, `total_beads_in_progress`, `total_beads_blocked`.
    - Computes combined LiteLLM spend/budget deduplicating shared non-empty `key_alias` (taking max `spend_usd` and max `max_budget_usd` per distinct `key_alias`, while summing unnamed keys individually) so shared API keys are never double-counted; calculates `combined_remaining_usd` and `combined_utilization_pct` when `combined_max_budget_usd > 0`.
    - Builds `hotspots` tuple of workspace slugs with `memory_pressure is True`, ordered by `(max(mem_pct or 0, swap_pct or 0))` descending then `slug`.
    - Sorts `alerts` with `has_external_blocker` first, then `has_needs_owner`, then `(workspace_slug, pr_number)`; sorts `workspaces` by `slug`.
  - `class FleetAggregator`:
    - `__init__(self, targets_provider: Callable[[], tuple[tuple[FleetTarget, ...], str, str]], *, coder_url: str = "", token_provider: Callable[[], str] | None = None, cache_ttl_s: float = 8.0, request_timeout_s: float = 5.0, max_workers: int = 8, opener: Callable[..., Any] | None = None, clock: Callable[[], float] | None = None)`
    - `poll_target(self, target: FleetTarget, token: str) -> tuple[FleetWorkspaceSummary, tuple[FleetBlockerAlert, ...]]`:
      - If `target.status != "running"` (e.g. `"stopped"`, `"stopping"`), immediately returns `FleetWorkspaceSummary(..., reachable=False, status="stopped", checked_utc=utc_now())` without making a network request.
      - Otherwise fetches `GET <target.api_base_url.rstrip("/")>/api/snapshot` with no-redirect opener, attaching `Coder-Session-Token` ONLY when `token` is non-empty AND target origin `(scheme, netloc)` matches `coder_url` origin (never sends Coder tokens to arbitrary static URLs!).
      - Enforces `request_timeout_s` and bounded read size (2 MiB). On any error/timeout/non-200/invalid JSON, returns `FleetWorkspaceSummary(..., reachable=False, status="unavailable", error=scrub_secret(..., token)[:240], checked_utc=utc_now())` and `()`.
    - `get_overview(self, *, force_refresh: bool = False) -> FleetOverviewSnapshot`:
      - Thread-safe TTL cache (`cache_ttl_s` seconds). Polls all targets concurrently with `ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(targets) or 1)))` and returns `FleetOverviewSnapshot` (never raises).
- **Tests:** running + stopped + timing-out target gives 1/1/1 counts (REQ-FL-03 example) with HTTP-level isolation; counting invariant `running + paused + stopped + unavailable == total_factories` including a reachable `status="error"` workspace counted as unavailable; malformed JSON; oversize body (>2 MiB); Coder token sent only on a same-origin target and never to a static foreign origin; key_alias dedup (shared alias counted once, unnamed keys summed); memory-pressure threshold boundaries; alert extraction and ordering; cache TTL and `force_refresh`; `max_workers` bound; **`LITELLM_API_KEY` non-leakage:** with the env var set to a sentinel, the serialized overview JSON (`to_dict()` + `json.dumps`) and all `error` strings contain no occurrence of the sentinel or the Coder token.

#### 4. `FLEET-3` — Hardened Read-Only Fleet Drill-Down Proxy (`fleet_proxy.py`) [`risk: high`]
- **Files:** `src/factory_dashboard/fleet_proxy.py`, `tests/unit/test_fleet_proxy.py`
- **Imports:** `FleetTarget`, `validate_workspace_slug` from `factory_dashboard.models`; `validate_bead_id` from `factory_dashboard.pr_reviews`; `scrub_secret` from `factory_dashboard.telemetry`.
- **Security & Public API:**
  - `STRIPPED_RESPONSE_HEADERS = frozenset({"set-cookie", "authorization", "proxy-authenticate", "www-authenticate", "coder-session-token", "transfer-encoding", "connection", "keep-alive", "proxy-connection", "upgrade", "te", "trailer"})`
  - `ALLOWED_LOG_QUERY_KEYS = frozenset({"lines", "bead", "level", "cursor"})`
  - `ALLOWED_LOG_STREAM_QUERY_KEYS = frozenset({"lines", "bead", "level"})`
  - `class ProxyError(Exception)`: `__init__(self, status: int, problem_type: str, detail: str)` with attributes `.status`, `.problem_type`, `.detail`. `detail` is pre-scrubbed (no token, no raw upstream body). FLEET-5 maps it to `application/problem+json` via the existing `_problem` format (`status`, `type=problem_type`, `detail`).
  - `@dataclass(frozen=True) class ProxyRoute`: `workspace_slug: str`, `endpoint: str` (`"snapshot"|"reviews"|"bead_reviews"|"logs"|"logs_stream"`), `upstream_path: str`, `query: str`, `is_sse: bool`.
  - `@dataclass(frozen=True) class ProxyResult`: `status: int`, `content_type: str`, `body: bytes`, `headers: tuple[tuple[str, str], ...] = ()`, `problem_type: str = ""`, `problem_detail: str = ""`.
  - `parse_fleet_proxy_path(subpath: str, query: str = "") -> ProxyRoute`:
    - Parses `/api/fleet/<ws>/<rest>`. Rejects `..`, `%2f`, `%5c`, backslashes, null bytes, or invalid `ws` via `validate_workspace_slug` -> raises `ProxyError(400, "invalid_workspace_slug", ...)`.
    - Matches ONLY:
      - `snapshot` -> `/api/snapshot` (ignores query)
      - `reviews` -> `/api/reviews` (ignores query)
      - `reviews/<bid>` -> validates `<bid>` via `validate_bead_id` (`400`, `"invalid_bead_id"`) -> `/api/reviews/<bid>`
      - `logs` -> `/api/logs` forwarding ONLY sanitized `lines`, `bead`, `level`, `cursor` params
      - `logs/stream` -> `/api/logs/stream` forwarding ONLY sanitized `lines`, `bead`, `level` params (`is_sse=True`)
    - Any other subpath raises `ProxyError(404, "not_found", ...)`.
  - `strip_upstream_headers(headers: Sequence[tuple[str, str]]) -> tuple[tuple[str, str], ...]`: drops every header whose lowercase name is in `STRIPPED_RESPONSE_HEADERS` or starts with `x-coder-` / `set-cookie`.
  - `class FleetProxy`:
    - `__init__(self, target_lookup: Callable[[str], FleetTarget | None], *, coder_url: str = "", token_provider: Callable[[], str] | None = None, timeout_s: float = 5.0, sse_timeout_s: float = 30.0, max_body_bytes: int = 4 * 1024 * 1024, opener: Callable[..., Any] | None = None)`
    - Refuses redirects via custom no-redirect handler; attaches `Coder-Session-Token` via `add_unredirected_header` ONLY when target origin matches `coder_url` origin.
    - `fetch(self, route: ProxyRoute) -> ProxyResult`: resolves target (`404` if unknown, `503` if target `status != "running"`), sends upstream `GET`, caps body read at `max_body_bytes` (`502` if exceeded), strips forbidden headers, scrubs token from any error body, and returns `ProxyResult`.
    - **Status mapping (applies to `fetch` and to `stream_sse` before any bytes are sent):** upstream 3xx (the no-redirect `HTTPError`) -> `502` `upstream_redirect_refused` (`Location` is never followed or forwarded); upstream 404 -> `404` passthrough with a scrubbed body; any other upstream 4xx/5xx -> `502`; connection error -> `502`; `socket.timeout`/`TimeoutError` -> `504`. FLEET-5 sends the response status line only after `stream_sse` has returned its `(status, content_type, iterator)` tuple, i.e. before iterating the generator, so error statuses are never preceded by body bytes.
    - `stream_sse(self, route: ProxyRoute, *, last_event_id: str = "", stop_event: threading.Event | None = None) -> tuple[int, str, Iterator[bytes]]`: validates target, forwards sanitized `Last-Event-ID` (ASCII digits/safe chars only, no CR/LF), opens upstream SSE with no-redirect handler, yields unbuffered chunks/lines (`readline()` / `read1(4096)`) until EOF or `stop_event.is_set()`, ensuring upstream stream is always closed in `finally`.
- **Tests:** path traversal (`..`, `%2f`, `%5c`, backslash, NUL); invalid slug 400, unknown slug 404, non-running target 503; invalid bead id 400; query allowlist drops unknown params; one test per mapping case (upstream 302 -> 502 `upstream_redirect_refused` with no `Location` forwarded; upstream 404 -> 404 scrubbed; upstream 500 -> 502; upstream 403 -> 502; `socket.timeout` -> 504; connection refused -> 502), each for `fetch` and for `stream_sse` pre-body; `ProxyError` attributes and scrubbed `detail`; `Set-Cookie`, `Authorization` and `Coder-Session-Token` stripped; body cap -> 502; SSE `Last-Event-ID` CR/LF rejected; `stop_event` closes the upstream stream.

#### 5. `FLEET-4` — Fleet Mission Control Web UI SPA (`static/fleet.{html,css,js}`)
- **Files:** `src/factory_dashboard/static/fleet.html`, `src/factory_dashboard/static/fleet.css`, `src/factory_dashboard/static/fleet.js`, `tests/unit/test_fleet_ui.py`
- **Strict Disjointness & Safety:** Does NOT touch `index.html`, `styles.css`, `app.js`, or `test_static_ui.py`. ZERO external CDNs/fonts/scripts. ZERO unsafe DOM sinks (`innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval(`).
- **UI Contract:**
  - `fleet.html`: embeds `window.__BASE_PATH__ = "{{BASE_PATH}}";` before `./static/fleet.js`, loads `./static/fleet.css`, includes containers `#fleet-header`, `#fleet-kpis`, `#fleet-alerts` (hidden when empty), `#fleet-hotspots`, `#fleet-workspaces`, `#fleet-drawer` (`#drawer-title`, `#drawer-tabs`, `#drawer-logs`, `#drawer-reviews`, `#drawer-snapshot`, `#drawer-close`), and `#fleet-overview-link` (`./api/fleet/overview`).
  - `fleet.js`: resolves `basePath` from `window.__BASE_PATH__` (ignoring literal `"{{BASE_PATH}}"`), connects `EventSource` to `${basePath}/api/fleet/events` (event `fleet`) with 10s fallback polling of `${basePath}/api/fleet/overview`; renders combined KPI strip, alert banner for `external-blocker`/`needs-owner` PRs with `https://`-validated links and 1-click Reviews button, per-factory cards/table (status pill, active builders, open PRs, beads counts, spend progress bar, RAM & Swap meters with hotspot warning styling, direct `https://`-validated Coder app link, and Logs/Reviews/Snapshot buttons), and 1-click drill-down drawer streaming `${basePath}/api/fleet/<encodeURIComponent(ws)>/logs/stream` (bead/level filter, pause, auto-scroll, 500-line cap) and fetching `${basePath}/api/fleet/<ws>/reviews` + `/reviews/<bid>` rendered strictly via `textContent`.
  - `tests/unit/test_fleet_ui.py`: offline asset verification mirroring `test_static_ui.py` (existence, `{{BASE_PATH}}`, relative `./static/fleet.*`, zero external URLs, zero unsafe sinks, all Fleet API endpoints & DOM containers verified).

#### 6. `UX-2` — Single-Workspace Server Warm-Prime & Identity Fallback (`server.py`)
- **Files:** `src/factory_dashboard/server.py`, `src/factory_dashboard/pr_reviews.py`, `tests/unit/test_server.py`, `tests/unit/test_pr_reviews.py`
- **Changes in `src/factory_dashboard/server.py`:**
  - In `DashboardApp.__init__`: call `self.telemetry_service.warm_prime(stop_event=self.shutdown_event)` ONLY when `telemetry_service is None` (i.e. default real `TelemetryService`) OR `type(telemetry_service) is TelemetryService`, so injected test subclasses like `_TelemetrySource` are never perturbed, while production startups prime `CgroupTelemetrySampler` immediately and stop cleanly on `shutdown_event`!
  - In `DashboardApp.build_snapshot()`:
    - Collect `drain` first (as already done).
    - Compute fallback identity using `parse_coder_base_path(config.base_path)` from `factory_dashboard.models`:
      - `inferred_owner, inferred_name = parse_coder_base_path(config.base_path)`
      - `hostname = socket.gethostname()`
      - `workspace_name = config.workspace_name or inferred_name or hostname`
      - `owner = config.workspace_owner or inferred_owner`
      - `repo_slug = config.repo_slug or drain.repo_slug`
    - **`repo_slug` mechanism (chosen option b):** `PRReviewsService` accepts a slug callable. `DashboardApp.__init__` builds `pr_service` with `slug_provider=lambda: self.config.repo_slug or self._drain_repo_slug()`, where `_drain_repo_slug()` returns the `repo_slug` from the latest `drain_reader` result (cached per request; `""` when unavailable). An explicit `config.repo_slug` always wins; when both are empty the existing 'repo slug missing' error is unchanged. The PR feed therefore works once the slug is inferred from `drain-status.json`, without breaking any existing `test_server.py` assertions (note: `test_server.py` sets explicit `workspace_id`, `workspace_name`, `workspace_owner`, `repo_slug`, so all existing assertions stay 100% identical!).
- **Tests in `tests/unit/test_server.py`:** Add offline tests verifying warm-prime invocation & shutdown cleanup on default `DashboardApp` (and not for injected subclasses), fallback `WorkspaceIdentity` inference from `base_path` / `hostname`, `pr_service` invoked with the drain-derived slug when `config.repo_slug == ""`, an explicit `config.repo_slug` winning over the drain slug, and the unchanged error when both are empty.
- **Note on `PRReviewsService`:** this requires a small additive change in `src/factory_dashboard/pr_reviews.py` (optional `slug_provider` ctor arg, default preserves current behavior); add `src/factory_dashboard/pr_reviews.py` and `tests/unit/test_pr_reviews.py` to UX-2's paths.

#### 7. `FLEET-5` — Fleet HTTP/SSE Server (`fleet_server.py`) [`risk: high`]
- **Files:** `src/factory_dashboard/fleet_server.py`, `tests/unit/test_fleet_server.py`
- **Imports:** `FLEET_SCHEMA_VERSION`, `DashboardConfig`, `FleetOverviewSnapshot` from `factory_dashboard.models`; `SECURITY_HEADERS`, `build_security_policy`, `resolve_base_path`, `rewrite_location_header`, `validate_host_headers` from `factory_dashboard.security`; `SSE_KEEPALIVE`, `format_sse_event` from `factory_dashboard.log_stream`; `FleetDiscoveryService` from `factory_dashboard.fleet_discovery`; `FleetAggregator` from `factory_dashboard.fleet_aggregator`; `FleetProxy`, `ProxyError`, `parse_fleet_proxy_path` from `factory_dashboard.fleet_proxy`.
- **Public API:**
  - `class FleetApp`: owns `config`, `policy = build_security_policy(config)`, `discovery`, `aggregator`, `proxy`, `static_dir`, `shutdown_event`, and shared SSE connection slot tracker (`max_sse_clients`).
  - `class FleetDashboardServer(ThreadingHTTPServer)` and `create_fleet_server(config: DashboardConfig, *, app: FleetApp | None = None) -> FleetDashboardServer`.
  - **Security & Routing:**
    - Allows ONLY `GET`, `HEAD`, `OPTIONS` (`405` on mutations).
    - Enforces `validate_host_headers` (`400` duplicate Host, `421` disallowed Host with `application/problem+json`) and attaches `SECURITY_HEADERS` to every response.
    - Handles subpath prefix stripping and `307` redirect via `resolve_base_path` / `rewrite_location_header`.
    - Route precedence: fixed routes `/api/fleet/overview` and `/api/fleet/events` are matched BEFORE the `/api/fleet/<ws>/...` slug route; bare `/api/fleet/<ws>` (no endpoint) returns `404`. Workspace slugs `overview`/`events` are reserved (FLEET-1 never emits them).
    - `ProxyError` raised by FLEET-3 is rendered as `application/problem+json` with `status=e.status`, `type=e.problem_type`, `detail=e.detail`.
    - Routes:
      - `GET /`: serves `static/fleet.html` with `{{BASE_PATH}}` injection (minimal dark-mode placeholder fallback if absent).
      - `GET /static/<name>`: symlink-safe regular file from `static_dir`.
      - `GET /api/health`: `200` JSON `{"ok": true, "mode": "fleet", "version": __version__, "schema_version": FLEET_SCHEMA_VERSION}`.
      - `GET /api/fleet/overview`: `200` JSON `app.aggregator.get_overview().to_dict()`.
      - `GET /api/fleet/events`: unbuffered SSE (`Content-Type: text/event-stream`, `Cache-Control: no-cache`, `X-Accel-Buffering: no`) emitting SHA-256 deduped `fleet` events + `SSE_KEEPALIVE`; `503` when `max_sse_clients` reached.
      - `GET /api/fleet/<ws>/{snapshot,reviews,reviews/<bid>,logs}`: delegates to `FleetProxy.fetch(...)`, never leaks `Coder-Session-Token`, strips auth/cookie headers from upstream responses.
      - `GET /api/fleet/<ws>/logs/stream`: checks SSE slot limit (`503` if full), delegates to `FleetProxy.stream_sse(...)`, writes unbuffered frames directly to client socket until disconnect or `shutdown_event`.
- **Tests (`tests/unit/test_fleet_server.py`):** Real loopback `ThreadingHTTPServer` tests with mocked upstream workspace HTTP server(s) verifying `/`, `/static/fleet.js`, `/api/health`, `/api/fleet/overview` (HTTP 200 with mixed healthy + unavailable targets), `/api/fleet/events` SSE + `503` saturation, drill-down proxy (`/snapshot`, `/reviews`, `/reviews/<bid>`, `/logs`, unbuffered `/logs/stream` SSE), `400` invalid slug, `404` unknown slug / disallowed path, `405` `POST`, `421` disallowed Host, stripped `Set-Cookie`/`Authorization`, and zero token leakage! Additional tests: fixed routes win over slug route (a target slugged `overview` cannot shadow `/api/fleet/overview`); bare `/api/fleet/<ws>` -> 404; `ProxyError` -> problem+json body; upstream redirect -> 502 with status line sent before any body bytes; **`LITELLM_API_KEY` non-leakage:** sentinel value set in env is absent from `/api/fleet/overview` JSON and from all error bodies.

#### 8. `CLI-1` — CLI UX Polish & Fleet Mode Integration (`cli.py`)
- **Files:** `src/factory_dashboard/cli.py`, `tests/unit/test_cli.py`
- **v0.2 UX Polish:**
  - `infer_repo_slug(state_dir: Path, repo_dir: Path, *, runner=None) -> str`:
    1. Reads `<state_dir>/drain-status.json` via `O_NOFOLLOW` regular-file check; if `"repo_slug"` is a valid non-empty `"owner/repo"` string, returns it.
    2. Otherwise runs `git -C <repo_dir> remote get-url origin` (timeout 3s); parses `git@github.com:owner/repo(.git)` or `https://github.com/owner/repo(.git)` or `ssh://git@github.com/owner/repo(.git)` -> `"owner/repo"`; returns `""` on any error.
  - Add `--workspace-id`, `--workspace-name`, `--workspace-owner` flags; resolve from CLI > `CODER_WORKSPACE_ID` / `CODER_WORKSPACE_NAME` / (`CODER_WORKSPACE_OWNER_NAME` or `CODER_WORKSPACE_OWNER`) > `parse_coder_base_path(base_path)`.
  - In `render_systemd_unit(config)`: when `config.workspace_id`, `config.workspace_name`, or `config.workspace_owner` are non-empty, append `--workspace-id` / `--workspace-name` / `--workspace-owner` to `ExecStart` (keeping 12-line output & zero `Environment=` lines when empty so all existing `test_cli.py` tests pass 100%!).
- **Tests (`tests/unit/test_cli.py`):** `infer_repo_slug` from drain-status (valid, symlink, malformed) then git SSH/HTTPS/`ssh://` URLs, git failure and timeout; workspace identity precedence CLI > env > base_path; unit with identity flags; unit with empty identity stays 12 lines with no `Environment=` lines; `--fleet` defaults to port 8375 and single mode stays 8374; `render_fleet_systemd_unit` never contains the `CODER_API_TOKEN` value or a `LITELLM_API_KEY` sentinel (also absent from the single-workspace unit and `format_tailscale_serve_instructions`); `--fleet-unit-name` default; `main()` dispatch to `create_fleet_server`; `resolve_config` fills `config.repo_slug` from `infer_repo_slug` when unset.
- **Fleet Mode CLI:**
  - Add flags: `--fleet`, `--coder-url` (`CODER_URL`), `--coder-token-file` (`CODER_API_TOKEN_FILE`), `--coder-workspace-query` (`FACTORY_DASHBOARD_CODER_QUERY`, default `""`), `--coder-app-slug` (`FACTORY_DASHBOARD_CODER_APP_SLUG`, default `"factory-dashboard"`), `--fleet-targets` (`FACTORY_DASHBOARD_FLEET_TARGETS`), `--fleet-cache-ttl-s` (default `8.0`), `--fleet-request-timeout-s` (default `5.0`), `--fleet-max-workers` (default `8`), `--print-fleet-systemd-unit`, `--install-fleet-systemd`, `--fleet-unit-name` (default `DEFAULT_FLEET_UNIT_NAME = "factory-fleet-dashboard.service"`).
  - When `--fleet` is set and neither `--port` nor `FACTORY_DASHBOARD_PORT` is provided, default `port` to `8375` (single-workspace mode still defaults to `8374`).
  - `render_fleet_systemd_unit(config: DashboardConfig, *, python_executable: str | None = None, env_file: str = "/etc/factory-fleet-dashboard/env") -> str`: renders an always-on `factory-fleet-dashboard.service` unit running `<python> -m factory_dashboard --fleet ...` with `EnvironmentFile=-<env_file>` (and `--coder-token-file` when configured), NEVER embedding raw `CODER_API_TOKEN` or any secret value!
  - `format_tailscale_serve_instructions(config: DashboardConfig, *, https_port: int = 8443) -> str`: renders concise operator `tailscale serve` instructions pointing at `http://127.0.0.1:<port>`.
  - `install_fleet_systemd_unit(...)`: atomically writes the fleet unit file (`0644`), reloads systemd if available, and prints path + Tailscale Serve instructions in `main()`.
  - In `main()`: when `config.fleet_mode` is `True`, runs `create_fleet_server(config)` instead of `create_server(config)`; single-workspace mode stays 100% unchanged!

#### 9. `OPS-1` — Downstream Non-Blocking `ops-manual` Bead
- **Labels:** `["ops-manual"]` (NOT `factory-ready`; depends on `CLI-1`, blocks ZERO code beads).
- **Scope:** Deploy `factory-fleet-dashboard.service` + `tailscale serve` on `personal-coder` VM using host-local `0600` read-only `CODER_API_TOKEN`, bump & tag `v0.2.0` release wheel, and verify live multi-factory fleet view across running workspaces.

## Non-Goals

- Adding any third-party Python or JavaScript runtime dependencies.
- Supporting write/mutating HTTP methods (`POST`/`PUT`/`DELETE`/`PATCH`) in single-workspace or fleet mode.
- Storing `CODER_API_TOKEN` inside Coder agent workspaces, systemd unit files, or browser payloads.
- Modifying protected repository paths (`pyproject.toml`, `.github/`, `.mergify.yml`, `.beads/`) inside automated code beads.
- Breaking `factory-dashboard.snapshot.v1` or any of the 402 existing v0.1.0 unit tests.

## Verification

Every code bead MUST pass 100% offline in local `.venv` and AWS RunsOn CI:

```bash
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
.venv/bin/pyright --project pyproject.toml
.venv/bin/pytest -q --cov=factory_dashboard --cov-fail-under=80
```

Per-work-item targeted offline proofs:
- `BASE-0` (`models.py`): `.venv/bin/pytest -q tests/unit/test_models.py`
- `UX-1`: `.venv/bin/pytest -q tests/unit/test_telemetry.py tests/unit/test_static_ui.py`
- `FLEET-1`: `.venv/bin/pytest -q tests/unit/test_fleet_discovery.py`
- `FLEET-2`: `.venv/bin/pytest -q tests/unit/test_fleet_aggregator.py`
- `FLEET-3`: `.venv/bin/pytest -q tests/unit/test_fleet_proxy.py`
- `FLEET-4`: `.venv/bin/pytest -q tests/unit/test_fleet_ui.py`
- `UX-2`: `.venv/bin/pytest -q tests/unit/test_server.py tests/unit/test_pr_reviews.py`
- `FLEET-5`: `.venv/bin/pytest -q tests/unit/test_fleet_server.py`
- `CLI-1`: `.venv/bin/pytest -q tests/unit/test_cli.py`
