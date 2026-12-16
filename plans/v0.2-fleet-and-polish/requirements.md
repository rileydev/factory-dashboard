---
schema: gc.build.requirements.v1
workflow:
  id: v0.2-fleet-and-polish
  formula: build-full-factory
methodology:
  pack: gc
  name: factory-v4
producer:
  formula: build-full-factory
  stage: requirements
  attempt: 1
status: approved
trace:
  upstream: []
  coverage: []
---

# factory-dashboard v0.2.0 — UX Polish & Always-On Fleet Mode Requirements

## Problem Statement

`factory-dashboard` v0.1.0 ships a hardened, read-only single-workspace dashboard (`factory-dashboard.snapshot.v1`, 402 passing unit tests, zero third-party runtime dependencies). However, two gaps limit daily operator workflows across multiple Gas City factories:

1. **Single-workspace UX friction:** Operators must manually supply `--repo-slug` / `FACTORY_DASHBOARD_REPO_SLUG` even when `drain-status.json` or `git remote origin` already identifies the repo; `systemd --user` units installed by `--install-systemd` drop Coder workspace identity env vars (`CODER_WORKSPACE_ID`, `CODER_WORKSPACE_NAME`, `CODER_WORKSPACE_OWNER_NAME` / `CODER_WORKSPACE_OWNER`) leaving `WorkspaceIdentity` incomplete; and the initial `/api/snapshot` poll after startup returns `cpu_pct: null` because `CgroupTelemetrySampler` requires two samples to compute a delta, which renders awkwardly in the UI.
2. **No fleet-wide always-on mission control:** Operators running multiple Coder factory workspaces (`factory-dashboard`, `countyzoning`, etc.) must open each workspace app separately and have no single pane of glass showing combined builder utilization, aggregate LiteLLM spend/budget, cross-repo `external-blocker` / `needs-owner` PR alerts, RAM/Swap pressure hotspots, or 1-click drill-down into any factory's logs and `R_lean` reviews from an always-on host (`personal-coder` VM).

## W6H

- **Who:** Software factory operators monitoring 1..N autonomous Gas City factories on Coder + Tailscale.
- **What:** v0.2 UX polish for single-workspace mode plus Phase 2 Always-On Fleet Mode (`--fleet`) providing Coder API + static target discovery, parallel `/api/snapshot` aggregation (`factory-dashboard.fleet.v1`), read-only drill-down proxying (including unbuffered SSE logs), a zero-CDN dark-mode Fleet Mission Control SPA, and `--install-fleet-systemd` unit generation.
- **Where:** `rileydev/factory-dashboard` (`src/factory_dashboard/`, `src/factory_dashboard/static/`, `tests/unit/`), running in single-workspace mode on Coder workspaces (`127.0.0.1:8374`) and in `--fleet` mode on an always-on host VM (`127.0.0.1:8375` behind Tailscale Serve).
- **When:** v0.2.0 release cycle, built via Gas City `gc-factory-drain` v4 with parallel Wave-1 execution.
- **Why:** Eliminate manual config drift in single-workspace installs and give operators a single, secret-safe, always-on mission control view across every active software factory without breaking v0.1.0 compatibility.
- **How:** Stdlib-only Python 3.12+ modules with strictly disjoint file boundaries, frozen shared DTOs on `main`, read-only HTTP/SSE security controls (`421` Host allowlist, `405` on mutations, no-redirect token handling, response header stripping, secret scrubbing), and 100% offline unit/loopback tests.

## User Stories

