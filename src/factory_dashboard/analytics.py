"""Cost & wall-clock analytics engine for ``drain-runs.jsonl`` (v0.3, V03-2).

Read-only: parses drain run records, attributes cost across parallel runs,
joins live Beads data, and builds per-task / per-epic / time-bucket rollups
plus a formula-injection-safe, secret-scrubbed CSV export.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import math
import os
import re
import stat
import subprocess
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from factory_dashboard.models import (
    AnalyticsSnapshot,
    EpicCostRollup,
    TaskAttemptSummary,
    TaskCostRollup,
    TimeBucketMetrics,
    utc_now,
)
from factory_dashboard.telemetry import _parse_issue_list, scrub_secret

type JsonObject = dict[str, object]

MAX_RUNS_BYTES = 16 * 1024 * 1024
HOURLY_BUCKETS = 48
DAILY_BUCKETS = 30
MONTHLY_BUCKETS = 12
EPIC_TYPES = frozenset({"convoy", "epic"})
LIVE_STATUSES = frozenset({"closed", "in_progress", "open", "blocked"})
CSV_VIEWS = ("tasks", "epics", "hourly", "daily", "monthly")
MODE_EXACT = "exact"
MODE_WEIGHTED = "concurrency_weighted"
MODE_EMPTY = "empty"

_SECRET_ENV_VARS = ("CODER_API_TOKEN", "LITELLM_API_KEY", "GITHUB_TOKEN")
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
)
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_OVERRIDE_REASON_RE = re.compile(
    r"^(?:(?:manual|human|operator) (?:(?:gate )?override|close|closure|merge|promotion|takeover)"
    r"|(?:gate )?override"
    r"|(?:pr )?(?:manually (?:closed|merged|promoted)"
    r"|(?:closed|merged|promoted) (?:manually|externally|by (?:a )?(?:human|operator))))\b",
    re.IGNORECASE,
)
REDACTED = "[REDACTED]"


# --------------------------------------------------------------------- helpers
def scrub_text(text: str) -> str:
    """Remove configured secret values and well-known token shapes."""
    for name in _SECRET_ENV_VARS:
        text = scrub_secret(text, os.environ.get(name, ""))
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _is_override_reason(value: object) -> bool:
    reason = _text(value).strip().replace("_", " ").replace("-", " ")
    return _OVERRIDE_REASON_RE.match(reason) is not None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _parse_ts(value: str) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=dt.UTC)
        return parsed.astimezone(dt.UTC)
    except (ValueError, OverflowError):
        return None


# ---------------------------------------------------------------------- reader
def read_run_lines(path: Path, max_bytes: int = MAX_RUNS_BYTES) -> list[JsonObject]:
    """Read valid JSON-object lines; tolerate partial/malformed lines.

    Files larger than ``max_bytes`` are read from the tail (newest records),
    dropping a partial first line. Missing, unreadable, or symlinked files and
    state directories return ``[]``.
    """
    try:
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # A FIFO must not block while waiting for a writer.
            fd = os.open(
                path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd
            )
        finally:
            os.close(directory_fd)
    except OSError:
        return []
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return []
        truncated = info.st_size > max_bytes
        if truncated:
            # Include the byte before the tail to detect a line boundary.
            os.lseek(fd, info.st_size - max_bytes - 1, os.SEEK_SET)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(max_bytes + 1 if truncated else max_bytes)
    except OSError:
        return []
    finally:
        os.close(fd)
    if truncated:
        if raw[:1] == b"\n":
            raw = raw[1:]  # tail starts exactly at a line boundary; keep first row
        else:
            _, _, raw = raw.partition(b"\n")  # drop the partial first line
    lines = raw.split(b"\n")
    records: list[JsonObject] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(entry, dict):
            records.append(entry)
    return records


# ----------------------------------------------------------------- attribution
@dataclass(frozen=True)
class _Run:
    bead_id: str
    title: str
    ts: dt.datetime | None
    ts_utc: str
    outcome: str
    status: str
    lane: str
    wall_s: float
    raw_cost: float
    exact_cost: float | None
    is_resume: bool
    pr_url: str
    merge_sha: str
    failure_reason: str
    project_slug: str
    has_override: bool


def _run_completion(entry: JsonObject) -> tuple[dt.datetime | None, str]:
    """Use the explicit completion timestamp, falling back to the legacy timestamp."""
    end_ts = _text(entry.get("end_ts"))
    ts = _parse_ts(end_ts)
    if ts is not None:
        return ts, end_ts
    ts_utc = _text(entry.get("ts_utc"))
    return _parse_ts(ts_utc), ts_utc or end_ts


def _to_run(entry: JsonObject) -> _Run | None:
    bead_id = _text(entry.get("bead_id"))
    if not bead_id:
        return None
    ts, ts_utc = _run_completion(entry)
    exact = _number(entry.get("exact_cost_usd"))
    raw = _number(entry.get("cost_usd"))
    wall = _number(entry.get("wall_s"))
    return _Run(
        bead_id=bead_id,
        title=_text(entry.get("title")),
        ts=ts,
        ts_utc=ts_utc,
        outcome=_text(entry.get("outcome")),
        status=_text(entry.get("status")),
        lane=_text(entry.get("lane")),
        wall_s=max(0.0, wall or 0.0),
        raw_cost=max(0.0, raw if raw is not None else (exact or 0.0)),
        exact_cost=None if exact is None else max(0.0, exact),
        is_resume=entry.get("is_resume") is True,
        pr_url=_text(entry.get("pr_url")),
        merge_sha=_text(entry.get("merge_sha")),
        failure_reason=_text(entry.get("failure_reason")),
        project_slug=_text(entry.get("project_slug")),
        has_override=(
            entry.get("human_override") is True
            or entry.get("promotion_source") == "external"
            or entry.get("draft_status") == "merged_external"
            or entry.get("docs_sync") == "reconciled"
            or _is_override_reason(entry.get("failure_reason"))
        ),
    )


def concurrency_weights(runs: Sequence[_Run]) -> list[float]:
    """Sweep-line weights in [0, 1]: mean of 1/concurrency over each run's span.

    Each run occupies ``[end_ts - wall_s, end_ts]``. Runs without a usable
    interval keep weight 1.0.
    """
    weights = [1.0] * len(runs)
    events: list[tuple[float, int, int]] = []
    for idx, run in enumerate(runs):
        if run.ts is None or run.wall_s <= 0:
            continue
        end = run.ts.timestamp()
        events.append((end - run.wall_s, 1, idx))
        events.append((end, 0, idx))
    events.sort()
    cum = 0.0
    active = 0
    last_t = 0.0
    at_start: dict[int, float] = {}
    for t, kind, idx in events:
        if active > 0:
            cum += (t - last_t) / active
        last_t = t
        if kind == 1:
            at_start[idx] = cum
            active += 1
        else:
            active -= 1
            weights[idx] = min(1.0, max(0.0, (cum - at_start[idx]) / runs[idx].wall_s))
    return weights


def attribute_costs(runs: Sequence[_Run]) -> tuple[list[float], str]:
    """Return per-run attributed cost and the attribution mode."""
    if not runs:
        return [], MODE_EMPTY
    if all(run.exact_cost is not None for run in runs):
        return [run.exact_cost or 0.0 for run in runs], MODE_EXACT
    weights = concurrency_weights(runs)
    costs = [
        run.exact_cost if run.exact_cost is not None else run.raw_cost * w
        for run, w in zip(runs, weights, strict=True)
    ]
    return costs, MODE_WEIGHTED


# ----------------------------------------------------------------------- beads
@dataclass(frozen=True)
class BeadsIndex:
    status: dict[str, str]
    title: dict[str, str]
    parent: dict[str, str]  # bead_id -> epic/convoy id
    override_closures: frozenset[str] = frozenset()


def _dep_edges(issue: JsonObject) -> Iterable[tuple[str, str]]:
    """Yield (kind, other_id) from an issue's dependency list."""
    deps = issue.get("dependencies")
    if not isinstance(deps, list):
        return
    for dep in deps:
        if isinstance(dep, dict):
            kind = _text(dep.get("type")) or _text(dep.get("dependency_type"))
            other = _text(dep.get("depends_on_id")) or _text(dep.get("id"))
        elif isinstance(dep, str):
            kind, other = "", dep
        else:
            continue
        if other:
            yield kind, other


