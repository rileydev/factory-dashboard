"""Parallel fleet snapshot aggregator for always-on fleet mode."""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import http.client
import json
import math
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import suppress
from functools import partial
from io import BytesIO
from itertools import chain
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from factory_dashboard.analytics import (
    MAX_RUNS_BYTES,
    _parse_ts,
    _run_completion,
    read_run_lines,
    scrub_text,
)
from factory_dashboard.fleet_discovery import _MAX_BODY_BYTES as _MAX_DISCOVERY_BYTES
from factory_dashboard.fleet_github import (
    FleetGitHubCollector,
    GitHubCollectionError,
    GitHubPullRequest,
    GitHubRepoSnapshot,
    _outcome_time,
)
from factory_dashboard.fleet_store import (
    FleetSample,
    Row,
    convoy_completion,
    convoy_eta,
    convoy_progress,
)
from factory_dashboard.models import (
    DEFAULT_HUMAN_HOURLY_RATE_USD,
    FLEET_SCHEMA_VERSION,
    MAX_SNAPSHOT_BYTES,
    OUTCOMES_SCHEMA_VERSION,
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
    OutcomesSnapshot,
    ProjectCostRollup,
    TaskAttemptSummary,
    TaskCostRollup,
    TimeBucketMetrics,
    utc_now,
)
from factory_dashboard.outcomes_econ import (
    DEFAULT_RUNSON_RATES,
    acceptance_yield,
    drain_attempt_costs,
    drain_spend_buckets,
    human_event_minutes,
    reconcile_llm_spend,
    runson_job_cost,
)
from factory_dashboard.outcomes_flow import (
    FUNNEL_STAGES,
    _stage,
    dora_events,
    duration,
    exact_funnel,
    first_commit_time,
    human_response_samples,
)
from factory_dashboard.outcomes_quality import (
    ci_tree_observations,
    exact_autonomy,
    flaky_trees,
    gate_flags,
    github_cohort,
    github_steering,
    protected_touches,
    read_outcome_history,
    retired_invocations,
    runtime_jobs,
    socket_verdict,
)
from factory_dashboard.outcomes_roi import REPO, scrub_audit_text, valid_transcript
from factory_dashboard.server import scrub_outcomes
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
    FleetWorkspaceSummary,
    tuple[FleetBlockerAlert, ...],
    FleetAnalyticsSnapshot | None,
    dict[str, Any] | None,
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


def _weighted(values: Sequence[tuple[float, float]]) -> float | None:
    if len(values) == 1:
        return values[0][0]
    scale = max((weight for _, weight in values), default=0.0)
    shares = [(value, weight / scale) for value, weight in values if weight > 0 and scale > 0]
    total = sum(weight for _, weight in shares)
    return sum(value * (weight / total) for value, weight in shares) if total else None


def _sum_numbers(
    rows: Sequence[dict[str, Any]], key: str, *, require_complete: bool = False
) -> float | None:
    observed = [value for row in rows if (value := _num(row.get(key))) is not None]
    if require_complete and len(observed) != len(rows):
        return None
    result = sum(observed)
    return result if observed and math.isfinite(result) else None


_PR_REF = re.compile(
    r"^https://github\.com/([\w.-]+/[\w.-]+)/pull/([1-9][0-9]{0,9})(?:[/?#]|$)", re.I
)
_PHASE2_ATTEMPT_FIELDS = (
    "bead_id",
    "pr_url",
    "pr_number",
    "merge_sha",
    "outcome",
    "status",
    "is_resume",
    "wall_s",
    "failure_reason",
    "human_override",
    "human_code_edit",
    "draft_status",
    "docs_sync",
    "exact_cost_usd",
    "cost_usd",
    "phase_costs_usd",
    "model_costs_usd",
    "phase_timings_s",
    "ci_cycles",
    "models_used",
    "review_rounds",
    "visual_rounds",
    "pack_sha",
    "effective_config_sha",
    "gate_flags",
    "gate_override",
    "pushed_shas",
    "promotion_source",
    "tree_sha",
    "run_id",
    "attempt_id",
    "harness_exception",
    "b2_uri",
    "transcript_uri",
    "failure_bundle_uri",
    "linked_bead_id",
)
_EVIDENCE_BUDGET = 256 * 1024


def add_workspace_outcome_evidence(
    data: dict[str, Any],
    state_dir: Path,
    repo_slug: str,
    now: dt.datetime,
    *,
    load_litellm_spend: Callable[[dt.datetime, dt.datetime], dict[str, object] | None]
    | None = None,
) -> None:
    """Put bounded drain evidence on the existing workspace outcomes wire."""
    if data.get("error"):
        return
    start = now - dt.timedelta(days=data["window_days"])
    data["repo_slug"] = repo_slug
    outcomes = data["outcomes"]
    shipped = {_str(row["bead_id"]) for row in outcomes}
    run_path = state_dir / "drain-runs.jsonl"
    raw = read_run_lines(run_path)
    completed = [(at, run) for run in raw if (at := _run_completion(run)[0]) and at <= now]
    completed.sort(key=lambda entry: entry[0])
    linked_beads = shipped | {
        bead
        for _, run in completed
        if (_pr_ref(run, repo_slug) or run.get("merge_sha")) and (bead := _str(run.get("bead_id")))
    }
    window_runs = [run for at, run in completed if at >= start]
    buckets = drain_spend_buckets((run for _, run in completed), shipped)
    costs = iter(drain_attempt_costs(window_runs))
    infra = duration(data["economics"].get("c_infra_used_usd")) or 0.0
    idle_infra = duration(data["economics"].get("c_infra_idle_tax_usd")) or 0.0
    wall = sum(duration(run.get("wall_s")) or 0.0 for run in window_runs)
    attempts = []
    prior_cost_attempts = []
    exact = []
    for at, row in completed:
        exact_cost = duration(row.get("exact_cost_usd"))
        legacy_cost = duration(row.get("cost_usd"))
        cost = next(costs) if at >= start else None
        if cost is None:
            if not (
                _str(row.get("bead_id")) in linked_beads
                or _pr_ref(row, repo_slug)
                or row.get("merge_sha")
            ):
                continue
            skip_cost = exact_cost if exact_cost is not None else legacy_cost
        else:
            skip_cost = cost
        if row.get("outcome") == "skip" and not skip_cost:
            continue
        attempt = {field: row[field] for field in _PHASE2_ATTEMPT_FIELDS if field in row}
        attempt["ts_utc"] = at.isoformat()
        if bucket := buckets.get(id(row)):
            attempt["spend_bucket"] = "harness" if row.get("harness_exception") is True else bucket
        for key in ("b2_uri", "transcript_uri", "failure_bundle_uri"):
            if key in attempt and not valid_transcript(attempt[key]):
                attempt.pop(key)

        if cost is not None:
            if exact_cost is not None or legacy_cost is not None:
                attempt["c_llm_usd"] = cost
            attempt["c_infra_usd"] = (
                (duration(row.get("wall_s")) or 0.0) / wall * infra if wall else 0.0
            )
            exact.append(exact_cost)
        elif not (infra or idle_infra):
            # Historical attempts have no historical allocation for metered infrastructure.
            attempt["c_infra_usd"] = 0.0
        if at < start and _str(row.get("bead_id")) not in shipped:
            prior_cost_attempts.append(attempt)
        else:
            attempts.append(attempt)

    history = {}
    bead_ids = shipped | {_str(run.get("bead_id")) for run in attempts}
    for kind in ("review", "visual"):
        unique = {}
        for row in read_outcome_history(state_dir, f"{kind}-history.jsonl", start, now, bead_ids):
            item = {
                field: row[field]
                for field in (
                    "bead_id",
                    "ts_utc",
                    "run_id",
                    "attempt_id",
                    "round",
                    "round_num",
                    "tree_sha",
                    "verdict",
                    "head_sha",
                    "deterministic_ok",
                    "vlm_verdict",
                    "chair",
                    "chair_id",
                    "chair_verdicts",
                    "b2_uri",
                    "transcript_uri",
                    "linked_bead_id",
                    "cash_usd",
                    "steering_min",
                )
                if field in row
            }
            unique[json.dumps(item, sort_keys=True)] = item
        if kind == "review":
            observed = {
                (row.get("bead_id"), row.get("round_num", row.get("round")))
                for row in unique.values()
                if row.get("chair") or row.get("chair_id") or row.get("chair_verdicts")
            }
            for item in _list(_dict(data.get("chairs")).get("disagreements")):
                row = _dict(item)
                if (row.get("bead_id"), row.get("round_num")) not in observed:
                    unique[json.dumps(row, sort_keys=True)] = row
        history[kind] = sorted(unique.values(), key=lambda row: row["ts_utc"])
    if not attempts and not prior_cost_attempts and not any(history.values()):
        return

    report: dict[str, Any] = {
        "start_utc": start.isoformat(),
        "end_utc": now.isoformat(),
        "total_attempts": len(exact),
        "exact_cost_attempts": sum(cost is not None for cost in exact),
        "exact_cost_usd": sum(cost for cost in exact if cost is not None)
        if any(cost is not None for cost in exact)
        else None,
        "attempts": [],
        "review_history": [],
        "visual_history": [],
        "prior_cost_attempts": [],
    }
    with suppress(OSError):
        if run_path.stat(follow_symlinks=False).st_size > MAX_RUNS_BYTES:
            report["attempts_truncated"] = True
    remaining = _EVIDENCE_BUDGET
    for key, rows in (
        ("attempts", attempts),
        ("review_history", history["review"]),
        ("visual_history", history["visual"]),
        ("prior_cost_attempts", prior_cost_attempts),
    ):
        for row in reversed(rows):
            size = len(json.dumps(row, ensure_ascii=True).encode()) + 2
            if size > remaining:
                report[f"{key}_truncated"] = True
                break
            report[key].append(row)
            remaining -= size
        report[key].reverse()
    if (
        load_litellm_spend is not None
        and exact
        and all(cost is not None for cost in exact)
        and not report.get("attempts_truncated")
        and (spend := load_litellm_spend(start, now)) is not None
    ):
        report["litellm_spend"] = spend
    data["economics"]["phase2_evidence"] = report


def _pr_ref(row: dict[str, Any], repo: str) -> tuple[str, int] | None:
    if match := _PR_REF.match(_str(row.get("pr_url"))):
        return match[1].lower(), int(match[2])
    if repo and 0 < (number := _int(row.get("pr_number"))):
        return repo, number
    return None


def _pct(numerator: float, denominator: float) -> float | None:
    return 100 * numerator / denominator if denominator > 0 else None


def _record_ci_flakiness(
    governance: dict[str, Any], source: str, flips: int, measured: int
) -> None:
    by_source = governance.setdefault("flaky_ci_by_source", {})
    by_source[source] = {"pct": _pct(flips, measured), "n": measured}
    by_source[source]["alert"] = bool(measured and flips / measured >= 0.05)
    # Drain cycles and GitHub jobs can describe the same runs at different granularity.
    # Surface the higher measured rate and keep the underlying counts separate.
    observed = {name: row for name, row in by_source.items() if row["n"]}
    selected = max(observed, key=lambda name: observed[name]["pct"], default=None)
    summary = observed.get(selected, {"pct": None, "n": 0, "alert": False})
    governance.update(
        flaky_ci_pct=summary["pct"],
        flaky_ci_n=summary["n"],
        flaky_ci_alert=summary["alert"],
        flaky_ci_source=selected,
    )


