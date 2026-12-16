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

## 4. Analytics engine

- The engine reads up to the newest 16 MiB of `drain-runs.jsonl` by default and skips malformed lines. A missing or unreadable file produces an empty run set. Snapshots are cached for 30 seconds by default.
- The engine runs `bd list --all --json` to join current titles, statuses, and epic or convoy membership. If Beads is unavailable, task rollups use recorded data and a merge SHA supplies a fallback `closed` status. Epic rollups cover linked tasks with recorded runs.
- `exact` means every run has `exact_cost_usd`. In `concurrency_weighted` mode, runs with exact cost retain it. For other runs, the engine averages `1 / concurrent runs` over the attempt interval, from end time minus `wall_s` to end time, and multiplies raw cost by that weight. Runs without a usable interval retain their raw cost. `empty` means there are no usable run records.
- Wall time sums attempt durations. Runs are assigned to UTC buckets by end time. The 48 hourly, 30 daily, and 12 monthly buckets include the current period and are zero-filled when no runs are recorded. If LiteLLM spend is supplied to the engine, unattributed spend is the positive difference between that spend and total attributed cost, or zero when attribution meets or exceeds it.
- The engine supports CSV views `tasks`, `epics`, `hourly`, `daily`, and `monthly`. In addition to redaction, CSV text cells that begin with `=`, `+`, `-`, `@`, a tab, or a carriage return receive a leading apostrophe.

## 5. Single-factory analytics and telemetry

- **Tasks (Beads)** groups attempts by bead and shows status, attempt count, total wall time, and attributed cost. Click a row or focus it and press Enter to see individual attempts, including PR links and failure reasons when available. Select **raw attempts** to switch to the recent-runs table.
- **Cost & Wall-Clock Analytics** shows attributed cost, raw cost, unattributed spend, summed wall time, and attribution mode. Choose **By Task**, **By Epic**, **Hourly**, **Daily**, or **Monthly** to change the attributed-cost SVG chart and corresponding table. **Export CSV** downloads the selected view through the dashboard's base path.
- **Disk** shows a usage bar per reported mount with used and free space. A mount is marked **low disk** when it reaches the default 85% usage threshold or has less than 5 GB free. **History** shows CPU, RAM, swap, and maximum disk usage across reported mounts as sparklines.

`GET /api/analytics` returns the local factory's analytics as JSON. If collection fails, the response is HTTP 200 with `available: false` and an error message. The dashboard reads `drain-runs.jsonl` from its state directory and uses LiteLLM spend when budget data is available.

`GET /api/analytics.csv?view=tasks` downloads `analytics-tasks.csv` as UTF-8 CSV. The `view` parameter accepts `tasks`, `epics`, `hourly`, `daily`, and `monthly`, and defaults to `tasks` when omitted. A blank or unsupported view returns HTTP 400 with the problem type `invalid_view`. Both endpoints support `HEAD`. When calling them through the Coder proxy, prepend the dashboard's base path.