def build_beads_index(issues: Iterable[object]) -> BeadsIndex:
    items = [i for i in issues if isinstance(i, dict) and _text(i.get("id"))]
    status: dict[str, str] = {}
    title: dict[str, str] = {}
    containers: set[str] = set()
    override_closures: set[str] = set()
    for issue in items:
        bead = _text(issue["id"])
        live_status = _text(issue.get("status")).lower().replace("-", "_")
        if live_status == "open" and issue.get("is_blocked"):
            live_status = "blocked"
        status[bead] = live_status
        title[bead] = _text(issue.get("title"))
        if live_status == "closed" and _is_override_reason(issue.get("close_reason")):
            override_closures.add(bead)
        if _text(issue.get("issue_type")).lower() in EPIC_TYPES:
            containers.add(bead)
    parent: dict[str, str] = {}

    def link(child: str, container: str) -> None:
        if container in containers and child != container:
            parent.setdefault(child, container)

    for issue in sorted(items, key=lambda i: _text(i["id"])):
        bead = _text(issue["id"])
        for key in ("parent", "parent_id"):
            if _text(issue.get(key)):
                link(bead, _text(issue[key]))
        for kind, other in _dep_edges(issue):
            if kind == "tracks":
                link(other, bead)
            elif kind in ("parent", "parent-child", "parent_child"):
                link(bead, other)
    return BeadsIndex(status, title, parent, frozenset(override_closures))