- **US-1 (Zero-config repo slug):** As an operator starting `factory-dashboard` without `--repo-slug`, I want `repo_slug` inferred automatically from `<state_dir>/drain-status.json` or `git remote get-url origin` so PR feeds and headers work immediately.
- **US-2 (Persistent workspace identity):** As an operator running `factory-dashboard --install-systemd` inside a Coder workspace, I want `CODER_WORKSPACE_ID`, `CODER_WORKSPACE_NAME`, and `CODER_WORKSPACE_OWNER_NAME` / `CODER_WORKSPACE_OWNER` (or fallback inference from `FACTORY_DASHBOARD_BASE_PATH` and hostname) preserved in the systemd unit and `WorkspaceIdentity`.
- **US-3 (Immediate CPU reading & graceful sampling UI):** As an operator loading a freshly started dashboard, I want the server to warm-prime `CgroupTelemetrySampler` on startup and the UI to display `"sampling…"` whenever `cpu_pct` is `null` instead of `"—%"`.
- **US-4 (Always-on fleet discovery):** As an operator hosting Fleet Mode on `personal-coder`, I want running Coder workspaces automatically discovered via Coder's read-only API using a host-local `0600` token file or `CODER_API_TOKEN` env var, plus static `--fleet-targets <json>` support for offline tests and custom fleets.
- **US-5 (Fleet overview & cross-repo alerting):** As an operator, I want a fast, TTL-cached Fleet Overview (`factory-dashboard.fleet.v1`) aggregating factory statuses, active builders, combined LiteLLM spend/budget, all `external-blocker`/`needs-owner` PR alerts across repos, and RAM/Swap pressure hotspots without any single stopped/unreachable workspace failing HTTP 200.
- **US-6 (1-click read-only drill-down):** As an operator in Fleet Mission Control, I want to click any factory card or alert to inspect its live SSE `drain.log` stream and `R_lean` review transcripts in a drawer, or jump straight to its Coder app URL, with zero credentials exposed to my browser.
- **US-7 (Backward-compatible CLI & systemd installer):** As an operator, I want `python3 -m factory_dashboard --fleet` and `--install-fleet-systemd` to manage always-on Fleet Mode cleanly while keeping all existing v0.1.0 single-workspace flags, endpoints, and tests 100% intact.

## Technical Stories

- **TS-1:** Shared frozen v0.2 Fleet DTOs (`FleetTarget`, `FleetBlockerAlert`, `FleetWorkspaceSummary`, `FleetAggregateMetrics`, `FleetOverviewSnapshot`, `FLEET_SCHEMA_VERSION = "factory-dashboard.fleet.v1"`), `validate_workspace_slug`, `parse_coder_base_path`, and optional backward-compatible fleet fields on `DashboardConfig` in `src/factory_dashboard/models.py`.
- **TS-2:** Thread-safe `CgroupTelemetrySampler.prime()` / `warm_prime()` and `TelemetryService.warm_prime()` plus UI `"sampling…"` fallback in `static/app.js`, keeping `CgroupTelemetrySampler.sample()` first-call contract intact for existing tests.
- **TS-3:** Startup warm-priming and `WorkspaceIdentity` fallback resolution (`repo_slug` from `drain.repo_slug`, `owner`/`workspace_name` from `base_path`/hostname) in `src/factory_dashboard/server.py`.
- **TS-4:** `src/factory_dashboard/fleet_discovery.py` implementing symlink-safe `0600` token loading, read-only Coder `/api/v2/workspaces` discovery with non-redirecting `Coder-Session-Token`, static JSON `--fleet-targets` loading, and TTL-cached `FleetDiscoveryService`.
- **TS-5:** `src/factory_dashboard/fleet_aggregator.py` implementing bounded `ThreadPoolExecutor` polling of each workspace's `/api/snapshot`, 5–10s TTL cache, graceful `stopped`/`unavailable` isolation, key-alias deduplicated LiteLLM spend rollups, blocker alert extraction, and RAM/Swap pressure hotspot detection.
- **TS-6:** `src/factory_dashboard/fleet_proxy.py` implementing strict workspace slug validation (`^[a-z0-9][a-z0-9-]{0,63}$`), read-only `GET`/`HEAD` proxying for `/snapshot`, `/reviews`, `/reviews/<bid>`, `/logs`, and unbuffered SSE `/logs/stream`, cross-origin redirect blocking, response auth-header stripping, and secret scrubbing.
- **TS-7:** Zero-CDN dark-mode XSS-safe Fleet Mission Control SPA (`src/factory_dashboard/static/fleet.{html,css,js}`) disjoint from single-workspace `index.html`/`styles.css`/`app.js`.
- **TS-8:** `src/factory_dashboard/fleet_server.py` wiring discovery, aggregator, proxy, and Fleet SPA behind `security.py`'s `421` Host allowlist, `405` read-only enforcement, `SECURITY_HEADERS`, `/api/fleet/overview`, `/api/fleet/events` SSE, and `/api/fleet/<ws>/*` drill-down routes.
- **TS-9:** `src/factory_dashboard/cli.py` integration adding v0.2 UX polish (`repo_slug` auto-inference, workspace identity forwarding in `--install-systemd`) and `--fleet` / `--install-fleet-systemd` / Tailscale Serve instructions without breaking any v0.1.0 CLI tests.

