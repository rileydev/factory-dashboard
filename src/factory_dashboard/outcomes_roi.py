"""Phase 3 analytics over observed warehouse evidence."""

from __future__ import annotations

import datetime as dt
import math
import os
import random
import re
import stat
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence, Set
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import mean
from typing import Any

from factory_dashboard.analytics import _SECRET_PATTERNS
from factory_dashboard.fleet_git_audit import AuditConfig, _Outcome
from factory_dashboard.fleet_store import INTERVENTION_FIELDS, OUTCOME_RETENTION, Row, _instant
from factory_dashboard.models import DEFAULT_HUMAN_HOURLY_RATE_USD
from factory_dashboard.outcomes_quality import _FACTORY_LINES

DAY = dt.timedelta(days=1)
AUTONOMOUS = {"L0", "L1"}
TAKEOVERS = {"L3", "L4"}
LEVELS = AUTONOMOUS | {"L2"} | TAKEOVERS
MAINTENANCE = ("bug", "ktlo")
WASTE = {
    "chair_disagreement": "Chair disagreement skew",
    "draft_polish": "Draft-polish churn",
    "harness_exception": "Harness exceptions",
    "visual_flake": "Visual flakes",
    "human_retry": "Human /retry dwell",
}
TAX_BUCKETS = {"rework", "zerodiff", "harness", "abandoned"}
REPO = re.compile(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+\Z")
TOKEN = re.compile(
    "|".join(pattern.pattern for pattern in _SECRET_PATTERNS if "(?i)" not in pattern.pattern)
    + r"|(?i:\bbearer\s+[A-Za-z0-9._~+/=-]{8,})"
    + r"|\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{8,}"
    + r"|\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
    + r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
)
ARTIFACT = re.compile(r"(?:\.(?:log|jsonl)(?:\.\d+)?$|(?:review|summary|summaries).*)", re.I)
ARTIFACT_DIRS = {"logs", "reviews", "summaries"}
MAX_AUDIT_BYTES = 64 * 1024 * 1024
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
MAX_LINE_BYTES = 256 * 1024


def scrub_audit_text(text: str) -> str:
    return TOKEN.sub("[REDACTED]", text)


def number(value: object, *, signed: bool = False) -> float | None:
    if type(value) not in (float, int) or not isinstance(value, (float, int)):
        return None
    try:
        return float(value) if math.isfinite(value) and (signed or value >= 0) else None
    except OverflowError:
        return None


def ratio(part: float, total: float) -> float | None:
    return part / total if total > 0 else None


def cash(row: Row) -> float | None:
    if (direct := number(row.get("c_direct_usd"))) is not None:
        return direct
    components = [number(row.get(f"c_{key}_usd")) for key in ("llm", "ci", "infra")]
    return sum(v for v in components if v is not None) if None not in components else None


def _sum(rows: Iterable[Row], key: str, *, signed: bool = False) -> float:
    return sum(number(row.get(key), signed=signed) or 0.0 for row in rows)


def _window(rows: Iterable[Row], field: str, start: dt.datetime, end: dt.datetime) -> list[Row]:
    return [row for row in rows if (at := _instant(row.get(field))) and start < at <= end]


def maintenance_erosion(
    outcomes: Sequence[Row],
    events: Sequence[Row],
    now: dt.datetime,
    *,
    human_rate: float = DEFAULT_HUMAN_HOURLY_RATE_USD,
) -> dict[str, Any]:
    """Daily trailing 14-day shares with matched, non-overlapping output windows."""
    shipments = [(at, r) for r in outcomes if (at := _instant(r.get("merged_ts"))) and at <= now]
    attempts = [(at, r) for r in events if (at := _instant(r.get("ts_utc"))) and at <= now]

    def work(row: Row) -> tuple[object, object]:
        return row.get("repo_slug"), row.get("bead_id")

    shipped = {work(row) for _, row in shipments if row.get("bead_id")}

    def period(end: dt.datetime, days: int) -> dict[str, Any]:
        start = end - days * DAY
        rows = [r for at, r in shipments if start < at <= end]
        matched = {work(row) for row in rows if row.get("bead_id")}
        spend = [
            r
            for at, r in attempts
            if r.get("spend_bucket")
            and (work(r) in matched or (start < at <= end and work(r) not in shipped))
        ]
        costs = [(r, cash(r), number(r.get("h_proxy_min"))) for r in rows]
        priced = [
            (r, direct, minutes)
            for r, direct, minutes in costs
            if direct is not None and minutes is not None
        ]
        maintenance = [r for r in rows if r.get("invest_bucket") in MAINTENANCE]
        loose = [r for r in spend if work(r) not in matched]
        priced_human = sum(minutes for _, _, minutes in priced)
        total = sum(direct for _, direct, _ in priced) + _sum(loose, "c_direct_usd")
        total += priced_human * human_rate / 60
        product = sum(
            direct + minutes * human_rate / 60
            for r, direct, minutes in priced
            if r.get("invest_bucket") in MAINTENANCE
        )

        def steering_minutes(row: Row, minutes: float) -> float:
            observed = number(row.get("steering_min"))
            return (
                min(minutes, observed) if observed is not None else minutes if _factory(row) else 0
            )

        steering = sum(steering_minutes(r, minutes) for r, _, minutes in priced)
        maint_steering = sum(
            minutes if r.get("invest_bucket") in MAINTENANCE else steering_minutes(r, minutes)
            for r, _, minutes in costs
            if minutes is not None
        )
        # A linked attempt belongs to its shipment, so its dollars already occur in C_direct.
        priced_work = {work(r) for r, _, _ in priced}
        llm_waste = _sum(
            (
                r
                for r in spend
                if r["spend_bucket"] in TAX_BUCKETS
                and (work(r) in priced_work or work(r) not in matched)
            ),
            "cash_usd",
        )
        rework = sum(number(r.get("rework_passes")) or 0 for r in rows)
        return {
            "end_utc": end.isoformat(),
            "n": len(rows),
            "priced_n": len(priced),
            "prod_maint_pct": _percent(product, total),
            "factory_tax_pct": _percent(llm_waste + steering * human_rate / 60, total),
            "human_maint_steering_pct": _percent(maint_steering, _sum(rows, "h_proxy_min")),
            "maintenance_output": len(maintenance) + rework,
        }

    trend = [period(now - i * DAY, 14) for i in range(90, -1, -1)]
    current, prior = trend[-1], trend[-15]
    weekly, prev_week = period(now, 7), period(now - 7 * DAY, 7)
    a, b = weekly["prod_maint_pct"], prev_week["prod_maint_pct"]
    wow = a - b if a is not None and b is not None else None
    treadmill = (
        ratio(
            current["maintenance_output"] - prior["maintenance_output"], current["n"] - prior["n"]
        )
        if prior["n"]
        else None
    )
    human = current["human_maint_steering_pct"]
    critical = (treadmill is not None and treadmill >= 0.70) or (human is not None and human > 60)
    warning = (a is not None and b is not None and min(a, b) > 45) or (
        wow is not None and wow >= 10 - 1e-9
    )
    return {
        **current,
        "prior": prior,
        "trend": trend,
        "wow_pp": wow,
        "treadmill_ratio": treadmill,
        "threshold_pct": 45,
        "treadmill_alert": critical or warning,
        "severity": "critical" if critical else "warning" if warning else "none",
    }


def _percent(part: float, total: float) -> float | None:
    share = ratio(part, total)
    return None if share is None else 100 * share


def _factory(row: Row) -> bool:
    work = row.get("work_line")
    return (
        work in _FACTORY_LINES
        if isinstance(work, str) and work
        else str(row.get("cohort") or "").startswith("agent")
    )


def ranked_insights(
    events: Sequence[Row],
    now: dt.datetime,
    *,
    human_rate: float = DEFAULT_HUMAN_HOURLY_RATE_USD,
    window_days: int = 30,
) -> list[dict[str, Any]]:
    """Rank recurring clusters on observed costs, with dwell reported as elapsed time."""
    groups: dict[str, list[Row]] = defaultdict(list)
    for row in _window(events, "ts_utc", now - window_days * DAY, now):
        if row.get("category") in WASTE:
            groups[row["category"]].append(row)

    def recoverable_cash(row: Row) -> float:
        direct = cash(row)
        return direct if direct is not None else number(row.get("cash_usd")) or 0

    def value(row: Row) -> float:
        return recoverable_cash(row) + (number(row.get("steering_min")) or 0) * (human_rate / 60)

    output = []
    for category, rows in groups.items():
        if len(rows) < 2:
            continue
        if category == "chair_disagreement":
            directions = Counter(r.get("direction") for r in rows if r.get("direction"))
            if directions:
                dominant, count = directions.most_common(1)[0]
                if count < 2 or count / directions.total() < 0.70:
                    continue
                rows = [row for row in rows if row.get("direction") == dominant]
        examples = {}
        for row in sorted(rows, key=lambda r: (value(r), str(r.get("ts_utc"))), reverse=True):
            example = {
                key: row[key] for key in ("repo_slug", "pr_number", "bead_id") if row.get(key)
            }
            if example.get("pr_number") or example.get("bead_id"):
                examples.setdefault(
                    (example.get("repo_slug"), example.get("pr_number") or example.get("bead_id")),
                    example,
                )
        output.append(
            {
                "category": category,
                "title": WASTE[category],
                "n": len(rows),
                "monthly_recoverable_usd": round(sum(map(value, rows)) * 30 / window_days, 2),
                "cash_usd": round(sum(map(recoverable_cash, rows)), 2),
                "steering_min": _sum(rows, "steering_min"),
                "dwell_s": _sum(rows, "dwell_s"),
                "examples": list(examples.values())[:3],
                "b2_uris": sorted({r["b2_uri"] for r in rows if valid_transcript(r.get("b2_uri"))}),
                "linked_beads": sorted(
                    {r["linked_bead_id"] for r in rows if r.get("linked_bead_id")}
                ),
                # A cluster can span repositories, so keep each Bead with its own repository.
                "linked_bead_refs": [
                    {"repo_slug": repo, "bead_id": bead}
                    for repo, bead in sorted(
                        {
                            (str(r.get("repo_slug") or ""), str(r["linked_bead_id"]))
                            for r in rows
                            if r.get("linked_bead_id")
                        }
                    )
                ],
            }
        )
    return sorted(output, key=lambda r: (-r["monthly_recoverable_usd"], r["category"]))


def valid_transcript(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"(?:b2|https)://[^\s<>]{1,1000}", value))


