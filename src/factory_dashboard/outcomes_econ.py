"""Unit economics and investment balance for one repository and observation window.

The caller supplies release/gate acceptance, revert evidence, and the window's
matched telemetry. Drain records can establish a merge for spend yield, but
only accepted outcomes earn throughput or a manual-hours baseline.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import re
import time
import urllib.request
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Literal
from urllib.parse import urlencode

from factory_dashboard.analytics import (
    BeadsIndex,
    JsonObject,
    _number,
    _parse_ts,
    _text,
    _to_run,
    attribute_costs,
)
from factory_dashboard.models import DEFAULT_HUMAN_HOURLY_RATE_USD, INVESTMENT_LABELS, ReviewSummary
from factory_dashboard.outcomes_flow import duration

type InvestmentBucket = Literal["feature", "bug", "debt", "ktlo", "unclassified"]
type EffortTier = Literal["XS", "S", "M", "L", "XL"]
type EffortConfidence = Literal["override", "measured", "estimated", "unknown"]
type SpendBucket = Literal["first_pass", "rework", "zerodiff", "harness", "abandoned"]
type HumanEventKind = Literal[
    "planning",
    "retry",
    "label_nudge",
    "comment",
    "review",
    "manual_merge",
    "override",
    "direct_fix",
    "interactive",
]

BEAD_FRAGMENTATION_WARNING = "BEAD_FRAGMENTATION_WARNING"
DEFAULT_RUNSON_RATES: Mapping[str, float] = {
    "2cpu": 0.085,
    "4cpu": 0.17,
    "8cpu": 0.34,
    "16cpu": 0.68,
    "fallback": 0.085,
}
_RUNSON_CPU = re.compile(r"(?:^|[=/])([0-9]+cpu)(?=$|[-/])", re.I)
UNCLASSIFIED_INVESTMENT_WARNING = "UNCLASSIFIED_INVESTMENT_WARNING"
INVESTMENT_BUCKETS: tuple[InvestmentBucket, ...] = (
    "feature",
    "bug",
    "debt",
    "ktlo",
    "unclassified",
)
OUTCOME_POINTS: Mapping[EffortTier, float] = {"XS": 0.5, "S": 1, "M": 2, "L": 4, "XL": 8}
# The plan supplies the endpoints. The midpoint is the provisional P50.
MANUAL_HOURS_PRIORS: Mapping[EffortTier, tuple[float, float]] = {
    "XS": (0.5, 1.5),
    "S": (1.5, 4),
    "M": (3.5, 9),
    "L": (7, 18),
    "XL": (14, 36),
}
_EFFORT_LIMITS: tuple[tuple[EffortTier, int, int], ...] = (
    ("XS", 1, 15),
    ("S", 3, 75),
    ("M", 8, 250),
    ("L", 20, 750),
)
_LANE_TIERS: Mapping[str, EffortTier] = {"quick": "S", "thorough": "M", "critical": "L"}

_CANONICAL_SIGNALS: Mapping[InvestmentBucket, frozenset[str]] = {
    "feature": frozenset({"feature", "enhancement"}),
    "bug": frozenset({"bug", "bugfix", "incident", "regression"}),
    "debt": frozenset({"debt", "tech-debt", "technical-debt", "refactor"}),
    "ktlo": frozenset({"ktlo", "ops", "ops-manual", "infra", "maintenance", "ci", "chore"}),
}
_PREFIX_BUCKETS: Mapping[str, InvestmentBucket] = {
    "feat": "feature",
    "fix": "bug",
    "hotfix": "bug",
    "refactor": "debt",
    "ci": "ktlo",
    "chore": "ktlo",
    "build": "ktlo",
    "ops": "ktlo",
}
_CONVENTIONAL_PREFIX = re.compile(r"^([a-z]+)(?:\([^)]+\))?!?:", re.IGNORECASE)
_OPS_DIRS = (".github/", ".gc/", "infra/", "deploy/", "config/")
_OPS_FILES = frozenset(
    {
        ".mergify.yml",
        ".pre-commit-config.yaml",
        "Dockerfile",
        "pyproject.toml",
        "package.json",
        "package-lock.json",
        "uv.lock",
        "poetry.lock",
    }
)
_MERGE_SIGNALS = frozenset({"merged", "merged_external"})
_AGENT_COHORTS = frozenset({"agent_gc", "agent_bb"})
_FAILED_ATTEMPTS = frozenset({"fail", "failed", "closed", "abandoned", "superseded", "skip"})
_ZERO_DIFF = re.compile(
    r"\b(?:zero[-_ ]diff|zero staged changes|no (?:code )?(?:diff|changes))\b", re.IGNORECASE
)
_HARNESS_FAILURE = re.compile(
    r"^(?:harness (?:error|fail(?:ure|ed)?|crash|exception)|"
    r"(?:shepherd|worker|builder|draft polish) exception)\b",
    re.IGNORECASE,
)
_BOT_COMMENT = re.compile(
    r"<!--\s*(?:gc-bot:v1\b|gc-visual-evidence\b)|"
    r"^[ \t]*(?:###[ \t]*(?:(?:`R_lean` Feedback|R_lean Feedback|Draft Polish Pass)\b|"
    r"`(?:EXTERNAL_BLOCKER|NEEDS_OWNER)`(?=[ \t]|$))|"
    r"Draft polish pass(?:.*zero diff| \d+/\d+ failed:)|Gas City shepherd\b)",
    re.IGNORECASE | re.MULTILINE,
)
_EVENT_MINUTES: Mapping[HumanEventKind, float] = {
    "planning": 25,
    "retry": 2,
    "label_nudge": 2,
    "comment": 15,
    "review": 15,
    "manual_merge": 15,
    "override": 15,
}
_STEERING_EVENTS = frozenset(
    {"retry", "label_nudge", "comment", "review", "manual_merge", "override"}
)


@dataclass(frozen=True)
class InvestmentSignals:
    labels: tuple[str, ...] = ()
    issue_type: str = ""
    pr_title: str = ""
    commit_subject: str = ""
    paths: tuple[str, ...] = ()
    parent_bucket: InvestmentBucket = "unclassified"
    regression_age_days: float | None = None


@dataclass(frozen=True)
class EconomicOutcome:
    outcome_id: str
    bead_id: str = ""
    convoy_id: str = ""
    shipped: bool = False  # Work-line acceptance, including the release boundary.
    merged: bool = False  # Merge evidence for work that may still await release.
    reverted: bool = False
    cohort: Literal["agent_gc", "agent_bb", "human", ""] = ""
    investment: InvestmentSignals = InvestmentSignals()
    effort_tier: str = ""
    non_generated_files: int | None = None
    non_test_net_loc: int | None = None
    lane: str = ""
    originating_convoy_id: str = ""
    repair_age_days: float | None = None


@dataclass(frozen=True)
class CIJob:
    runner_label: str
    duration_s: float
    outcome_id: str = ""


def runson_job_cost(label: str, duration_s: float, rates: Mapping[str, float]) -> float:
    runner = next(
        (part.removeprefix("runner=") for part in label.split("/") if part.startswith("runner=")),
        label,
    )
    tier = _RUNSON_CPU.search(runner)
    hourly = rates.get(label, rates.get(runner))
    if hourly is None and tier:
        hourly = rates.get(tier[1].lower())
    if hourly is None:
        hourly = rates["fallback"]
    return max(60, duration_s + 35) / 3600 * hourly


def read_litellm_window_spend(
    base_url: str, api_key: str, start: datetime, end: datetime
) -> dict[str, object] | None:
    """Read a complete, key-scoped LiteLLM spend-log window when available."""
    if not base_url or not api_key or start >= end:
        return None
    if any(not 0x20 <= ord(char) <= 0xFF or char == "\x7f" for char in api_key):
        return None
    key_hash = hashlib.sha256(api_key.encode()).hexdigest()
    page_size = 500
    max_pages = 10
    limit_bytes = 4 * 1024 * 1024
    deadline = time.monotonic() + 2.0
    # Include older rows so an empty or retention-clipped response cannot
    # attest to coverage. The API accepts whole seconds, so trim locally.
    lower = (start - timedelta(days=1)).replace(microsecond=0)
    upper = end.replace(microsecond=0) + timedelta(seconds=bool(end.microsecond))
    params = {
        "api_key": key_hash,
        "start_date": lower.strftime("%Y-%m-%d %H:%M:%S"),
        "end_date": upper.strftime("%Y-%m-%d %H:%M:%S"),
        "page_size": page_size,
        "sort_by": "startTime",
        "sort_order": "asc",
    }
    seen: set[str] = set()
    total = None
    reaches_start = False
    spend = 0.0
    for page in range(1, max_pages + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            query = urlencode(params | {"page": page})
            request = urllib.request.Request(
                f"{base_url.rstrip('/')}/spend/logs/v2?{query}",
                headers={"Accept": "application/json"},
            )
            request.add_unredirected_header("Authorization", f"Bearer {api_key}")
            with urllib.request.urlopen(request, timeout=remaining) as response:
                body = response.read(limit_bytes + 1)
            if len(body) > limit_bytes:
                return None
            payload = json.loads(body)
        except (OSError, ValueError, RecursionError, http.client.HTTPException):
            return None
        if not isinstance(payload, dict) or payload.get("total_is_capped"):
            return None
        count = payload.get("total")
        rows = payload.get("data")
        if (
            type(count) is not int
            or not 0 < count <= page_size * max_pages
            or (total is not None and count != total)
            or payload.get("page") != page
            or payload.get("page_size") != page_size
            or not isinstance(rows, list)
            or len(rows) != min(page_size, count - len(seen))
        ):
            return None
        total = count
        for row in rows:
            if not isinstance(row, dict) or row.get("api_key") != key_hash:
                return None
            identity = _text(row.get("request_id"))
            at = _parse_ts(_text(row.get("startTime")))
            cost = duration(row.get("spend"))
            if (
                not identity
                or identity in seen
                or at is None
                or not lower <= at <= upper
                or cost is None
            ):
                return None
            seen.add(identity)
            reaches_start |= at <= start
            if start <= at <= end:
                spend += cost
        if not reaches_start:
            # The results are sorted oldest first.
            return None
        if len(seen) == total:
            if not math.isfinite(spend):
                return None
            return {
                "start_utc": start.isoformat(),
                "end_utc": end.isoformat(),
                "spend_usd": spend,
                "complete": True,
            }
    return None


def reconcile_llm_spend(
    exact_cost_usd: float | None,
    spend: Mapping[str, object],
    start: datetime,
    end: datetime,
) -> tuple[float | None, bool | None]:
    """Verify only a spend report that covers the same key and complete period."""
    if exact_cost_usd is None or spend.get("complete") is not True:
        return None, None
    if (
        _parse_ts(_text(spend.get("start_utc"))) != start
        or _parse_ts(_text(spend.get("end_utc"))) != end
    ):
        return None, None
    wallet = duration(spend.get("spend_usd"))
    if wallet is None:
        return None, None
    if wallet == 0:
        return (0.0, True) if exact_cost_usd == 0 else (None, False)
    percent = 100 * abs(wallet - exact_cost_usd) / wallet
    return percent, percent <= 5 or math.isclose(percent, 5, abs_tol=1e-9)


def drain_attempt_costs(records: list[JsonObject]) -> list[float]:
    """Reuse the Phase 1 concurrency sweep and prefer exact ct-33h costs."""
    runs = [
        _to_run({**record, "bead_id": _text(record.get("bead_id")) or " "}) for record in records
    ]
    costs, _ = attribute_costs([run for run in runs if run is not None])
    return costs


def acceptance_yield(
    merged: int,
    closed: int,
    stale_drafts: int,
    merged_cash: float | None,
    terminal_cash: float | None,
) -> dict[str, float | int | None]:
    return {
        "merged": merged,
        "closed_unmerged": closed,
        "stale_drafts": stale_drafts,
        "count_pct": _pct(merged, merged + closed + stale_drafts),
        "dollar_weighted_pct": _pct(merged_cash, terminal_cash)
        if merged_cash is not None and terminal_cash is not None
        else None,
        "merged_c_direct_usd": merged_cash,
        "terminal_c_direct_usd": terminal_cash,
    }


@dataclass(frozen=True)
class InfraAllocation:
    host_monthly_cost_usd: float
    workspace_share: float
    window_hours: float
    average_concurrency: float = 1.0
    active_wall_s: float | None = None  # Summed attempt wall time when omitted.
    month_hours: float = 730.0


@dataclass(frozen=True)
class HumanEvent:
    event_id: str  # Stable across collectors, e.g. the source comment or session ID.
    kind: HumanEventKind
    outcome_id: str = ""
    convoy_id: str = ""
    investment: InvestmentSignals = InvestmentSignals()
    actor_type: str = ""
    actor_login: str = ""
    body: str = ""
    substantive: bool = True
    lines_changed: int = 0
    interactive_spend_usd: float = 0.0
    day_utc: date | None = None  # Required for the per-day interactive cap.


@dataclass(frozen=True)
class FragmentationBaseline:
    beads_per_convoy: float
    c_direct_per_convoy_usd: float | None = None
    convoy_lead_time_s: float | None = None


@dataclass(frozen=True)
class SpendYield:
    y_first_pass_usd: float
    y_rework_usd: float
    y_zerodiff_usd: float
    y_harness_usd: float
    y_abandoned_usd: float
    net_shipped_yield_pct: float | None
    first_pass_efficiency_pct: float | None
    rework_multiplier: float | None
    unattributed_spend_pct: float | None
    llm_reconciliation_pct: float | None
    cost_per_review_round_usd: float | None
    review_rounds: int
    unpriced_review_beads: int = 0  # Reviewed beads without complete attempt phase costs.
    # Attributed LLM spend on reviewed beads per round when phase pricing is incomplete.
    estimated_cost_per_review_round_usd: float | None = None


@dataclass(frozen=True)
class PercentileBand:
    p20: float
    p50: float
    p80: float


@dataclass(frozen=True)
class CostSensitivity:
    low_usd: float
    base_usd: float
    high_usd: float


@dataclass(frozen=True)
class InvestmentMix:
    combined_pct: dict[InvestmentBucket, float | None]
    agent_pct: dict[InvestmentBucket, float | None]
    human_pct: dict[InvestmentBucket, float | None]
    c_total_est_by_bucket_usd: dict[InvestmentBucket, float]
    product_maintenance_pct: float | None
    factory_internal_tax_pct: float | None


@dataclass(frozen=True)
class EffortAssessment:
    tier: EffortTier | None
    confidence: EffortConfidence


@dataclass(frozen=True)
class EconomicsSnapshot:
    spend_yield: SpendYield
    investment: InvestmentMix
    c_llm_usd: float
    c_ci_usd: float
    unpriced_ci_jobs: int
    c_infra_used_usd: float | None
    c_infra_idle_tax_usd: float | None
    c_direct_usd: float
    c_direct_per_bead_usd: float | None
    c_direct_per_convoy_usd: float | None
    c_direct_per_outcome_point_usd: float | None
    c_direct_by_convoy_usd: dict[str, float]
    c_direct_by_outcome_usd: dict[str, float]
    c_llm_by_outcome_usd: dict[str, float]
    h_proxy_min: float
    h_proxy_min_per_outcome: float | None
    human_hourly_rate_usd: float
    c_human_estimate: CostSensitivity
    c_total_estimate: CostSensitivity
    net_human_hours_saved: PercentileBand
    compute_leverage_roi: PercentileBand | None
    shipped_outcomes: int
    shipped_beads: int
    shipped_convoys: int
    weighted_outcome_points: float
    savings_sample_size: int
    xs_share_pct: float | None
    beads_per_convoy: float | None
    alerts: tuple[str, ...]
    effort_by_outcome_id: dict[str, EffortAssessment] = field(default_factory=dict)


def _ratio(numerator: float, denominator: float) -> float | None:
    return numerator / denominator if denominator else None


def _pct(numerator: float, denominator: float) -> float | None:
    return _ratio(100 * numerator, denominator)


def _nonnegative(value: float, name: str) -> float:
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and nonnegative")
    return value


def classify_investment(signals: InvestmentSignals) -> InvestmentBucket:
    """Classify a work item or session using the first recognized evidence."""
    labels = {label.strip().lower() for label in signals.labels}
    for label, bucket in zip(INVESTMENT_LABELS, INVESTMENT_BUCKETS, strict=False):
        if label in labels:
            return bucket

    prefix = None
    for subject in (signals.pr_title, signals.commit_subject):
        match = _CONVENTIONAL_PREFIX.match(subject.strip())
        if match and match[1].lower() in _PREFIX_BUCKETS:
            prefix = match[1].lower()
            break
    paths = [path.removeprefix("./") for path in signals.paths if path.strip()]
    ops_only = bool(paths) and all(
        path.startswith(_OPS_DIRS) or path in _OPS_FILES for path in paths
    )

    issue_type = signals.issue_type.strip().lower().replace("_", "-")
    inferred: InvestmentBucket | None = next(
        (bucket for bucket, names in _CANONICAL_SIGNALS.items() if issue_type in names),
        None,
    )
    if inferred is None:
        canonical_labels = {label.replace("_", "-") for label in labels}
        inferred = next(
            (bucket for bucket, names in _CANONICAL_SIGNALS.items() if names & canonical_labels),
            None,
        )
    if inferred is None and prefix:
        inferred = _PREFIX_BUCKETS[prefix]
    if inferred is None:
        inferred = "ktlo" if ops_only else signals.parent_bucket

    if inferred == "feature":
        if signals.regression_age_days is not None and 0 <= signals.regression_age_days < 7:
            return "bug"
        if prefix == "feat" and ops_only:
            return "ktlo"
    return inferred


def classify_effort(outcome: EconomicOutcome) -> EffortTier | None:
    """Return the tier from an override, measured diff, or lane estimate."""
    return _assess_effort(outcome).tier


def _assess_effort(outcome: EconomicOutcome) -> EffortAssessment:
    override = outcome.effort_tier.strip().upper()
    for tier in OUTCOME_POINTS:
        if tier == override:
            return EffortAssessment(tier, "override")
    lane_tier = _LANE_TIERS.get(outcome.lane.strip().lower())
    files = outcome.non_generated_files
    net_loc = outcome.non_test_net_loc
    if files is None or net_loc is None:
        return EffortAssessment(lane_tier, "estimated" if lane_tier else "unknown")
    loc = abs(net_loc)
    for tier, file_limit, loc_limit in _EFFORT_LIMITS:
        if files <= file_limit and loc <= loc_limit:
            if tier != "XS" and lane_tier and OUTCOME_POINTS[lane_tier] > OUTCOME_POINTS[tier]:
                return EffortAssessment(lane_tier, "estimated")
            return EffortAssessment(tier, "measured")
    return EffortAssessment("XL", "measured")


def _infra_costs(infra: InfraAllocation | None, wall_s: float) -> tuple[float, float]:
    if infra is None:
        return 0.0, 0.0
    if not 0 <= infra.workspace_share <= 1:
        raise ValueError("workspace_share must be in [0, 1]")
    if _nonnegative(infra.average_concurrency, "average_concurrency") < 1:
        raise ValueError("average_concurrency must be at least one")
    if _nonnegative(infra.month_hours, "month_hours") == 0:
        raise ValueError("month_hours must be positive")
    host_rate = (
        _nonnegative(infra.host_monthly_cost_usd, "host_monthly_cost_usd") / infra.month_hours
    )
    hourly = host_rate * infra.workspace_share
    window = _nonnegative(infra.window_hours, "window_hours")
    active = (
        wall_s
        if infra.active_wall_s is None
        else _nonnegative(infra.active_wall_s, "active_wall_s")
    )
    used_hours = min(window, active / 3600 / infra.average_concurrency)
    return hourly * used_hours, hourly * (window - used_hours)


def _hours_saved(tiers: Iterable[EffortTier], h_proxy_min: float) -> PercentileBand:
    priors = [MANUAL_HOURS_PRIORS[tier] for tier in tiers]
    low = math.fsum(low for low, _ in priors)
    high = math.fsum(high for _, high in priors)
    steering = h_proxy_min / 60
    return PercentileBand(low - steering, (low + high) / 2 - steering, high - steering)


def _event_minutes(event: HumanEvent) -> float:
    if (
        event.actor_type.strip().lower() == "bot"
        or event.actor_login.strip().lower().endswith("[bot]")
        or _BOT_COMMENT.search(event.body)
    ):
        return 0.0
    if event.kind in {"comment", "review"} and not event.substantive:
        return 0.0
    if event.kind == "direct_fix":
        return min(90.0, 15 * (1 + 0.5 * math.log1p(abs(event.lines_changed) / 50)))
    if event.kind == "interactive":
        if event.day_utc is None:
            raise ValueError("interactive events require day_utc")
        # Above the cap a single session already covers the day's allowance.
        return 8 * _nonnegative(event.interactive_spend_usd, "interactive_spend_usd")
    return _EVENT_MINUTES[event.kind]


def _human_minutes(events: Iterable[HumanEvent]) -> Iterable[tuple[HumanEvent, float]]:
    minutes_by_id: dict[str, tuple[HumanEvent, float]] = {}
    interactive_by_day: dict[date, float] = defaultdict(float)
    for event in events:
        if event.event_id in minutes_by_id:
            continue
        minutes = _event_minutes(event)
        if not minutes:
            continue
        if not event.event_id.strip():
            raise ValueError("human events require a stable event_id")
        minutes_by_id[event.event_id] = (event, minutes)
        if event.kind == "interactive" and event.day_utc is not None:
            interactive_by_day[event.day_utc] += minutes
    for event, minutes in minutes_by_id.values():
        if event.kind == "interactive" and event.day_utc is not None:
            day_minutes = interactive_by_day[event.day_utc]
            minutes *= min(1.0, 120 / day_minutes)
        yield event, minutes


def human_event_minutes(events: Iterable[HumanEvent]) -> float:
    return sum(minutes for _, minutes in _human_minutes(events))


def _mix_percentages(counts: Counter[InvestmentBucket]) -> dict[InvestmentBucket, float | None]:
    total = counts.total()
    return {bucket: _pct(counts[bucket], total) for bucket in INVESTMENT_BUCKETS}


def _fragmentation_warning(
    xs_share_pct: float | None,
    beads_per_convoy: float | None,
    unit_cost: float | None,
    lead_time: float | None,
    previous: FragmentationBaseline | None,
) -> bool:
    if xs_share_pct is not None and xs_share_pct > 35:
        return True
    if (
        previous is None
        or previous.beads_per_convoy <= 0
        or beads_per_convoy is None
        or beads_per_convoy <= 1.4 * previous.beads_per_convoy
    ):
        return False
    return any(
        current is not None and prior is not None and current >= prior
        for current, prior in (
            (unit_cost, previous.c_direct_per_convoy_usd),
            (lead_time, previous.convoy_lead_time_s),
        )
    )


@dataclass(frozen=True)
class _Spend:
    cost: float
    wall_s: float
    review_cost: float | None


@dataclass
class _DrainSpend:
    buckets: defaultdict[SpendBucket, float] = field(default_factory=lambda: defaultdict(float))
    by_work: dict[str, list[_Spend]] = field(default_factory=lambda: defaultdict(list))


def _drain_spend(
    records: Iterable[JsonObject],
    merged_ids: set[str],
    *,
    buckets_by_record: dict[int, SpendBucket] | None = None,
) -> _DrainSpend:
    result = _DrainSpend()
    entries = []
    for record in records:
        bead_id = _text(record.get("bead_id")).strip()
        # Preserve session-only spend in the shared attribution sweep.
        run = _to_run({**record, "bead_id": bead_id or " "})
        if run is None:
            continue
        outcome = run.outcome.strip().lower()
        status = run.status.strip().lower()
        merged = (
            bool(run.merge_sha.strip())
            or outcome in _MERGE_SIGNALS
            or status in _MERGE_SIGNALS
            or record.get("draft_status") == "merged_external"
            or record.get("docs_sync") == "reconciled"
        )
        if bead_id and merged:
            merged_ids.add(bead_id)
        entries.append((run, record, bead_id, merged, outcome, status))

    entries.sort(key=lambda entry: (entry[0].ts.timestamp() if entry[0].ts else 0, entry[0].ts_utc))
    costs, _ = attribute_costs([entry[0] for entry in entries])
    attempted: set[str] = set()
    reviewable: set[str] = set()
    for (run, record, bead_id, merged, outcome, status), cost in zip(entries, costs, strict=True):
        bucket: SpendBucket
        reason = run.failure_reason.strip()
        attempt_state = outcome or status
        failed = not merged and (
            attempt_state in _FAILED_ATTEMPTS
            or (attempt_state in {"abstained", "external_blocker"} and not run.pr_url.strip())
        )
        if (
            record.get("harness_exception") is True
            or {"harness", "harness_crash", "harness_failure", "harness_error", "harness_exception"}
            & {outcome, status}
            or _HARNESS_FAILURE.search(reason)
        ):
            bucket = "harness"
            if run.is_resume and run.pr_url.strip():
                # A resumed crash can still identify an existing reviewable PR.
                reviewable.add(bead_id)
        elif {"zero_diff", "zerodiff", "zero-diff"} & {outcome, status} or _ZERO_DIFF.search(
            reason
        ):
            bucket = "zerodiff"
            if run.is_resume and "draft" in {outcome, status}:
                # The existing draft can predate the observation window.
                reviewable.add(bead_id)
        elif bead_id not in merged_ids:
            bucket = "abandoned"
        elif (
            bead_id in reviewable
            or (run.is_resume and bead_id not in attempted)
            or outcome in {"rework", "polish", "draft_polish"}
            or failed
        ):
            bucket = "rework"
        else:
            bucket = "first_pass"
        # A resume at the start of the window implies earlier work. Within the
        # window, only attempts that left reviewable work consume the first pass.
        attempted.add(bead_id)
        if bucket not in {"harness", "zerodiff"} and not failed:
            reviewable.add(bead_id)
        if buckets_by_record is not None:
            buckets_by_record[id(record)] = bucket
        result.buckets[bucket] += cost
        phase_costs = record.get("phase_costs_usd")
        review = _number(phase_costs.get("review")) if isinstance(phase_costs, dict) else None
        if review is not None and review < 0:
            review = None
        result.by_work[bead_id].append(_Spend(cost, run.wall_s, review))
    return result


def drain_spend_buckets(
    records: Iterable[JsonObject], merged_ids: Collection[str]
) -> dict[int, SpendBucket]:
    """Classify the same attempt records used by the spend-yield rollup."""
    buckets: dict[int, SpendBucket] = {}
    _drain_spend(records, set(merged_ids), buckets_by_record=buckets)
    return buckets


def build_outcomes_econ(
    records: Iterable[JsonObject] = (),
    outcomes: Iterable[EconomicOutcome] = (),
    *,
    beads: BeadsIndex | None = None,
    live_merged_bead_ids: Collection[str] = (),
    shipped_convoy_ids: Collection[str] = (),
    reviews: Iterable[ReviewSummary] = (),
    ci_jobs: Iterable[CIJob] = (),
    runson_rates: Mapping[str, float] | None = None,
    infra: InfraAllocation | None = None,
    litellm_spend_usd: float | None = None,
    human_events: Iterable[HumanEvent] = (),
    human_hourly_rate_usd: float = DEFAULT_HUMAN_HOURLY_RATE_USD,
    previous: FragmentationBaseline | None = None,
    convoy_lead_time_s: float | None = None,
) -> EconomicsSnapshot:
    """Compute the snapshot from read-only, same-window facts.

    Rates are hourly and keyed by the job's RunsOn runner label. Unpriced jobs
    are counted separately. Each outcome ID and any linked bead ID are aliases
    for one work item. Convoy completion is supplied independently of bead merges.
    The balance mix counts shipped work and distinct direct-fix and interactive
    sessions. Its cost shares include all period cash and human proxy minutes.
    Manual-hours priors apply only to known agent cohorts. Effort confidence is
    available by shipped outcome ID.
    """
    rate = _nonnegative(human_hourly_rate_usd, "human_hourly_rate_usd")
    beads = beads or BeadsIndex({}, {}, {})
    shipped_convoys = set(shipped_convoy_ids) - {""}
    merged_ids = {bid for bid, status in beads.status.items() if status in _MERGE_SIGNALS}
    merged_ids.update(bid for bid in live_merged_bead_ids if bid)

    outcomes = list(outcomes)
    by_work: dict[str, EconomicOutcome] = {}
    for outcome in outcomes:
        if not outcome.outcome_id.strip():
            raise ValueError("outcomes require a stable outcome_id")
        for key in {outcome.outcome_id, outcome.bead_id} - {""}:
            if key in by_work:
                raise ValueError(f"duplicate outcome or bead ID: {key}")
            by_work[key] = outcome
        if outcome.bead_id and (outcome.shipped or outcome.merged):
            merged_ids.add(outcome.bead_id)

    def classify_convoy(convoy_id: str) -> InvestmentBucket:
        convoy = by_work.get(convoy_id)
        if convoy is not None:
            bucket = classify_investment(convoy.investment)
            if bucket != "unclassified":
                return bucket
        return classify_investment(InvestmentSignals(pr_title=beads.title.get(convoy_id, "")))

    classifications: dict[str, InvestmentBucket] = {}
    shipped: list[tuple[EconomicOutcome, EffortAssessment]] = []
    agent_counts: Counter[InvestmentBucket] = Counter()
    human_counts: Counter[InvestmentBucket] = Counter()
    other_counts: Counter[InvestmentBucket] = Counter()
    for outcome in outcomes:
        convoy = outcome.convoy_id or beads.parent.get(outcome.bead_id, "")
        signals = outcome.investment
        bucket = classify_investment(signals)
        if bucket == "unclassified" and convoy:
            bucket = classify_investment(replace(signals, parent_bucket=classify_convoy(convoy)))
        classifications[outcome.outcome_id] = bucket

        trivial = outcome.non_test_net_loc is not None and abs(outcome.non_test_net_loc) < 15
        if (
            not outcome.shipped
            or outcome.bead_id.startswith("gc-wisp-")
            or (
                outcome.bead_id
                and bucket == "feature"
                and trivial
                and convoy not in shipped_convoys
                and beads.status.get(convoy) != "closed"
            )
        ):
            continue
        shipped.append((outcome, _assess_effort(outcome)))
        if outcome.cohort == "human":
            human_counts[bucket] += 1
        elif outcome.cohort in _AGENT_COHORTS:
            agent_counts[bucket] += 1
        else:
            other_counts[bucket] += 1

    direct_by_convoy: dict[str, float] = dict.fromkeys(sorted(shipped_convoys), 0.0)
    direct_by_outcome: defaultdict[str, float] = defaultdict(float)
    llm_by_outcome: defaultdict[str, float] = defaultdict(float)
    cost_by_bucket: dict[InvestmentBucket, float] = dict.fromkeys(INVESTMENT_BUCKETS, 0.0)

    def allocate_cash(work_id: str, amount: float) -> None:
        outcome = by_work.get(work_id)
        bucket: InvestmentBucket = "unclassified"
        convoy = beads.parent.get(work_id, "")
        if outcome is not None:
            direct_by_outcome[outcome.outcome_id] += amount
            bucket = classifications[outcome.outcome_id]
            convoy = outcome.convoy_id or beads.parent.get(outcome.bead_id, "")
            if outcome.originating_convoy_id and (
                outcome.repair_age_days is not None and 0 <= outcome.repair_age_days <= 14
            ):
                convoy = outcome.originating_convoy_id
        cost_by_bucket[bucket] += amount
        if convoy:
            direct_by_convoy[convoy] = direct_by_convoy.get(convoy, 0.0) + amount

    drain = _drain_spend(records, merged_ids)
    c_llm = math.fsum(drain.buckets.values())
    wall_s = math.fsum(spend.wall_s for group in drain.by_work.values() for spend in group)
    c_infra, idle_tax = _infra_costs(infra, wall_s)
    if not wall_s:
        allocate_cash("", c_infra)
    for work_id, group in drain.by_work.items():
        share = _ratio(math.fsum(spend.wall_s for spend in group), wall_s) or 0
        llm_cost = math.fsum(spend.cost for spend in group)
        if outcome := by_work.get(work_id):
            llm_by_outcome[outcome.outcome_id] += llm_cost
        allocate_cash(work_id, llm_cost + share * c_infra)

    rates = runson_rates or {}
    c_ci = 0.0
    unpriced_ci_jobs = 0
    for job in ci_jobs:
        if job.runner_label not in rates:
            unpriced_ci_jobs += 1
            continue
        duration = _nonnegative(job.duration_s, "CI job duration")
        hourly = _nonnegative(rates[job.runner_label], "RunsOn hourly rate")
        cost = max(60, duration + 35) / 3600 * hourly
        c_ci += cost
        allocate_cash(job.outcome_id, cost)

    rounds = {(review.bead_id, review.round_num) for review in reviews if review.round_num > 0}
    reviewed_beads = {bead_id for bead_id, _ in rounds}
    reviewed_spend = [drain.by_work.get(bid, []) for bid in reviewed_beads]
    unpriced_review_beads = sum(
        not group or any(spend.review_cost is None for spend in group) for group in reviewed_spend
    )
    review_cost_per_round = None
    estimated_review_cost_per_round = None
    if rounds and not unpriced_review_beads:
        review_cost = math.fsum(
            spend.review_cost
            for group in reviewed_spend
            for spend in group
            if spend.review_cost is not None
        )
        review_cost_per_round = review_cost / len(rounds)
    elif any(reviewed_spend):
        attributed_reviewed_spend = math.fsum(
            spend.cost for group in reviewed_spend for spend in group
        )
        estimated_review_cost_per_round = attributed_reviewed_spend / len(rounds)
    unattributed = reconciliation = None
    if litellm_spend_usd is not None:
        wallet = _nonnegative(litellm_spend_usd, "litellm_spend_usd")
        unattributed = _pct(max(0.0, wallet - c_llm), wallet)
        reconciliation = _pct(abs(wallet - c_llm), wallet)

    yield_spend = drain.buckets
    first = yield_spend["first_pass"]
    rework = yield_spend["rework"]
    spend_yield = SpendYield(
        first,
        rework,
        yield_spend["zerodiff"],
        yield_spend["harness"],
        yield_spend["abandoned"],
        _pct(first + rework, c_llm),
        _pct(first, c_llm),
        _ratio(first + rework, first),
        unattributed,
        reconciliation,
        review_cost_per_round,
        len(rounds),
        unpriced_review_beads,
        estimated_cost_per_review_round_usd=estimated_review_cost_per_round,
    )

    h_proxy_min = steering_min = 0.0
    for event, minutes in _human_minutes(human_events):
        bucket = classify_investment(event.investment)
        linked = by_work.get(event.outcome_id)
        if bucket == "unclassified" and linked is not None:
            bucket = classifications[linked.outcome_id]
        if bucket == "unclassified":
            convoy_id = event.convoy_id or beads.parent.get(event.outcome_id, "")
            if not convoy_id and linked is not None:
                convoy_id = linked.convoy_id or beads.parent.get(linked.bead_id, "")
            bucket = classify_convoy(convoy_id)
        h_proxy_min += minutes
        if event.kind in _STEERING_EVENTS:
            steering_min += minutes
        if event.kind in {"direct_fix", "interactive"}:
            human_counts[bucket] += 1
        cost_by_bucket[bucket] += minutes / 60 * rate

    c_direct = math.fsum((c_llm, c_ci, c_infra))
    c_human = h_proxy_min / 60 * rate
    c_total = c_direct + c_human
    combined = _mix_percentages(agent_counts + human_counts + other_counts)
    investment = InvestmentMix(
        combined,
        _mix_percentages(agent_counts),
        _mix_percentages(human_counts),
        cost_by_bucket,
        _pct(cost_by_bucket["bug"] + cost_by_bucket["ktlo"], c_total),
        _pct(c_llm - first + steering_min / 60 * rate, c_total),
    )

    shipped_beads = [(outcome, effort) for outcome, effort in shipped if outcome.bead_id]
    points = math.fsum(OUTCOME_POINTS[effort.tier] for _, effort in shipped if effort.tier)
    eligible_tiers: list[EffortTier] = [
        effort.tier
        for outcome, effort in shipped
        if outcome.cohort in _AGENT_COHORTS and not outcome.reverted and effort.tier is not None
    ]
    hours_saved = _hours_saved(eligible_tiers, h_proxy_min)
    leverage = None
    if c_direct:
        factor = rate / c_direct
        leverage = PercentileBand(
            hours_saved.p20 * factor, hours_saved.p50 * factor, hours_saved.p80 * factor
        )
    beads_per_convoy = _ratio(
        sum(
            (outcome.convoy_id or beads.parent.get(outcome.bead_id, "")) in shipped_convoys
            for outcome, _ in shipped_beads
        ),
        len(shipped_convoys),
    )
    xs_share = _pct(sum(effort.tier == "XS" for _, effort in shipped_beads), len(shipped_beads))
    unit_cost = _ratio(c_direct, len(shipped_convoys))
    alerts = []
    if _fragmentation_warning(xs_share, beads_per_convoy, unit_cost, convoy_lead_time_s, previous):
        alerts.append(BEAD_FRAGMENTATION_WARNING)
    unclassified = combined["unclassified"]
    if unclassified is not None and unclassified > 15:
        alerts.append(UNCLASSIFIED_INVESTMENT_WARNING)
    if spend_yield.net_shipped_yield_pct is not None and spend_yield.net_shipped_yield_pct < 75:
        alerts.append("LOW_NET_SHIPPED_YIELD")
    if spend_yield.rework_multiplier is not None and spend_yield.rework_multiplier > 1.8:
        alerts.append("HIGH_REWORK_MULTIPLIER")
    if unattributed is not None and unattributed > 20:
        alerts.append("HIGH_UNATTRIBUTED_SPEND")

    return EconomicsSnapshot(
        spend_yield=spend_yield,
        investment=investment,
        c_llm_usd=c_llm,
        c_ci_usd=c_ci,
        unpriced_ci_jobs=unpriced_ci_jobs,
        c_infra_used_usd=c_infra if infra is not None else None,
        c_infra_idle_tax_usd=idle_tax if infra is not None else None,
        c_direct_usd=c_direct,
        c_direct_per_bead_usd=_ratio(c_direct, len(shipped_beads)),
        c_direct_per_convoy_usd=unit_cost,
        c_direct_per_outcome_point_usd=_ratio(c_direct, points),
        c_direct_by_convoy_usd=direct_by_convoy,
        c_direct_by_outcome_usd=dict(direct_by_outcome),
        c_llm_by_outcome_usd=dict(llm_by_outcome),
        h_proxy_min=h_proxy_min,
        h_proxy_min_per_outcome=_ratio(h_proxy_min, len(shipped)),
        human_hourly_rate_usd=rate,
        c_human_estimate=CostSensitivity(0.6 * c_human, c_human, 1.5 * c_human),
        c_total_estimate=CostSensitivity(
            c_direct + 0.6 * c_human, c_total, c_direct + 1.5 * c_human
        ),
        net_human_hours_saved=hours_saved,
        compute_leverage_roi=leverage,
        shipped_outcomes=len(shipped),
        shipped_beads=len(shipped_beads),
        shipped_convoys=len(shipped_convoys),
        weighted_outcome_points=points,
        savings_sample_size=len(eligible_tiers),
        xs_share_pct=xs_share,
        beads_per_convoy=beads_per_convoy,
        alerts=tuple(alerts),
        effort_by_outcome_id={outcome.outcome_id: effort for outcome, effort in shipped},
    )