def _phase2_dora(
    result: dict[str, Any],
    snapshots: Sequence[GitHubRepoSnapshot],
    generated: set[tuple[str, int]],
    now: dt.datetime,
    github_complete: bool,
) -> tuple[dict[tuple[str, int], dt.datetime], dict[tuple[str, int], dt.datetime]]:
    published: dict[tuple[str, int], dt.datetime] = {}
    deployed: dict[tuple[str, int], dt.datetime] = {}
    counts: Counter[tuple[str, int, str]] = Counter()
    lead_times: dict[tuple[str, int, str], list[float]] = defaultdict(list)
    partial_lead_times: set[str] = set()
    coverage: dict[str, bool] = {}
    for kind in ("releases", "deployments"):
        coverage[kind] = github_complete and all(
            kind not in snapshot.incomplete_sections
            and "pull_requests" not in snapshot.incomplete_sections
            for snapshot in snapshots
        )
    coverage["delivery"] = github_complete
    for snapshot in snapshots:
        repo = snapshot.repo_slug
        use_releases = (
            not snapshot.deployments
            and snapshot.deployments_present is not True
            and "deployments" not in snapshot.incomplete_sections
        )
        statuses_observed = all(
            deployment.get("transient_environment") is True
            or isinstance(deployment.get("statuses"), (list, tuple))
            for deployment in snapshot.deployments
        )
        coverage["deployments"] &= statuses_observed
        coverage["delivery"] &= (
            "pull_requests" not in snapshot.incomplete_sections
            and ("releases" if use_releases else "deployments") not in snapshot.incomplete_sections
            and (use_releases or statuses_observed)
        )
        for kind, at, prs, membership_complete in dora_events(snapshot):
            if at > now:
                continue
            preferred = (kind == "releases") == use_releases
            series_names = (kind, "delivery") if preferred else (kind,)
            in_window = at >= now - dt.timedelta(days=30)
            if not membership_complete and in_window:
                partial_lead_times.update(series_names)
                if not prs:
                    for series in series_names:
                        coverage[series] = False
            first_delivery = published if kind == "releases" else deployed
            newly_delivered = {pr.number for pr in prs if (repo, pr.number) not in first_delivery}
            for pr in prs:
                first_delivery.setdefault((repo, pr.number), at)
            if not prs or not in_window:
                continue
            cohorts = {"combined"}
            samples = []
            for pr in prs:
                cohort = "agent" if (repo, pr.number) in generated else "human"
                cohorts.add(cohort)
                if pr.number in newly_delivered:
                    first = first_commit_time(pr)
                    if first and first <= at:
                        samples.append((cohort, (at - first).total_seconds()))
                    else:
                        partial_lead_times.update(series_names)
            for days in (7, 30):
                if at < now - dt.timedelta(days=days):
                    continue
                for series in series_names:
                    counts.update((series, days, cohort) for cohort in cohorts)
                    for cohort, lead_time in samples:
                        lead_times[series, days, cohort].append(lead_time)
    result["dora"] = {
        kind: {
            "collection_complete": complete,
            "lead_time_complete": complete and kind not in partial_lead_times,
            **{
                str(days): {
                    "count": counts[kind, days, "combined"],
                    **{
                        cohort: {
                            "count": counts[kind, days, cohort],
                            "lead_time": _stage(
                                "lead_time", lead_times[kind, days, cohort], source="timeline"
                            ).to_dict(),
                        }
                        for cohort in ("agent", "human")
                    },
                }
                for days in (7, 30)
            },
        }
        for kind, complete in coverage.items()
    }
    if coverage["releases"]:
        result["scorecard"]["speed"]["dora_releases_30d"] = counts["releases", 30, "combined"]
    return published, deployed


def _phase2_ci_and_governance(
    result: dict[str, Any],
    snapshots: Sequence[GitHubRepoSnapshot],
    generated: set[tuple[str, int]],
    rates: dict[str, float],
    start: dt.datetime,
    end: dt.datetime,
    github_complete: bool,
) -> tuple[dict[tuple[str, int], float], dict[tuple[str, int], float], bool]:
    ci: dict[tuple[str, int], float] = defaultdict(float)
    lifetime_ci: dict[tuple[str, int], float] = defaultdict(float)
    counts: Counter[str] = Counter()
    hosted_seconds = priced = 0.0
    violations = []
    complete = github_complete and all(
        "action_runs" not in snapshot.incomplete_sections for snapshot in snapshots
    )
    ambiguous_window: set[tuple[str, int]] = set()
    allocation_gap = False
    result["repo_governance"] = {}
    for snapshot in snapshots:
        previous = counts.copy()
        hosted_before = hosted_seconds
        bad_paths_before = len(violations)
        repo = snapshot.repo_slug
        by_sha: dict[str, set[int]] = defaultdict(set)
        by_commit: dict[str, set[int]] = defaultdict(set)
        pull_requests = (*snapshot.pull_requests, *(snapshot.open_pull_requests or ()))
        pr_numbers = {pr.number for pr in pull_requests}
        for pr in pull_requests:
            for sha in (pr.head_sha, pr.merge_commit_sha):
                if sha:
                    by_sha[sha].add(pr.number)
            for commit in pr.commits:
                if sha := _str(commit.data.get("sha")):
                    by_commit[sha].add(pr.number)
            merged = _parse_ts(pr.merged_at or "")
            if (repo, pr.number) not in generated or not merged or not start <= merged <= end:
                continue
            counts["merged"] += 1
            touches = protected_touches(pr)
            if touches:
                violations.append(
                    {"repo_slug": repo, "pr_number": pr.number, "paths": list(touches)}
                )
            if touches or (
                "files" not in pr.incomplete_sections and (pr.files or pr.changed_files == 0)
            ):
                counts["audited"] += 1
            verdict = socket_verdict(pr, snapshot)
            if verdict is not None:
                counts["socket"] += 1
                counts["clean"] += verdict
        flaky, measured = flaky_trees(ci_tree_observations(snapshot, start, end))
        counts["flaky_ci"] += flaky
        counts["ci_n"] += measured
        ci_start = min(snapshot.action_runs_since or start, start)
        for job in runtime_jobs(snapshot, ci_start, end):
            in_window = job.at >= start
            counts["jobs"] += in_window
            if not job.runson:
                if in_window:
                    hosted_seconds += job.duration_s or 0.0
                    counts["untimed_non_runson"] += job.duration_s is None
                continue
            counts["runson"] += in_window
            direct = set(job.pull_requests)
            numbers = direct or by_sha.get(job.head_sha) or by_commit.get(job.head_sha, set())
            # The same SHA can be on several PRs. Do not charge each of them.
            if len(numbers) > 1 or job.duration_s is None:
                allocation_gap = True
                if in_window:
                    ambiguous_window.update((repo, number) for number in numbers)
            if job.duration_s is None:
                counts["unpriced_ci"] += in_window
                continue
            cost = runson_job_cost(job.label, job.duration_s, rates)
            if in_window:
                priced += cost
            if not numbers or numbers.isdisjoint(pr_numbers):
                counts["unattributed_ci"] += in_window
                allocation_gap = True
            elif len(numbers) == 1:
                ref = repo, next(iter(numbers))
                lifetime_ci[ref] += cost
                if in_window:
                    ci[ref] += cost
        observed = counts - previous
        paths_bad = len(violations) - bad_paths_before
        minutes = (hosted_seconds - hosted_before) / 60
        all_jobs = "action_runs" not in snapshot.incomplete_sections
        all_paths = "pull_requests" not in snapshot.incomplete_sections
        result["repo_governance"][repo] = {
            "runson": False
            if observed["jobs"] > observed["runson"]
            else True
            if observed["jobs"] and all_jobs
            else None,
            "github_hosted_minutes": minutes
            if minutes or (all_jobs and observed["jobs"] and not observed["untimed_non_runson"])
            else None,
            "protected_paths": False
            if paths_bad
            else True
            if observed["merged"] and observed["audited"] == observed["merged"] and all_paths
            else None,
            "socket": False
            if observed["socket"] > observed["clean"]
            else True
            if observed["merged"] and observed["socket"] == observed["merged"] and all_paths
            else None,
        }
    score = result["scorecard"]["governance"]
    score.update(
        runson_runtime_pct=_pct(counts["runson"], counts["jobs"]),
        gh_hosted_minutes=(
            hosted_seconds / 60
            if hosted_seconds or (complete and not counts["untimed_non_runson"])
            else None
        ),
        protected_path_pct=_pct(counts["audited"] - len(violations), counts["audited"]),
        socket_clean_pct=_pct(counts["clean"], counts["socket"]),
    )
    result["governance"].update(
        jobs_observed=counts["jobs"],
        runtime_collection_complete=complete,
        gh_hosted_minutes_alert=hosted_seconds > 0,
        untimed_non_runson_jobs=counts["untimed_non_runson"],
        protected_path_violations=violations,
        protected_path_alert=bool(violations),
        protected_path_audited_prs=counts["audited"],
        protected_path_collection_complete=github_complete
        and all("pull_requests" not in snapshot.incomplete_sections for snapshot in snapshots)
        and counts["audited"] == counts["merged"],
        merged_agent_prs=counts["merged"],
        socket_evaluated_prs=counts["socket"],
    )
    _record_ci_flakiness(result["governance"], "github", counts["flaky_ci"], counts["ci_n"])
    result["economics"].update(
        priced_ci_usd=priced,
        ci_cost_complete=complete and not counts["unpriced_ci"],
        unpriced_ci_jobs=counts["unpriced_ci"],
        unattributed_ci_jobs=counts["unattributed_ci"],
    )
    for ref in ambiguous_window:
        ci.pop(ref, None)
    return ci, lifetime_ci, complete and not allocation_gap


def _phase2_drain_details(
    row: dict[str, Any],
    attempts: Sequence[dict[str, Any]],
    history: dict[str, list[dict[str, Any]]],
) -> None:
    priced = [run for run in attempts if duration(run.get("c_llm_usd")) is not None]
    if attempts and all(run.get("spend_bucket") for run in attempts):
        row["rework_passes"] = sum(run["spend_bucket"] == "rework" for run in attempts)
        if len(priced) == len(attempts):
            for bucket, field in (("first_pass", "first_pass_usd"), ("rework", "rework_usd")):
                row[field] = sum(
                    run["c_llm_usd"] for run in priced if run["spend_bucket"] == bucket
                )
    for field in ("pack_sha", "effective_config_sha", "promotion_source"):
        if values := [_str(run.get(field)) for run in attempts if _str(run.get(field))]:
            row[field] = values[-1]
    latest_flags = next(
        (run["gate_flags"] for run in reversed(attempts) if "gate_flags" in run), None
    )
    if latest_flags is not None:
        row["gate_flags"] = gate_flags(latest_flags)
    for field in ("review_rounds", "visual_rounds", "ci_cycles"):
        counts = [
            len(value) if field == "ci_cycles" and isinstance(value, list) else value
            for run in attempts
            if (value := run.get(field)) is not None
        ]
        if counts and all(type(count) is int and count >= 0 for count in counts):
            row[field] = sum(counts)
    for kind, entries in history.items():
        rounds = {
            (
                _str(
                    entry.get("attempt_id")
                    or entry.get("run_id")
                    or entry.get("tree_sha")
                    or entry.get("head_sha")
                    or entry.get("ts_utc")
                ),
                number,
            )
            for entry in entries
            if (number := _int(entry.get("round_num", entry.get("round")))) > 0
        }
        if rounds:
            row[f"{kind}_rounds"] = max(_int(row.get(f"{kind}_rounds")), len(rounds))
    for key in ("phase_costs_usd", "model_costs_usd"):
        totals: dict[str, float] = defaultdict(float)
        for run in attempts:
            for name, amount in _dict(run.get(key)).items():
                if (cost := duration(amount)) is not None:
                    totals[name] += cost
        if totals:
            row[key] = dict(totals)