## Behavior Requirements

- **REQ-UX-01 (Repo slug auto-inference):** When `--repo-slug` and `FACTORY_DASHBOARD_REPO_SLUG` are omitted, `cli.resolve_config` infers `repo_slug` first from `<state_dir>/drain-status.json` (`repo_slug` string, symlink-safe) and second from `git -C <repo_dir> remote get-url origin` (parsing SSH `git@github.com:owner/repo(.git)` and HTTPS `https://github.com/owner/repo(.git)` URLs). `server.py` also falls back to `drain.repo_slug` in `WorkspaceIdentity` when `config.repo_slug` is empty.
- **REQ-UX-02 (Workspace identity forwarding & fallback):** `cli.resolve_config` reads `--workspace-id`/`CODER_WORKSPACE_ID`, `--workspace-name`/`CODER_WORKSPACE_NAME`, and `--workspace-owner`/`CODER_WORKSPACE_OWNER_NAME` (falling back to `CODER_WORKSPACE_OWNER`), infers missing `(workspace_owner, workspace_name)` from `base_path` matching `/@<owner>/<ws>[.<agent>]/apps/<slug>`, and forwards non-empty values into `render_systemd_unit` without adding `Environment=` lines when empty or embedding any secrets. `server.py` falls back to `parse_coder_base_path(config.base_path)` and `socket.gethostname()` for `WorkspaceIdentity`.
- **REQ-UX-03 (Telemetry warm-prime & UI sampling state):** `CgroupTelemetrySampler` provides `prime()` (records baseline sample without failing) and `warm_prime(delay_s=..., stop_event=...)` (baseline + non-blocking warm sample on a daemon thread so subsequent `sample()` calls yield a numeric `cpu_pct`, while standalone `CgroupTelemetrySampler().sample()` still returns `cpu_pct=None` on its first call). `DashboardApp` starts non-blocking warm-priming on init and cancels cleanly on shutdown. `static/app.js` renders `"sampling…"` when `t.cpu_pct == null`.
- **REQ-FL-01 (Shared Fleet DTOs & backward compatibility):** `src/factory_dashboard/models.py` defines `FLEET_SCHEMA_VERSION = "factory-dashboard.fleet.v1"`, `WORKSPACE_SLUG_RE`, `validate_workspace_slug`, `parse_coder_base_path`, frozen dataclasses `FleetTarget`, `FleetBlockerAlert`, `FleetWorkspaceSummary`, `FleetAggregateMetrics`, `FleetOverviewSnapshot`, and backward-compatible default fleet fields on `DashboardConfig`. `SNAPSHOT_SCHEMA_VERSION` and all existing DTO fields remain unchanged.
- **REQ-FL-02 (Coder workspace discovery & static targets):** `fleet_discovery.py` loads `CODER_API_TOKEN` from env or a non-symlink `0600` token file (refusing symlinks and group/world-readable files), queries `GET <coder_url>/api/v2/workspaces?q=...` with unredirected `Coder-Session-Token`, resolves each workspace's app URL (`/@<owner>/<ws>.<agent>/apps/<slug>`), supports offline/static `--fleet-targets <json_file>`, filters/classifies running vs non-running workspaces cleanly, and scrubs tokens from all error strings.
- **REQ-FL-03 (Parallel fleet snapshot aggregator):** `fleet_aggregator.py` polls targets concurrently via bounded `ThreadPoolExecutor`, enforces per-target timeout, caches `FleetOverviewSnapshot` for `fleet_cache_ttl_s` (5–10s default 8s), isolates stopped/unreachable/malformed targets as per-workspace `status="stopped"|"unavailable"` without failing the overview, computes aggregate KPIs (factory counts, active builders, open PRs, key-alias deduplicated LiteLLM spend/budget, all `external-blocker`/`needs-owner` PR alerts, RAM/Swap pressure hotspots), and never sends `Coder-Session-Token` to non-Coder origins or redirects.
- **REQ-FL-04 (Hardened read-only fleet drill-down proxy):** `fleet_proxy.py` strictly validates workspace slugs (`^[a-z0-9][a-z0-9-]{0,63}$`, returning `400` on invalid and `404` on unknown), proxies ONLY read-only `GET`/`HEAD` for `/snapshot`, `/reviews`, `/reviews/<bid>` (validating `bid`), `/logs` (sanitized query params), and unbuffered SSE `/logs/stream` (`X-Accel-Buffering: no`, `Last-Event-ID` passthrough), refuses redirects, strips all auth/cookie/hop-by-hop response headers, and scrubs secrets from all errors.
- **REQ-FL-05 (Fleet Mission Control Web UI SPA):** `static/fleet.html`, `static/fleet.css`, and `static/fleet.js` provide a zero-CDN, dark-mode, XSS-safe (`textContent`-only) SPA featuring combined KPIs, cross-repo blocker alert banner, per-factory status cards/table with spend and RAM/Swap meters, 1-click drill-down drawer (live SSE logs + `R_lean` reviews), direct Coder app links (`https://`-validated), SSE live updates (`/api/fleet/events`) with polling fallback, and subpath support (`{{BASE_PATH}}`).
- **REQ-FL-06 (Fleet HTTP/SSE server & security):** `fleet_server.py` exposes `/`, `/static/<name>`, `/api/health`, `/api/fleet/overview`, `/api/fleet/events`, and `/api/fleet/<ws>/{snapshot,reviews,reviews/<bid>,logs,logs/stream}` enforcing `421` Host allowlist, `400` duplicate Host, `405` on mutations, `SECURITY_HEADERS`, shared `max_sse_clients` cap (`503` when full), and prompt shutdown of open SSE streams.
- **REQ-FL-07 (Fleet Mode CLI & systemd installer):** `cli.py` adds `--fleet` (default port `8375` when `--port` omitted), `--coder-url`, `--coder-token-file`, `--coder-workspace-query`, `--coder-app-slug`, `--fleet-targets`, `--fleet-cache-ttl-s`, `--fleet-request-timeout-s`, `--fleet-max-workers`, `--print-fleet-systemd-unit`, `--install-fleet-systemd`, and `--fleet-unit-name` (default `factory-fleet-dashboard.service`), rendering an always-on unit + Tailscale Serve operator instructions while NEVER writing token secrets into unit files and keeping single-workspace mode 100% backward-compatible.
- **REQ-OPS-01 (Non-blocking host deployment rehearsal):** Separate downstream `ops-manual` bead (never blocking any code bead) covers deploying `factory-fleet-dashboard.service` + `tailscale serve` on the `personal-coder` VM, tagging `v0.2.0`, and verifying the live multi-factory fleet view.

