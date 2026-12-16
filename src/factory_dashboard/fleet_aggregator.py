"""Parallel fleet snapshot aggregator for always-on fleet mode."""

from __future__ import annotations

import dataclasses
import http.client
import json
import math
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import suppress
from typing import Any
from urllib.parse import urlsplit

from factory_dashboard.models import (
    FLEET_SCHEMA_VERSION,
    MAX_SNAPSHOT_BYTES,
    EpicCostRollup,
    FleetAggregateMetrics,
    FleetAnalyticsSnapshot,
    FleetBlockerAlert,
    FleetOverviewSnapshot,
    FleetPRPreview,
    FleetTarget,
    FleetWorkerPreview,
    FleetWorkspaceSummary,
    HostTelemetrySnapshot,
    ProjectCostRollup,
    TaskAttemptSummary,
    TaskCostRollup,
    TimeBucketMetrics,
    utc_now,
)
from factory_dashboard.telemetry import scrub_secret

MEMORY_PRESSURE_RAM_PCT = 80.0
MEMORY_PRESSURE_SWAP_PCT = 50.0
MEMORY_PRESSURE_MIN_AVAIL_MB = 1500.0

MAX_BODY_BYTES = MAX_SNAPSHOT_BYTES
_IDLE_WORKER_STATES = frozenset({"", "idle", "idle_waiting", "stopped"})
_RUNNING_STATUSES = frozenset({"running", "idle"})
_DEADLINE_MESSAGE = "snapshot request deadline exceeded"

MAX_WORKER_PREVIEWS = 8
MAX_PR_PREVIEWS = 10
MAX_ANALYTICS_RUNS_PER_TASK = 20
MAX_ANALYTICS_BUCKETS = 400
_TEXT_CAP = 200
_ID_CAP = 80
_HOST_ERROR_CAP = 240

type _Scrub = Callable[[str], str]
type _PollResult = tuple[
    FleetWorkspaceSummary, tuple[FleetBlockerAlert, ...], FleetAnalyticsSnapshot | None
]


def is_memory_pressure(
    mem_pct: float | None, swap_pct: float | None, mem_avail_mb: float | None
) -> bool:
    """True when RAM or swap usage is high, or available memory is low."""
    if mem_pct is not None and mem_pct >= MEMORY_PRESSURE_RAM_PCT:
        return True
    if swap_pct is not None and swap_pct >= MEMORY_PRESSURE_SWAP_PCT:
        return True
    return mem_avail_mb is not None and mem_avail_mb < MEMORY_PRESSURE_MIN_AVAIL_MB