def load_beads_via_bd(
    repo_dir: Path | None = None,
    beads_dir: Path | None = None,
    timeout_s: float = 20.0,
) -> list[object] | None:
    """Read-only ``bd list --all --limit 0 --json``; ``None`` on failure.

    Mirrors the backlog reader's project selection (cwd=repo_dir, BEADS_DIR
    set from config and never inherited) and response parsing.
    """
    try:
        env = os.environ.copy()
        env.pop("LITELLM_API_KEY", None)
        env.pop("BEADS_DIR", None)
        if beads_dir is not None:
            env["BEADS_DIR"] = str(beads_dir)
        proc = subprocess.run(
            ["bd", "list", "--all", "--limit", "0", "--json"],
            cwd=str(repo_dir) if repo_dir is not None else None,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return list(_parse_issue_list(proc.stdout))
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return None


# --------------------------------------------------------------------- rollups
def _bucket_keys(now: dt.datetime) -> tuple[list[str], list[str], list[str]]:
    hour = now.replace(minute=0, second=0, microsecond=0)
    hourly = [
        (hour - dt.timedelta(hours=i)).strftime("%Y-%m-%dT%H:00Z")
        for i in range(HOURLY_BUCKETS - 1, -1, -1)
    ]
    daily = [
        (now - dt.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(DAILY_BUCKETS - 1, -1, -1)
    ]
    monthly: list[str] = []
    year, month = now.year, now.month
    for _ in range(MONTHLY_BUCKETS):
        monthly.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    monthly.reverse()
    return hourly, daily, monthly


def _buckets(
    keys: list[str], fmt: str, runs: Sequence[_Run], costs: Sequence[float]
) -> tuple[TimeBucketMetrics, ...]:
    acc = {k: [0, 0, 0.0, 0.0, 0.0] for k in keys}
    for run, cost in zip(runs, costs, strict=True):
        if run.ts is None:
            continue
        slot = acc.get(run.ts.strftime(fmt))
        if slot is None:
            continue
        slot[0] += 1
        slot[1] += 1 if _is_merged_run(run) else 0
        slot[2] += run.wall_s
        slot[3] += run.raw_cost
        slot[4] += cost
    return tuple(
        TimeBucketMetrics(k, int(v[0]), int(v[1]), v[2], v[3], v[4]) for k, v in acc.items()
    )


def _is_merged_run(run: _Run) -> bool:
    return bool(run.merge_sha) or run.outcome == "merged"


def build_analytics(
    records: Sequence[JsonObject],
    beads: BeadsIndex | None = None,
    litellm_spend_usd: float | None = None,
    now: dt.datetime | None = None,
    project_slug: str = "",
) -> AnalyticsSnapshot:
    now = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)
    runs = [r for r in (_to_run(e) for e in records) if r is not None]
    beads = beads or BeadsIndex({}, {}, {})
    runs.sort(key=lambda r: (r.ts.timestamp() if r.ts else 0.0, r.ts_utc))
    costs, mode = attribute_costs(runs)

    grouped: dict[str, list[int]] = defaultdict(list)
    for idx, run in enumerate(runs):
        grouped[run.bead_id].append(idx)

    tasks: list[TaskCostRollup] = []
    for bead_id, idxs in grouped.items():
        group = [runs[i] for i in idxs]
        last = group[-1]
        merged_sha = next((r.merge_sha for r in reversed(group) if r.merge_sha), "")
        live = beads.status.get(bead_id, "")
        if not live:
            live = "closed" if merged_sha else (last.status or "unknown")
        merged = bool(merged_sha) or live == "closed"
        epic_id = beads.parent.get(bead_id, "")
        summaries = tuple(
            TaskAttemptSummary(
                ts_utc=scrub_text(runs[i].ts_utc),
                outcome=scrub_text(runs[i].outcome),
                status=scrub_text(runs[i].status),
                lane=scrub_text(runs[i].lane),
                wall_s=runs[i].wall_s,
                raw_cost_usd=runs[i].raw_cost,
                attributed_cost_usd=costs[i],
                is_resume=runs[i].is_resume,
                pr_url=scrub_text(runs[i].pr_url),
                merge_sha=scrub_text(runs[i].merge_sha),
                failure_reason=scrub_text(runs[i].failure_reason),
            )
            for i in idxs
        )
        title = beads.title.get(bead_id) or next((r.title for r in reversed(group) if r.title), "")
        tasks.append(
            TaskCostRollup(
                bead_id=scrub_text(bead_id),
                title=scrub_text(title),
                live_status=scrub_text(live),
                epic_id=scrub_text(epic_id),
                epic_title=scrub_text(beads.title.get(epic_id, "")),
                lane=scrub_text(last.lane),
                attempts=len(group),
                merged=merged,
                first_try_merged=(
                    len(group) == 1
                    and last.outcome == "merged"
                    and bool(last.merge_sha.strip())
                    and not last.is_resume
                    and not last.has_override
                    and bead_id not in beads.override_closures
                ),
                total_wall_s=sum(r.wall_s for r in group),
                raw_cost_usd=sum(r.raw_cost for r in group),
                attributed_cost_usd=sum(costs[i] for i in idxs),
                pr_url=scrub_text(next((r.pr_url for r in reversed(group) if r.pr_url), "")),
                merge_sha=scrub_text(merged_sha),
                first_ts_utc=scrub_text(group[0].ts_utc),
                last_ts_utc=scrub_text(last.ts_utc),
                runs=summaries,
                project_slug=scrub_text(project_slug or last.project_slug),
                has_merge_evidence=any(_is_merged_run(run) for run in group),
            )
        )
    tasks.sort(key=lambda t: (t.last_ts_utc, t.bead_id), reverse=True)

    by_epic: dict[str, list[TaskCostRollup]] = defaultdict(list)
    for task in tasks:
        if task.epic_id:
            by_epic[task.epic_id].append(task)
    epics: list[EpicCostRollup] = []
    for epic_id, members in by_epic.items():
        merged_n = sum(1 for t in members if t.merged)
        attributed = sum(t.attributed_cost_usd for t in members)
        epics.append(
            EpicCostRollup(
                epic_id=scrub_text(epic_id),
                title=scrub_text(beads.title.get(epic_id, "")),
                status=scrub_text(beads.status.get(epic_id, "")),
                total_tasks=len(members),
                merged_tasks=merged_n,
                total_attempts=sum(t.attempts for t in members),
                total_wall_s=sum(t.total_wall_s for t in members),
                raw_cost_usd=sum(t.raw_cost_usd for t in members),
                attributed_cost_usd=attributed,
                cost_per_merged_task_usd=attributed / merged_n if merged_n else None,
                project_slug=scrub_text(project_slug),
            )
        )
    epics.sort(key=lambda e: (-e.attributed_cost_usd, e.epic_id))

    total_attr = sum(costs, 0.0)
    hk, dk, mk = _bucket_keys(now)
    return AnalyticsSnapshot(
        available=True,
        attribution_mode=mode,
        total_raw_cost_usd=sum((r.raw_cost for r in runs), 0.0),
        total_attributed_cost_usd=total_attr,
        unattributed_spend_usd=(
            max(0.0, litellm_spend_usd - total_attr) if litellm_spend_usd is not None else None
        ),
        total_wall_s=sum((r.wall_s for r in runs), 0.0),
        tasks=tuple(tasks),
        epics=tuple(epics),
        hourly=_buckets(hk, "%Y-%m-%dT%H:00Z", runs, costs),
        daily=_buckets(dk, "%Y-%m-%d", runs, costs),
        monthly=_buckets(mk, "%Y-%m", runs, costs),
        generated_utc=utc_now(),
    )


# ---------------------------------------------------------------------- engine
class AnalyticsEngine:
    """Builds :class:`AnalyticsSnapshot` from a state dir with TTL caching."""

    def __init__(
        self,
        runs_path: Path,
        *,
        beads_loader: Callable[[], Iterable[object]] | None = None,
        repo_dir: Path | None = None,
        beads_dir: Path | None = None,
        litellm_spend_loader: Callable[[], float | None] | None = None,
        project_slug: str = "",
        cache_ttl_s: float = 30.0,
        max_bytes: int = MAX_RUNS_BYTES,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], dt.datetime] | None = None,
    ) -> None:
        self._runs_path = runs_path
        self._beads_loader = beads_loader or (lambda: load_beads_via_bd(repo_dir, beads_dir) or [])
        self._spend_loader = litellm_spend_loader
        self._project_slug = project_slug
        self._ttl = cache_ttl_s
        self._max_bytes = max_bytes
        self._clock = clock
        self._now = now or (lambda: dt.datetime.now(dt.UTC))
        self._cached: tuple[float, AnalyticsSnapshot] | None = None

    def snapshot(self) -> AnalyticsSnapshot:
        stamp = self._clock()
        if self._cached is not None and stamp - self._cached[0] < self._ttl:
            return self._cached[1]
        try:
            result = self._build()
        except Exception as exc:  # noqa: BLE001 - never crash the dashboard
            result = AnalyticsSnapshot(
                available=False,
                error=scrub_text(f"{type(exc).__name__}: {exc}")[:300],
                generated_utc=utc_now(),
            )
        self._cached = (stamp, result)
        return result

    def _build(self) -> AnalyticsSnapshot:
        records = read_run_lines(self._runs_path, self._max_bytes)
        try:
            index = build_beads_index(self._beads_loader())
        except Exception:  # noqa: BLE001 - beads join is best-effort
            index = BeadsIndex({}, {}, {})
        spend: float | None = None
        if self._spend_loader is not None:
            try:
                spend = self._spend_loader()
            except Exception:  # noqa: BLE001
                spend = None
            spend = _number(spend)
        return build_analytics(records, index, spend, self._now(), self._project_slug)