def _phase2_drain_rollup(
    result: dict[str, Any],
    reports: dict[str, dict[str, Any]],
    repos: dict[str, str],
) -> None:
    economy = result["economics"]
    economy["exact_llm_cost_usd"] = _sum_numbers(list(reports.values()), "exact_cost_usd")
    economy["exact_llm_attempts"] = sum(
        _int(report.get("exact_cost_attempts")) for report in reports.values()
    )
    economy["llm_attempts"] = sum(_int(report.get("total_attempts")) for report in reports.values())
    reconciliation = {}
    model_counts = []
    visual = []
    ci_cycles = []
    cost_breakdown: dict[str, dict[str, float]] = {
        key: defaultdict(float) for key in ("phase_costs_usd", "model_costs_usd")
    }
    review_cost = 0.0
    review_rounds = unpriced_rounds = 0
    for slug, report in reports.items():
        starts = _parse_ts(_str(report.get("start_utc")))
        ends = _parse_ts(_str(report.get("end_utc")))
        count = _int(report.get("total_attempts"))
        exact = (
            _num(report.get("exact_cost_usd"))
            if count == _int(report.get("exact_cost_attempts"))
            and not report.get("attempts_truncated")
            else None
        )
        spend = _dict(report.get("litellm_spend"))
        difference, verified = (
            reconcile_llm_spend(exact, spend, starts, ends) if starts and ends else (None, None)
        )
        reconciliation[slug] = {"difference_pct": difference, "within_5_pct": verified}
        priced_beads = set()
        run_rounds: Counter[str] = Counter()
        for entry in _list(report.get("attempts")):
            run = _dict(entry)
            at = _parse_ts(_str(run.get("ts_utc")))
            if starts is None or ends is None or at is None or not starts <= at <= ends:
                continue
            model_counts.append(retired_invocations(run.get("models_used")))
            for key, totals in cost_breakdown.items():
                for name, value in _dict(run.get(key)).items():
                    if (cost := duration(value)) is not None:
                        totals[name] += cost
            for value in _list(run.get("ci_cycles")):
                cycle = _dict(value)
                if tree := _str(cycle.get("tree_sha") or run.get("tree_sha")):
                    ci_cycles.append(
                        (
                            f"{repos.get(slug) or slug}/{tree}",
                            _str(cycle.get("workflow")) or "ci",
                            _str(
                                cycle.get("conclusion")
                                or cycle.get("verdict")
                                or cycle.get("status")
                            ),
                        )
                    )
            bead = _str(run.get("bead_id"))
            rounds = max(0, _int(run.get("review_rounds")))
            run_rounds[bead] += rounds
            if (cost := duration(_dict(run.get("phase_costs_usd")).get("review"))) is not None:
                review_cost += cost
                priced_beads.add(bead)
            else:
                unpriced_rounds += rounds
        for entry in _list(report.get("visual_history")):
            item = _dict(entry)
            if tree := _str(item.get("tree_sha")):
                visual.append(
                    (f"{repos.get(slug) or slug}/{tree}", "visual", _str(item.get("verdict")))
                )
        rounds_by_bead = defaultdict(set)
        for entry in _list(report.get("review_history")):
            review = _dict(entry)
            number = _int(review.get("round_num", review.get("round")))
            if number > 0:
                rounds_by_bead[_str(review.get("bead_id"))].add(
                    (
                        number,
                        _str(
                            review.get("attempt_id")
                            or review.get("run_id")
                            or review.get("head_sha")
                            or review.get("ts_utc")
                        ),
                    )
                )
        review_rounds += sum(
            max(len(rounds_by_bead[bead]), run_rounds[bead])
            for bead in rounds_by_bead.keys() | run_rounds.keys()
        )
        unpriced_rounds += sum(
            len(rounds)
            for bead, rounds in rounds_by_bead.items()
            if bead not in priced_beads and not run_rounds[bead]
        )
    economy["litellm_reconciliation"] = reconciliation
    economy.update({key: dict(totals) for key, totals in cost_breakdown.items() if totals})
    checks = [row["within_5_pct"] for row in reconciliation.values()]
    economy["litellm_reconciliation_ok"] = (
        False if False in checks else True if checks and all(checks) else None
    )
    if (
        review_rounds
        and not unpriced_rounds
        and all(
            report
            and not report.get("attempts_truncated")
            and not report.get("review_history_truncated")
            for report in reports.values()
        )
    ):
        economy["review_cost_per_round_usd"] = review_cost / review_rounds
    audited = (
        bool(model_counts)
        and None not in model_counts
        and all(report and not report.get("attempts_truncated") for report in reports.values())
    )
    retired = sum(count for count in model_counts if count is not None)
    governance = result["scorecard"]["governance"]
    observed = result["governance"]
    if audited or retired:
        governance["retired_model_calls"] = retired
    if retired:
        governance["a4_config_pct"] = 0.0
    flaky, measured = flaky_trees(visual)
    flaky_ci, ci_n = flaky_trees(ci_cycles)
    observed.update(
        retired_model_usage_complete=audited,
        retired_model_alert=bool(retired or governance["retired_model_calls"]),
        flaky_visual_pct=_pct(flaky, measured),
        flaky_visual_n=measured,
        flaky_visual_alert=bool(measured and flaky / measured >= 0.05),
    )
    _record_ci_flakiness(observed, "drain", flaky_ci, ci_n)


def _phase2_cash_and_acceptance(
    result: dict[str, Any],
    sources: dict[str, dict[str, Any]],
    reports: dict[str, dict[str, Any]],
    snapshots: Sequence[GitHubRepoSnapshot],
    prs: dict[tuple[str, int], GitHubPullRequest],
    generated: set[tuple[str, int]],
    by_pr: dict[tuple[str, int], list[dict[str, Any]]],
    ci: dict[tuple[str, int], float],
    allocation_complete: bool,
    start: dt.datetime,
    now: dt.datetime,
    human_cost_delta: float,
    github_complete: bool,
) -> None:
    economy = result["economics"]
    score = result["scorecard"]["economics"]
    inputs = [_dict(source.get("economics")) for source in sources.values()]
    old_ci = _sum_numbers(inputs, "c_ci_usd") or 0.0
    new_ci = economy["priced_ci_usd"] if economy["ci_cost_complete"] else None
    delta = new_ci - old_ci if new_ci is not None else 0.0
    economy["c_ci_usd"] = new_ci
    cash = _sum_numbers(inputs, "c_direct_usd", require_complete=True)
    if cash is not None:
        cash += delta
    elif new_ci:
        cash = (_num(economy["c_direct_usd"]) or 0.0) + delta
    economy["c_direct_usd"] = cash
    estimates = [_dict(row.get("c_total_estimate")) for row in inputs]
    estimates_out = {}
    for key, factor in (("low_usd", 0.6), ("base_usd", 1.0), ("high_usd", 1.5)):
        if (total := _sum_numbers(estimates, key, require_complete=True)) is not None:
            estimates_out[key] = total + delta + human_cost_delta * factor
    economy["c_total_estimate"] = estimates_out
    shipments = _num(economy["shipped_outcomes"])
    convoys = _num(economy["shipped_convoys"])
    points = _sum_numbers(inputs, "weighted_outcome_points", require_complete=True)
    if cash is not None:
        score["c_direct_per_outcome_usd"] = cash / shipments if shipments else None
        score["c_direct_per_convoy_usd"] = cash / convoys if convoys else None
        economy["c_direct_per_outcome_point_usd"] = cash / points if points else None
    if shipments and "base_usd" in estimates_out:
        score["c_total_est_per_outcome_usd"] = estimates_out["base_usd"] / shipments

    merged = closed = stale = 0
    merged_cash = terminal_cash = 0.0
    count_complete = github_complete and all(
        snapshot.open_pull_requests is not None
        and not {"pull_requests", "open_pull_requests"} & set(snapshot.incomplete_sections)
        for snapshot in snapshots
    )
    dollar_complete = (
        count_complete
        and allocation_complete
        and bool(reports)
        and all(
            report
            and not (
                report.get("attempts_truncated") or report.get("prior_cost_attempts_truncated")
            )
            for report in reports.values()
        )
    )
    ci_since = {snapshot.repo_slug: snapshot.action_runs_since or start for snapshot in snapshots}
    for ref in generated:
        pr = prs[ref]
        shipped_at = _parse_ts(pr.merged_at or "")
        closed_at = _parse_ts(pr.closed_at)
        last_activity = _parse_ts(pr.updated_at) or _parse_ts(pr.created_at)
        if shipped_at and start <= shipped_at <= now:
            merged += 1
        elif not shipped_at and closed_at and start <= closed_at <= now:
            closed += 1
        elif (
            not shipped_at
            and not closed_at
            and pr.data.get("draft") is True
            and last_activity
            and last_activity < now - dt.timedelta(days=7)
        ):
            stale += 1
            continue
        else:
            continue
        labels = {
            _str(_dict(label).get("name") or label).lower()
            for label in _list(pr.data.get("labels"))
        }
        runs = by_pr.get(ref, ())
        if "superseded" in labels or any(run.get("outcome") == "superseded" for run in runs):
            continue
        earliest_ci = ci_since[ref[0]]
        opened = _parse_ts(pr.created_at)
        if opened is None or opened < earliest_ci:
            dollar_complete = False
        if not runs and (ref not in ci or github_cohort(pr) != "agent_bb"):
            dollar_complete = False
        dollars = ci.get(ref, 0.0)
        for run in runs:
            at = _parse_ts(_str(run.get("ts_utc")))
            llm = duration(run.get("c_llm_usd"))
            exact = duration(run.get("exact_cost_usd"))
            # Older workspace payloads used zero for missing spend.
            if llm == 0 and exact is None and duration(run.get("cost_usd")) is None:
                llm = None
            if llm is None and at is not None and at < start:
                llm = exact
            infra = duration(run.get("c_infra_usd"))
            wall = duration(run.get("wall_s")) or 0.0
            if (
                at is None
                or (at - earliest_ci).total_seconds() < wall
                or llm is None
                or infra is None
            ):
                dollar_complete = False
                continue
            dollars += llm + infra
        terminal_cash += dollars
        if shipped_at:
            merged_cash += dollars
    yield_data = acceptance_yield(
        merged,
        closed,
        stale,
        merged_cash if dollar_complete else None,
        terminal_cash if dollar_complete else None,
    )
    if not count_complete:
        yield_data["count_pct"] = None
    economy["generated_work_acceptance"] = {
        **yield_data,
        "count_complete": count_complete,
        "cost_complete": dollar_complete,
    }


