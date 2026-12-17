# factory-dashboard Operator Runbook

> Maintained automatically by Gas City's triggered `docs-sync` stage (`gpt-6.2-sol:medium`) whenever `src/factory_dashboard/cli.py` or `src/factory_dashboard/server.py` change (configured in `docs/docs-map.yml`).

## 1. Local Setup & Verification
- Bootstrap `.venv` and dev tools (`ruff`, `pyright`, `pytest`, `pytest-cov`):
  ```bash
  bash .gc/setup-env.sh
  ```
- CI runs exclusively on AWS RunsOn (`.github/workflows/ci.yml`) — zero bare `ubuntu-*` runners.
- Pull requests on `^(rileydev|hta)/` with the `merge-queue` label land automatically via Mergify's serial queue (`.mergify.yml`) once both `Enforce AWS RunsOn CI policy` and `Python CI (lint, typecheck, tests)` pass.

## 2. Running the Dashboard
- Default bind: `127.0.0.1:8374` (`python3 -m factory_dashboard --port 8374` or `factory-dashboard --port 8374`).
- Systemd user unit: `factory-dashboard --install-systemd` writes `~/.config/systemd/user/factory-dashboard.service`.
- Health check: `GET http://127.0.0.1:8374/api/health`.
- Fleet Aggregator snapshot at `GET http://127.0.0.1:8374/api/snapshot` (`factory-dashboard.snapshot.v1`) includes the local factory's analytics under `analytics`.

## 3. Environment Variables & Security
- `FACTORY_DASHBOARD_BASE_PATH` / `X-Forwarded-Prefix`: subpath prefix for Coder workspace proxy (`/@<owner>/<ws>.main/apps/factory-dashboard`). Ignored for loopback `Host` requests.
- `GC_EXTERNAL_ACCESS_URL` & `FACTORY_DASHBOARD_ALLOWED_HOSTS` & `~/.gc/supervisor.toml`: allowed external `Host` headers. Disallowed hosts receive `421 Misdirected Request` (`application/problem+json`).
- `LITELLM_BASE_URL` and `LITELLM_API_KEY` configure read-only `/key/info` budget polling.
- The analytics engine redacts all nonempty values of `CODER_API_TOKEN`, `LITELLM_API_KEY`, and `GITHUB_TOKEN` as well as recognized token formats. Redaction covers CSV text cells, task and epic titles, attempt failure reasons, and analytics build errors.
- `CODER_WORKSPACE_ID`, `CODER_WORKSPACE_NAME`, `CODER_WORKSPACE_OWNER_NAME`: optional metadata populated into `FleetSnapshot.workspace`.

### Telemetry and analytics settings

Each numeric setting uses the CLI flag first, then the nonempty environment variable, then the default. The CLI rejects invalid values, including non-finite numbers, before starting the server or generating a unit.

| CLI flag | Environment variable | Default | Valid values and effect |
| --- | --- | --- | --- |
| `--disk-warn-pct` | `FACTORY_DASHBOARD_DISK_WARN_PCT` | `85.0` | Finite percentage greater than `0` and at most `100`. Sets the low-disk usage threshold for the single-factory workspace sampler and the fleet host sampler. |
| `--history-max-samples` | `FACTORY_DASHBOARD_HISTORY_MAX_SAMPLES` | `360` | Integer from `1` to `100000`, inclusive. Caps the number of retained samples in the single-factory workspace and fleet host history ring buffers. |
| `--analytics-cache-ttl-s` | `FACTORY_DASHBOARD_ANALYTICS_CACHE_TTL_S` | `15.0` | Finite number of seconds greater than or equal to `0`. Applies to single-factory analytics. At `0`, each snapshot request rebuilds the analytics. |

Fleet host VM sampling is enabled by default. Pass `--no-host-telemetry` with `--fleet` when running the fleet dashboard directly. The toggle is CLI-only.

```bash
FACTORY_DASHBOARD_DISK_WARN_PCT=90 factory-dashboard --dry-run \
  --history-max-samples 720 --analytics-cache-ttl-s 0
```

The dry-run JSON reports `disk_warn_pct`, `history_max_samples`, `analytics_cache_ttl_s`, and `host_telemetry` under `telemetry`.

Both the single-factory (`--print-systemd-unit` or `--install-systemd`) and fleet (`--print-fleet-systemd-unit` or `--install-fleet-systemd`) unit commands put the three resolved numeric settings in `ExecStart` as flags. Pass `--no-host-telemetry` when generating or installing the fleet unit to persist the toggle. To change an installed unit's settings, reinstall it with the desired flags or environment values and restart the user service. Environment variables resolved when generating the unit become explicit flags that take precedence over the service's runtime environment.

## 4. Analytics engine

