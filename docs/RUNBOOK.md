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
- Fleet Aggregator snapshot: `GET http://127.0.0.1:8374/api/snapshot` (`factory-dashboard.snapshot.v1`).

## 3. Environment Variables & Security
- `FACTORY_DASHBOARD_BASE_PATH` / `X-Forwarded-Prefix`: subpath prefix for Coder workspace proxy (`/@<owner>/<ws>.main/apps/factory-dashboard`). Ignored for loopback `Host` requests.
- `GC_EXTERNAL_ACCESS_URL` & `FACTORY_DASHBOARD_ALLOWED_HOSTS` & `~/.gc/supervisor.toml`: allowed external `Host` headers. Disallowed hosts receive `421 Misdirected Request` (`application/problem+json`).
- `LITELLM_BASE_URL` / `LITELLM_API_KEY`: read-only `/key/info` budget polling only; secret values are never logged, serialized, or returned in errors.
- `CODER_WORKSPACE_ID`, `CODER_WORKSPACE_NAME`, `CODER_WORKSPACE_OWNER_NAME`: optional metadata populated into `FleetSnapshot.workspace`.
