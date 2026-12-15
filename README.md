# HTA Software Factory Project Starter

Template repository seeded by `scripts/new-project --template-repo rileydev/hta-factory-starter`.

Included defaults:
- **AWS RunsOn CI** (`.github/workflows/ci.yml`) — zero GitHub-hosted Action minutes; rejects bare `ubuntu-*`/`macos-*`/`windows-*` runners.
- **Mergify Serial Merge Queue** (`.mergify.yml`) — auto-merges green PRs on `^(rileydev|hta)/` branches carrying the `merge-queue` label.
- **Triggered `docs-sync` Runbook Scaffolding** (`docs/docs-map.yml` + `docs/RUNBOOK.md`) — keeps project docs and operator runbooks automatically synced via Gas City (`gpt-6.2-sol:medium`) whenever migrations, scripts, API routes, or environment variables change.