- The engine reads up to the newest 16 MiB of `drain-runs.jsonl` by default and skips malformed lines. A missing or unreadable file produces an empty run set. The single-factory CLI defaults to caching analytics snapshots for 15 seconds. `AnalyticsEngine` defaults to 30 seconds when instantiated directly without a TTL.
- The engine runs `bd list --all --json` to join current titles, statuses, and epic or convoy membership. If Beads is unavailable, task rollups use recorded data and a merge SHA supplies a fallback `closed` status. Epic rollups cover linked tasks with recorded runs.
- `exact` means every run has `exact_cost_usd`. In `concurrency_weighted` mode, runs with exact cost retain it. For other runs, the engine averages `1 / concurrent runs` over the attempt interval, from end time minus `wall_s` to end time, and multiplies raw cost by that weight. Runs without a usable interval retain their raw cost. `empty` means there are no usable run records.
- Wall time sums attempt durations. Runs are assigned to UTC buckets by end time. The 48 hourly, 30 daily, and 12 monthly buckets include the current period and are zero-filled when no runs are recorded. If LiteLLM spend is supplied to the engine, unattributed spend is the positive difference between that spend and total attributed cost, or zero when attribution meets or exceeds it.
- The engine supports CSV views `tasks`, `epics`, `hourly`, `daily`, and `monthly`. In addition to redaction, CSV text cells that begin with `=`, `+`, `-`, `@`, a tab, or a carriage return receive a leading apostrophe.

## 5. Single-factory analytics and telemetry

- **Tasks (Beads)** groups attempts by bead and shows status, attempt count, total wall time, and attributed cost. Click a row or focus it and press Enter to see individual attempts, including PR links and failure reasons when available. Select **raw attempts** to switch to the recent-runs table.
- **Cost & Wall-Clock Analytics** shows attributed cost, raw cost, unattributed spend, summed wall time, and attribution mode. Choose **By Task**, **By Epic**, **Hourly**, **Daily**, or **Monthly** to change the attributed-cost SVG chart and corresponding table. **Export CSV** downloads the selected view through the dashboard's base path.
- **Disk** shows a usage bar per reported mount with used and free space. A mount is marked **low disk** when usage reaches `--disk-warn-pct` (85% by default) or free space falls below 5 GB. **History** shows CPU, RAM, swap, and maximum disk usage across reported mounts as sparklines.

`GET /api/analytics` returns the local factory's analytics as JSON. If collection fails, the response is HTTP 200 with `available: false` and an error message. The dashboard reads `drain-runs.jsonl` from its state directory and uses LiteLLM spend when budget data is available.

`GET /api/analytics.csv?view=tasks` downloads `analytics-tasks.csv` as UTF-8 CSV. The `view` parameter accepts `tasks`, `epics`, `hourly`, `daily`, and `monthly`, and defaults to `tasks` when omitted. A blank or unsupported view returns HTTP 400 with the problem type `invalid_view`. Both endpoints support `HEAD`. When calling them through the Coder proxy, prepend the dashboard's base path.

## 6. Outcomes Mission Control

Select **Outcomes** on the workspace or Fleet dashboard. The UI refreshes every 15 seconds while the panel is open.

- **Outcomes & Flow** shows stage timings, live queue aging, utilization and starvation history, and convoy delivery and forecasts.
- **Autonomy & Quality** shows the autonomy ladder, steering and reviewer metrics, wave babysitting, and quality and survival cohorts. Fleet adds the **Autonomy × Quality matrix** by repository and wave, with 30-day PR survival and steering actions per shipped outcome.
- **Economics & Mix** shows direct costs, estimated hours saved, spend yield, and investment mix for the combined, agent, and human cohorts. Fleet adds the **Maintenance erosion** chart and **Treadmill Alert**.
- **Governance** shows policy checks and CSV downloads. Fleet adds **Ranked recoverable waste**, the **Intervention stratified ROI ledger**, repository policy checks, and workspace coverage.

| Scope | JSON | CSV |
| --- | --- | --- |
| Workspace | `GET /api/outcomes` | `GET /api/outcomes.csv` |
| Fleet | `GET /api/fleet/outcomes` | `GET /api/fleet/outcomes.csv` |

All four routes support `HEAD`. Prepend the dashboard's base path when calling through a Coder proxy. The JSON schema is `factory-outcomes.v1` and reports a rolling 30-day window alongside live queue and capacity signals. CSV downloads are UTF-8 and escape text that spreadsheets could interpret as formulas. The `view` parameter defaults to `outcomes` and also accepts `convoys` and `scorecard`. Blank, repeated, or unsupported `view` values return HTTP 400 with problem type `invalid_view`. Fleet outcomes and convoy CSVs include a `workspace_slug` column.

Set `HOST_MONTHLY_COST_USD` or `--host-monthly-cost-usd` to the monthly infrastructure cost allocated to this workspace. The dashboard divides the monthly price by 730 hours and uses recorded run time within the 30-day window to estimate used and idle costs. On a shared host, supply each workspace's share of the monthly price. With no price configured, used and idle infrastructure costs are unavailable. An explicit zero reports $0 for both.