def _deployment_interventions(snapshots: Sequence[GitHubRepoSnapshot]) -> list[Row]:
    rows: list[Row] = []
    for snapshot in snapshots:
        for deployment in snapshot.deployments:
            raw = deployment.get("payload")
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
            detail = _dict(raw)
            target = _str(detail.get("repo_scope") or snapshot.repo_slug).lower()
            if not REPO.fullmatch(target) and target != "*":
                continue
            pack = _str(detail.get("pack_sha") or deployment.get("pack_sha"))
            config = _str(
                detail.get("effective_config_sha") or deployment.get("effective_config_sha")
            )
            at = _outcome_time(deployment, deployments=True)
            identity = _int(deployment.get("id"))
            if not at or not identity or not (pack or config):
                continue
            rows.append(
                {
                    "intervention_id": f"{snapshot.repo_slug}:deployment:{identity}",
                    "deployed_ts": at.isoformat(),
                    "repo_scope": target,
                    "category": _str(detail.get("category"))[:100] or "configuration",
                    "pack_sha": pack[:128],
                    "effective_config_sha": config[:128],
                    "linked_bead_id": _str(detail.get("linked_bead_id"))[:80],
                    "hypothesis": _str(detail.get("hypothesis"))[:400],
                    "verdict": "PENDING",
                }
            )
    return rows


def _evidence_event(repo: str, row: Row, category: str, key: str, **observed: Any) -> Row:
    kind = "drain_attempt" if observed.get("spend_bucket") else category
    identity = hashlib.sha256(f"{repo}/{kind}/{key}".encode()).hexdigest()
    return {
        "event_id": identity,
        "repo_slug": repo,
        "category": category,
        "ts_utc": row.get("ts_utc"),
        "bead_id": row.get("bead_id"),
        "pr_number": row.get("pr_number"),
        "linked_bead_id": row.get("linked_bead_id"),
        "b2_uri": next(
            (
                row[k]
                for k in ("b2_uri", "transcript_uri", "failure_bundle_uri")
                if valid_transcript(row.get(k))
            ),
            None,
        ),
        **observed,
    }


def _drain_waste(
    reports: Mapping[str, dict[str, Any]],
    repos: Mapping[str, str],
    refs_by_bead: Mapping[tuple[str, str], set[tuple[str, int]]],
) -> list[Row]:
    events: dict[str, Row] = {}
    visual: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    chairs: dict[tuple[str, str, str, int], dict[str, dict[str, Any]]] = defaultdict(dict)

    def record(repo: str, item: Row, kind: str, key: str, **fields: Any) -> None:
        event = _evidence_event(repo, item, kind, key, **fields)
        events[event["event_id"]] = event

    for slug, report in reports.items():
        if not (repo := repos.get(slug)):
            continue
        for kind in ("attempts", "prior_cost_attempts", "review_history", "visual_history"):
            for raw in _list(report.get(kind)):
                row = _dict(raw).copy()
                bead = _str(row.get("bead_id"))
                stamp = _str(row.get("ts_utc"))
                if not stamp:
                    continue
                refs = refs_by_bead.get((slug, bead), set())
                ref = _pr_ref(row, repo) or (next(iter(refs)) if len(refs) == 1 else None)
                if ref and ref[0] == repo:
                    row["pr_number"] = ref[1]
                if kind in ("attempts", "prior_cost_attempts"):
                    bucket = _str(row.get("spend_bucket"))
                    llm = duration(row.get("c_llm_usd"))
                    if llm is None:
                        llm = duration(row.get("exact_cost_usd"))
                    infra = duration(row.get("c_infra_usd"))
                    category = {"rework": "draft_polish", "harness": "harness_exception"}.get(
                        bucket, "attempt_spend"
                    )
                    attempt_id = row.get("attempt_id") or row.get("run_id")
                    key = f"{bead}/{attempt_id or stamp}"
                    direct = (
                        (llm or 0) + (infra or 0) if llm is not None or infra is not None else None
                    )
                    if bucket:
                        record(
                            repo,
                            row,
                            category,
                            key,
                            spend_bucket=bucket,
                            cash_usd=llm,
                            c_direct_usd=direct,
                        )
                elif kind == "visual_history" and (tree := _str(row.get("tree_sha"))):
                    visual[repo, tree].append(row)
                elif kind == "review_history":
                    round_number = _int(row.get("round_num", row.get("round")))
                    identity = _str(
                        row.get("attempt_id") or row.get("run_id") or row.get("head_sha")
                    )
                    if round_number > 0:
                        chair = _str(row.get("chair") or row.get("chair_id"))
                        for name, verdict in (
                            _dict(row.get("chair_verdicts")) or {chair: row.get("verdict")}
                        ).items():
                            if name:
                                chairs[repo, bead, identity, round_number][name] = {
                                    **row,
                                    "verdict": _str(verdict).upper(),
                                }
    for (repo, tree), rows in visual.items():
        checks = []
        for row in rows:
            deterministic = row.get("deterministic_ok")
            if type(deterministic) is bool:
                checks.append((tree, "deterministic", "pass" if deterministic else "fail"))
            checks.extend(
                (tree, kind, _str(row.get(field)))
                for kind, field in (
                    ("overall", "verdict"),
                    ("vlm", "vlm_verdict"),
                )
            )
        if flaky_trees(checks)[0]:
            item = max(rows, key=lambda r: _str(r.get("ts_utc")))
            record(
                repo,
                item,
                "visual_flake",
                tree,
                cash_usd=duration(item.get("cash_usd")),
                steering_min=duration(item.get("steering_min")),
            )
    for (repo, bead, attempt, round_number), verdicts in chairs.items():
        if len(verdicts) == 2 and {r["verdict"] for r in verdicts.values()} == {
            "APPROVE",
            "REQUEST_CHANGES",
        }:
            direction, item = next(
                (name, r) for name, r in verdicts.items() if r["verdict"] == "REQUEST_CHANGES"
            )
            record(
                repo,
                item,
                "chair_disagreement",
                f"{bead}/{attempt}/{round_number}",
                direction=direction,
                cash_usd=duration(item.get("cash_usd")),
                steering_min=duration(item.get("steering_min")),
            )
    return list(events.values())


def _apply_phase2(
    result: dict[str, Any],
    sources: dict[str, dict[str, Any]],
    snapshots: Sequence[GitHubRepoSnapshot],
    repos: dict[str, str],
    rates: dict[str, float],
    now: dt.datetime,
    human_rate: float,
    *,
    github_complete: bool = True,
) -> None:
    reports = {
        slug: _dict(_dict(source.get("economics")).get("phase2_evidence"))
        for slug, source in sources.items()
    }
    if not any(reports.values()) and not snapshots:
        return
    result["governance"] = {}
    _phase2_drain_rollup(result, reports, repos)
    start = now - dt.timedelta(days=result["window_days"])
    prs: dict[tuple[str, int], GitHubPullRequest] = {}
    by_sha = {}
    for snapshot in snapshots:
        repo = snapshot.repo_slug
        for pr in (*(snapshot.open_pull_requests or ()), *snapshot.pull_requests):
            ref = repo, pr.number
            prs[ref] = pr
            if pr.merge_commit_sha:
                by_sha[repo, pr.merge_commit_sha] = ref
    rows: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    refs_by_bead: dict[tuple[str, str], set[tuple[str, int]]] = defaultdict(set)
    runs_by_bead = defaultdict(list)
    runs_by_pr = defaultdict(list)
    history_by_bead = defaultdict(lambda: defaultdict(list))
    unassigned = []
    for row in result["outcomes"]:
        slug = row["workspace_slug"]
        repo = _str(row.get("repo_slug")).lower() or repos.get(slug, "")
        if ref := _pr_ref(row, repo) or by_sha.get((repo, _str(row.get("merge_sha")))):
            rows[ref].append(row)
            refs_by_bead[slug, _str(row.get("bead_id"))].add(ref)
    seen_runs: dict[tuple[str, str], str] = {}
    for slug, report in reports.items():
        repo = repos.get(slug, "")
        reported_attempts = _list(report.get("attempts"))
        for raw in reported_attempts:
            run = _dict(raw)
            runs_by_bead[slug, _str(run.get("bead_id"))].append(run)
        for raw in chain(reported_attempts, _list(report.get("prior_cost_attempts"))):
            run = _dict(raw)
            bead = _str(run.get("bead_id"))
            key = slug, bead
            ref = _pr_ref(run, repo) or by_sha.get((repo, _str(run.get("merge_sha"))))
            # Mirrored state from another workspace may contain the same attempt.
            identity = (repo or (ref[0] if ref else slug), json.dumps(run, sort_keys=True))
            if seen_runs.setdefault(identity, slug) != slug:
                continue
            if ref:
                runs_by_pr[ref].append(run)
                refs_by_bead[key].add(ref)
            else:
                unassigned.append((key, run))
        for kind in ("review", "visual"):
            for value in _list(report.get(f"{kind}_history")):
                item = _dict(value)
                history_by_bead[slug, _str(item.get("bead_id"))][kind].append(item)
    for key, run in unassigned:
        refs = refs_by_bead[key]
        if key[1] and len(refs) == 1:
            runs_by_pr[next(iter(refs))].append(run)
    truncated_workspaces = {
        slug for slug, report in reports.items() if report.get("attempts_truncated")
    }
    truncated_repos = {repos.get(slug, "") for slug in truncated_workspaces}
    incomplete_attempt_prs = {
        ref
        for (slug, _), refs in refs_by_bead.items()
        if slug in truncated_workspaces
        for ref in refs
    } | {ref for ref in prs if ref[0] in truncated_repos}
    for row in result["outcomes"]:
        key = row["workspace_slug"], _str(row.get("bead_id"))
        _phase2_drain_details(row, runs_by_bead[key], history_by_bead[key])
    result["_waste_events"] = _drain_waste(reports, repos, refs_by_bead)
    result["_deployments"] = _deployment_interventions(snapshots)
    card = result["scorecard"]
    if any("GATE_RELAXED" in gate_flags(row.get("gate_flags")) for row in result["outcomes"]):
        card["autonomy"]["gate_relaxed"] = True
    if not snapshots:
        return
    generated = {
        ref
        for ref, pr in prs.items()
        if github_cohort(pr) != "human"
        or runs_by_pr[ref]
        or any(row.get("autonomy_level") for row in rows[ref])
    }
    ci, lifetime_ci, allocation_complete = _phase2_ci_and_governance(
        result,
        snapshots,
        generated,
        rates,
        start,
        now,
        github_complete,
    )
    released, deployed = _phase2_dora(result, snapshots, generated, now, github_complete)
    for ref, at in deployed.items():
        for row in rows[ref]:
            row["deployed_ts"] = at.isoformat()
    human_delta = _apply_pr_outcomes(
        result,
        prs,
        generated,
        rows,
        runs_by_pr,
        released,
        ci,
        start,
        now,
        human_rate,
        sum(
            max(0, _int(_dict(source.get("metric_weights")).get("autonomy.tar_pct")))
            for source in sources.values()
        ),
        incomplete_attempt_prs=incomplete_attempt_prs,
    )
    _phase2_cash_and_acceptance(
        result,
        sources,
        reports,
        snapshots,
        prs,
        generated,
        runs_by_pr,
        lifetime_ci,
        allocation_complete,
        start,
        now,
        human_delta,
        github_complete,
    )