ROI_WINDOW_DAYS = 14
MATURITY_DAYS = 30
MIN_STRATUM = 3
MIN_COHORT = 10
QUALITY_MARGIN = 0.05
ROI_METRICS = (
    "delta_c_direct_pct",
    "delta_h_proxy_pct",
    "delta_rework_mult",
    "verified_savings_usd_mo",
)
TAKEOVER_RATE = "takeover_rate"
QUALITY_METRICS = ("survival", "cfr", "qar", "full_gates", "test_integrity", TAKEOVER_RATE)
QUALITY_REGRESSION = "Quality, autonomy, or required gate integrity regressed"
_GATE_CONFIG = AuditConfig()


def _gate_evidence(row: Row) -> bool | None:
    flags = row.get("gate_flags")
    if isinstance(flags, (str, list, tuple)) and "GATE_RELAXED" in flags:
        return False
    outcome = _Outcome.from_row(row)
    if outcome is None:
        return None
    if outcome.gate_override:
        return False
    if not outcome.gates:
        return None
    return all(
        outcome.gates.get(name, 0) >= minimum for name, minimum in _GATE_CONFIG.required_gates
    )


def _bool(value: object) -> bool | None:
    return bool(value) if value in (0, 1) else None


def _test_integrity(row: Row) -> bool | None:
    if (number(row.get("skip_marker_delta")) or 0) >= _GATE_CONFIG.skip_marker_delta_warn:
        return False
    warning = _bool(row.get("test_del_warning"))
    return None if warning is None else not warning