## Example Mapping

| Requirement | Concrete Example | Expected Outcome |
|---|---|---|
| `REQ-UX-01` | `cli.resolve_config` with no `--repo-slug`, `drain-status.json` containing `"repo_slug": "rileydev/factory-dashboard"` | `config.repo_slug == "rileydev/factory-dashboard"`; if absent, parses `git@github.com:rileydev/factory-dashboard.git` -> `"rileydev/factory-dashboard"`. |
| `REQ-UX-02` | `CODER_WORKSPACE_OWNER_NAME=harold CODER_WORKSPACE_NAME=factory-dashboard` + `--install-systemd` | Unit passes `--workspace-name factory-dashboard --workspace-owner harold`; when env empty & `--base-path /@harold/foo.main/apps/factory-dashboard`, infers `owner="harold"`, `workspace_name="foo"`. |
| `REQ-UX-03` | Fresh `DashboardApp` with mock cgroup advancing clock; UI receives `cpu_pct: null` | Background warm-prime establishes baseline + warm sample so first snapshot has numeric `cpu_pct`; if `cpu_pct` is still `null`, `app.js` renders `"sampling…"`. |
| `REQ-FL-02` | `--coder-token-file` with permissions `0644` or symlink | Token loader refuses file with clear non-secret error; `0600` regular file loads cleanly and token never appears in any exception or JSON field. |
| `REQ-FL-03` | Fleet with 1 running workspace, 1 stopped workspace, 1 timing-out workspace | `GET /api/fleet/overview` returns HTTP 200 with `running_factories=1`, `stopped_factories=1`, `unavailable_factories=1`, and full alerts/metrics from the healthy workspace. |
| `REQ-FL-04` | `GET /api/fleet/../etc/snapshot` or `POST /api/fleet/ws1/snapshot` or upstream returning `Set-Cookie` / `302` redirect | `400` on invalid slug, `405` on `POST`, redirect refused (`502`), `Set-Cookie`/`Authorization`/`Coder-Session-Token` stripped from proxied response. |
| `REQ-FL-05` | Malicious PR title `<img src=x onerror=alert(1)>` in fleet overview | Rendered strictly via `textContent`; zero unsafe DOM sinks exist in `fleet.{html,css,js}`. |
| `REQ-FL-06` | Request with disallowed `Host: evil.example` to `FleetDashboardServer` | Returns `421 Misdirected Request` (`application/problem+json`) with `SECURITY_HEADERS`. |

