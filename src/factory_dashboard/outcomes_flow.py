"""Read-only Flow and Capacity metrics over Beads and dashboard snapshots."""

from __future__ import annotations

import datetime as dt
import math
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from itertools import pairwise

from factory_dashboard.models import (
    ConvoyOutcomeRollup,
    DrainSnapshot,
    FactoryPR,
    OutcomeRecord,
    QueueAgingBucket,
    RunRecord,
    ScorecardCapacity,
    ScorecardSpeed,
    StageTiming,
    TelemetrySample,
)
from factory_dashboard.telemetry import _is_factory_ready, _is_factory_work

_SCOPE_TYPES = frozenset({"convoy", "epic"})
_STOPPED_POLISH = frozenset(
    {"exhausted", "blocked", "zero_diff", "label_fail", "checkpoint_drift", "checkpoint_pushing"}
)
_POINTS = {"XS": 0.5, "S": 1.0, "M": 2.0, "L": 4.0, "XL": 8.0}


@dataclass(frozen=True)
class TrackDependency:
    """One period of a tracks edge with removal, shipment, and plan data."""

    convoy_id: str
    bead_id: str
    created_at: str
    removed_at: str = ""
    shipped: bool = False
    shipped_points: float | None = None
    shipped_at: str = ""
    planned_points: float | None = None
    observed_points: float | None = None


@dataclass(frozen=True)
class CIQueueEntry:
    """Earliest observed entry into the combined CI and merge queue."""

    pr_number: int
    bead_id: str
    entered_at: str


@dataclass(frozen=True)
class FleetUtilization:
    busy_slot_seconds: float = 0.0
    busy_observed_slot_seconds: float = 0.0
    starved_slot_seconds: float = 0.0
    starvation_observed_slot_seconds: float = 0.0
    throttled_slot_seconds: float = 0.0
    throttling_observed_slot_seconds: float = 0.0

    @property
    def busy_util_pct(self) -> float | None:
        return _percent(self.busy_slot_seconds, self.busy_observed_slot_seconds)

    @property
    def starvation_pct(self) -> float | None:
        return _percent(self.starved_slot_seconds, self.starvation_observed_slot_seconds)

    @property
    def mem_throttled_pct(self) -> float | None:
        return _percent(self.throttled_slot_seconds, self.throttling_observed_slot_seconds)


@dataclass(frozen=True)
class FlowCapacity:
    """Flow DTOs and the four live queue buckets, followed by the two draft subsets."""

    speed: ScorecardSpeed
    capacity: ScorecardCapacity
    stage_timings: tuple[StageTiming, ...]
    outcomes: tuple[OutcomeRecord, ...]
    convoys: tuple[ConvoyOutcomeRollup, ...]
    queue_aging: tuple[QueueAgingBucket, ...]
    track_history: tuple[TrackDependency, ...]
    ci_queue_history: tuple[CIQueueEntry, ...] = ()
    processing_s: float = 0.0
    delivery_s: float = 0.0


@dataclass(frozen=True)
class _Bead:
    title: str
    issue_type: str
    status: str
    created: dt.datetime | None
    started: dt.datetime | None
    closed: dt.datetime | None
    delivered_on_close: bool
    factory: bool
    ready: bool
    blocks: frozenset[str]
    tracks: dict[str, dt.datetime | None]
    points: float | None


@dataclass
class _TrackInterval:
    removed: dt.datetime | None = None
    shipped: bool = False
    shipped_points: float | None = None
    shipped_at: dt.datetime | None = None
    planned_points: float | None = None
    observed_points: float | None = None


type _TrackIntervals = dict[tuple[str, dt.datetime], _TrackInterval]


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _utc(value: dt.datetime) -> dt.datetime:
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)