# --- defensive extraction helpers ---
def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _str(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        return int(value)
    except (OverflowError, ValueError):
        return default


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _derive_status(drain: dict[str, Any]) -> str:
    state = _str(drain.get("state"))
    if drain.get("paused") or state == "paused":
        return "paused"
    if drain.get("available") and state == "running":
        return "running"
    if state in {"stopped", "idle"}:
        return "stopped"
    if state == "error":
        return "error"
    return "idle"


def _clean(value: Any, limit: int, scrub: _Scrub | None) -> str:
    """Scrub secrets first, then length-cap, so a secret is never partially cut."""
    text = _str(value)
    if scrub is not None:
        text = scrub(text)
    return text[:limit]


def _float(value: Any, default: float = 0.0) -> float:
    number = _num(value)
    return default if number is None else number


def _extract_disk(tel: dict[str, Any]) -> tuple[float | None, float | None, bool]:
    """Return ``(disk_used_pct, disk_free_gb, disk_pressure)`` from workspace telemetry."""
    mounts = [d for d in _list(tel.get("disks")) if isinstance(d, dict)]
    workspace_path = _str(tel.get("workspace_disk_path"))
    if workspace_path:
        disk = next((d for d in mounts if d.get("mount") == workspace_path), {})
        return _num(disk.get("used_pct")), _num(disk.get("free_gb")), bool(disk.get("low_disk"))
    used = [v for d in mounts if (v := _num(d.get("used_pct"))) is not None]
    free = [v for d in mounts if (v := _num(d.get("free_gb"))) is not None]
    pressure = bool(tel.get("disk_pressure")) or any(bool(d.get("low_disk")) for d in mounts)
    return (max(used) if used else None, min(free) if free else None, pressure)


def _worker_previews(workers: Sequence[dict[str, Any]], scrub: _Scrub | None):
    out = []
    for w in workers:
        if _str(w.get("state")) in _IDLE_WORKER_STATES:
            continue
        out.append(
            FleetWorkerPreview(
                slot=_clean(w.get("worker_id"), _ID_CAP, scrub),
                bead_id=_clean(w.get("bead_id"), _ID_CAP, scrub),
                lane=_clean(w.get("lane"), _ID_CAP, scrub),
                state=_clean(w.get("state"), _ID_CAP, scrub),
                elapsed_s=_num(w.get("elapsed_s")),
            )
        )
        if len(out) >= MAX_WORKER_PREVIEWS:
            break
    return tuple(out)


def _pr_previews(prs: Sequence[dict[str, Any]], scrub: _Scrub | None):
    return tuple(
        FleetPRPreview(
            number=_int(pr.get("number")),
            title=_clean(pr.get("title"), _TEXT_CAP, scrub),
            bead_id=_clean(pr.get("bead_id"), _ID_CAP, scrub),
            is_draft=bool(pr.get("is_draft")),
            ci_status=_clean(pr.get("ci_state"), _ID_CAP, scrub),
            has_blocker=bool(pr.get("has_external_blocker") or pr.get("has_needs_owner")),
            url=_clean(pr.get("url"), _TEXT_CAP, scrub),
        )
        for pr in prs[:MAX_PR_PREVIEWS]
    )


def _bucket(d: dict[str, Any], scrub: _Scrub | None) -> TimeBucketMetrics:
    return TimeBucketMetrics(
        bucket=_clean(d.get("bucket"), _ID_CAP, scrub),
        runs=_int(d.get("runs")),
        merged_runs=_int(d.get("merged_runs")),
        wall_s=_float(d.get("wall_s")),
        raw_cost_usd=_float(d.get("raw_cost_usd")),
        attributed_cost_usd=_float(d.get("attributed_cost_usd")),
    )


def _buckets(value: Any, scrub: _Scrub | None) -> tuple[TimeBucketMetrics, ...]:
    items = [d for d in _list(value) if isinstance(d, dict)][:MAX_ANALYTICS_BUCKETS]
    return tuple(b for b in (_bucket(d, scrub) for d in items) if b.bucket)


def _task(d: dict[str, Any], slug: str, scrub: _Scrub | None) -> TaskCostRollup:
    runs = tuple(
        TaskAttemptSummary(
            ts_utc=_clean(r.get("ts_utc"), _ID_CAP, scrub),
            outcome=_clean(r.get("outcome"), _ID_CAP, scrub),
            status=_clean(r.get("status"), _ID_CAP, scrub),
            lane=_clean(r.get("lane"), _ID_CAP, scrub),
            wall_s=_float(r.get("wall_s")),
            raw_cost_usd=_float(r.get("raw_cost_usd")),
            attributed_cost_usd=_float(r.get("attributed_cost_usd")),
            is_resume=bool(r.get("is_resume")),
            pr_url=_clean(r.get("pr_url"), _TEXT_CAP, scrub),
            merge_sha=_clean(r.get("merge_sha"), _ID_CAP, scrub),
            failure_reason=_clean(r.get("failure_reason"), _TEXT_CAP, scrub),
        )
        for r in [x for x in _list(d.get("runs")) if isinstance(x, dict)][
            :MAX_ANALYTICS_RUNS_PER_TASK
        ]
    )
    return TaskCostRollup(
        bead_id=_clean(d.get("bead_id"), _ID_CAP, scrub),
        title=_clean(d.get("title"), _TEXT_CAP, scrub),
        live_status=_clean(d.get("live_status"), _ID_CAP, scrub),
        epic_id=_clean(d.get("epic_id"), _ID_CAP, scrub),
        epic_title=_clean(d.get("epic_title"), _TEXT_CAP, scrub),
        lane=_clean(d.get("lane"), _ID_CAP, scrub),
        attempts=_int(d.get("attempts")),
        merged=bool(d.get("merged")),
        first_try_merged=bool(d.get("first_try_merged")),
        total_wall_s=_float(d.get("total_wall_s")),
        raw_cost_usd=_float(d.get("raw_cost_usd")),
        attributed_cost_usd=_float(d.get("attributed_cost_usd")),
        pr_url=_clean(d.get("pr_url"), _TEXT_CAP, scrub),
        merge_sha=_clean(d.get("merge_sha"), _ID_CAP, scrub),
        first_ts_utc=_clean(d.get("first_ts_utc"), _ID_CAP, scrub),
        last_ts_utc=_clean(d.get("last_ts_utc"), _ID_CAP, scrub),
        runs=runs,
        project_slug=slug,
        has_merge_evidence=bool(d.get("has_merge_evidence")),
    )


def _epic(d: dict[str, Any], slug: str, scrub: _Scrub | None) -> EpicCostRollup:
    return EpicCostRollup(
        epic_id=_clean(d.get("epic_id"), _ID_CAP, scrub),
        title=_clean(d.get("title"), _TEXT_CAP, scrub),
        status=_clean(d.get("status"), _ID_CAP, scrub),
        total_tasks=_int(d.get("total_tasks")),
        merged_tasks=_int(d.get("merged_tasks")),
        total_attempts=_int(d.get("total_attempts")),
        total_wall_s=_float(d.get("total_wall_s")),
        raw_cost_usd=_float(d.get("raw_cost_usd")),
        attributed_cost_usd=_float(d.get("attributed_cost_usd")),
        cost_per_merged_task_usd=_num(d.get("cost_per_merged_task_usd")),
        project_slug=slug,
    )


def _cost_per_merged(cost: float, merged: int) -> float | None:
    return _num(round(cost / merged, 6)) if merged > 0 else None


def parse_workspace_analytics(
    target: FleetTarget,
    payload: dict[str, Any],
    *,
    repo_slug: str = "",
    scrub: _Scrub | None = None,
) -> FleetAnalyticsSnapshot:
    """Build a single-workspace ``FleetAnalyticsSnapshot`` from a snapshot payload.

    Uses ``payload["analytics"]`` when available; v0.2.0 workspaces fall back to
    ``drain.metrics`` and ``budget.spend_usd`` for a project-level rollup only.
    """
    payload = _dict(payload)
    slug = scrub(target.slug) if scrub is not None else target.slug
    repo_slug = scrub(repo_slug) if scrub is not None else repo_slug
    spend = _num(_dict(payload.get("budget")).get("spend_usd"))
    analytics = _dict(payload.get("analytics"))
    if analytics.get("available"):
        tasks = tuple(
            _task(row, slug, scrub)
            for row in _list(analytics.get("tasks"))
            if isinstance(row, dict)
        )
        epics = tuple(
            _epic(row, slug, scrub)
            for row in _list(analytics.get("epics"))
            if isinstance(row, dict)
        )
        total = _int(analytics.get("tasks_total"), len(tasks))
        merged = _int(analytics.get("tasks_merged"), sum(1 for task in tasks if task.merged))
        attributed = _float(analytics.get("total_attributed_cost_usd"))
        project = ProjectCostRollup(
            slug=slug,
            repo_slug=repo_slug,
            total_tasks=total,
            merged_tasks=merged,
            total_wall_s=_float(analytics.get("total_wall_s")),
            raw_cost_usd=_float(analytics.get("total_raw_cost_usd")),
            attributed_cost_usd=attributed,
            litellm_spend_usd=spend,
            cost_per_merged_task_usd=_cost_per_merged(attributed, merged),
        )
        return FleetAnalyticsSnapshot(
            generated_utc=_clean(analytics.get("generated_utc"), _ID_CAP, scrub),
            projects=(project,),
            tasks=tasks,
            epics=epics,
            hourly=_buckets(analytics.get("hourly"), scrub),
            daily=_buckets(analytics.get("daily"), scrub),
            monthly=_buckets(analytics.get("monthly"), scrub),
        )

    metrics = _dict(_dict(payload.get("drain")).get("metrics"))
    cost = _float(metrics.get("total_cost_usd"))
    merged = _int(metrics.get("merged_count"))
    project = ProjectCostRollup(
        slug=slug,
        repo_slug=repo_slug,
        total_tasks=_int(metrics.get("total_runs")),
        merged_tasks=merged,
        raw_cost_usd=cost,
        attributed_cost_usd=cost,
        litellm_spend_usd=spend,
        cost_per_merged_task_usd=_cost_per_merged(cost, merged),
    )
    return FleetAnalyticsSnapshot(projects=(project,))


def _merge_buckets(
    groups: Sequence[tuple[TimeBucketMetrics, ...]],
) -> tuple[TimeBucketMetrics, ...]:
    merged: dict[str, TimeBucketMetrics] = {}
    for group in groups:
        for b in group:
            cur = merged.get(b.bucket)
            if cur is None:
                merged[b.bucket] = b
                continue
            merged[b.bucket] = TimeBucketMetrics(
                bucket=b.bucket,
                runs=cur.runs + b.runs,
                merged_runs=cur.merged_runs + b.merged_runs,
                wall_s=_float(cur.wall_s + b.wall_s),
                raw_cost_usd=_float(cur.raw_cost_usd + b.raw_cost_usd),
                attributed_cost_usd=_float(cur.attributed_cost_usd + b.attributed_cost_usd),
            )
    return tuple(merged[k] for k in sorted(merged))


def aggregate_analytics(
    parts: Sequence[FleetAnalyticsSnapshot], *, generated_utc: str | None = None
) -> FleetAnalyticsSnapshot:
    """Combine per-workspace analytics into one fleet-wide rollup."""
    return FleetAnalyticsSnapshot(
        generated_utc=generated_utc if generated_utc is not None else utc_now(),
        projects=tuple(sorted((p for a in parts for p in a.projects), key=lambda p: p.slug)),
        tasks=tuple(
            sorted(
                (t for a in parts for t in a.tasks),
                key=lambda t: (-t.attributed_cost_usd, t.project_slug, t.bead_id),
            )
        ),
        epics=tuple(
            sorted(
                (e for a in parts for e in a.epics),
                key=lambda e: (-e.attributed_cost_usd, e.project_slug, e.epic_id),
            )
        ),
        hourly=_merge_buckets([a.hourly for a in parts]),
        daily=_merge_buckets([a.daily for a in parts]),
        monthly=_merge_buckets([a.monthly for a in parts]),
    )


def parse_workspace_snapshot(
    target: FleetTarget,
    payload: dict[str, Any],
    *,
    checked_utc: str,
    scrub: _Scrub | None = None,
) -> tuple[FleetWorkspaceSummary, tuple[FleetBlockerAlert, ...]]:
    """Convert a ``factory-dashboard.snapshot.v1`` payload to a summary and alerts."""
    summary, alerts, _analytics = _parse_snapshot_full(
        target, payload, checked_utc=checked_utc, scrub=scrub
    )
    return summary, alerts


def _parse_snapshot_full(
    target: FleetTarget,
    payload: dict[str, Any],
    *,
    checked_utc: str,
    scrub: _Scrub | None = None,
) -> tuple[FleetWorkspaceSummary, tuple[FleetBlockerAlert, ...], FleetAnalyticsSnapshot]:
    """Parse once, returning the summary, alerts, and analytics snapshot."""
    payload = _dict(payload)
    workspace = _dict(payload.get("workspace"))
    drain = _dict(payload.get("drain"))
    prs = _dict(payload.get("prs"))
    beads = _dict(payload.get("beads"))
    budget = _dict(payload.get("budget"))
    tel = _dict(payload.get("telemetry"))

    workers = [w for w in _list(drain.get("active_workers")) if isinstance(w, dict)]
    active = sum(1 for w in workers if _str(w.get("state")) not in _IDLE_WORKER_STATES)
    repo_slug = (
        target.repo_slug
        or _str(prs.get("repo_slug"))
        or _str(drain.get("repo_slug"))
        or _str(workspace.get("repo_slug"))
    )

    pr_items = [p for p in _list(prs.get("prs")) if isinstance(p, dict)]
    alerts: list[FleetBlockerAlert] = []
    for pr in pr_items:
        ext = bool(pr.get("has_external_blocker"))
        owner = bool(pr.get("has_needs_owner"))
        if not (ext or owner):
            continue
        alerts.append(
            FleetBlockerAlert(
                workspace_slug=target.slug,
                repo_slug=repo_slug,
                pr_number=_int(pr.get("number")),
                bead_id=_str(pr.get("bead_id")),
                title=_str(pr.get("title")),
                pr_url=_str(pr.get("url")),
                app_url=target.app_url,
                has_external_blocker=ext,
                has_needs_owner=owner,
                mergify_state=_str(pr.get("mergify_state"), "none"),
                ci_state=_str(pr.get("ci_state"), "none"),
                updated_at=_str(pr.get("updated_at")),
            )
        )

    blocker_count = len(alerts)
    mem_pct = _num(tel.get("mem_pct"))
    swap_pct = _num(tel.get("swap_pct"))
    mem_avail = _num(tel.get("mem_avail_mb"))
    status = _derive_status(drain)
    disk_used_pct, disk_free_gb, disk_pressure = _extract_disk(tel)
    analytics = parse_workspace_analytics(target, payload, repo_slug=repo_slug, scrub=scrub)
    project = analytics.projects[0]
    disk_alerts: list[FleetBlockerAlert] = []
    if disk_pressure:
        detail = []
        if disk_used_pct is not None:
            detail.append(f"{disk_used_pct:.1f}% used")
        if disk_free_gb is not None:
            detail.append(f"{disk_free_gb:.1f} GB free")
        disk_alerts.append(
            FleetBlockerAlert(
                workspace_slug=target.slug,
                repo_slug=repo_slug,
                pr_number=0,
                bead_id="",
                title="Low disk space" + (f" ({', '.join(detail)})" if detail else ""),
                app_url=target.app_url,
                updated_at=checked_utc,
            )
        )

    summary = FleetWorkspaceSummary(
        slug=target.slug,
        owner=target.owner or _str(workspace.get("owner")),
        workspace_name=target.workspace_name or _str(workspace.get("workspace_name")),
        workspace_id=target.workspace_id or _str(workspace.get("workspace_id")),
        repo_slug=repo_slug,
        app_url=target.app_url,
        source=target.source,
        reachable=True,
        status=status,
        drain_state=_str(drain.get("state"), "missing") or "missing",
        stale=bool(drain.get("stale")),
        paused=status == "paused",
        active_builders=active,
        workers_configured=_int(drain.get("workers_configured")),
        open_prs=len(pr_items),
        blocker_prs=blocker_count,
        beads_ready=_int(beads.get("ready")),
        beads_factory_ready=_int(beads.get("factory_ready")),
        beads_in_progress=_int(beads.get("in_progress")),
        beads_blocked=_int(beads.get("blocked")),
        beads_closed=_int(beads.get("closed")),
        beads_total=_int(beads.get("total")),
        beads_merged_session=_int(drain.get("beads_merged")),
        spend_usd=_num(budget.get("spend_usd")),
        max_budget_usd=_num(budget.get("max_budget_usd")),
        remaining_usd=_num(budget.get("remaining_usd")),
        utilization_pct=_num(budget.get("utilization_pct")),
        key_alias=_str(budget.get("key_alias")),
        cpu_pct=_num(tel.get("cpu_pct")),
        mem_used_mb=_num(tel.get("mem_used_mb")),
        mem_limit_mb=_num(tel.get("mem_limit_mb")),
        mem_avail_mb=mem_avail,
        mem_pct=mem_pct,
        swap_used_mb=_num(tel.get("swap_used_mb")),
        swap_limit_mb=_num(tel.get("swap_limit_mb")),
        swap_pct=swap_pct,
        memory_pressure=is_memory_pressure(mem_pct, swap_pct, mem_avail),
        generated_utc=_str(payload.get("generated_utc")),
        checked_utc=checked_utc,
        disk_used_pct=disk_used_pct,
        disk_free_gb=disk_free_gb,
        disk_pressure=disk_pressure,
        active_worker_details=_worker_previews(workers, scrub),
        open_pr_details=_pr_previews(pr_items, scrub),
        total_attributed_cost_usd=project.attributed_cost_usd,
        total_wall_s=project.total_wall_s,
        tasks_merged=project.merged_tasks,
        cost_per_merged_task_usd=project.cost_per_merged_task_usd,
    )
    return summary, tuple(alerts) + tuple(disk_alerts), analytics


def _pressure_key(s: FleetWorkspaceSummary) -> tuple[float, str]:
    return (-max(s.mem_pct or 0.0, s.swap_pct or 0.0, s.disk_used_pct or 0.0), s.slug)


def aggregate_fleet(
    summaries: Sequence[FleetWorkspaceSummary],
    alerts: Sequence[FleetBlockerAlert],
    *,
    coder_url: str = "",
    discovery_source: str = "none",
    discovery_error: str = "",
    generated_utc: str | None = None,
    host: HostTelemetrySnapshot | None = None,
    analytics: FleetAnalyticsSnapshot | None = None,
) -> FleetOverviewSnapshot:
    """Combine per-workspace summaries into a fleet overview."""
    running = paused = stopped = unavailable = 0
    for s in summaries:
        if not s.reachable:
            if s.status == "stopped":
                stopped += 1
            else:
                unavailable += 1
        elif s.status in _RUNNING_STATUSES:
            running += 1
        elif s.status == "paused":
            paused += 1
        elif s.status == "stopped":
            stopped += 1
        else:
            unavailable += 1

    # Deduplicate budgets by shared key alias; unnamed keys are summed individually.
    alias_spend: dict[str, float] = {}
    alias_max: dict[str, float] = {}
    spend = 0.0
    max_budget = 0.0
    has_budget = False
    for s in summaries:
        if s.spend_usd is None and s.max_budget_usd is None:
            continue
        if s.key_alias:
            if s.spend_usd is not None:
                alias_spend[s.key_alias] = max(alias_spend.get(s.key_alias, 0.0), s.spend_usd)
            if s.max_budget_usd is not None:
                alias_max[s.key_alias] = max(alias_max.get(s.key_alias, 0.0), s.max_budget_usd)
        else:
            spend += s.spend_usd or 0.0
            if s.max_budget_usd is not None:
                max_budget += s.max_budget_usd
        if s.max_budget_usd is not None:
            has_budget = True
    spend += sum(alias_spend.values())
    max_budget += sum(alias_max.values())

    combined_spend = _num(spend)
    combined_max = _num(max_budget) if has_budget else None
    remaining: float | None = None
    utilization: float | None = None
    if combined_spend is not None and combined_max is not None and combined_max > 0:
        remaining = _num(max(combined_max - combined_spend, 0.0))
        utilization = _num(round(combined_spend / combined_max * 100.0, 2))

    hotspots = tuple(
        s.slug
        for s in sorted(
            (s for s in summaries if s.memory_pressure or s.disk_pressure), key=_pressure_key
        )
    )
    sorted_alerts = tuple(
        sorted(
            alerts,
            key=lambda a: (
                not a.has_external_blocker,
                not a.has_needs_owner,
                a.workspace_slug,
                a.pr_number,
            ),
        )
    )
    metrics = FleetAggregateMetrics(
        total_factories=len(summaries),
        running_factories=running,
        paused_factories=paused,
        stopped_factories=stopped,
        unavailable_factories=unavailable,
        total_active_builders=sum(s.active_builders for s in summaries),
        total_open_prs=sum(s.open_prs for s in summaries),
        total_blocker_alerts=sum(
            1 for a in sorted_alerts if a.has_external_blocker or a.has_needs_owner
        ),
        total_beads_factory_ready=sum(s.beads_factory_ready for s in summaries),
        total_beads_in_progress=sum(s.beads_in_progress for s in summaries),
        total_beads_blocked=sum(s.beads_blocked for s in summaries),
        # The DTO uses a non-nullable spend field with a zero default.
        combined_spend_usd=combined_spend if combined_spend is not None else 0.0,
        combined_max_budget_usd=combined_max,
        combined_remaining_usd=remaining,
        combined_utilization_pct=utilization,
        hotspots=hotspots,
    )
    return FleetOverviewSnapshot(
        schema_version=FLEET_SCHEMA_VERSION,
        generated_utc=generated_utc if generated_utc is not None else utc_now(),
        coder_url=coder_url,
        discovery_source=discovery_source,
        discovery_error=discovery_error,
        aggregates=metrics,
        alerts=sorted_alerts,
        workspaces=tuple(sorted(summaries, key=lambda s: s.slug)),
        host=host,
        analytics=analytics,
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        raise urllib.error.HTTPError(req.full_url, 302, "redirects refused", headers, fp)


class _RequestDeadline:
    def __init__(self, timeout: float) -> None:
        self.expires_at = time.monotonic() + timeout
        self._lock = threading.Lock()
        self._socket: socket.socket | None = None

    def connect(
        self, address: tuple[str, int], timeout: float, source_address: tuple[str, int] | None
    ) -> socket.socket:
        remaining = self.expires_at - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(_DEADLINE_MESSAGE)
        connection = socket.create_connection(address, min(timeout, remaining), source_address)
        try:
            with self._lock:
                if time.monotonic() >= self.expires_at:
                    raise TimeoutError(_DEADLINE_MESSAGE)
                # Keep a shutdown handle through TLS wrapping and response ownership.
                self._socket = connection.dup()
        except BaseException:
            connection.close()
            raise
        return connection

    def cancel(self) -> None:
        with self._lock:
            if self._socket is not None:
                with suppress(OSError):
                    self._socket.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        with self._lock:
            if self._socket is not None:
                self._socket.close()
                self._socket = None


class _SnapshotRequest(urllib.request.Request):
    def __init__(self, url: str, deadline: _RequestDeadline) -> None:
        super().__init__(url, headers={"Accept": "application/json"})
        self.deadline = deadline


class _DeadlineHTTPConnection(http.client.HTTPConnection):
    def set_deadline(self, deadline: _RequestDeadline) -> None:
        self._create_connection = deadline.connect


class _DeadlineHTTPSConnection(http.client.HTTPSConnection, _DeadlineHTTPConnection):
    pass


class _DeadlineHandler(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    def do_open(
        self,
        http_class: Callable[..., http.client.HTTPConnection],
        req: urllib.request.Request,
        **http_conn_args: Any,
    ) -> http.client.HTTPResponse:
        if not isinstance(req, _SnapshotRequest):
            return super().do_open(http_class, req, **http_conn_args)

        deadline = req.deadline
        connection_type = (
            _DeadlineHTTPSConnection
            if http_class is http.client.HTTPSConnection
            else _DeadlineHTTPConnection
        )

        def make_connection(host: str, **kwargs: Any) -> http.client.HTTPConnection:
            connection = connection_type(host, **kwargs)
            connection.set_deadline(deadline)
            return connection

        return super().do_open(make_connection, req, **http_conn_args)


def _origin(url: str) -> tuple[str, str]:
    try:
        parts = urlsplit(url)
    except ValueError:
        return ("", "")
    return (parts.scheme.lower(), parts.netloc.lower())


class FleetAggregator:
    def __init__(
        self,
        targets_provider: Callable[[], tuple[tuple[FleetTarget, ...], str, str]],
        *,
        coder_url: str = "",
        token_provider: Callable[[], str] | None = None,
        cache_ttl_s: float = 8.0,
        request_timeout_s: float = 5.0,
        max_workers: int = 8,
        opener: Callable[..., Any] | None = None,
        clock: Callable[[], float] | None = None,
        host_sampler: Callable[[], HostTelemetrySnapshot] | None = None,
    ) -> None:
        self._host_sampler = host_sampler
        self._targets_provider = targets_provider
        self._coder_url = coder_url
        self._token_provider = token_provider
        self._ttl = cache_ttl_s
        self._timeout = request_timeout_s
        self._max_workers = max(1, max_workers)
        self._pool = ThreadPoolExecutor(max_workers=self._max_workers)
        self._polls: dict[str, Future[_PollResult]] = {}
        self._pool_lock = threading.Lock()
        self._opener = (
            opener or urllib.request.build_opener(_DeadlineHandler(), _NoRedirectHandler()).open
        )
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._cached: FleetOverviewSnapshot | None = None
        self._cached_at = 0.0

    def _scrub(self, text: str, token: str) -> str:
        secrets = dict.fromkeys(
            (
                token,
                os.environ.get("CODER_API_TOKEN", "").strip(" "),
                os.environ.get("LITELLM_API_KEY", ""),
                os.environ.get("GITHUB_TOKEN", ""),
                os.environ.get("GH_TOKEN", ""),
            )
        )
        # Redact a longer credential before one it contains.
        for secret in sorted(secrets, key=len, reverse=True):
            text = scrub_secret(text, secret)
        return text

    def _scrub_text_fields[T: FleetWorkspaceSummary | FleetBlockerAlert](
        self, obj: T, token: str
    ) -> T:
        changes = {
            f.name: self._scrub(v, token)
            for f in dataclasses.fields(obj)
            if isinstance(v := getattr(obj, f.name), str)
        }
        return dataclasses.replace(obj, **changes)

    def _scrub_analytics(
        self, analytics: FleetAnalyticsSnapshot, token: str
    ) -> FleetAnalyticsSnapshot:
        projects = tuple(self._scrub_text_fields_any(p, token) for p in analytics.projects)
        return dataclasses.replace(analytics, projects=projects)

    def _scrub_text_fields_any(self, obj: Any, token: str) -> Any:
        changes = {
            f.name: self._scrub(v, token)
            for f in dataclasses.fields(obj)
            if isinstance(v := getattr(obj, f.name), str)
        }
        return dataclasses.replace(obj, **changes)

    def _sample_host(self, token: str) -> HostTelemetrySnapshot | None:
        if self._host_sampler is None:
            return None
        try:
            host = self._host_sampler()
            if not isinstance(host, HostTelemetrySnapshot):
                raise TypeError("host sampler returned a non-HostTelemetrySnapshot value")
            return dataclasses.replace(
                host,
                hostname=self._scrub(host.hostname, token),
                disks=tuple(
                    dataclasses.replace(d, mount=self._scrub(d.mount, token)) for d in host.disks
                ),
                history=tuple(
                    dataclasses.replace(sample, ts_utc=self._scrub(sample.ts_utc, token))
                    for sample in host.history
                ),
                checked_utc=self._scrub(host.checked_utc, token),
                error=self._scrub(host.error, token)[:_HOST_ERROR_CAP],
            )
        except Exception as exc:  # noqa: BLE001 - host sampling must never break the overview
            try:
                error = self._scrub(f"{type(exc).__name__}: {exc}", token)[:_HOST_ERROR_CAP]
            except Exception:  # noqa: BLE001
                error = "host sampling failed"
            return HostTelemetrySnapshot(available=False, checked_utc=utc_now(), error=error)

    def _inactive_result(
        self, target: FleetTarget, status: str, token: str, *, error: str = ""
    ) -> _PollResult:
        summary = FleetWorkspaceSummary(
            slug=target.slug,
            owner=target.owner,
            workspace_name=target.workspace_name,
            workspace_id=target.workspace_id,
            repo_slug=target.repo_slug,
            app_url=target.app_url,
            source=target.source,
            reachable=False,
            status=status,
            error=error,
            checked_utc=utc_now(),
        )
        summary = self._scrub_text_fields(summary, token)
        return dataclasses.replace(summary, error=summary.error[:240]), (), None

    def poll_target(
        self, target: FleetTarget, token: str
    ) -> tuple[FleetWorkspaceSummary, tuple[FleetBlockerAlert, ...]]:
        summary, alerts, _analytics = self._poll_targets((target,), token)[0]
        return summary, alerts

    def _fetch_target(
        self, target: FleetTarget, token: str, deadline: _RequestDeadline
    ) -> _PollResult:
        try:
            url = target.api_base_url.rstrip("/") + "/api/snapshot"
            req = _SnapshotRequest(url, deadline)
            if token and self._coder_url and _origin(url) == _origin(self._coder_url):
                req.add_unredirected_header("Coder-Session-Token", token)
            if time.monotonic() >= deadline.expires_at:
                raise TimeoutError(_DEADLINE_MESSAGE)
            with self._opener(req, timeout=self._timeout) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                if status != 200:
                    raise ValueError(f"HTTP {status}")
                body = bytearray()
                # Check the deadline between reads of the data already available.
                read_chunk = getattr(resp, "read1", resp.read)
                while len(body) <= MAX_BODY_BYTES and time.monotonic() < deadline.expires_at:
                    chunk = read_chunk(min(64 * 1024, MAX_BODY_BYTES + 1 - len(body)))
                    if not chunk:
                        break
                    body.extend(chunk)
            if time.monotonic() >= deadline.expires_at:
                raise TimeoutError(_DEADLINE_MESSAGE)
            if len(body) > MAX_BODY_BYTES:
                raise ValueError("response body exceeds 2 MiB")
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("snapshot is not a JSON object")

            def scrub(text: str) -> str:
                return self._scrub(text, token)

            summary, alerts, analytics = _parse_snapshot_full(
                target, payload, checked_utc=utc_now(), scrub=scrub
            )
            return (
                self._scrub_text_fields(summary, token),
                tuple(self._scrub_text_fields(a, token) for a in alerts),
                self._scrub_analytics(analytics, token),
            )
        except Exception as exc:  # noqa: BLE001 - isolate every per-target failure
            if isinstance(exc, urllib.error.HTTPError):
                with suppress(OSError):
                    exc.close()
            if time.monotonic() >= deadline.expires_at:
                return self._timeout_result(target, token)
            return self._inactive_result(
                target, "unavailable", token, error=f"{type(exc).__name__}: {exc}"
            )
        finally:
            deadline.close()

    def _timeout_result(self, target: FleetTarget, token: str) -> _PollResult:
        return self._inactive_result(
            target, "unavailable", token, error=f"TimeoutError: {_DEADLINE_MESSAGE}"
        )

    def _poll_targets(self, targets: Sequence[FleetTarget], token: str) -> list[_PollResult]:
        results: list[_PollResult] = []
        pending: deque[FleetTarget] = deque()
        for target in targets:
            if target.status == "running":
                pending.append(target)
            else:
                results.append(self._inactive_result(target, "stopped", token))

        active: dict[Future[_PollResult], tuple[FleetTarget, _RequestDeadline]] = {}
        while pending or active:
            with self._pool_lock:
                self._polls = {slug: f for slug, f in self._polls.items() if not f.done()}
                # A fetch holds its slot and slug until it exits, even after timeout.
                while pending:
                    target = pending[0]
                    if target.slug in self._polls:
                        results.append(
                            self._inactive_result(
                                target,
                                "unavailable",
                                token,
                                error="previous snapshot poll is still active",
                            )
                        )
                    elif len(self._polls) < self._max_workers:
                        deadline = _RequestDeadline(self._timeout)
                        future = self._pool.submit(self._fetch_target, target, token, deadline)
                        self._polls[target.slug] = future
                        active[future] = (target, deadline)
                    else:
                        break
                    pending.popleft()
                occupied = set(self._polls.values())

            if not active:
                if (
                    not pending
                    or not wait(occupied, timeout=self._timeout, return_when=FIRST_COMPLETED).done
                ):
                    break
                continue

            next_deadline = min(deadline.expires_at for _, deadline in active.values())
            wait(
                active.keys() | occupied,
                timeout=max(0.0, next_deadline - time.monotonic()),
                return_when=FIRST_COMPLETED,
            )
            now = time.monotonic()
            for future, (target, deadline) in tuple(active.items()):
                if future.done():
                    try:
                        results.append(future.result())
                    except Exception as exc:  # noqa: BLE001 - isolate the failed worker
                        error = f"{type(exc).__name__}: {exc}"
                        results.append(
                            self._inactive_result(target, "unavailable", token, error=error)
                        )
                elif now >= deadline.expires_at:
                    deadline.cancel()
                    results.append(self._timeout_result(target, token))
                else:
                    continue
                del active[future]

        for target in pending:
            results.append(
                self._inactive_result(
                    target, "unavailable", token, error="snapshot poll workers are busy"
                )
            )
        return results

    def _build(self) -> FleetOverviewSnapshot:
        token = ""
        if self._token_provider is not None:
            try:
                token = self._token_provider()
            except Exception:  # noqa: BLE001
                token = ""
            if not isinstance(token, str):
                token = ""
        try:
            targets, source, error = self._targets_provider()
            results = self._poll_targets(targets, token)
            summaries = [r[0] for r in results]
            alerts = [a for r in results for a in r[1]]
            parts = [r[2] for r in results if len(r) > 2 and r[2] is not None]
            return aggregate_fleet(
                summaries,
                alerts,
                host=self._sample_host(token),
                analytics=aggregate_analytics(parts),
                coder_url=self._scrub(self._coder_url, token),
                discovery_source=self._scrub(source, token),
                discovery_error=self._scrub(error, token)[:300],
            )
        except Exception as exc:  # noqa: BLE001
            return aggregate_fleet(
                [],
                [],
                host=self._sample_host(token),
                analytics=aggregate_analytics([]),
                coder_url=self._scrub(self._coder_url, token),
                discovery_source=self._scrub("none", token),
                discovery_error=self._scrub(f"{type(exc).__name__}: {exc}", token)[:300],
            )

    def get_overview(self, *, force_refresh: bool = False) -> FleetOverviewSnapshot:
        with self._lock:
            try:
                now: float | None = self._clock()
            except Exception:  # noqa: BLE001
                now = None
            if (
                not force_refresh
                and self._cached is not None
                and now is not None
                and 0 <= now - self._cached_at < self._ttl
            ):
                return self._cached
            snap = self._build()
            try:
                self._cached_at = self._clock()
                self._cached = snap
            except Exception:  # noqa: BLE001
                self._cached = None
            return snap