Workspace JSON and CSV share a 10-second cache. When the workspace JSON exceeds the 2 MiB response budget, the server trims detail and sets `details_truncated`. Use the workspace CSV to retrieve the outcome or convoy rows before JSON trimming. Fleet polls workspace JSON on demand, so those omissions also affect Fleet detail exports. Its Outcomes cache uses `--fleet-cache-ttl-s` (8 seconds by default) and refreshes independently of the overview stream.

If Fleet coverage is incomplete, start with the workspace matrix. `stopped` workspaces are skipped. `unsupported` indicates the workspace returned HTTP 404 or 501 or reported a different schema version. `unavailable` covers fetch or collection failures. Check `/api/outcomes` directly on a running workspace to distinguish an endpoint problem from a Fleet polling problem. Inspect `error` and `discovery_error` in JSON even when HTTP returns 200. Fleet returns an error when reporting workspaces disagree on `window_days`. Some aggregate percentiles are unavailable when Fleet lacks the underlying observations.

For Governance isolation checks, the audit looks for `HINDSIGHT_DISABLED=1` and `HTA_JEV_GATES_ENABLED=off` across the city configuration, drain service configuration, and dashboard process environment. A missing reading appears as a dash. The Outcomes routes redact the configured `GH_TOKEN` value from JSON keys and values and from CSV data when it is present in the serving process environment.

### Fleet history and diagnostics

Set `--outcomes-db` or `FACTORY_DASHBOARD_OUTCOMES_DB` on Fleet to a persistent SQLite warehouse path. The views combine live evidence with warehouse outcomes, waste events, deployment records, and Git quality reports. If the historical read fails, inspect `warehouse_error` in the JSON and check the warehouse path and Fleet service permissions. The response can still contain live evidence. For mature quality and ROI evidence, run `python -m factory_dashboard.fleet_git_audit --state-dir <audit-state-dir> --outcomes-db <fleet-db> --repo <owner/repo>` against the same database. Repeat `--repo` for each repository and add `--once` for a single pass.

The Fleet Outcomes JSON includes these views. `GET /api/fleet/insights` and `GET /api/fleet/interventions` return the ranked waste and intervention ledger respectively. Both routes support `HEAD` and use the same base path as the Fleet Outcomes route. Set `--human-hourly-rate` or `FACTORY_DASHBOARD_HUMAN_HOURLY_RATE` on Fleet to price human steering and time savings. The default is $150 per hour.

**Maintenance erosion** plots daily trailing 14-day shares for product maintenance (bug fixes and keep-the-lights-on work) and factory internal tax. A warning fires when product maintenance exceeds 45% in both of the last two seven-day periods or rises by at least 10 percentage points week over week. A critical alert fires when maintenance and rework account for at least 70% of the increase in output between the two 14-day periods, or when maintenance and steering exceed 60% of measured human time. Check the priced shipment count when reading the shares.

**Ranked recoverable waste** uses the last 30 days of recurring chair disagreement, draft-polish churn, harness exceptions, visual flakes, and human `/retry` events. Open the available PR, Bead, or transcript links to inspect examples. Monthly estimates use observed cash and priced steering time. Retry dwell is shown as elapsed time. Clusters can share costs, so adding their estimates can double-count spend.

**Intervention stratified ROI ledger** uses successful, non-transient GitHub deployments with a `pack_sha` or `effective_config_sha`. The deployment payload can set `repo_scope` to `owner/repo` or `*` for Fleet-wide scope. The ledger compares attested factory shipments within matched repository, lane, and complexity strata, using up to 14 days on either side of the deployment. Each repository's adjacent deployments bound its own window and monthly savings estimate. Cost estimates need at least three priced outcomes per side in each usable stratum, with at least ten per side overall. Quality and autonomy also use matched outcomes without prices. An explicit gate or test-integrity failure counts on any attested post-deployment shipment in its repository's window. Expand an intervention to see its strata and verdict reason.

- `PENDING` means the post-deployment window and its 30-day quality maturity are still in progress.
- `INCONCLUSIVE` means the mature comparison has insufficient matched outcomes or evidence, or the confidence intervals did not establish savings and quality non-regression.
- `FALSE_ECONOMY_REJECT` means quality, autonomy, or required gate integrity regressed.
- `ACCEPTED` means the 95% confidence interval supports positive savings and the quality and autonomy checks passed. Rolling back a repository removes its contribution to **Verified Monthly Savings**. When configured, the Fleet warehouse retains mature verdicts, estimates, confidence intervals, and per-repository contributions after shipment evidence expires.

The repository policy matrix shows **Unavailable** when it lacks enough evidence for a check. The state artifact secret audit reports counts only. Workspace `secret_audit.complete` indicates whether the bounded scan completed, and Fleet combines available workspace findings with its own host scan under `secret_audit.fleet_violations`.
