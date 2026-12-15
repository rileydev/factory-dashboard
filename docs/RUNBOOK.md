# Project Operator Runbook

> Maintained automatically by Gas City's triggered `docs-sync` stage (`gpt-6.2-sol:medium`) whenever operational scripts, migrations, API routes, or environment variables change (configured in `docs/docs-map.yml`).

## 1. Local Setup & Verification
- CI runs exclusively on AWS RunsOn (`.github/workflows/ci.yml`) — zero bare `ubuntu-*` runners.
- Pull requests on `^(rileydev|hta)/` with the `merge-queue` label land automatically via Mergify's serial queue (`.mergify.yml`).

## 2. Environment Variables & Secrets
- Managed in Doppler (`prd_coder_workspace`) and injected into the Coder workspace at boot.
- Document project-specific environment variables below as they are added.

## 3. Migrations & Operational Scripts
- Document database migrations, scheduled jobs, and operational CLI commands below as they are added.