def _quality(row: Row) -> tuple[float, ...] | None:
    survival, failed = (_bool(row.get(key)) for key in ("survived_30d", "cfr_flag_30d"))
    gates, tests = _gate_evidence(row), _test_integrity(row)
    level = row.get("autonomy_level")
    if survival is None or failed is None or gates is None or tests is None or level not in LEVELS:
        return None
    return (
        float(survival),
        float(not failed),
        float(survival and not failed and gates and level in AUTONOMOUS),
        float(gates),
        float(tests),
        float(level in TAKEOVERS),
    )


def _economics(row: Row) -> tuple[float, ...] | None:
    direct = cash(row)
    human = number(row.get("h_proxy_min"))
    if direct is None or human is None:
        return None
    return (
        direct,
        human,
        number(row.get("first_pass_usd")) or 0.0,
        number(row.get("rework_usd")) or 0.0,
    )


type Vectors = list[tuple[float, ...]]
type Strata = list[tuple[Vectors, Vectors]]


def _standardize(
    groups: Strata, rng: random.Random | None = None, *, weights: Sequence[int] | None = None
) -> tuple[tuple, tuple]:
    """Standardize both periods to the observed post-intervention mix."""
    if weights is None:
        weights = [len(post) for _, post in groups]
    values = []
    for side in (0, 1):
        samples = [group[side] for group in groups]
        if rng is not None:
            samples = [rng.choices(rows, k=len(rows)) for rows in samples]
        averages = [tuple(map(mean, zip(*sample, strict=True))) for sample in samples]
        values.append(
            tuple(
                sum(v * w for v, w in zip(metric, weights, strict=True)) / sum(weights)
                for metric in zip(*averages, strict=True)
            )
        )
    return values[0], values[1]


def _interval(draws: Iterable[float | None]) -> list[float] | None:
    values = sorted(x for x in draws if x is not None)
    if not values:
        return None
    return [values[math.floor((len(values) - 1) * q)] for q in (0.025, 0.975)]


def _sha_pair(row: Row) -> tuple[str, str]:
    return str(row.get("pack_sha") or ""), str(row.get("effective_config_sha") or "")


def _matches(row: Row, deployment: Row) -> bool:
    observed = _sha_pair(row)
    required = _sha_pair(deployment)
    return any(required) and all(
        not sha or sha == seen for sha, seen in zip(required, observed, strict=True)
    )


def _restores_baseline(baseline: Row, deployment: Row, later: Row) -> bool:
    changed = [
        (old, restored)
        for old, current, restored in zip(
            _sha_pair(baseline), _sha_pair(deployment), _sha_pair(later), strict=True
        )
        if old and current and old != current
    ]
    return bool(changed) and _matches(baseline, later) and all(old == new for old, new in changed)


def _comparison(
    intervention: Row,
    at: dt.datetime,
    spans: dict[str, dt.timedelta],
    merged_by_repo: dict[str, list[Row]],
    now: dt.datetime,
    human_rate: float,
    draws: int,
) -> dict[str, Any]:
    candidates: dict[tuple, tuple[list[Row], list[Row]]] = defaultdict(lambda: ([], []))
    required = _sha_pair(intervention)
    baselines: dict[str, tuple[dt.datetime, Row]] = {}
    observed_integrity_failure = False
    for repo, span in spans.items():
        for row in merged_by_repo.get(repo, ()):
            merged = _instant(row.get("merged_ts"))
            if merged is None or not at - span <= merged < at + span or merged > now:
                continue
            side = int(merged >= at)
            # Missing attestation never identifies either an old or a new config.
            if any(sha and not seen for sha, seen in zip(required, _sha_pair(row), strict=True)):
                continue
            if bool(side) != _matches(row, intervention):
                continue
            if side:
                observed_integrity_failure = (
                    observed_integrity_failure
                    or _gate_evidence(row) is False
                    or _test_integrity(row) is False
                )
                if (_instant(row.get("started_ts")) or merged) < at:
                    continue
            elif repo not in baselines or merged > baselines[repo][0]:
                baselines[repo] = (merged, row)
            lane, tier = row.get("lane"), row.get("complexity_tier")
            if lane and tier and str(tier).lower() not in {"unknown", "unclassified"}:
                candidates[repo, lane, tier][side].append(row)
    for before, _ in candidates.values():
        if before:
            latest = max(before, key=lambda r: _instant(r["merged_ts"]) or now)
            before[:] = [row for row in before if _sha_pair(row) == _sha_pair(latest)]
    result = _evaluate(
        intervention,
        candidates,
        at,
        spans,
        now,
        human_rate,
        draws,
        observed_integrity_failure=observed_integrity_failure,
    )
    result["_baseline_shas"] = {
        repo: dict(zip(("pack_sha", "effective_config_sha"), _sha_pair(row), strict=True))
        for repo, (_, row) in baselines.items()
    }
    return result


