# factory-dashboard

Read-only, stdlib-only Python 3.12+ live dashboard and Fleet Aggregator snapshot server for Gas City (`gc-factory-drain` v4) workspaces.

## Architecture

- **Zero runtime dependencies**: pure Python 3.12+ standard library (`ThreadingHTTPServer`, `json`, `urllib`, `dataclasses`, `tomllib`) plus a zero-build dark-mode static web UI.
- **Loopback + Coder subpath native**: binds `127.0.0.1:8374`, enforces a DNS-rebinding `Host` allowlist (`~/.gc/supervisor.toml` + `GC_EXTERNAL_ACCESS_URL` + `FACTORY_DASHBOARD_ALLOWED_HOSTS`, returning `421 Misdirected Request`), and serves identically at `/` and `/@<owner>/<workspace>.main/apps/factory-dashboard/`.
- **Panels 1–5**:
  1. Live worker & `gc-factory-drain` v4 state (`drain-status.json`, `drain-attempted.json`, `draft-polish-state.json`, `drain-runs.jsonl`, `drain.pause`, `drain.lock`).
  2. Open `hta/gc/*` PR shepherd queue, CI/Mergify status, and persisted `R_lean` Chair 1 / Chair 2 review transcripts (`reviews/<bead>/`).
  3. Beads backlog counts, read-only LiteLLM budget telemetry (never exposing secrets), and cgroup v2 CPU/RAM/swap telemetry.
  4. Unbuffered SSE live `drain.log` stream with severity/bead filtering and byte-offset resume.
  5. Phase-2 Fleet Aggregator JSON contract (`GET /api/snapshot`, `factory-dashboard.snapshot.v1`).

## Cost and wall-clock analytics

The v0.3 analytics engine reads `drain-runs.jsonl` and joins live Beads titles, statuses, and epic or convoy membership when available. It rolls up attempts, wall time, and raw and attributed costs by task, epic, and UTC hour, day, or month. Attribution uses exact per-run cost when recorded and estimates the rest based on how many runs overlapped. Wall time sums attempt durations, including overlapping attempts.

The engine can export task, epic, hourly, daily, and monthly rollups as CSV. See the operator runbook for input limits and redaction behavior. [Operator runbook](docs/RUNBOOK.md#4-analytics-engine)

## Telemetry configuration

- `--disk-warn-pct` sets the disk usage warning threshold (default 85%).
- `--history-max-samples` sets the telemetry history ring buffer capacity (default 360 samples).
- `--analytics-cache-ttl-s` sets the single-factory analytics cache lifetime (default 15 seconds). Use `0` to rebuild on every snapshot request.
- `--no-host-telemetry` disables the fleet host VM sampler, which is enabled by default.

Use `factory-dashboard --dry-run` to inspect the resolved settings under `telemetry`. See the runbook for environment variables, valid ranges, and systemd configuration. [Telemetry and analytics settings](docs/RUNBOOK.md#telemetry-and-analytics-settings)

## Outcomes Mission Control

Select **Outcomes** on a workspace dashboard or in Fleet Mission Control to see the rolling 30-day scorecard and the **Outcomes & Flow**, **Autonomy & Quality**, **Economics & Mix**, and **Governance** tabs. Fleet shows how many workspaces are reporting, and **Governance** lists coverage by workspace and provides CSV downloads.

The workspace serves JSON at `/api/outcomes` and CSV at `/api/outcomes.csv`. Fleet serves `/api/fleet/outcomes` and `/api/fleet/outcomes.csv`. Both CSV endpoints accept `view=outcomes`, `view=convoys`, or `view=scorecard`. [Outcomes endpoints and troubleshooting](docs/RUNBOOK.md#6-outcomes-mission-control)

## Local Setup & Verification

```bash
bash .gc/setup-env.sh
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
.venv/bin/pyright --project pyproject.toml
.venv/bin/pytest -q --cov=factory_dashboard --cov-fail-under=80
```