## Acceptance Criteria

1. All 402 existing v0.1.0 unit tests continue to pass without breaking `factory-dashboard.snapshot.v1` or existing CLI/server behavior.
2. Every requirement `REQ-UX-01` through `REQ-FL-07` is covered by dedicated offline unit/loopback tests under `tests/unit/` with zero external network or live Coder dependencies.
3. Zero third-party runtime dependencies added (`pyproject.toml` untouched; stdlib-only Python 3.12+).
4. `ruff check src tests`, `ruff format --check src tests`, `pyright --project pyproject.toml`, and `pytest -q --cov=factory_dashboard --cov-fail-under=80` all pass cleanly.
5. Security invariants verified by tests: `CODER_API_TOKEN` and `LITELLM_API_KEY` never appear in logs, error responses, serialized snapshots, or rendered systemd units; `421` Host allowlist, `405` read-only enforcement, slug validation, redirect refusal, header stripping, and zero-XSS DOM rules all pass.
6. Live host deployment on `personal-coder` VM (`REQ-OPS-01`) is isolated in a non-blocking downstream `ops-manual` bead per `/gc-factory-planning`.

## Out Of Scope

- Mutating factory actions (pausing/restarting drains, closing PRs, merging PRs, writing to Beads) from the dashboard or fleet UI — dashboard remains strictly read-only.
- Placing `CODER_API_TOKEN` inside agent workspaces or forwarding any auth token to browsers.
- Modifying `pyproject.toml`, `.github/workflows/`, `.mergify.yml`, or local `coder-templates` files within automated factory code beads.
- Bundling third-party frontend frameworks, npm build chains, or external CDN assets.

## Open Questions

None — all design contracts, schemas, security boundaries, and deployment targets are resolved for v0.2.0.