def _apply_pr_outcomes(
    result: dict[str, Any],
    prs: dict[tuple[str, int], GitHubPullRequest],
    generated: set[tuple[str, int]],
    rows: dict[tuple[str, int], list[dict[str, Any]]],
    runs: dict[tuple[str, int], list[dict[str, Any]]],
    released: dict[tuple[str, int], dt.datetime],
    ci: dict[tuple[str, int], float],
    start: dt.datetime,
    now: dt.datetime,
    human_rate: float,
    factory_shipped: int,
    *,
    incomplete_attempt_prs: set[tuple[str, int]],
) -> float:
    card = result["scorecard"]
    economy = result["economics"]
    autonomy = card["autonomy"]
    ladder = autonomy["ladder"]
    stages = defaultdict(list)
    intervals = defaultdict(list)
    categories: Counter[str] = Counter()
    human_delta = processing = delivery = 0.0
    exact_n = efficiency_n = 0
    audited = 0
    lead_times = []
    for ref, pr in prs.items():
        merged = _parse_ts(pr.merged_at or "")
        closed = _parse_ts(pr.closed_at)
        end = min(merged or closed or now, now)
        old_rows = rows[ref]
        # An old context with no in-window activity does not enter the fleet cohort.
        if end < start:
            continue
        actions = github_steering(ref[0], pr, _parse_ts(pr.created_at) or start, end)
        window_actions = tuple(action for action in actions if action.at >= start)
        overrides = tuple(
            action
            for action in actions
            if action.event.kind in ("manual_merge", "override")
            or action.category == "GATE_OVERRIDE"
        )
        if ref in generated:
            categories.update(action.category for action in window_actions)
            if not overrides and any(
                run.get("human_override") is True
                and (at := _parse_ts(_str(run.get("ts_utc")))) is not None
                and start <= at <= now
                for run in runs[ref]
            ):
                categories["HUMAN_OVERRIDE"] += 1
            retry_dwell: dict[dt.datetime, float] = {}
            waits = human_response_samples(
                pr,
                (action.at for action in actions if action.event.kind == "retry"),
                (action.at for action in actions if action.category == "PRODUCTIVE_SPEC"),
                start,
                end,
                retry_dwell=retry_dwell,
            )
            for name, samples in waits.items():
                intervals[name].extend(samples)
            for action in window_actions:
                if action.event.kind != "retry":
                    continue
                evidence = {
                    **(old_rows[0] if old_rows else {}),
                    "pr_number": pr.number,
                    "ts_utc": action.at.isoformat(),
                }
                result["_waste_events"].append(
                    _evidence_event(
                        ref[0],
                        evidence,
                        "human_retry",
                        action.event.event_id,
                        steering_min=human_event_minutes([action.event]),
                        dwell_s=retry_dwell.pop(action.at, None),
                    )
                )
        if not merged or not old_rows:
            if ref in generated:
                human_delta += human_event_minutes(action.event for action in window_actions)
            continue
        lead = next((row for row in old_rows if row.get("autonomy_level")), old_rows[0])
        old_override = lead.get("autonomy_level") == "L3"
        attempts = sorted(runs[ref], key=lambda run: _str(run.get("ts_utc")))
        attempts_complete = ref not in incomplete_attempt_prs
        for row in old_rows:
            previous = _str(row.get("autonomy_level"))
            if previous:
                level, subtype, source = exact_autonomy(
                    previous, pr, attempts, actions, attempts_complete=attempts_complete
                )
                audited += source == "exact"
                if previous in ladder and previous != level:
                    ladder[previous] = max(0, ladder[previous] - 1)
                    ladder[level] += 1
                row.update(
                    autonomy_level=level,
                    autonomy_source=source,
                    l2_subtype=subtype if level == "L2" else "",
                    l3_subtype=subtype if level == "L3" else "",
                )
            row.update(
                pr_number=pr.number,
                pr_created_ts=pr.created_at,
                merged_ts=pr.merged_at,
                merged_ts_source="github",
            )
            if pr.merge_commit_sha:
                row["merge_sha"] = pr.merge_commit_sha
            if ref in released:
                row["released_ts"] = released[ref].isoformat()
            created = _parse_ts(_str(row.get("created_ts")))
            if created and created <= merged <= now:
                timings = _list(row.get("stage_timings")).copy()
                for index, value in enumerate(timings):
                    stage = _dict(value)
                    if stage.get("stage_name") == "bead_lead_time":
                        seconds = (merged - created).total_seconds()
                        timings[index] = {**stage, "duration_s": seconds, "source": "timeline"}
                        row["stage_timings"] = timings
                        lead_times.append(seconds)
                        break
            if row is not lead:
                continue
            if ref in ci:
                row["c_ci_usd"] = ci[ref]
                row["c_direct_usd"] = (_num(row.get("c_direct_usd")) or 0.0) + ci[ref]
            if attempts or ref in released:
                timings, reconciliation = exact_funnel(
                    row, attempts, pr, released.get(ref), attempts_complete=attempts_complete
                )
                row["stage_timings"] = [
                    *_list(row.get("stage_timings")),
                    *(stage.to_dict() for stage in timings),
                ]
                row["funnel_reconciliation"] = reconciliation
                for stage in timings:
                    if stage.source != "partial":
                        stages[stage.stage_name].append(stage)
                exact_n += reconciliation["reconciled"]
                if (active := _num(reconciliation["processing_s"])) is not None:
                    processing += active
                    delivery += reconciliation["delivery_s"]
                    efficiency_n += 1

        # Keep locally estimated retries/overrides when the matching GitHub
        # events are unavailable. A single observable action is charged once.
        old = _num(lead.get("h_proxy_min")) or 0.0
        prior_override = 15.0 if old_override else 0.0
        retries = any(action.event.kind == "retry" for action in window_actions)
        manual = any(action.at >= start for action in overrides)
        fallback = (0.0 if retries else max(0.0, old - prior_override)) + (
            0.0 if manual else min(old, prior_override)
        )
        minutes = fallback + human_event_minutes(action.event for action in window_actions)
        human_delta += minutes - old
        lead["h_proxy_min"] = minutes
        lead["steering_min"] = minutes
        if not {"timeline", "comments", "reviews"}.intersection(pr.incomplete_sections):
            lead["steering_actions"] = len(window_actions)

    denominator = max(factory_shipped, sum(ladder.values()))
    total = categories.total()
    if generated:
        result["steering"] = {
            "productive_spec": categories["PRODUCTIVE_SPEC"],
            "friction_retry": categories["FRICTION_RETRY"],
            "friction_other": total - categories["PRODUCTIVE_SPEC"] - categories["FRICTION_RETRY"],
            "factory_shipped": denominator,
            "exact_ladder_outcomes": audited,
            "dprr_pct": _pct(ladder["L1"], denominator - ladder["L0"]),
        }
        autonomy.update(
            hspao=total / denominator if denominator else None,
            tar_pct=_pct(ladder["L0"] + ladder["L1"], denominator),
            ftar_pct=_pct(ladder["L0"], denominator),
            spec_clarity_debt_pct=_pct(categories["PRODUCTIVE_SPEC"], total),
        )
        result["human_response_latency"] = {
            name: _stage(name, intervals[name], source="timeline").to_dict()
            for name in ("human_retry", "needs_owner")
        }
        card["capacity"]["human_retry_p50_s"] = result["human_response_latency"]["human_retry"][
            "p50_s"
        ]
    minutes = (_num(economy.get("h_proxy_min")) or 0.0) + human_delta
    shipments = _num(economy.get("shipped_outcomes"))
    economy["h_proxy_min"] = minutes
    if shipments:
        card["economics"]["h_proxy_min_per_outcome"] = minutes / shipments
    if lead_times and len(lead_times) == card["speed"]["n"] and not result["details_truncated"]:
        summary = _stage("bead_lead_time", lead_times, source="timeline")
        for index, stage in enumerate(result["stage_funnel"]):
            if stage.get("stage_name") == "bead_lead_time":
                result["stage_funnel"][index] = summary.to_dict()
                break
        card["speed"].update(
            bead_lead_p50_s=summary.p50_s,
            bead_lead_p90_s=summary.p90_s,
            bead_lead_p95_s=summary.p95_s,
        )
    for name in FUNNEL_STAGES:
        timings = stages[name]
        if timings:
            sources = {timing.source for timing in timings}
            result["stage_funnel"].append(
                _stage(
                    name,
                    (timing.duration_s for timing in timings if timing.duration_s is not None),
                    source=next(iter(sources)) if len(sources) == 1 else "mixed",
                ).to_dict()
            )
    if stages and any(stages.values()):
        result["exact_flow"] = {
            "reconciled_n": exact_n,
            "efficiency_n": efficiency_n,
            "processing_s": processing,
            "delivery_s": delivery,
            "efficiency_pct": _pct(processing, delivery),
        }
        if efficiency_n and efficiency_n == card["speed"]["n"] and not result["details_truncated"]:
            card["speed"]["flow_efficiency_pct"] = _pct(processing, delivery)
            result["flow_efficiency"] = {"processing_s": processing, "delivery_s": delivery}
    return human_delta * human_rate / 60