def _timestamp(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return _utc(dt.datetime.fromisoformat(value))
    except (ValueError, OverflowError):
        return None


def _iso(value: dt.datetime | None) -> str:
    return value.isoformat().replace("+00:00", "Z") if value is not None else ""


def _elapsed(start: dt.datetime | None, end: dt.datetime | None) -> float | None:
    return (
        (end - start).total_seconds()
        if start is not None and end is not None and end >= start
        else None
    )


def _index_beads(rows: Iterable[object]) -> dict[str, _Bead]:
    beads: dict[str, _Bead] = {}
    for row in rows:
        if not isinstance(row, dict) or not (bead_id := _text(row.get("id"))):
            continue
        if bead_id.startswith("gc-wisp-") or row.get("ephemeral") is True:
            continue
        blocks: set[str] = set()
        tracks: dict[str, dt.datetime | None] = {}
        deps = row.get("dependencies")
        for dep in deps if isinstance(deps, list) else ():
            if not isinstance(dep, dict):
                continue
            other = _text(dep.get("depends_on_id")) or _text(dep.get("id"))
            if not other:
                continue
            kind = dep.get("type") or dep.get("dependency_type")
            if kind == "blocks":
                blocks.add(other)
            elif kind == "tracks" and other != bead_id:
                time = _timestamp(dep.get("created_at"))
                previous = tracks.get(other)
                if previous is None or (time is not None and time < previous):
                    tracks[other] = time
        beads[bead_id] = _Bead(
            title=_text(row.get("title")),
            issue_type=_text(row.get("issue_type")),
            status=_text(row.get("status")),
            created=_timestamp(row.get("created_at")),
            started=_timestamp(row.get("started_at")),
            closed=_timestamp(row.get("closed_at")),
            delivered_on_close=_text(row.get("close_reason")).startswith("Merged via Gas City ("),
            factory=_is_factory_work(row),
            ready=_is_factory_ready(row) and not row.get("is_blocked"),
            blocks=frozenset(blocks),
            tracks=tracks,
            points=_POINTS.get(_text(row.get("effort_tier")).upper()),
        )
    return beads


def _unblocked(bead: _Bead, beads: Mapping[str, _Bead]) -> dt.datetime | None:
    unblocked = bead.created
    for key in bead.blocks:
        dep = beads.get(key)
        if dep is None or dep.status != "closed" or dep.closed is None or unblocked is None:
            return None
        unblocked = max(unblocked, dep.closed)
    return unblocked


def _percentile(ordered: Sequence[float], p: float) -> float | None:
    if not ordered:
        return None
    rank = (len(ordered) - 1) * p
    lower, upper = math.floor(rank), math.ceil(rank)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (rank - lower)


def _percent(numerator: float, denominator: float) -> float | None:
    return 100 * numerator / denominator if denominator > 0 else None


def _stage(name: str, values: Iterable[float]) -> StageTiming:
    ordered = sorted(values)
    return StageTiming(
        stage_name=name,
        source="coarse",
        p50_s=_percentile(ordered, 0.50),
        p90_s=_percentile(ordered, 0.90),
        p95_s=_percentile(ordered, 0.95),
        n=len(ordered),
    )


def _delivery_runs(
    beads: Mapping[str, _Bead],
    runs: Iterable[RunRecord],
    merged_at: Mapping[str, str | None],
    now: dt.datetime,
) -> tuple[dict[str, list[tuple[dt.datetime, float]]], dict[str, dt.datetime | None]]:
    attempts: dict[str, list[tuple[dt.datetime, float]]] = defaultdict(list)
    merges: dict[str, dt.datetime | None] = {}
    for run in runs:
        bead = beads.get(run.bead_id)
        if bead is None:
            continue
        time = _timestamp(run.ts_utc)
        if time is not None and (time > now or (bead.created is not None and time < bead.created)):
            continue
        if time is not None and math.isfinite(run.wall_s) and run.wall_s >= 0:
            attempts[run.bead_id].append((time, run.wall_s))
        if merged_at.get(run.bead_id, "") is None:
            continue
        if run.outcome == "merged" or run.merge_sha.strip():
            previous = merges.setdefault(run.bead_id, None)
            if time is not None and (previous is None or time > previous):
                merges[run.bead_id] = time
    for key, value in merged_at.items():
        bead = beads.get(key)
        time = _timestamp(value)
        if bead is not None and time is not None and time <= now:
            if bead.created is None or time >= bead.created:
                merges[key] = time
    return attempts, merges


def _bead_flow(
    beads: Mapping[str, _Bead],
    attempts: Mapping[str, Sequence[tuple[dt.datetime, float]]],
    merge_times: Mapping[str, dt.datetime | None],
    repo_slug: str,
    now: dt.datetime,
) -> tuple[tuple[OutcomeRecord, ...], tuple[StageTiming, ...], float, float]:
    metrics: dict[str, list[float]] = {
        "bead_lead_time": [],
        "ready_to_claim_queue_wait": [],
        "active_delivery_cycle": [],
    }
    outcomes: list[OutcomeRecord] = []
    processing = available = 0.0
    for key, bead in sorted(beads.items()):
        if not bead.factory:
            continue
        started = bead.started if bead.started is not None and bead.started <= now else None
        if started is not None and bead.created is not None and started < bead.created:
            started = None
        unblocked = _unblocked(bead, beads)
        wait = _elapsed(unblocked, started)
        if bead.status != "closed":
            if wait is not None:
                metrics["ready_to_claim_queue_wait"].append(wait)
            continue
        merged = merge_times.get(key)
        closed = bead.closed if bead.closed is not None and bead.closed <= now else None
        durations = (
            _elapsed(bead.created, merged or closed),
            wait,
            _elapsed(started, merged),
        )
        stages = []
        for (stage, samples), seconds in zip(metrics.items(), durations, strict=True):
            if seconds is not None:
                samples.append(seconds)
                stages.append(StageTiming(stage_name=stage, duration_s=seconds, source="coarse"))
        elapsed = _elapsed(unblocked, merged)
        if elapsed and unblocked is not None and key in attempts:
            available += elapsed
            # A run is timestamped at completion. Clip its wall time to the delivery window.
            for end, wall_s in attempts[key]:
                end_s = (end - unblocked).total_seconds()
                processing += max(0.0, min(end_s, elapsed) - max(0.0, end_s - wall_s))
        outcomes.append(
            OutcomeRecord(
                bead_id=key,
                repo_slug=repo_slug,
                title=bead.title,
                created_ts=_iso(bead.created),
                unblocked_ts=_iso(unblocked),
                started_ts=_iso(started),
                merged_ts=_iso(merged),
                stage_timings=tuple(stages),
            )
        )
    return (
        tuple(outcomes),
        tuple(_stage(k, v) for k, v in metrics.items()),
        processing,
        available,
    )


def _track_history(
    beads: Mapping[str, _Bead], archive: Iterable[TrackDependency], now: dt.datetime
) -> dict[str, _TrackIntervals]:
    history: dict[str, _TrackIntervals] = defaultdict(dict)
    for edge in archive:
        time = _timestamp(edge.created_at)
        if time is None:
            continue
        interval = history[edge.convoy_id].setdefault((edge.bead_id, time), _TrackInterval())
        removed = _timestamp(edge.removed_at)
        if (
            removed is not None
            and time <= removed
            and (interval.removed is None or removed < interval.removed)
        ):
            interval.removed = removed
        if edge.shipped:
            interval.shipped = True
            weight = edge.shipped_points
            if weight is not None and math.isfinite(weight) and weight > 0:
                interval.shipped_points = weight
            shipped_at = _timestamp(edge.shipped_at)
            if shipped_at is not None and time <= shipped_at <= now:
                interval.shipped_at = shipped_at
        weight = edge.planned_points
        if weight is not None and math.isfinite(weight) and weight > 0:
            interval.planned_points = weight
        weight = edge.observed_points
        if weight is not None and math.isfinite(weight) and weight > 0:
            interval.observed_points = weight
    for key, bead in beads.items():
        if bead.issue_type not in _SCOPE_TYPES:
            continue
        recorded = history[key]
        for (child, linked), interval in recorded.items():
            if interval.removed is not None or linked > now:
                continue
            current = bead.tracks.get(child)
            if child not in bead.tracks:
                interval.removed = now
            elif current is not None and linked < current <= now:
                interval.removed = current
        for child, time in bead.tracks.items():
            if time is not None and time <= now:
                recorded.setdefault((child, time), _TrackInterval())
    return history


def _critical_path(remaining: set[str], beads: Mapping[str, _Bead]) -> int | None:
    graph: dict[str, set[str]] = {}
    pending = list(remaining)
    while pending:
        key = pending.pop()
        if key in graph:
            continue
        blocks: set[str] = set()
        for dep in beads[key].blocks:
            blocker = beads.get(dep)
            if blocker is None:
                return None
            if blocker.status != "closed":
                blocks.add(dep)
        graph[key] = blocks
        pending.extend(blocks)
    lengths: dict[str, int] = {}
    try:
        for key in TopologicalSorter(graph).static_order():
            lengths[key] = 1 + max((lengths[dep] for dep in graph[key]), default=0)
    except CycleError:
        return None
    return max(lengths.values(), default=0)


def _sum_points(keys: set[str], points: Mapping[str, float]) -> float | None:
    return sum(points[key] for key in keys) if keys <= points.keys() else None


def _convoy_shipments(
    tracks: Mapping[str, dt.datetime | None],
    recorded: _TrackIntervals,
    deliveries: Mapping[str, dt.datetime | None],
    points: Mapping[str, float],
    now: dt.datetime,
) -> tuple[dict[str, dt.datetime | None], dict[str, float]]:
    tracked = {child for child, _ in recorded}
    removed = {child for (child, _), interval in recorded.items() if interval.removed is not None}
    shipped: dict[str, dt.datetime | None] = {
        child: None
        for child, linked in tracks.items()
        if linked is None and child not in tracked and child in deliveries
    }
    shipped_points: dict[str, float] = {}
    for (child, linked), interval in recorded.items():
        if linked > now:
            continue
        active = interval.removed is None and child in tracks
        delivered = deliveries.get(child)
        if delivered is None:
            # Legacy shipment evidence without a date can count on an uninterrupted link.
            confirmed = active and child in deliveries and child not in removed
        else:
            confirmed = linked <= delivered and (
                active if interval.removed is None else delivered < interval.removed
            )
        if confirmed:
            interval.shipped = True
            interval.shipped_at = interval.shipped_at or delivered
        if not interval.shipped:
            continue
        previous = shipped.setdefault(child, None)
        shipped_at = interval.shipped_at
        if shipped_at is not None and (previous is None or shipped_at < previous):
            shipped[child] = shipped_at
        interval.shipped_points = points.get(child, interval.shipped_points)
        if interval.shipped_points is not None:
            shipped_points[child] = interval.shipped_points
    return shipped, shipped_points


def _convoys(
    beads: Mapping[str, _Bead],
    history: Mapping[str, _TrackIntervals],
    merge_times: Mapping[str, dt.datetime | None],
    points: Mapping[str, float],
    points_per_day: float | None,
    p50_cycle: float | None,
    repo_slug: str,
    now: dt.datetime,
) -> tuple[ConvoyOutcomeRollup, ...]:
    result: list[ConvoyOutcomeRollup] = []
    deliveries: dict[str, dt.datetime | None] = {}
    for key, bead in beads.items():
        if bead.status != "closed" or (bead.closed is not None and bead.closed > now):
            continue
        if key in merge_times or bead.delivered_on_close:
            merged = merge_times.get(key)
            deliveries[key] = (
                max(merged, bead.closed)
                if merged is not None and bead.closed is not None
                else merged or bead.closed
            )

    for key, bead in sorted(beads.items()):
        if bead.issue_type not in _SCOPE_TYPES:
            continue
        recorded = history.get(key, {})
        frozen = bead.created is not None and now - bead.created >= dt.timedelta(hours=1)
        if bead.created is None:
            planned, added = {}, set()
        else:
            cutoff = bead.created + min(dt.timedelta(hours=1), now - bead.created)
            planned = {
                child: interval
                for (child, linked), interval in recorded.items()
                if linked <= cutoff and (interval.removed is None or cutoff < interval.removed)
            }
            added = {child for child, linked in recorded if cutoff < linked <= now} - planned.keys()
        original = set(planned)
        current = bead.tracks.keys() & beads.keys()
        shipped, shipped_points = _convoy_shipments(bead.tracks, recorded, deliveries, points, now)
        convoy_points = {}
        for child, interval in planned.items():
            weight = (
                interval.planned_points
                or points.get(child)
                or interval.observed_points
                or shipped_points.get(child)
            )
            if weight is not None:
                convoy_points[child] = weight
                if frozen:
                    interval.planned_points = weight
                    interval.observed_points = None
                else:
                    interval.observed_points = weight
        shipped_original = original & shipped.keys()
        planned_pts = _sum_points(original, convoy_points)
        shipped_pts = _sum_points(shipped_original, convoy_points)
        remaining = {child for child in current if beads[child].status != "closed"}
        remaining_pts = _sum_points(remaining, points)
        completed = bead.closed
        if bead.status != "closed":
            required = original | bead.tracks.keys() | shipped.keys()
            dates = [when for child in required if (when := shipped.get(child)) is not None]
            completed = (
                max(dates) if dates and len(dates) == len(required) and not remaining else None
            )
        eta = ""
        if (
            bead.status != "closed"
            and remaining
            and (path := _critical_path(remaining, beads)) is not None
        ):
            estimates = []
            if p50_cycle is not None:
                estimates.append(path * p50_cycle)
            if remaining_pts is not None and points_per_day is not None and points_per_day > 0:
                estimates.append(remaining_pts / points_per_day * 86400)
            if estimates and math.isfinite(max(estimates)):
                try:
                    eta = _iso(now + dt.timedelta(seconds=max(estimates)))
                except OverflowError:
                    pass
        result.append(
            ConvoyOutcomeRollup(
                convoy_id=key,
                repo_slug=repo_slug,
                title=bead.title,
                planned_original=len(original),
                shipped_original=len(shipped_original),
                shipped=len(shipped),
                descoped=len(original - current),
                added_creep=len(added),
                say_do_pct=_percent(len(shipped_original), len(original)),
                weighted_say_do_pct=(
                    _percent(shipped_pts, planned_pts)
                    if shipped_pts is not None and planned_pts is not None
                    else None
                ),
                scope_creep_pct=_percent(len(added), len(original)),
                lead_time_s=_elapsed(bead.created, completed),
                remaining_pts=remaining_pts,
                eta_utc=eta,
            )
        )
    return tuple(result)


def compute_fleet_utilization(
    history: Iterable[TelemetrySample],
    *,
    workers_configured: int = 0,
    max_sample_gap_s: float | None = None,
) -> FleetUtilization:
    """Integrate the observed slot counts between samples, including idle time in the denominator.

    Legacy samples with absent counts contribute no slot time to the affected metric.
    A single timestamp gives an instantaneous estimate (for a newly started buffer).
    When a maximum sample gap is given, longer intervals are unobserved.
    """
    samples = {
        time: sample for sample in history if (time := _timestamp(sample.ts_utc)) is not None
    }
    ordered = sorted(samples)
    intervals = [(start, (end - start).total_seconds()) for start, end in pairwise(ordered)]
    if len(ordered) == 1:
        intervals.append((ordered[0], 1.0))

    busy_time = busy_capacity = starved_time = starved_capacity = mem_time = mem_capacity = 0.0
    for start, seconds in intervals:
        if max_sample_gap_s is not None and seconds > max_sample_gap_s:
            continue
        sample = samples[start]
        busy, idle, throttled = sample.workers_busy, sample.workers_idle, sample.workers_throttled
        known = [value for value in (busy, idle, throttled) if value is not None]
        if not known:
            continue
        observed_slots = sum(known)
        slots = observed_slots if len(known) == 3 else workers_configured
        if slots <= 0 or observed_slots > slots or any(value < 0 for value in known):
            continue
        capacity = slots * seconds
        if busy is not None:
            busy_time += busy * seconds
            busy_capacity += capacity
        if throttled is not None:
            mem_time += throttled * seconds
            mem_capacity += capacity
        if sample.ready_backlog == 0:
            starved_capacity += capacity
        elif (sample.ready_backlog or 0) > 0 and idle is not None and throttled is not None:
            starved_capacity += capacity
            starved_time += (idle + throttled) * seconds
    return FleetUtilization(
        busy_slot_seconds=busy_time,
        busy_observed_slot_seconds=busy_capacity,
        starved_slot_seconds=starved_time,
        starvation_observed_slot_seconds=starved_capacity,
        throttled_slot_seconds=mem_time,
        throttling_observed_slot_seconds=mem_capacity,
    )


def _queue(name: str, entries: Sequence[tuple[float | None, str]]) -> QueueAgingBucket:
    ordered = sorted(age for age, _ in entries if age is not None)
    return QueueAgingBucket(
        queue=name,
        depth=len(entries),
        oldest_age_s=ordered[-1] if ordered else None,
        p90_age_s=_percentile(ordered, 0.90),
        pr_urls=tuple(url for _, url in entries if url),
    )


def _queues(
    beads: Mapping[str, _Bead],
    prs: Iterable[FactoryPR],
    drain: DrainSnapshot,
    ci_queue_history: Iterable[CIQueueEntry],
    max_polish_passes: int,
    now: dt.datetime,
) -> tuple[tuple[QueueAgingBucket, ...], tuple[CIQueueEntry, ...]]:
    open_prs = {pr.number: pr for pr in prs}
    shepherds = {pr.pr_number: pr for pr in drain.active_shepherd_prs}
    active = set(drain.active_beads)
    active.update(pr.bead_id for pr in open_prs.values())
    active.update(pr.bead_id for pr in shepherds.values())
    ready = [
        (_elapsed(_unblocked(bead, beads), now), "")
        for key, bead in beads.items()
        if bead.ready
        and key not in active
        and all(
            (dep := beads.get(dep_id)) is not None and dep.status == "closed"
            for dep_id in bead.blocks
        )
    ]
    polishes = {entry.key: entry for entry in drain.draft_polish}
    auto, exhausted, human, ci = [], [], [], []
    for number, pr in sorted(open_prs.items()):
        item = (_elapsed(_timestamp(pr.created_at), now), pr.url)
        needs_owner = pr.has_needs_owner or "needs-owner" in pr.labels
        if pr.is_draft or needs_owner:
            shepherds.pop(number, None)
        if needs_owner or (not pr.is_draft and number not in shepherds):
            human.append(item)
        if not pr.is_draft:
            continue

        polish = polishes.get(f"{drain.repo_slug}#{number}") or polishes.get(str(number))
        passes, status = pr.draft_polish_passes, pr.draft_polish_status
        if polish is not None and polish.bead_id == pr.bead_id and not status:
            passes, status = polish.passes, polish.last_status
        if (
            pr.has_external_blocker
            or "external-blocker" in pr.labels
            or status in _STOPPED_POLISH
            or (passes >= max_polish_passes and status != "in_progress")
        ):
            exhausted.append(item)
        elif not needs_owner:
            auto.append(item)

    previous = {
        (entry.pr_number, entry.bead_id): time
        for entry in ci_queue_history
        if (time := _timestamp(entry.entered_at)) is not None and time <= now
    }
    queue_history = []
    for number, pr in sorted(shepherds.items()):
        entered = _timestamp(pr.ts_utc)
        if entered is None or entered > now:
            entered = now
            elapsed = pr.elapsed_s
            if elapsed is not None and math.isfinite(elapsed) and elapsed >= 0:
                try:
                    entered = now - dt.timedelta(seconds=elapsed)
                except OverflowError:
                    pass
        entered = min(entered, previous.get((number, pr.bead_id), now))
        queue_history.append(CIQueueEntry(number, pr.bead_id, _iso(entered)))
        url = pr.pr_url or (open_prs[number].url if number in open_prs else "")
        ci.append(((now - entered).total_seconds(), url))
    return (
        (
            _queue("ready_backlog", ready),
            _queue("draft_hold", auto + exhausted),
            _queue("human_review", human),
            _queue("ci_merge_queue", ci),
            _queue("auto_polishing", auto),
            _queue("exhausted_or_blocked", exhausted),
        ),
        tuple(queue_history),
    )


def _binding_constraint(
    ready: QueueAgingBucket,
    human: QueueAgingBucket,
    ci: QueueAgingBucket,
    exhausted: QueueAgingBucket,
    workers: int,
    shepherd_workers: int,
    util: FleetUtilization,
) -> str:
    if (human.p90_age_s or 0) > 4 * 3600 or (workers > 0 and exhausted.depth >= workers):
        return "HUMAN_BANDWIDTH_BOUND"
    if workers > 0 and (util.busy_util_pct or 0) > 85 and ready.depth > 2 * workers:
        return "CAPACITY_BOUND"
    if (util.mem_throttled_pct or 0) > 15:
        return "MEM_BOUND"
    if (shepherd_workers > 0 and ci.depth >= shepherd_workers) or (ci.p90_age_s or 0) > 20 * 60:
        return "CI_MERGIFY_BOUND"
    return "HEALTHY"


def build_flow_capacity(
    bead_rows: Iterable[object],
    *,
    runs: Iterable[RunRecord] | None = None,
    prs: Iterable[FactoryPR] = (),
    drain: DrainSnapshot | None = None,
    telemetry_history: Iterable[TelemetrySample] = (),
    merged_at: Mapping[str, str | None] | None = None,
    track_history: Iterable[TrackDependency] = (),
    ci_queue_history: Iterable[CIQueueEntry] = (),
    outcome_points: Mapping[str, float] | None = None,
    rolling_7d_pts_per_day: float | None = None,
    max_draft_polish_passes: int = 2,
    now_utc: dt.datetime | None = None,
) -> FlowCapacity:
    """Build metrics for one workspace using historical runs and merge times by bead ID.

    Pass the returned track and CI queue histories to the next workspace snapshot.
    Track intervals record membership at the cutoff, using the first observed absence
    as the removal time. CI aging starts at the first observation when the source has
    no usable entry timing and resets when the PR leaves the queue. Flow efficiency
    sums the portion of attempts inside the delivery window. A null entry in
    ``merged_at`` suppresses inference from runs for that bead. Convoy shipment requires
    a closed bead with merge evidence or Gas City's delivery close reason. Track history
    retains confirmed shipments and known frozen plan weights if the bead or merge
    record disappears. Open convoys complete at the last required shipment. ETA uses
    throughput and the open dependency path floor. Stalled drafts
    awaiting an owner count in both draft hold and human review.
    """
    drain = drain or DrainSnapshot()
    now = _utc(now_utc) if now_utc is not None else dt.datetime.now(dt.UTC)
    beads = _index_beads(bead_rows)
    attempts, merge_times = _delivery_runs(
        beads, runs if runs is not None else drain.recent_runs, merged_at or {}, now
    )
    outcomes, stages, processing_s, delivery_s = _bead_flow(
        beads, attempts, merge_times, drain.repo_slug, now
    )
    history = _track_history(beads, track_history, now)
    points = {key: bead.points for key, bead in beads.items() if bead.points is not None}
    points.update(
        {
            key: value
            for key, value in (outcome_points or {}).items()
            if math.isfinite(value) and value > 0
        }
    )
    lead, _, cycle = stages
    convoys = _convoys(
        beads,
        history,
        merge_times,
        points,
        rolling_7d_pts_per_day,
        cycle.p50_s,
        drain.repo_slug,
        now,
    )
    queues, queue_history = _queues(
        beads, prs, drain, ci_queue_history, max_draft_polish_passes, now
    )
    ready, _, human, ci, _, exhausted = queues
    utilization = compute_fleet_utilization(
        telemetry_history, workers_configured=drain.workers_configured
    )
    planned = sum(c.planned_original for c in convoys)
    return FlowCapacity(
        speed=ScorecardSpeed(
            bead_lead_p50_s=lead.p50_s,
            bead_lead_p90_s=lead.p90_s,
            bead_lead_p95_s=lead.p95_s,
            flow_efficiency_pct=_percent(processing_s, delivery_s),
            n=lead.n,
        ),
        capacity=ScorecardCapacity(
            convoy_say_do_pct=_percent(sum(c.shipped_original for c in convoys), planned),
            scope_creep_pct=_percent(sum(c.added_creep for c in convoys), planned),
            binding_constraint=_binding_constraint(
                ready,
                human,
                ci,
                exhausted,
                drain.workers_configured,
                drain.shepherd_workers,
                utilization,
            ),
            busy_util_pct=utilization.busy_util_pct,
            starvation_pct=utilization.starvation_pct,
        ),
        stage_timings=(
            *stages,
            _stage(
                "convoy_lead_time", (c.lead_time_s for c in convoys if c.lead_time_s is not None)
            ),
        ),
        outcomes=outcomes,
        convoys=convoys,
        queue_aging=queues,
        processing_s=processing_s,
        delivery_s=delivery_s,
        track_history=tuple(
            TrackDependency(
                convoy,
                child,
                _iso(linked),
                _iso(interval.removed),
                shipped=interval.shipped,
                shipped_points=interval.shipped_points,
                shipped_at=_iso(interval.shipped_at),
                planned_points=interval.planned_points,
                observed_points=interval.observed_points,
            )
            for convoy, recorded in sorted(history.items())
            for (child, linked), interval in sorted(recorded.items())
        ),
        ci_queue_history=queue_history,
    )