def evaluate_interventions(
    registry: Sequence[Row],
    outcomes: Sequence[Row],
    now: dt.datetime,
    *,
    human_rate: float = DEFAULT_HUMAN_HOURLY_RATE_USD,
    bootstrap_draws: int = 800,
    evidence_cutoff: dt.datetime | None = None,
    intervention_ids: Set[str] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate bounded, maturity-aligned pre/post windows around successful deployments."""
    if bootstrap_draws < 1:
        raise ValueError("bootstrap_draws must be positive")
    deployments: list[tuple[dt.datetime, str, Row]] = []
    for row in registry:
        scope = str(row.get("repo_scope") or "").lower()
        if (
            (scope == "*" or REPO.fullmatch(scope))
            and (at := _instant(row.get("deployed_ts")))
            and at <= now
            and any(_sha_pair(row))
        ):
            deployments.append((at, scope, row))
    deployments.sort(key=lambda entry: (entry[0], str(entry[2].get("intervention_id"))))
    merged_by_repo: dict[str, list[Row]] = defaultdict(list)
    for row in outcomes:
        repo = str(row.get("repo_slug") or "").lower()
        if _factory(row) and REPO.fullmatch(repo):
            merged_by_repo[repo].append(row)
    known_repos = sorted(
        merged_by_repo.keys()
        | {scope for _, scope, _ in deployments if scope != "*"}
        | {
            repo
            for _, _, row in deployments
            for repo in (row.get("roi_result") or {}).get("repo_window_days", {})
        }
    )
    latest_sha_by_repo: dict[str, tuple[str, str]] = {}
    history: dict[str, set[tuple[str, str]]] = defaultdict(set)
    boundaries: dict[str, list[dt.datetime]] = defaultdict(list)
    changes: list[
        tuple[dt.datetime, str, Row, list[str], dict[str, frozenset[tuple[str, str]]]]
    ] = []
    for at, scope, row in deployments:
        required = _sha_pair(row)
        # A Fleet deploy can supersede or repeat the config in each repository.
        repos = (known_repos or ["*"]) if scope == "*" else [scope]
        affected = [repo for repo in repos if latest_sha_by_repo.get(repo) != required]
        if affected:
            # Configs that were already live before this change, per repository.
            changes.append((at, scope, row, affected, {r: frozenset(history[r]) for r in affected}))
        for repo in affected:
            latest_sha_by_repo[repo] = required
            history[repo].add(required)
            boundaries[repo].append(at)

    output = []
    for index, (at, scope, intervention, affected, prior) in enumerate(changes):
        if (
            intervention_ids is not None
            and intervention.get("intervention_id") not in intervention_ids
        ):
            continue
        max_span = ROI_WINDOW_DAYS * DAY
        checkpoint = intervention.get("roi_result")
        evaluated_at = _instant(intervention.get("roi_evaluated_ts"))
        if (
            checkpoint
            and evaluated_at
            and evaluated_at <= now
            and evidence_cutoff is not None
            and at - checkpoint["window_days"] * DAY <= evidence_cutoff
        ):
            result = dict(checkpoint)
            result["_archived"] = True
            repos = list(result["repo_window_days"])
        else:
            repos = [repo for repo in affected if scope != "*" or repo in merged_by_repo]
            spans = {
                repo: min((max_span, *(abs(at - t) for t in boundaries[repo] if t != at)))
                for repo in repos
            }
            result = _comparison(
                intervention, at, spans, merged_by_repo, now, human_rate, bootstrap_draws
            )
        baselines = result["_baseline_shas"]
        required = _sha_pair(intervention)
        repo_rollbacks: dict[str, tuple[dt.datetime, Row]] = {}
        for when, _, later, later_repos, _ in changes[index + 1 :]:
            restored = _sha_pair(later)
            if restored == required:
                continue
            for repo in later_repos:
                if repo not in repos or repo in repo_rollbacks:
                    continue
                if restored in prior.get(repo, ()) or (
                    repo in baselines and _restores_baseline(baselines[repo], intervention, later)
                ):
                    repo_rollbacks[repo] = (when, later)
        active_savings = [
            savings
            for repo, savings in result["repo_savings_usd_mo"].items()
            if repo not in repo_rollbacks
        ]
        result["current_savings_usd_mo"] = (
            sum(active_savings) if active_savings and result["verdict"] == "ACCEPTED" else None
        )
        compared_repos = {stratum["repo"] for stratum in result["strata"]} or set(repos)
        full_rollback = (
            max(
                (repo_rollbacks[repo] for repo in compared_repos),
                key=lambda entry: (entry[0], str(entry[1].get("intervention_id"))),
            )
            if compared_repos and compared_repos <= repo_rollbacks.keys()
            else None
        )
        result["rolled_back_ts"] = full_rollback[0].isoformat() if full_rollback else None
        result["rolled_back_by"] = (
            full_rollback[1].get("intervention_id") if full_rollback else None
        )
        result["repo_rollbacks"] = {
            repo: {"deployed_ts": when.isoformat(), "intervention_id": later.get("intervention_id")}
            for repo, (when, later) in sorted(repo_rollbacks.items())
        }
        output.append(result)
    return list(reversed(output))


def _audit_quality(
    candidates: Iterable[tuple[list[Row], list[Row]]],
    rng: random.Random,
    draws: int,
    result: dict[str, Any],
) -> tuple[bool | None, str]:
    quality: Strata = []
    line_quality: Strata = []
    quality_weights: list[int] = []
    line_weights: list[int] = []
    complete = line_complete = True
    for before, after in candidates:
        if min(len(before), len(after)) < MIN_STRATUM:
            continue
        pre, post = (
            [v for row in group if (v := _quality(row)) is not None] for group in (before, after)
        )
        complete &= len(pre) == len(before) and len(post) == len(after)
        if min(len(pre), len(post)) >= MIN_STRATUM:
            quality.append((pre, post))
            quality_weights.append(len(after))
        pre_lines, post_lines = (
            [
                (survival,)
                for row in group
                if (survival := number(row.get("unplanned_line_survival_30d"))) is not None
            ]
            for group in (before, after)
        )
        line_complete &= len(pre_lines) == len(before) and len(post_lines) == len(after)
        if min(len(pre_lines), len(post_lines)) >= MIN_STRATUM:
            line_quality.append((pre_lines, post_lines))
            line_weights.append(len(after))

    point: dict[str, float] = result["quality_deltas_pp"]
    bounds: dict[str, list[float] | None] = result["quality_intervals_pp"]

    def compare(names: tuple[str, ...], groups: Strata, weights: list[int]) -> None:
        if (
            min(sum(len(pre) for pre, _ in groups), sum(len(post) for _, post in groups))
            < MIN_COHORT
        ):
            return

        def deltas(before: tuple, after: tuple) -> tuple:
            return tuple(100 * (b - a) for a, b in zip(before, after, strict=True))

        point.update(zip(names, deltas(*_standardize(groups, weights=weights)), strict=True))
        samples = [deltas(*_standardize(groups, rng, weights=weights)) for _ in range(draws)]
        bounds.update(
            (name, _interval(draw))
            for name, draw in zip(names, zip(*samples, strict=True), strict=True)
        )

    compare(QUALITY_METRICS, quality, quality_weights)
    compare(("unplanned_line_survival",), line_quality, line_weights)
    margin = 100 * QUALITY_MARGIN + 1e-9
    breach = any(p > margin if name == TAKEOVER_RATE else p < -margin for name, p in point.items())
    if breach:
        return False, QUALITY_REGRESSION
    if not complete or not all(name in point for name in QUALITY_METRICS):
        return None, "Incomplete cost or quality evidence"
    if not line_complete or "unplanned_line_survival" not in point:
        return None, "Incomplete 30-day line-survival evidence"
    if all(
        ci and (ci[1] <= margin if name == TAKEOVER_RATE else ci[0] >= -margin)
        for name, ci in bounds.items()
    ):
        return True, ""
    return None, "Quality non-regression was not established"


def _evaluate(
    deployment: Row,
    candidates: dict[tuple, tuple[list[Row], list[Row]]],
    at: dt.datetime,
    spans: dict[str, dt.timedelta],
    now: dt.datetime,
    human_rate: float,
    draws: int,
    *,
    observed_integrity_failure: bool,
) -> dict[str, Any]:
    span = max(spans.values(), default=ROI_WINDOW_DAYS * DAY)
    result = {
        **{key: deployment.get(key) for key in INTERVENTION_FIELDS},
        **dict.fromkeys(ROI_METRICS),
        "current_savings_usd_mo": None,
        "verdict": "PENDING",
        "quality_non_regression_ok": None,
        "confidence_intervals": {},
        "n_pre": 0,
        "n_post": 0,
        "strata": [],
        "quality_deltas_pp": {},
        "quality_intervals_pp": {},
        "window_days": span / DAY,
        "repo_window_days": {repo: window / DAY for repo, window in spans.items()},
        "repo_savings_usd_mo": {},
        "maturity_days": MATURITY_DAYS,
    }
    eligible_by_repo: dict[str, Strata] = defaultdict(list)
    missing = 0
    rework_spend_complete = True
    strata = sorted(candidates.items())
    for (repo, lane, tier), (before, after) in strata:
        pre, post = (
            [v for row in group if (v := _economics(row)) is not None] for group in (before, after)
        )
        if min(len(pre), len(post)) < MIN_STRATUM:
            continue
        result["strata"].append(
            {
                "repo": repo,
                "lane": lane,
                "complexity_tier": tier,
                "n_pre": len(pre),
                "n_post": len(post),
            }
        )
        eligible_by_repo[repo].append((pre, post))
        missing += len(before) + len(after) - len(pre) - len(post)
        rework_spend_complete &= all(
            number(row.get("first_pass_usd")) is not None
            and number(row.get("rework_usd")) is not None
            for row in before + after
        )
    eligible = [group for groups in eligible_by_repo.values() for group in groups]
    n_pre = result["n_pre"] = sum(len(pre) for pre, _ in eligible)
    n_post = result["n_post"] = sum(len(post) for _, post in eligible)
    mature = now >= at + span + MATURITY_DAYS * DAY
    result["reason"] = "Waiting for the post-deployment window and 30-day maturity"
    cost_ready = min(n_pre, n_post) >= MIN_COHORT

    repo_sizes = {
        repo: sum(len(post) for _, post in groups) for repo, groups in eligible_by_repo.items()
    }

    def economics(rng: random.Random | None = None) -> tuple[tuple, dict[str, float]]:
        by_repo = {repo: _standardize(groups, rng) for repo, groups in eligible_by_repo.items()}
        before, after = (
            tuple(
                sum(value * count for value, count in zip(metric, repo_sizes.values(), strict=True))
                / n_post
                for metric in zip(*(row[side] for row in by_repo.values()), strict=True)
            )
            for side in (0, 1)
        )
        savings = {
            repo: (pre[0] - post[0] + (pre[1] - post[1]) * human_rate / 60)
            * (repo_sizes[repo] * 30 * DAY / spans[repo])
            for repo, (pre, post) in by_repo.items()
        }
        direct, human = (ratio(b - a, a) for a, b in zip(before[:2], after[:2], strict=True))
        first = ratio(before[2] + before[3], before[2])
        last = ratio(after[2] + after[3], after[2])
        rework = (
            last - first
            if rework_spend_complete and first is not None and last is not None
            else None
        )
        return (
            (
                None if direct is None else 100 * direct,
                None if human is None else 100 * human,
                rework,
                sum(savings.values()),
            ),
            savings,
        )

    rng = random.Random(0)
    cost, savings_ci = None, None
    if cost_ready:
        cost, result["repo_savings_usd_mo"] = economics()
        samples = [economics(rng)[0] for _ in range(draws)]
        result.update(zip(ROI_METRICS[:3], cost[:3], strict=True))
        result["estimated_savings_usd_mo"] = cost[-1]
        intervals = {
            key: _interval(sample)
            for key, sample in zip(ROI_METRICS, zip(*samples, strict=True), strict=True)
        }
        result["confidence_intervals"] = intervals
        savings_ci = intervals["verified_savings_usd_mo"]
    if not mature:
        return result
    if observed_integrity_failure:
        result.update(
            verdict="FALSE_ECONOMY_REJECT",
            quality_non_regression_ok=False,
            reason=QUALITY_REGRESSION,
        )
        return result

    # Mature quality evidence has its own cohort, including matched shipments without prices.
    quality_ok, reason = _audit_quality((group for _, group in strata), rng, draws, result)
    if quality_ok is False:
        result.update(
            verdict="FALSE_ECONOMY_REJECT",
            quality_non_regression_ok=False,
            reason=reason,
        )
    elif cost is None:
        result.update(verdict="INCONCLUSIVE", reason="Insufficient matched strata")
    elif missing:
        result.update(verdict="INCONCLUSIVE", reason="Incomplete cost or quality evidence")
    elif quality_ok is None:
        result.update(verdict="INCONCLUSIVE", reason=reason)
    elif not savings_ci or savings_ci[0] <= 0:
        result.update(
            verdict="INCONCLUSIVE",
            quality_non_regression_ok=True,
            reason="Positive savings were not established",
        )
    else:
        result.update(
            verdict="ACCEPTED",
            quality_non_regression_ok=True,
            verified_savings_usd_mo=cost[-1],
            reason="Savings and quality/autonomy gates verified",
        )
    return result


def autonomy_trajectory(rows: Sequence[Row], now: dt.datetime) -> list[dict[str, Any]]:
    by_repo: dict[tuple[str, str], list[tuple[dt.datetime, Row]]] = defaultdict(list)
    for row in rows:
        if not _factory(row) or not (at := _instant(row.get("merged_ts"))) or at > now - 30 * DAY:
            continue
        wave = str(row.get("convoy_id") or at.strftime("%Y-%m"))
        if row.get("repo_slug"):
            by_repo[str(row["repo_slug"]), wave].append((at, row))
    points = []
    for (repo, wave), sample in by_repo.items():
        members = [
            row
            for _, row in sample
            if row.get("autonomy_level") in LEVELS and _bool(row.get("survived_30d")) is not None
        ]
        if not members:
            continue
        lines = [
            v
            for row in members
            if (v := number(row.get("unplanned_line_survival_30d"))) is not None
        ]
        points.append(
            {
                "repo_slug": repo,
                "wave": wave,
                "end_utc": max(at for at, _ in sample).isoformat(),
                "n": len(members),
                "matured_n": len(sample),
                "tar_pct": _percent(
                    sum(r["autonomy_level"] in AUTONOMOUS for r in members), len(members)
                ),
                "survival_pct": _percent(
                    sum(bool(r["survived_30d"]) for r in members), len(members)
                ),
                "line_survival_pct": 100 * mean(lines) if lines else None,
                "outcome_points": sum(number(r.get("outcome_points")) or 1 for r in members),
                "hspao": mean(r["steering_actions"] for r in members)
                if all(number(r.get("steering_actions")) is not None for r in members)
                else None,
            }
        )
    return sorted(points, key=lambda p: (p["repo_slug"], p["end_utc"], p["wave"]))


@dataclass(frozen=True)
class SecretAudit:
    scanned_files: int
    violations: int
    complete: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@contextmanager
def _directory(path: str, parent: int | None = None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def audit_state(root: os.PathLike[str]) -> SecretAudit:
    """Inspect regular artifacts via no-follow descriptors and publish counts only."""
    files = violations = 0
    remaining = MAX_AUDIT_BYTES
    complete = True

    def scan(parent: int, depth: int = 0) -> None:
        nonlocal files, violations, remaining, complete
        for name in sorted(os.listdir(parent)):
            try:
                mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode) and (depth or name in ARTIFACT_DIRS):
                    if depth >= 8:
                        complete = False
                        continue
                    with _directory(name, parent) as folder:
                        scan(folder, depth + 1)
                elif stat.S_ISREG(mode) and (depth or ARTIFACT.search(name)):
                    if remaining <= 0:
                        complete = False
                        return
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                    with os.fdopen(fd, "rb") as stream:
                        info = os.fstat(stream.fileno())
                        if not stat.S_ISREG(info.st_mode):
                            complete = False
                            continue
                        budget = min(remaining, MAX_ARTIFACT_BYTES, info.st_size)
                        if info.st_size > budget:
                            stream.seek(info.st_size - budget)
                            complete = False
                        files += 1
                        while budget > 0:
                            chunk = stream.readline(min(budget, MAX_LINE_BYTES))
                            if not chunk:
                                break
                            budget -= len(chunk)
                            remaining -= len(chunk)
                            violations += sum(
                                1 for _ in TOKEN.finditer(chunk.decode(errors="replace"))
                            )
                            if len(chunk) >= MAX_LINE_BYTES and not chunk.endswith(b"\n"):
                                complete = False
                        if stream.read(1):
                            complete = False
            except OSError:
                complete = False

    try:
        parts = Path(root).absolute().parts
        with ExitStack() as stack:
            folder = stack.enter_context(_directory(parts[0]))
            for part in parts[1:]:
                if part == "..":
                    return SecretAudit(0, 0, False)
                folder = stack.enter_context(_directory(part, folder))
            scan(folder)
    except OSError:
        complete = False
    return SecretAudit(files, violations, complete and bool(files))


def _quality_summary(
    rows: Sequence[Row],
    reports: Sequence[Row],
    now: dt.datetime,
) -> dict[str, Any]:
    quality: dict[str, Any] = {}
    audited_repos = {r["repo_slug"] for r in reports}
    for days in (7, 30, 90):
        cohorts = {}
        mature = [
            r for r in rows if (at := _instant(r.get("merged_ts"))) and at <= now - days * DAY
        ]
        for cohort in ("all", "agent", "human"):
            members = [
                r
                for r in mature
                if cohort == "all" or str(r.get("cohort") or "").startswith(cohort)
            ]
            latest = [r for r in members if r.get("repo_slug") not in audited_repos]

            def audit(metric: str, days: int = days, cohort: str = cohort) -> list[dict[str, Any]]:
                return [r.get(metric, {}).get(str(days), {}).get(cohort, {}) for r in reports]

            def rate(
                summaries: Sequence[Row],
                field: str,
                rows: Sequence[Row] = latest,
            ) -> tuple[int, float | None]:
                flags = [flag for r in rows if (flag := _bool(r.get(field))) is not None]
                count = sum(r.get("n", 0) for r in summaries) + len(flags)
                hits = sum(r.get("hits", 0) for r in summaries) + sum(flags)
                return count, _percent(hits, count)

            survival_n, survival = rate(audit("pr_survival"), f"survived_{days}d")
            cfr_n, cfr = rate(audit("cfr"), f"cfr_flag_{days}d")
            lines = [
                v
                for r in latest
                if (v := number(r.get(f"unplanned_line_survival_{days}d"))) is not None
            ]
            audited_lines = audit("line_survival")
            # Audit reports provide exact eligible line counts. On older rows with
            # only a per-outcome ratio, the fallback uses the mean of those ratios.
            eligible = sum(r.get("eligible_lines", 0) for r in audited_lines)
            surviving = sum(r.get("surviving_lines", 0) for r in audited_lines)
            cohorts[cohort] = {
                "matured_n": len(members),
                "survival_n": survival_n,
                "pr_survival_pct": survival,
                "unplanned_line_survival_pct": _percent(surviving, eligible)
                if eligible
                else 100 * mean(lines)
                if lines
                else None,
                "line_survival_n": sum(r.get("n", 0) for r in audited_lines) or len(lines),
                "cfr_n": cfr_n,
                "cfr_pct": cfr,
            }
        quality[str(days)] = cohorts
    return quality


def _qualified(rows: Sequence[Row], reports: Sequence[Row], now: dt.datetime) -> dict[str, Any]:
    audited_repos = {r["repo_slug"] for r in reports}
    output = {}
    for days in (14, 30):
        measured = sum(r.get("qar", {}).get(str(days), {}).get("n", 0) for r in reports)
        qualified = sum(r.get("qar", {}).get(str(days), {}).get("hits", 0) for r in reports)
        pending = sum(r.get("qar_pending", {}).get(str(days), 0) for r in reports)
        for r in rows:
            if (
                r.get("repo_slug") in audited_repos
                or not _factory(r)
                or not (at := _instant(r.get("merged_ts")))
                or at > now - days * DAY
            ):
                continue
            gates = _gate_evidence(r)
            level = r.get("autonomy_level")
            if level in LEVELS - AUTONOMOUS:
                measured += 1
            elif (
                level in AUTONOMOUS
                and days == 30
                and gates is not None
                and (survived := _bool(r.get("survived_30d"))) is not None
                and (failed := _bool(r.get("cfr_flag_30d"))) is not None
            ):
                measured += 1
                qualified += bool(gates and survived and not failed)
            else:
                pending += 1
        output[str(days)] = {
            "pct": _percent(qualified, measured),
            "n": measured,
            "pending": pending,
        }
    return output


def _merge_rows(outcomes: Sequence[Row], live: Sequence[Row]) -> tuple[list[Row], list[Row]]:
    index = {(r["repo_slug"], r["outcome_id"]): r for r in outcomes}
    public = []
    for row in live:
        repo = str(row.get("repo_slug") or "").lower()
        identity = str(row.get("outcome_id") or row.get("bead_id") or "")
        if not repo or not identity:
            public.append(row)
            continue
        key = repo, identity if identity.startswith(f"{repo}:") else f"{repo}:{identity}"
        persisted = index.get(key, index.get((repo, identity), {}))
        audit = {
            k: persisted[k]
            for k in (
                "survived_7d",
                "survived_30d",
                "survived_90d",
                "cfr_flag_30d",
                "unplanned_line_survival_30d",
                "unplanned_line_survival_90d",
                "test_del_warning",
                "skip_marker_delta",
            )
            if persisted.get(k) is not None
        }
        public.append({**row, **audit})
        if (repo, identity) in index and (repo, identity) != key:
            index.pop((repo, identity))
        index[key] = {
            **persisted,
            **{k: v for k, v in row.items() if v not in (None, "")},
            **audit,
            "repo_slug": repo,
        }
    return list(index.values()), public


def _governance(
    data: Row,
    rows: Sequence[Row],
    reports: Sequence[Row],
    local: SecretAudit,
    now: dt.datetime,
) -> tuple[list[dict[str, Any]], int | None]:
    github = data.get("repo_governance", {})
    discovered = not (data.get("discovery_error") or data.get("error"))
    repos = {report["repo_slug"] for report in reports} | set(github)
    workspace_by_repo: dict[str, list[Row]] = defaultdict(list)
    all_workspaces = data.get("workspaces", [])
    for workspace in all_workspaces:
        if repo := workspace.get("repo_slug"):
            repos.add(repo)
            workspace_by_repo[repo].append(workspace)
    test_flags: dict[str, list[Row]] = defaultdict(list)
    for row in _window(rows, "merged_ts", now - 30 * DAY, now):
        if row.get("repo_slug") and (
            row.get("skip_marker_delta") is not None or row.get("test_del_warning") is not None
        ):
            test_flags[row["repo_slug"]].append(row)

    def status(values: list[bool | None]) -> bool | None:
        return (
            False
            if False in values
            else True
            if values and all(v is True for v in values)
            else None
        )

    matrix = []
    audits = [local.to_dict(), *(w.get("secret_audit", {}) for w in all_workspaces)]
    for repo in sorted(repos):
        workspaces = workspace_by_repo[repo]
        scans = [w.get("secret_audit", {}) for w in workspaces]
        git = github.get(repo, {})
        tests = test_flags[repo]
        visual: list[bool | None] = []
        policy: list[bool | None] = []
        for w in workspaces:
            v = w.get("visual", {})
            passed = v.get("deterministic_pass_pct")
            axe = v.get("axe_blocking_count") if v.get("rounds") else None
            visual.append(
                False
                if axe or (passed is not None and passed < 100)
                else True
                if passed == 100 and axe == 0
                else None
            )
            c = w.get("config_compliance", {})
            a4 = w.get("scorecard", {}).get("governance", {}).get("a4_config_pct")
            policy.append(
                status(
                    [
                        c.get("hindsight_disabled"),
                        c.get("a4_gc_optimal"),
                        None if a4 is None else a4 == 100,
                    ]
                )
            )
        matrix.append(
            {
                "repo_slug": repo,
                "runson": git.get("runson"),
                "github_hosted_minutes": git.get("github_hosted_minutes"),
                "protected_paths": git.get("protected_paths"),
                "secrets": status(
                    [
                        False
                        if scan.get("violations")
                        else True
                        if scan.get("complete") and discovered
                        else None
                        for scan in scans
                    ]
                ),
                "a4_hindsight": status(policy),
                "socket": git.get("socket"),
                "visual_axe": status(visual),
                "test_integrity": status(
                    [
                        not bool(r.get("test_del_warning"))
                        and (r.get("skip_marker_delta") or 0) < 3
                        if r.get("test_del_warning") is not None
                        else None
                        for r in tests
                    ]
                ),
                "test_flags": [
                    {
                        k: r.get(k)
                        for k in ("pr_number", "bead_id", "test_del_warning", "skip_marker_delta")
                    }
                    for r in tests
                    if r.get("test_del_warning") or (r.get("skip_marker_delta") or 0) >= 3
                ],
            }
        )
    violations = sum(audit.get("violations", 0) for audit in audits)
    # Failed discovery leaves no workspace entry to report itself incomplete.
    complete = discovered and all(audit.get("complete") for audit in audits)
    scanned = any(audit.get("scanned_files") for audit in audits)
    return matrix, violations if violations or (complete and scanned) else None


def enrich_snapshot(
    data: Row,
    outcomes: Sequence[Row],
    events: Sequence[Row],
    registry: Sequence[Row],
    reports: Sequence[Row],
    now: dt.datetime,
    local: SecretAudit,
    *,
    human_rate: float = DEFAULT_HUMAN_HOURLY_RATE_USD,
    record_interventions: Callable[[Sequence[Row]], None] | None = None,
) -> dict[str, Any]:
    live = [r for r in data.get("outcomes", []) if isinstance(r, dict)]
    rows, public = _merge_rows(outcomes, live)
    all_events = {r["event_id"]: r for r in (*events, *data.get("_waste_events", ()))}
    all_deploys = {r["intervention_id"]: r for r in data.get("_deployments", ())}
    all_deploys.update({r["intervention_id"]: r for r in registry})
    ledger = evaluate_interventions(
        list(all_deploys.values()),
        rows,
        now,
        human_rate=human_rate,
        evidence_cutoff=now - OUTCOME_RETENTION,
    )
    if record_interventions is not None:
        record_interventions(ledger)
    erosion = maintenance_erosion(rows, list(all_events.values()), now, human_rate=human_rate)
    quality = _quality_summary(rows, reports, now)
    qualified = _qualified(rows, reports, now)
    gate_relaxed = any(r.get("gate_relaxed", {}).get("alert") for r in reports)
    matrix, violations = _governance(data, rows, reports, local, now)
    score = {k: dict(v) for k, v in data.get("scorecard", {}).items()}
    mature30, mature90 = (quality[days]["all"] for days in ("30", "90"))
    measured_quality = {
        "cfr_30d_agent_pct": quality["30"]["agent"]["cfr_pct"],
        "cfr_30d_human_pct": quality["30"]["human"]["cfr_pct"],
        "pr_survival_30d_pct": mature30["pr_survival_pct"],
        "line_survival_30d_unplanned_pct": mature30["unplanned_line_survival_pct"],
        "pr_survival_90d_pct": mature90["pr_survival_pct"],
        "line_survival_90d_unplanned_pct": mature90["unplanned_line_survival_pct"],
        "matured_n": mature30["survival_n"] or None,
    }
    score.setdefault("quality", {}).update(
        {k: v for k, v in measured_quality.items() if v is not None}
    )
    autonomy = score.setdefault("autonomy", {})
    autonomy["gate_relaxed"] = bool(autonomy.get("gate_relaxed") or gate_relaxed)
    if qualified["30"]["pct"] is not None:
        autonomy["qar_30d_pct"] = qualified["30"]["pct"]
    investment = score.setdefault("investment", {})
    for key in ("prod_maint_pct", "factory_tax_pct"):
        if erosion[key] is not None:
            investment[key] = erosion[key]
    investment["treadmill_alert"] = bool(
        investment.get("treadmill_alert") or erosion["treadmill_alert"]
    )
    if violations is not None:
        score.setdefault("governance", {})["secret_leaks"] = violations
    insights = ranked_insights(list(all_events.values()), now, human_rate=human_rate)
    return {
        **{k: v for k, v in data.items() if not k.startswith("_")},
        "scorecard": score,
        "outcomes": public,
        "quality_cohorts": quality,
        "quality_audits": reports,
        "qar": qualified,
        "gate_relaxed": autonomy["gate_relaxed"],
        "erosion": erosion,
        "autonomy_trajectory": autonomy_trajectory(rows, now),
        "insights": insights,
        "interventions": [
            {k: v for k, v in row.items() if not k.startswith("_")} for row in ledger
        ],
        "verified_savings_usd_mo": _sum(ledger, "current_savings_usd_mo", signed=True),
        "roi_human_hourly_rate_usd": human_rate,
        "governance_matrix": matrix,
        "secret_audit": {**local.to_dict(), "fleet_violations": violations},
    }