def _aggregate_outcomes(parts: list[tuple[str, str, dict[str, Any]]]) -> dict[str, Any]:
    result = OutcomesSnapshot(generated_utc=utc_now()).to_dict()
    workspaces = []
    sources = []
    for slug, status, source in sorted(parts, key=lambda part: part[0]):
        pr_available = source.get("pr_feed_available")
        workspaces.append(
            {
                "slug": slug,
                "status": status,
                "scorecard": _dict(source.get("scorecard")),
                "config_compliance": _dict(source.get("config_compliance")),
                "secret_audit": _dict(source.get("secret_audit")),
                "visual": _dict(source.get("visual")),
                "pr_feed_available": pr_available if isinstance(pr_available, bool) else None,
            }
        )
        if status != "available":
            continue
        sources.append(source)
        for key in ("outcomes", "convoys", "insights", "interventions"):
            for row in _list(source.get(key)):
                if isinstance(row, dict):
                    copied = {**row, "workspace_slug": slug}
                    if key == "outcomes":
                        copied.pop("merged_ts_source", None)
                    result[key].append(copied)
    result["workspaces"] = workspaces
    pr_coverage = [workspace["pr_feed_available"] for workspace in workspaces]
    result["pr_feed_available"] = (
        False if False in pr_coverage else True if pr_coverage and all(pr_coverage) else None
    )
    if not sources:
        return result

    windows = {_int(source.get("window_days"), 30) for source in sources}
    # A fleet scorecard cannot combine counts across incompatible windows.
    if len(windows) != 1:
        result["error"] = "Workspaces reported different outcomes windows"
        return result
    result["window_days"] = windows.pop()
    result["details_truncated"] = any(source.get("details_truncated") is True for source in sources)
    scorecards = [(_dict(s.get("scorecard")), _dict(s.get("metric_weights"))) for s in sources]
    economics = [_dict(source.get("economics")) for source in sources]
    for pillar, group in result["scorecard"].items():
        for metric, default in group.items():
            values = [(_dict(s.get(pillar)).get(metric), w) for s, w in scorecards]
            weights = [(_num(value), _num(w.get(f"{pillar}.{metric}")) or 0) for value, w in values]
            if isinstance(default, bool):
                group[metric] = any(value is True for value, _ in values)
            elif isinstance(default, int) or metric in (
                "secret_leaks",
                "retired_model_calls",
                "dora_releases_30d",
            ):
                counts = [_int(v) for v, _ in values if _num(v) is not None]
                if counts and (metric != "retired_model_calls" or len(counts) == len(values)):
                    group[metric] = sum(counts)
            elif metric == "gh_hosted_minutes":
                group[metric] = _sum_numbers([{"minutes": v} for v, _ in values], "minutes")
            elif default is None:
                group[metric] = _weighted([(v, weight) for v, weight in weights if v is not None])
    flow_totals = [_dict(source.get("flow_efficiency")) for source in sources]
    if all(
        _num(totals.get("processing_s")) is not None and _num(totals.get("delivery_s")) is not None
        for totals in flow_totals
    ):
        processing_s = _sum_numbers(flow_totals, "processing_s")
        delivery_s = _sum_numbers(flow_totals, "delivery_s")
        result["flow_efficiency"] = {"processing_s": processing_s, "delivery_s": delivery_s}
        result["scorecard"]["speed"]["flow_efficiency_pct"] = (
            100 * (processing_s / delivery_s)
            if processing_s is not None and delivery_s is not None and delivery_s > 0
            else None
        )
    elif len(sources) > 1:
        result["scorecard"]["speed"]["flow_efficiency_pct"] = None

    policies = []
    for card, _ in scorecards:
        governance = _dict(card.get("governance"))
        config = _num(governance.get("a4_config_pct"))
        calls = _num(governance.get("retired_model_calls"))
        if (config is not None and config < 100) or (calls is not None and calls > 0):
            policies.append(False)
        elif config == 100 and calls == 0:
            policies.append(True)
        else:
            policies.append(None)
    result["scorecard"]["governance"]["a4_config_pct"] = (
        0.0 if False in policies else 100.0 if all(policies) else None
    )

    capacity = result["scorecard"]["capacity"]
    rank = ("HUMAN_BANDWIDTH_BOUND", "CAPACITY_BOUND", "MEM_BOUND", "CI_MERGIFY_BOUND")
    constraints = {
        _str(_dict(w["scorecard"].get("capacity")).get("binding_constraint"))
        if w["status"] == "available" and w["pr_feed_available"] is not False
        else ""
        for w in workspaces
    }
    capacity["binding_constraint"] = next(
        (key for key in rank if key in constraints),
        "HEALTHY" if constraints == {"HEALTHY"} else "",
    )
    convoys = result["convoys"]
    planned = sum(max(0, _int(c.get("planned_original"))) for c in convoys)
    if planned and not result["details_truncated"]:
        capacity["convoy_say_do_pct"] = (
            100 * sum(_int(c.get("shipped_original")) for c in convoys) / planned
        )
        capacity["scope_creep_pct"] = (
            100 * sum(_int(c.get("added_creep")) for c in convoys) / planned
        )

    stages: dict[str, list[float]] = defaultdict(list)
    timings: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for source in sources:
        for row in _list(source.get("stage_funnel")):
            stage = _dict(row)
            if name := _str(stage.get("stage_name")):
                timings[name].append(stage)
    for row in result["outcomes"]:
        for value in _list(row.get("stage_timings")):
            stage = _dict(value)
            duration = _num(stage.get("duration_s"))
            if (name := _str(stage.get("stage_name"))) and duration is not None and duration >= 0:
                stages[name].append(duration)
    stages["convoy_lead_time"] = [
        v for c in convoys if (v := _num(c.get("lead_time_s"))) is not None
    ]
    for name, rows in timings.items():
        n = sum(max(0, _int(row.get("n"))) for row in rows)
        if len(rows) == 1:
            stage = rows[0]
        elif len(stages[name]) == n and all(row.get("source") == "coarse" for row in rows):
            stage = _stage(name, stages[name]).to_dict()
        else:
            stage = {"stage_name": name, "n": n}
        result["stage_funnel"].append(stage)
        if name == "bead_lead_time":
            for p in ("p50", "p90", "p95"):
                result["scorecard"]["speed"][f"bead_lead_{p}_s"] = _num(stage.get(p + "_s"))

    autonomy = result["scorecard"]["autonomy"]
    for level in ("L0", "L1", "L2", "L3", "L4"):
        autonomy["ladder"][level] = sum(
            _int(_dict(_dict(card.get("autonomy")).get("ladder")).get(level))
            for card, _ in scorecards
        )
    by_queue: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if result["pr_feed_available"] is not False:
        for source in sources:
            for value in _list(source.get("queue_aging")):
                row = _dict(value)
                if name := _str(row.get("queue")):
                    by_queue[name].append(row)
    for name, rows in by_queue.items():
        result["queue_aging"].append(
            {
                "queue": name,
                "depth": sum(_int(row.get("depth")) for row in rows),
                "oldest_age_s": max(
                    (age for row in rows if (age := _num(row.get("oldest_age_s"))) is not None),
                    default=None,
                ),
                "p90_age_s": _num(rows[0].get("p90_age_s")) if len(rows) == 1 else None,
                "pr_urls": list(
                    dict.fromkeys(
                        url
                        for row in rows
                        for url in _list(row.get("pr_urls"))
                        if isinstance(url, str)
                    )
                )[:30],
            }
        )
    for key in result["wave_babysitting"]:
        result["wave_babysitting"][key] = sum(
            _int(_dict(s.get("wave_babysitting")).get(key)) for s in sources
        )
    configs = [_dict(source.get("config_compliance")) for source in sources]
    for key in result["config_compliance"]:
        values = [config.get(key) for config in configs]
        result["config_compliance"][key] = (
            False if False in values else True if all(value is True for value in values) else None
        )

    _aggregate_outcomes_economics(result, economics, scorecards)
    _aggregate_outcomes_health(result, sources)
    return result


def _aggregate_outcomes_economics(
    result: dict[str, Any], sources: list[dict[str, Any]], scorecards: list[tuple[dict, dict]]
) -> None:
    spend = [_dict(row.get("spend_yield")) for row in sources]
    yield_keys = (
        "y_first_pass_usd",
        "y_rework_usd",
        "y_zerodiff_usd",
        "y_harness_usd",
        "y_abandoned_usd",
    )
    dollars = {key: _sum_numbers(spend, key) for key in yield_keys}
    first = dollars["y_first_pass_usd"]
    rework = dollars["y_rework_usd"]
    score = result["scorecard"]["economics"]
    if first and rework is not None:
        score["rework_multiplier"] = (first + rework) / first
    bands = [_dict(_dict(card.get("economics")).get("hours_saved_band")) for card, _ in scorecards]
    score["hours_saved_band"] = {
        key: total
        for key in ("p20", "p50", "p80")
        if (total := _sum_numbers(bands, key)) is not None
    }

    buckets = {
        "feature": "features",
        "bug": "bugs",
        "debt": "debt",
        "ktlo": "ktlo",
        "unclassified": "unclassified",
    }
    mix = {}
    for cohort in ("combined", "agent", "human"):
        measures = [
            (
                _dict(_dict(row.get("investment")).get(cohort + "_pct")),
                _num(row.get(cohort + "_mix_n")) or 0,
            )
            for row in sources
        ]
        mix[cohort + "_pct"] = {
            key: _weighted(
                [(v, weight) for pcts, weight in measures if (v := _num(pcts.get(key))) is not None]
            )
            for key in buckets
        }
    for key, metric in buckets.items():
        if mix["combined_pct"][key] is not None:
            result["scorecard"]["investment"][metric + "_pct"] = mix["combined_pct"][key]
    result["economics"] = {
        **{
            key: _sum_numbers(sources, key)
            for key in (
                "c_direct_usd",
                "c_llm_usd",
                "c_ci_usd",
                "c_infra_used_usd",
                "c_infra_idle_tax_usd",
                "h_proxy_min",
                "savings_sample_size",
            )
        },
        "spend_yield": dollars,
        "investment": mix,
    }
    economy = result["economics"]
    cash = _sum_numbers(sources, "c_direct_usd", require_complete=True)
    shipments = _sum_numbers(sources, "shipped_outcomes", require_complete=True)
    convoys = _sum_numbers(sources, "shipped_convoys", require_complete=True)
    estimates = [_dict(row.get("c_total_estimate")) for row in sources]
    total_est = _sum_numbers(estimates, "base_usd", require_complete=True)
    economy.update(
        shipped_outcomes=_sum_numbers(sources, "shipped_outcomes"),
        shipped_convoys=_sum_numbers(sources, "shipped_convoys"),
    )
    score["c_direct_per_outcome_usd"] = cash / shipments if cash is not None and shipments else None
    score["c_direct_per_convoy_usd"] = cash / convoys if cash is not None and convoys else None
    score["c_total_est_per_outcome_usd"] = (
        total_est / shipments if cash is not None and total_est is not None and shipments else None
    )