# ------------------------------------------------------------------------- CSV
def csv_safe(value: object) -> str:
    """Scrub secrets and neutralize spreadsheet formula prefixes."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:.6f}".rstrip("0").rstrip(".") or "0"
    if isinstance(value, int):
        return str(value)
    text = scrub_text(str(value))
    if text.startswith(_FORMULA_PREFIXES):
        return "'" + text
    return text


_TASK_HEADER = (
    "bead_id", "title", "live_status", "epic_id", "epic_title", "lane", "attempts",
    "merged", "first_try_merged", "total_wall_s", "raw_cost_usd",
    "attributed_cost_usd", "pr_url", "merge_sha", "first_ts_utc", "last_ts_utc",
    "project_slug",
)  # fmt: skip
_EPIC_HEADER = (
    "epic_id", "title", "status", "total_tasks", "merged_tasks", "total_attempts",
    "total_wall_s", "raw_cost_usd", "attributed_cost_usd",
    "cost_per_merged_task_usd", "project_slug",
)  # fmt: skip
_BUCKET_HEADER = (
    "bucket", "runs", "merged_runs", "wall_s", "raw_cost_usd", "attributed_cost_usd",
)  # fmt: skip


def analytics_to_csv(snapshot: AnalyticsSnapshot, view: str = "tasks") -> str:
    """Serialize one analytics view to CSV text."""
    rows: list[Sequence[object]]
    if view == "tasks":
        header: Sequence[str] = _TASK_HEADER
        rows = [[getattr(t, name) for name in header] for t in snapshot.tasks]
    elif view == "epics":
        header = _EPIC_HEADER
        rows = [[getattr(e, name) for name in header] for e in snapshot.epics]
    elif view in ("hourly", "daily", "monthly"):
        header = _BUCKET_HEADER
        rows = [[getattr(b, name) for name in header] for b in getattr(snapshot, view)]
    else:
        raise ValueError(f"unknown analytics view: {view!r}")
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(header)
    for row in rows:
        writer.writerow([csv_safe(cell) for cell in row])
    return out.getvalue()
