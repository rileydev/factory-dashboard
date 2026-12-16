"""Shared typed dataclasses and serialization helpers for factory-dashboard."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

SNAPSHOT_SCHEMA_VERSION = "factory-dashboard.snapshot.v1"
FLEET_SCHEMA_VERSION = "factory-dashboard.fleet.v1"
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024

WORKSPACE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_CODER_BASE_PATH_RE = re.compile(
    r"^/@([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+?)(?:\.[A-Za-z0-9._-]+)?/apps/[^/?#]+/?$"
)


def utc_now() -> str:
    """Return the current UTC timestamp in ISO-8601 Zulu format."""
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_workspace_slug(slug: str) -> str:
    """Validate a workspace slug against ``^[a-z0-9][a-z0-9-]{0,63}$``."""
    if not isinstance(slug, str) or WORKSPACE_SLUG_RE.fullmatch(slug) is None:
        raise ValueError(f"invalid workspace slug: {slug!r}")
    return slug


def parse_coder_base_path(base_path: str) -> tuple[str, str]:
    """Extract ``(owner, workspace_name)`` from a Coder app subpath, or ``("", "")``."""
    if not isinstance(base_path, str):
        return ("", "")
    match = _CODER_BASE_PATH_RE.fullmatch(base_path)
    if match is None:
        return ("", "")
    return (match.group(1), match.group(2))


def to_plain(obj: Any) -> Any:
    """Recursively convert dataclasses, Paths, and collections to JSON-safe primitives."""
    if is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_plain(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (tuple, list)):
        return [to_plain(x) for x in obj]
    if isinstance(obj, frozenset):
        return sorted(to_plain(x) for x in obj)
    if isinstance(obj, dict):
        return {str(k): to_plain(v) for k, v in obj.items()}
    return obj


def _default_state_dir() -> Path:
    return Path.home() / ".local/state/gc-city"


def _default_supervisor_toml() -> Path:
    return Path.home() / ".gc/supervisor.toml"


class _Serializable:
    def to_dict(self) -> dict[str, Any]:
        return to_plain(self)


@dataclass(frozen=True)
class DashboardConfig(_Serializable):
    host: str = "127.0.0.1"
    port: int = 8374
    state_dir: Path = field(default_factory=_default_state_dir)
    repo_dir: Path = Path(".")
    repo_slug: str = ""
    beads_dir: Path | None = None
    branch_prefix: str = "hta/gc"
    supervisor_toml: Path = field(default_factory=_default_supervisor_toml)
    base_path: str = ""
    allowed_hosts: tuple[str, ...] = ()
    external_access_url: str = ""
    workspace_id: str = ""
    workspace_name: str = ""
    workspace_owner: str = ""
    pr_cache_ttl_s: float = 15.0
    beads_cache_ttl_s: float = 20.0
    budget_cache_ttl_s: float = 30.0
    sse_poll_interval_s: float = 1.0
    max_sse_clients: int = 16
    advisory_status_contexts: tuple[str, ...] = ("vercel",)
    fleet_mode: bool = False
    coder_url: str = ""
    coder_token_file: Path | None = None
    coder_workspace_query: str = ""
    coder_app_slug: str = "factory-dashboard"
    fleet_targets_file: Path | None = None
    fleet_cache_ttl_s: float = 8.0
    fleet_request_timeout_s: float = 5.0
    fleet_max_workers: int = 8


@dataclass(frozen=True)
class HttpSecurityPolicy(_Serializable):
    allowed_hosts: frozenset[str] = frozenset()
    configured_base_path: str = ""


# --- Panel 1: Live Worker & Drain State ---
@dataclass(frozen=True)
class WorkerSlot(_Serializable):
    worker_id: str
    state: str
    bead_id: str = ""
    lane: str = ""
    model: str = ""  # explicit or inferred A4_GC_Optimal model from (lane, state)
    ts_utc: str = ""
    elapsed_s: float | None = None
    pr_number: int | None = None
    avail_mem_mb: float | None = None


@dataclass(frozen=True)
class ShepherdPR(_Serializable):
    bead_id: str
    state: str
    pr_number: int
    pr_url: str = ""
    head_sha: str = ""
    lane: str = ""
    adopted: bool = False
    ts_utc: str = ""
    elapsed_s: float | None = None


@dataclass(frozen=True)
class AttemptedBead(_Serializable):
    bead_id: str
    outcome: str
    ts_utc: str = ""
    detail: str = ""
    pr_url: str = ""


@dataclass(frozen=True)
class DraftPolishEntry(_Serializable):
    key: str
    pr_number: int
    bead_id: str
    passes: int = 0
    last_status: str = ""
    last_polish_utc: str = ""
    last_retry_ts_utc: str = ""
    last_retry_id: str = ""
    last_gh_ts_utc: str = ""
    head_sha: str = ""
    updated_utc: str = ""


@dataclass(frozen=True)
class RunRecord(_Serializable):
    ts_utc: str
    bead_id: str
    title: str
    status: str
    outcome: str
    lane: str = ""
    cost_usd: float = 0.0
    wall_s: float = 0.0
    pr_url: str = ""
    merge_sha: str = ""
    docs_sync: str = ""
    is_resume: bool = False
    failure_reason: str = ""


@dataclass(frozen=True)
class DrainMetrics(_Serializable):
    total_runs: int = 0
    merged_count: int = 0
    draft_count: int = 0
    failed_count: int = 0
    abstained_count: int = 0
    merge_rate: float | None = None
    total_cost_usd: float = 0.0
    median_wall_s: float | None = None
    by_lane: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class DrainSnapshot(_Serializable):
    available: bool = False
    state: str = "missing"
    stop_reason: str = ""
    updated_utc: str = ""
    stale: bool = False
    paused: bool = False
    lock_pid: int | None = None
    lock_alive: bool = False
    repo_slug: str = ""
    workers_configured: int = 0
    shepherd_workers: int = 0
    min_avail_mem_mb: int = 0
    beads_claimed: int = 0
    beads_merged: int = 0
    beads_drafted: int = 0
    beads_abstained: int = 0
    beads_failed: int = 0
    consecutive_failures: int = 0
    active_beads: tuple[str, ...] = ()
    active_migrations: tuple[str, ...] = ()
    active_workers: tuple[WorkerSlot, ...] = ()
    active_shepherd_prs: tuple[ShepherdPR, ...] = ()
    attempted: tuple[AttemptedBead, ...] = ()
    draft_polish: tuple[DraftPolishEntry, ...] = ()
    recent_runs: tuple[RunRecord, ...] = ()
    metrics: DrainMetrics = field(default_factory=DrainMetrics)
    error: str = ""


# --- Panel 2: PR Shepherd, Drafts & Reviews ---
@dataclass(frozen=True)
class CheckStatus(_Serializable):
    name: str
    status: str
    conclusion: str = ""
    advisory: bool = False


@dataclass(frozen=True)
class ReviewSummary(_Serializable):
    bead_id: str
    round_num: int
    chair: str
    verdict: str
    ts_utc: str = ""
    p0_count: int = 0
    p1_count: int = 0
    p2_count: int = 0
    filename: str = ""


@dataclass(frozen=True)
class ReviewArtifact(_Serializable):
    summary: ReviewSummary
    body_md: str


@dataclass(frozen=True)
class FactoryPR(_Serializable):
    number: int
    bead_id: str
    title: str
    url: str
    branch: str
    head_sha: str = ""
    is_draft: bool = False
    labels: tuple[str, ...] = ()
    ci_state: str = "none"  # passed|pending|failed|none
    checks: tuple[CheckStatus, ...] = ()
    mergify_state: str = "none"  # checking|queued|dequeued|eligible|none
    merge_state_status: str = ""
    has_external_blocker: bool = False
    has_needs_owner: bool = False
    shepherd_state: str = ""
    draft_polish_passes: int = 0
    draft_polish_status: str = ""
    reviews: tuple[ReviewSummary, ...] = ()
    updated_at: str = ""


@dataclass(frozen=True)
class PRFeedSnapshot(_Serializable):
    available: bool = False
    repo_slug: str = ""
    prs: tuple[FactoryPR, ...] = ()
    review_index: dict[str, tuple[ReviewSummary, ...]] = field(default_factory=dict)
    checked_utc: str = ""
    error: str = ""


# --- Panel 3: Backlog, Budget & Cgroup Telemetry ---
@dataclass(frozen=True)
class BeadsBacklog(_Serializable):
    available: bool = False
    source: str = "unavailable"  # local|prod_beads_dir|unavailable
    ready: int = 0
    factory_ready: int = 0
    in_progress: int = 0
    blocked: int = 0
    closed: int = 0
    total: int = 0
    checked_utc: str = ""
    error: str = ""


@dataclass(frozen=True)
class BudgetSnapshot(_Serializable):
    available: bool = False
    key_alias: str = ""
    spend_usd: float | None = None
    max_budget_usd: float | None = None
    remaining_usd: float | None = None
    utilization_pct: float | None = None
    budget_reset_at: str = ""
    checked_utc: str = ""
    error: str = ""  # MUST NEVER contain LITELLM_API_KEY


@dataclass(frozen=True)
class DiskMountMetrics(_Serializable):
    mount: str
    used_gb: float | None = None
    free_gb: float | None = None
    total_gb: float | None = None
    used_pct: float | None = None
    low_disk: bool = False


@dataclass(frozen=True)
class TelemetrySample(_Serializable):
    ts_utc: str
    cpu_pct: float | None = None
    mem_pct: float | None = None
    swap_pct: float | None = None
    disk_used_pct: float | None = None


@dataclass(frozen=True)
class SystemTelemetry(_Serializable):
    available: bool = False
    cpu_quota_cores: float | None = None
    cpu_pct: float | None = None
    cpu_nr_throttled: int | None = None
    cpu_throttled_usec: int | None = None
    mem_limit_mb: float | None = None
    mem_used_mb: float | None = None
    mem_avail_mb: float | None = None
    mem_pct: float | None = None
    swap_limit_mb: float | None = None
    swap_used_mb: float | None = None
    swap_pct: float | None = None
    checked_utc: str = ""
    error: str = ""
    disks: tuple[DiskMountMetrics, ...] = ()
    disk_pressure: bool = False
    history: tuple[TelemetrySample, ...] = ()
    shared_disk_mounts: dict[str, str] = field(default_factory=dict)
    workspace_disk_path: str = ""


@dataclass(frozen=True)
class HostTelemetrySnapshot(_Serializable):
    available: bool = False
    hostname: str = ""
    cpu_pct: float | None = None
    mem_used_mb: float | None = None
    mem_limit_mb: float | None = None
    mem_pct: float | None = None
    swap_pct: float | None = None
    disks: tuple[DiskMountMetrics, ...] = ()
    disk_pressure: bool = False
    history: tuple[TelemetrySample, ...] = ()
    checked_utc: str = ""
    error: str = ""


# --- Analytics (v0.3) ---
@dataclass(frozen=True)
class TaskAttemptSummary(_Serializable):
    ts_utc: str
    outcome: str
    status: str
    lane: str
    wall_s: float
    raw_cost_usd: float
    attributed_cost_usd: float
    is_resume: bool = False
    pr_url: str = ""
    merge_sha: str = ""
    failure_reason: str = ""


@dataclass(frozen=True)
class TaskCostRollup(_Serializable):
    bead_id: str
    title: str
    live_status: str
    epic_id: str = ""
    epic_title: str = ""
    lane: str = ""
    attempts: int = 0
    merged: bool = False
    first_try_merged: bool = False
    total_wall_s: float = 0.0
    raw_cost_usd: float = 0.0
    attributed_cost_usd: float = 0.0
    pr_url: str = ""
    merge_sha: str = ""
    first_ts_utc: str = ""
    last_ts_utc: str = ""
    runs: tuple[TaskAttemptSummary, ...] = ()
    project_slug: str = ""
    has_merge_evidence: bool = False


@dataclass(frozen=True)
class EpicCostRollup(_Serializable):
    epic_id: str
    title: str
    status: str = ""
    total_tasks: int = 0
    merged_tasks: int = 0
    total_attempts: int = 0
    total_wall_s: float = 0.0
    raw_cost_usd: float = 0.0
    attributed_cost_usd: float = 0.0
    cost_per_merged_task_usd: float | None = None
    project_slug: str = ""


@dataclass(frozen=True)
class TimeBucketMetrics(_Serializable):
    bucket: str
    runs: int = 0
    merged_runs: int = 0
    wall_s: float = 0.0
    raw_cost_usd: float = 0.0
    attributed_cost_usd: float = 0.0


@dataclass(frozen=True)
class AnalyticsSnapshot(_Serializable):
    available: bool = False
    attribution_mode: str = "empty"
    total_raw_cost_usd: float = 0.0
    total_attributed_cost_usd: float = 0.0
    unattributed_spend_usd: float | None = None
    total_wall_s: float = 0.0
    tasks: tuple[TaskCostRollup, ...] = ()
    epics: tuple[EpicCostRollup, ...] = ()
    hourly: tuple[TimeBucketMetrics, ...] = ()
    daily: tuple[TimeBucketMetrics, ...] = ()
    monthly: tuple[TimeBucketMetrics, ...] = ()
    generated_utc: str = ""
    error: str = ""


# --- Panel 4: Live Log Stream ---
@dataclass(frozen=True)
class LogEntry(_Serializable):
    ts_utc: str
    level: str  # INFO|WARN|ERROR
    bead_id: str
    message: str
    raw: str


@dataclass(frozen=True)
class LogTail(_Serializable):
    available: bool = False
    entries: tuple[LogEntry, ...] = ()
    next_offset: int = 0
    truncated: bool = False
    error: str = ""


# --- Panel 5: Phase-2 Fleet Aggregator ---
@dataclass(frozen=True)
class WorkspaceIdentity(_Serializable):
    workspace_id: str = ""
    workspace_name: str = ""
    owner: str = ""
    hostname: str = ""
    repo_slug: str = ""
    state_dir: str = ""


@dataclass(frozen=True)
class FleetSnapshot(_Serializable):
    schema_version: str = SNAPSHOT_SCHEMA_VERSION
    generated_utc: str = ""
    workspace: WorkspaceIdentity = field(default_factory=WorkspaceIdentity)
    drain: DrainSnapshot = field(default_factory=DrainSnapshot)
    prs: PRFeedSnapshot = field(default_factory=PRFeedSnapshot)
    beads: BeadsBacklog = field(default_factory=BeadsBacklog)
    budget: BudgetSnapshot = field(default_factory=BudgetSnapshot)
    telemetry: SystemTelemetry = field(default_factory=SystemTelemetry)
    analytics: AnalyticsSnapshot | None = None


# ``DashboardSnapshot`` is the public name for the snapshot.v1 payload.
DashboardSnapshot = FleetSnapshot


# --- Phase 2: Always-On Fleet Mode DTOs ---
@dataclass(frozen=True)
class FleetTarget(_Serializable):
    slug: str
    owner: str = ""
    workspace_name: str = ""
    workspace_id: str = ""
    agent_name: str = "main"
    status: str = "running"
    app_url: str = ""
    api_base_url: str = ""
    repo_slug: str = ""
    source: str = "coder"


@dataclass(frozen=True)
class FleetBlockerAlert(_Serializable):
    workspace_slug: str
    repo_slug: str
    pr_number: int
    bead_id: str
    title: str
    pr_url: str = ""
    app_url: str = ""
    has_external_blocker: bool = False
    has_needs_owner: bool = False
    mergify_state: str = "none"
    ci_state: str = "none"
    updated_at: str = ""


@dataclass(frozen=True)
class FleetWorkerPreview(_Serializable):
    slot: str
    bead_id: str
    lane: str = ""
    state: str = ""
    elapsed_s: float | None = None


@dataclass(frozen=True)
class FleetPRPreview(_Serializable):
    number: int
    title: str
    bead_id: str = ""
    is_draft: bool = False
    ci_status: str = ""
    has_blocker: bool = False
    url: str = ""


@dataclass(frozen=True)
class FleetWorkspaceSummary(_Serializable):
    slug: str
    owner: str = ""
    workspace_name: str = ""
    workspace_id: str = ""
    repo_slug: str = ""
    app_url: str = ""
    source: str = "coder"
    reachable: bool = False
    status: str = "unavailable"
    drain_state: str = "missing"
    stale: bool = False
    paused: bool = False
    active_builders: int = 0
    workers_configured: int = 0
    open_prs: int = 0
    blocker_prs: int = 0
    beads_ready: int = 0
    beads_factory_ready: int = 0
    beads_in_progress: int = 0
    beads_blocked: int = 0
    beads_closed: int = 0
    beads_total: int = 0
    beads_merged_session: int = 0
    spend_usd: float | None = None
    max_budget_usd: float | None = None
    remaining_usd: float | None = None
    utilization_pct: float | None = None
    key_alias: str = ""
    cpu_pct: float | None = None
    mem_used_mb: float | None = None
    mem_limit_mb: float | None = None
    mem_avail_mb: float | None = None
    mem_pct: float | None = None
    swap_used_mb: float | None = None
    swap_limit_mb: float | None = None
    swap_pct: float | None = None
    memory_pressure: bool = False
    generated_utc: str = ""
    checked_utc: str = ""
    error: str = ""  # MUST NEVER contain CODER_API_TOKEN or LITELLM_API_KEY
    disk_used_pct: float | None = None
    disk_free_gb: float | None = None
    disk_pressure: bool = False
    active_worker_details: tuple[FleetWorkerPreview, ...] = ()
    open_pr_details: tuple[FleetPRPreview, ...] = ()
    total_attributed_cost_usd: float | None = None
    total_wall_s: float = 0.0
    tasks_merged: int = 0
    cost_per_merged_task_usd: float | None = None


@dataclass(frozen=True)
class ProjectCostRollup(_Serializable):
    slug: str
    repo_slug: str = ""
    total_tasks: int = 0
    merged_tasks: int = 0
    total_wall_s: float = 0.0
    raw_cost_usd: float = 0.0
    attributed_cost_usd: float = 0.0
    litellm_spend_usd: float | None = None
    cost_per_merged_task_usd: float | None = None


@dataclass(frozen=True)
class FleetAnalyticsSnapshot(_Serializable):
    schema_version: str = "factory-dashboard.fleet-analytics.v1"
    generated_utc: str = ""
    projects: tuple[ProjectCostRollup, ...] = ()
    tasks: tuple[TaskCostRollup, ...] = ()
    epics: tuple[EpicCostRollup, ...] = ()
    hourly: tuple[TimeBucketMetrics, ...] = ()
    daily: tuple[TimeBucketMetrics, ...] = ()
    monthly: tuple[TimeBucketMetrics, ...] = ()


@dataclass(frozen=True)
class FleetAggregateMetrics(_Serializable):
    total_factories: int = 0
    running_factories: int = 0
    paused_factories: int = 0
    stopped_factories: int = 0
    unavailable_factories: int = 0
    total_active_builders: int = 0
    total_open_prs: int = 0
    total_blocker_alerts: int = 0
    total_beads_factory_ready: int = 0
    total_beads_in_progress: int = 0
    total_beads_blocked: int = 0
    combined_spend_usd: float = 0.0
    combined_max_budget_usd: float | None = None
    combined_remaining_usd: float | None = None
    combined_utilization_pct: float | None = None
    hotspots: tuple[str, ...] = ()


@dataclass(frozen=True)
class FleetOverviewSnapshot(_Serializable):
    schema_version: str = FLEET_SCHEMA_VERSION
    generated_utc: str = ""
    coder_url: str = ""
    discovery_source: str = "none"
    discovery_error: str = ""
    aggregates: FleetAggregateMetrics = field(default_factory=FleetAggregateMetrics)
    alerts: tuple[FleetBlockerAlert, ...] = ()
    workspaces: tuple[FleetWorkspaceSummary, ...] = ()
    host: HostTelemetrySnapshot | None = None
    analytics: FleetAnalyticsSnapshot | None = None