def _aggregate_outcomes_health(result: dict[str, Any], sources: list[dict[str, Any]]) -> None:
    rejections: Counter[str] = Counter()
    for source in sources:
        for chair, count in _dict(
            _dict(source.get("chairs")).get("directional_rejections")
        ).items():
            rejections[chair] += max(0, _int(count))
    if rejections.total():
        result["scorecard"]["governance"]["chair_skew"] = (
            max(rejections.values()) / rejections.total()
        )
    # Keep guardrails visible if a breach in one workspace is masked by the fleet aggregate.
    result["chairs"] = {"directional_rejections": dict(rejections)}
    visual = [_dict(s.get("visual")) for s in sources if _int(_dict(s.get("visual")).get("rounds"))]
    result["visual"] = {
        "rounds": _sum_numbers(visual, "rounds"),
        "axe_blocking_count": _sum_numbers(visual, "axe_blocking_count"),
        # Round totals need not match the count of deterministic checks.
        "deterministic_pass_pct": visual[0].get("deterministic_pass_pct")
        if len(visual) == 1
        else None,
    }

    history: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for source in sources:
        bins: dict[int, dict[str, Any]] = {}
        for sample in _list(source.get("utilization_history")):
            row = _dict(sample)
            if ts := _parse_ts(_str(row.get("ts_utc"))):
                bins[int(ts.timestamp()) // 10] = row
        for bucket, row in bins.items():
            history[bucket].append(row)
    result["utilization_history"] = [
        {
            "ts_utc": dt.datetime.fromtimestamp(bucket * 10, dt.UTC).isoformat(),
            "ready_backlog": _sum_numbers(rows, "ready_backlog"),
            **{
                key: _weighted(
                    [
                        (v, _num(row.get("slots")) or 0)
                        for row in rows
                        if (v := _num(row.get(key))) is not None
                    ]
                )
                for key in ("busy_util_pct", "starvation_pct")
            },
        }
        for bucket, rows in sorted(history.items())[-360:]
    ]
    totals = [_dict(source.get("utilization_slot_seconds")) for source in sources]
    capacity = result["scorecard"]["capacity"]
    for metric, numerator, denominator in (
        ("busy_util_pct", "busy", "busy_observed"),
        ("starvation_pct", "starved", "starvation_observed"),
    ):
        used = _sum_numbers(totals, numerator, require_complete=True)
        observed = _sum_numbers(totals, denominator, require_complete=True)
        if used is not None and observed is not None:
            capacity[metric] = (
                100 * (used / observed) if 0 <= used <= observed and observed > 0 else None
            )
        elif len(sources) > 1:
            # Older workspaces may only report the percentage, without its denominator.
            capacity[metric] = None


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


def _sample_count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def _workspace_capacity(payload: dict[str, Any], summary: FleetWorkspaceSummary) -> dict[str, Any]:
    beads = _dict(payload.get("beads"))
    drain = _dict(payload.get("drain"))
    telem = _dict(payload.get("telemetry"))
    history = _list(telem.get("history"))
    latest = _dict(history[-1]) if history else {}
    drain_available = drain.get("available") is not False
    configured = _sample_count(drain.get("workers_configured")) if drain_available else None
    counts = {
        key: _sample_count(telem.get(key))
        if latest.get(key) is None
        else _sample_count(latest[key])
        for key in ("workers_busy", "workers_throttled", "workers_idle", "shepherd_active")
    }
    if not drain_available:
        counts = dict.fromkeys(counts)
    elif summary.stale or summary.status == "stopped":
        counts = dict.fromkeys(counts, 0 if summary.status == "stopped" else None)
    elif summary.status in ("running", "paused"):
        workers = drain.get("active_workers")
        if isinstance(workers, list):
            states = [_str(w.get("state")) for w in workers if isinstance(w, dict)]
            throttled = sum(state in {"mem_throttled", "throttled"} for state in states)
            busy = sum(state not in _IDLE_WORKER_STATES for state in states) - throttled
            if configured is not None and busy + throttled <= configured:
                for name, count in zip(
                    ("workers_busy", "workers_throttled", "workers_idle"),
                    (busy, throttled, configured - busy - throttled),
                    strict=True,
                ):
                    if counts[name] is None:
                        counts[name] = count
        if counts["shepherd_active"] is None:
            shepherds = drain.get("active_shepherd_prs")
            if isinstance(shepherds, list):
                counts["shepherd_active"] = sum(isinstance(pr, dict) for pr in shepherds)
    ready = None
    if beads.get("available") is not False:
        ready = _sample_count(latest.get("ready_backlog"))
        if ready is None:
            ready = _sample_count(beads.get("ready"))
    return {
        **counts,
        "workspace_slug": summary.slug,
        "workers_configured": configured,
        "ready_backlog": ready,
        "mem_pct": summary.mem_pct,
        "disk_pct": summary.disk_used_pct,
    }


_CAPACITY_QUEUES = {
    "ready_backlog": "ready_backlog",
    "auto_polishing": "draft_hold_auto",
    "exhausted_or_blocked": "draft_hold_exhausted",
    "human_review": "human_queue_depth",
}


def _convoy_progress_rank(row: Row) -> tuple[int, int, bool]:
    shipped, total = convoy_progress(row)
    # Keep progress and scope together. Break ties by scope, then by ETA availability.
    return (
        shipped if shipped is not None else -1,
        total if total is not None else -1,
        convoy_eta(row) is not None,
    )


def _warehouse_details(
    parts: list[tuple[str, str, dict[str, Any]]],
    data: dict[str, Any],
    repos: dict[str, str],
    capacity: dict[str, dict[str, Any]],
) -> FleetSample:
    outcomes: list[Row] = []
    reports: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for slug, status, source in parts:
        if status != "available":
            continue
        if repo := _str(source.get("repo_slug")):
            repos[slug] = repo
        if repo := repos.get(slug):
            next(w for w in data["workspaces"] if w["slug"] == slug)["repo_slug"] = repo
        if slug in capacity:
            for raw in _list(source.get("queue_aging")):
                queue = _dict(raw)
                name = _CAPACITY_QUEUES.get(_str(queue.get("queue")))
                # The queue rollup can contain a default zero during a Beads outage.
                if name == "ready_backlog" and capacity[slug].get(name) is None:
                    continue
                if name is not None and (depth := _sample_count(queue.get("depth"))) is not None:
                    capacity[slug][name] = depth
    for row in data["outcomes"]:
        workspace_repo = repos.get(row["workspace_slug"], "")
        pr = _pr_ref(row, workspace_repo)
        repo = (_str(row.get("repo_slug")) or (pr[0] if pr else workspace_repo)).lower()
        outcome_id = _str(row.get("outcome_id")) or _str(row.get("bead_id"))
        if repo and outcome_id:
            # Bead identifiers in the workspace feed can repeat across repositories.
            outcomes.append({**row, "repo_slug": repo, "outcome_id": f"{repo}:{outcome_id}"})
    for row in data["convoys"]:
        repo = (_str(row.get("repo_slug")) or repos.get(row["workspace_slug"], "")).lower()
        if repo and (convoy_id := _str(row.get("convoy_id"))):
            reports[repo, convoy_id].append(row)
    now = dt.datetime.now(dt.UTC)
    convoys = []
    for (repo, _), rows in reports.items():
        convoy = {**max(rows, key=_convoy_progress_rank), "repo_slug": repo}
        # Explicit completion and the best progress observation can come from different feeds.
        completion = max(
            (at for row in rows if (at := convoy_completion(row, now)) is not None),
            default=None,
        )
        convoy.pop("completed_ts", None)
        convoy.pop("closed_ts", None)
        convoy["actual_completion_utc"] = completion
        convoys.append(convoy)
    return FleetSample(
        tuple(capacity.values()),
        tuple(outcomes),
        tuple(convoys),
        tuple(data.get("_waste_events", ())),
        tuple(data.get("_deployments", ())),
    )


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
            self.expires_at = min(self.expires_at, time.monotonic())
            if self._socket is not None:
                with suppress(OSError):
                    self._socket.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        with self._lock:
            if self._socket is not None:
                self._socket.close()
                self._socket = None


class _DeadlineRequest(urllib.request.Request):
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
        if not isinstance(req, _DeadlineRequest):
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


class _WorkspacePolls:
    def __init__(self, max_workers: int) -> None:
        self.max_workers = max_workers
        self.executor = ThreadPoolExecutor(max_workers=max_workers)
        self.active: dict[tuple[str, str], Future[Any]] = {}
        self.lock = threading.Lock()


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
        github_collector: FleetGitHubCollector | None = None,
        runson_rates: Mapping[str, float] | None = None,
        human_hourly_rate_usd: float = DEFAULT_HUMAN_HOURLY_RATE_USD,
        warehouse_discovery: Callable[
            [Callable[..., BytesIO]], tuple[tuple[FleetTarget, ...], str, str]
        ]
        | None = None,
    ) -> None:
        self._host_sampler = host_sampler
        self.github_collector = github_collector
        self.github_repositories: tuple[str, ...] = ()
        self.human_hourly_rate_usd = human_hourly_rate_usd
        self._runson_rates = dict(DEFAULT_RUNSON_RATES)
        for label, rate in (runson_rates or {}).items():
            if (valid_rate := duration(rate)) is None:
                raise ValueError("RunsOn rates must be finite and nonnegative")
            self._runson_rates[label] = valid_rate
        self._targets_provider = targets_provider
        self._warehouse_discovery = warehouse_discovery
        self._coder_url = coder_url
        self._token_provider = token_provider
        self._ttl = cache_ttl_s
        self._timeout = request_timeout_s
        self._http_polls = _WorkspacePolls(max(1, max_workers))
        self._warehouse_polls = _WorkspacePolls(max(1, max_workers))
        self._opener = (
            opener or urllib.request.build_opener(_DeadlineHandler(), _NoRedirectHandler()).open
        )
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._cached: FleetOverviewSnapshot | None = None
        self._cached_at = 0.0
        self._outcomes_lock = threading.Lock()
        self._cached_outcomes: tuple[float, dict[str, Any]] | None = None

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
        return dataclasses.replace(summary, error=summary.error[:240]), (), None, None

    def poll_target(
        self, target: FleetTarget, token: str
    ) -> tuple[FleetWorkspaceSummary, tuple[FleetBlockerAlert, ...]]:
        summary, alerts, _, _ = self._poll_targets((target,), token)[0]
        return summary, alerts

    def _read_workspace(
        self, target: FleetTarget, token: str, deadline: _RequestDeadline, path: str
    ) -> dict[str, Any]:
        url = target.api_base_url.rstrip("/") + path
        req = _DeadlineRequest(url, deadline)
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
            raise ValueError("response is not a JSON object")

        return payload

    def _fetch_target(
        self,
        target: FleetTarget,
        token: str,
        deadline: _RequestDeadline,
        *,
        sample_capacity: bool = False,
    ) -> _PollResult:
        try:
            payload = self._read_workspace(target, token, deadline, "/api/snapshot")

            def scrub(text: str) -> str:
                return self._scrub(text, token)

            summary, alerts, analytics = _parse_snapshot_full(
                target, payload, checked_utc=utc_now(), scrub=scrub
            )
            summary = self._scrub_text_fields(summary, token)
            return (
                summary,
                tuple(self._scrub_text_fields(a, token) for a in alerts),
                self._scrub_analytics(analytics, token),
                _workspace_capacity(payload, summary) if sample_capacity else None,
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
        return self._schedule_polls(
            self._http_polls,
            targets,
            token,
            "snapshot",
            self._fetch_target,
            lambda target, status, error: self._inactive_result(target, status, token, error=error),
        )

    def _schedule_polls[T](
        self,
        polls: _WorkspacePolls,
        targets: Sequence[FleetTarget],
        token: str,
        resource: str,
        fetch: Callable[[FleetTarget, str, _RequestDeadline], T],
        inactive: Callable[[FleetTarget, str, str], T],
        *,
        shutdown_event: threading.Event | None = None,
        preserve_discovered_status: bool = False,
    ) -> list[T]:
        results: list[T] = []
        pending: deque[FleetTarget] = deque()
        for target in targets:
            if target.status == "running":
                pending.append(target)
            else:
                status = target.status if preserve_discovered_status else "stopped"
                results.append(inactive(target, status, ""))

        active: dict[Future[T], tuple[FleetTarget, _RequestDeadline]] = {}
        while pending or active:
            if shutdown_event is not None and shutdown_event.is_set():
                for _, deadline in active.values():
                    deadline.cancel()
                return []
            with polls.lock:
                polls.active = {
                    key: future for key, future in polls.active.items() if not future.done()
                }
                # A fetch holds its slot and slug until it exits, even after timeout.
                while pending:
                    target = pending[0]
                    key = (resource, target.slug)
                    if key in polls.active:
                        results.append(
                            inactive(
                                target, "unavailable", f"previous {resource} poll is still active"
                            )
                        )
                    elif len(polls.active) < polls.max_workers:
                        deadline = _RequestDeadline(self._timeout)
                        future = polls.executor.submit(fetch, target, token, deadline)
                        polls.active[key] = future
                        active[future] = (target, deadline)
                    else:
                        break
                    pending.popleft()
                occupied = set(polls.active.values())

            timeout = min(
                (
                    max(0.0, deadline.expires_at - time.monotonic())
                    for _, deadline in active.values()
                ),
                default=self._timeout,
            )
            # An idle poller still respects the original slot wait deadline.
            if not active:
                if not pending:
                    break
                slot_deadline = time.monotonic() + timeout
                while occupied:
                    remaining = max(0.0, slot_deadline - time.monotonic())
                    interval = remaining if shutdown_event is None else min(remaining, 0.1)
                    if wait(occupied, timeout=interval, return_when=FIRST_COMPLETED).done:
                        break
                    if shutdown_event is not None and shutdown_event.is_set():
                        return []
                    if time.monotonic() >= slot_deadline:
                        break
                if all(not future.done() for future in occupied):
                    break
                continue
            wait(
                active.keys() | occupied,
                timeout=timeout if shutdown_event is None else min(timeout, 0.1),
                return_when=FIRST_COMPLETED,
            )
            now = time.monotonic()
            for future, (target, deadline) in tuple(active.items()):
                if future.done():
                    try:
                        results.append(future.result())
                    except Exception as exc:  # noqa: BLE001 - isolate the failed worker
                        error = f"{type(exc).__name__}: {exc}"
                        results.append(inactive(target, "unavailable", error))
                elif now >= deadline.expires_at:
                    deadline.cancel()
                    results.append(
                        inactive(target, "unavailable", f"TimeoutError: {_DEADLINE_MESSAGE}")
                    )
                else:
                    continue
                del active[future]

        for target in pending:
            results.append(inactive(target, "unavailable", f"{resource} poll workers are busy"))
        return results

    def _token(self) -> str:
        token = ""
        if self._token_provider is not None:
            try:
                token = self._token_provider()
            except Exception:  # noqa: BLE001
                token = ""
            if not isinstance(token, str):
                token = ""
        return token

    def _build(self) -> FleetOverviewSnapshot:
        token = self._token()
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

    def _fetch_outcomes(
        self, target: FleetTarget, token: str, deadline: _RequestDeadline
    ) -> tuple[str, str, dict[str, Any]]:
        slug = self._scrub(target.slug, token)
        try:
            data = self._read_workspace(target, token, deadline, "/api/outcomes")
            if data.get("schema_version") != OUTCOMES_SCHEMA_VERSION:
                return slug, "unsupported", {}
            if data.get("error") or not isinstance(data.get("scorecard"), dict):
                return slug, "unavailable", {}
            return (
                slug,
                "available",
                scrub_outcomes(data, scrub=lambda value: scrub_text(self._scrub(value, token))),
            )
        except urllib.error.HTTPError as exc:
            with suppress(OSError):
                exc.close()
            return slug, "unsupported" if exc.code in (404, 501) else "unavailable", {}
        except Exception:
            return slug, "unavailable", {}
        finally:
            deadline.close()

    def _read_warehouse_discovery(
        self, request: urllib.request.Request, deadline: _RequestDeadline, timeout: float
    ) -> BytesIO:
        req = _DeadlineRequest(request.full_url, deadline)
        for name, value in request.header_items():
            req.add_unredirected_header(name, value)
        try:
            with self._opener(req, timeout=timeout) as response:
                return BytesIO(response.read(_MAX_DISCOVERY_BYTES + 1))
        except urllib.error.HTTPError as exc:
            exc.close()
            raise
        finally:
            deadline.close()

    def _open_warehouse_discovery(
        self, request: urllib.request.Request, *, timeout: float, shutdown_event: threading.Event
    ) -> BytesIO:
        if shutdown_event.is_set():
            raise TimeoutError("Fleet sampler is stopping")
        polls = self._warehouse_polls
        with polls.lock:
            if sum(not future.done() for future in polls.active.values()) >= polls.max_workers:
                raise TimeoutError("Fleet warehouse poll workers are busy")
            key = ("discovery", "")
            if (previous := polls.active.get(key)) is not None and not previous.done():
                raise TimeoutError("previous discovery poll is still active")
            deadline = _RequestDeadline(timeout)
            future = polls.executor.submit(
                self._read_warehouse_discovery, request, deadline, timeout
            )
            polls.active[key] = future
        # A socket read timeout restarts with each chunk. Enforce the whole request's deadline.
        while not shutdown_event.is_set():
            remaining = deadline.expires_at - time.monotonic()
            if remaining <= 0:
                break
            if wait((future,), timeout=min(remaining, 0.1)).done:
                return future.result()
        deadline.cancel()
        raise TimeoutError(_DEADLINE_MESSAGE)

    def sample_warehouse(self, shutdown_event: threading.Event) -> FleetSample:
        """Read workspace feeds on the Fleet sampler's thread, independent of HTTP caches."""
        token = self._token()
        if self._warehouse_discovery is None:
            targets, _, _ = self._targets_provider()
        else:
            targets, _, _ = self._warehouse_discovery(
                partial(self._open_warehouse_discovery, shutdown_event=shutdown_event)
            )
        if shutdown_event.is_set():
            return FleetSample()
        snapshots = self._schedule_polls(
            self._warehouse_polls,
            targets,
            token,
            "warehouse snapshot",
            partial(self._fetch_target, sample_capacity=True),
            lambda target, status, error: self._inactive_result(target, status, token, error=error),
            shutdown_event=shutdown_event,
            preserve_discovered_status=True,
        )
        capacity = {}
        repos = {}
        for summary, _, _, row in snapshots:
            if row is None:
                row = {"workspace_slug": summary.slug, "workers_busy": None}
                if summary.status == "stopped":
                    row.update(
                        workers_busy=0, workers_throttled=0, workers_idle=0, shepherd_active=0
                    )
            capacity[summary.slug] = row
            repos[summary.slug] = summary.repo_slug.lower()
        if shutdown_event.is_set():
            return FleetSample()
        parts = self._schedule_polls(
            self._warehouse_polls,
            targets,
            token,
            "warehouse outcomes",
            self._fetch_outcomes,
            lambda target, status, error: (self._scrub(target.slug, token), status, {}),
            shutdown_event=shutdown_event,
        )
        if shutdown_event.is_set():
            return FleetSample()
        data = self._outcomes_with_phase2(parts, repos)

        def scrub(value: str) -> str:
            return scrub_audit_text(scrub_text(self._scrub(value, token)))

        data["outcomes"] = [
            {**scrub_outcomes(row, scrub=scrub), "merged_ts_source": row.get("merged_ts_source")}
            for row in data["outcomes"]
        ]
        data["convoys"] = scrub_outcomes(data["convoys"], scrub=scrub)
        for key in ("_waste_events", "_deployments"):
            data[key] = scrub_outcomes(data.get(key, []), scrub=scrub)
        return _warehouse_details(parts, data, repos, capacity)

    def close_warehouse_polls(self) -> None:
        self._warehouse_polls.executor.shutdown(wait=False, cancel_futures=True)

    def get_outcomes(self) -> dict[str, Any]:
        """Poll Outcomes on demand, independently of the overview and its SSE cache."""
        with self._outcomes_lock:
            now = time.monotonic()
            if self._cached_outcomes and now - self._cached_outcomes[0] < self._ttl:
                return self._cached_outcomes[1]
            token = self._token()
            try:
                targets, _, discovery_error = self._targets_provider()
                parts = self._schedule_polls(
                    self._http_polls,
                    targets,
                    token,
                    "outcomes",
                    self._fetch_outcomes,
                    lambda target, status, error: (self._scrub(target.slug, token), status, {}),
                )
                target_repos = {
                    self._scrub(target.slug, token): target.repo_slug.lower()
                    for target in targets
                    if target.repo_slug
                }
                data = self._outcomes_with_phase2(parts, target_repos)
                for row in data["outcomes"]:
                    row.pop("merged_ts_source", None)
                if discovery_error:
                    data["discovery_error"] = "Workspace discovery is incomplete"
            except Exception:
                data = _aggregate_outcomes([])
                data["error"] = "Fleet outcomes collection failed"
            self._cached_outcomes = (time.monotonic(), data)
            return data

    def _outcomes_with_phase2(
        self,
        parts: list[tuple[str, str, dict[str, Any]]],
        target_repos: dict[str, str],
    ) -> dict[str, Any]:
        data = _aggregate_outcomes(parts)
        try:
            self._enrich_outcomes(parts, data, target_repos)
        except (TypeError, ValueError, OverflowError, KeyError, RecursionError):
            data = _aggregate_outcomes(parts)
            data["phase2_error"] = "Phase 2 evidence could not be evaluated"
        return data

    def _enrich_outcomes(
        self,
        parts: list[tuple[str, str, dict[str, Any]]],
        data: dict[str, Any],
        target_repos: dict[str, str],
    ) -> None:
        sources = {slug: source for slug, status, source in parts if status == "available"}
        if data.get("error"):
            return
        repos = {
            slug: _str(source.get("repo_slug")).lower() or target_repos.get(slug, "")
            for slug, source in sources.items()
        }
        overview = self._cached
        if overview:
            for workspace in overview.workspaces:
                if workspace.slug in repos and not repos[workspace.slug]:
                    repos[workspace.slug] = workspace.repo_slug.lower()
        for workspace in data["workspaces"]:
            workspace["repo_slug"] = repos.get(workspace["slug"]) or target_repos.get(
                workspace["slug"], ""
            )
        for row in data["outcomes"]:
            if not row.get("repo_slug") and (repo := repos.get(row["workspace_slug"])):
                row["repo_slug"] = repo
        known = set(self.github_repositories) | set(repos.values()) | set(target_repos.values())
        for row in data["outcomes"] + data["convoys"]:
            if repo := _str(row.get("repo_slug")).lower():
                known.add(repo)
                slug = row["workspace_slug"]
                repos[slug] = repos.get(slug) or repo
            if ref := _pr_ref(row, ""):
                known.add(ref[0])
        snapshots = []
        if self.github_collector is not None:
            for repo in sorted(known - {""}):
                with suppress(GitHubCollectionError):
                    if snapshot := self.github_collector.get_snapshot(repo):
                        snapshots.append(snapshot)
        if not sources and snapshots:
            _aggregate_outcomes_economics(data, [], [])
            data["scorecard"]["autonomy"]["ladder"] = dict.fromkeys(
                ("L0", "L1", "L2", "L3", "L4"), 0
            )
        _apply_phase2(
            data,
            sources,
            snapshots,
            repos,
            self._runson_rates,
            dt.datetime.now(dt.UTC),
            self.human_hourly_rate_usd,
            github_complete={snapshot.repo_slug for snapshot in snapshots} >= (known - {""}),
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
