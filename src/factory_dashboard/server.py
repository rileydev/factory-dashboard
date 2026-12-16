"""Read-only HTTP API and Server-Sent Events for the factory dashboard."""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import mimetypes
import os
import socket
import stat
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextvars import ContextVar
from dataclasses import asdict, fields, replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from statistics import median
from typing import Any, cast
from urllib.parse import parse_qs, quote, unquote

from factory_dashboard import __version__
from factory_dashboard.analytics import (
    CSV_VIEWS,
    AnalyticsEngine,
    _number,
    _parse_ts,
    _run_completion,
    _text,
    analytics_to_csv,
    build_beads_index,
    csv_safe,
    load_beads_via_bd,
    read_run_lines,
    scrub_text,
)
from factory_dashboard.drain_reader import (
    DRAIN_STALE_AFTER_S,
    read_drain_snapshot,
    read_wave_babysitting,
)
from factory_dashboard.log_stream import (
    _NOT_FOUND,
    SSE_KEEPALIVE,
    _open_log,
    _parse_filtered,
    format_sse_event,
    read_log_delta,
    read_log_tail,
)
from factory_dashboard.models import (
    MAX_SNAPSHOT_BYTES,
    SNAPSHOT_SCHEMA_VERSION,
    AnalyticsSnapshot,
    BeadsBacklog,
    BudgetSnapshot,
    ConvoyOutcomeRollup,
    DashboardConfig,
    DrainSnapshot,
    ExecutiveScorecard,
    FleetSnapshot,
    LogEntry,
    OutcomeRecord,
    OutcomesSnapshot,
    PRFeedSnapshot,
    RunRecord,
    ScorecardAutonomy,
    ScorecardEconomics,
    ScorecardGovernance,
    ScorecardInvestment,
    ScorecardQuality,
    StageTiming,
    SystemTelemetry,
    TaskCostRollup,
    TelemetrySample,
    WorkspaceIdentity,
    parse_coder_base_path,
    utc_now,
)
from factory_dashboard.outcomes_econ import (
    BEAD_FRAGMENTATION_WARNING,
    OUTCOME_POINTS,
    EconomicOutcome,
    HumanEvent,
    InfraAllocation,
    InvestmentSignals,
    build_outcomes_econ,
    classify_investment,
)
from factory_dashboard.outcomes_flow import (
    CIQueueEntry,
    TrackDependency,
    _binding_constraint,
    _stage,
    build_flow_capacity,
    compute_fleet_utilization,
)
from factory_dashboard.outcomes_quality import (
    _MANUAL_LINES,
    _classify,
    audit_a4_gc_optimal,
    read_autonomy_metrics,
    read_chair_metrics,
    read_visual_metrics,
)
from factory_dashboard.pr_reviews import PRReviewsService, validate_bead_id
from factory_dashboard.security import (
    SECURITY_HEADERS,
    build_security_policy,
    resolve_base_path,
    rewrite_location_header,
    validate_host_headers,
)
from factory_dashboard.telemetry import TelemetryHistory, TelemetryService, _labels, scrub_secret

_ALLOWED_METHODS = ("GET", "HEAD", "OPTIONS")
_ALLOW = ", ".join(_ALLOWED_METHODS)
OUTCOMES_CSV_VIEWS = ("outcomes", "convoys", "scorecard")
_OUTCOME_WINDOW = dt.timedelta(days=30)
_LOG_TAIL_BYTES = 512 * 1024
_LOG_DELTA_BYTES = 256 * 1024
_PLACEHOLDER = b"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="color-scheme" content="dark">
<title>factory-dashboard</title></head><body><h1>factory-dashboard</h1>
<p><a href="{{BASE_PATH}}/api/snapshot">Fleet snapshot (JSON)</a></p></body></html>"""


class _LogStreamReader:
    """Read complete SSE records and discard oversized records across bounded reads."""

    def __init__(self, state_dir: Path, offset: int | None) -> None:
        self.offset = offset
        self._state_dir = state_dir
        self._discarding = False
        self._file_id: tuple[int, int] | None = None

    def read(self, lines: int, bead: str, level: str) -> list[LogEntry]:
        offset = self.offset
        initial = offset is None
        discarding = self._discarding
        try:
            log, error = _open_log(self._state_dir)
            if log is None:
                if initial and error is _NOT_FOUND:
                    # Records in a log that appears later are live updates.
                    self.offset = 0
                return []
            with log:
                info = os.fstat(log.fileno())
                file_id = (info.st_dev, info.st_ino)
                if offset is None:
                    offset = max(0, info.st_size - _LOG_TAIL_BYTES)
                    max_bytes = info.st_size - offset
                    discarding = offset > 0
                else:
                    if not 0 <= offset <= info.st_size or self._file_id not in (None, file_id):
                        offset = 0
                        discarding = False
                    max_bytes = _LOG_DELTA_BYTES
                log.seek(offset)
                data = log.read(max_bytes)
        except OSError:
            return []

        self._file_id = file_id
        if discarding:
            boundary = data.find(b"\n") + 1
            if not boundary:
                self.offset = offset + len(data)
                self._discarding = True
                return []
            offset += boundary
            data = data[boundary:]

        complete_end = data.rfind(b"\n") + 1
        # A full delta window with no newline is already too long to emit.
        self._discarding = not initial and not complete_end and len(data) == _LOG_DELTA_BYTES
        self.offset = offset + (len(data) if self._discarding else complete_end)
        if not complete_end:
            return []
        entries = _parse_filtered(data[:complete_end], bead, level)
        return entries[-max(1, min(lines, 2000)) :] if initial else entries


class DashboardApp:
    """Own the read-only data sources and shared SSE connection limit."""

    def __init__(
        self,
        config: DashboardConfig,
        pr_service: PRReviewsService | None = None,
        telemetry_service: TelemetryService | None = None,
        static_dir: Path | None = None,
        analytics_engine: AnalyticsEngine | None = None,
        analytics_cache_ttl_s: float | None = None,
    ) -> None:
        self.config = config
        self.policy = build_security_policy(config)
        self.static_dir = (
            static_dir if static_dir is not None else Path(__file__).resolve().parent / "static"
        )
        self._latest_drain_slug = ""
        self._snapshot_drain_slug: ContextVar[str] = ContextVar("snapshot_drain_slug")
        self.pr_service = (
            pr_service
            if pr_service is not None
            else PRReviewsService(
                config.state_dir,
                config.repo_slug,
                branch_prefix=config.branch_prefix,
                advisory_status_contexts=config.advisory_status_contexts,
                cache_ttl_s=config.pr_cache_ttl_s,
                slug_provider=self._drain_repo_slug,
            )
        )
        self.telemetry_service = (
            telemetry_service
            if telemetry_service is not None
            else TelemetryService(
                config.repo_dir,
                beads_dir=config.beads_dir,
                litellm_base_url=os.environ.get("LITELLM_BASE_URL", ""),
                litellm_api_key=os.environ.get("LITELLM_API_KEY", ""),
                beads_cache_ttl_s=config.beads_cache_ttl_s,
                budget_cache_ttl_s=config.budget_cache_ttl_s,
            )
        )
        self.analytics_engine = (
            analytics_engine
            if analytics_engine is not None
            else (
                AnalyticsEngine(
                    config.state_dir / "drain-runs.jsonl",
                    repo_dir=config.repo_dir,
                    beads_dir=config.beads_dir,
                    litellm_spend_loader=self._spend_usd,
                    project_slug=config.repo_slug,
                )
                if analytics_cache_ttl_s is None
                else AnalyticsEngine(
                    config.state_dir / "drain-runs.jsonl",
                    repo_dir=config.repo_dir,
                    beads_dir=config.beads_dir,
                    litellm_spend_loader=self._spend_usd,
                    project_slug=config.repo_slug,
                    cache_ttl_s=analytics_cache_ttl_s,
                )
            )
        )
        self._analytics_preview_lock = threading.Lock()
        self._analytics_preview: _SnapshotAnalytics | None = None
        self._outcomes_lock = threading.Lock()
        self._outcomes_cache: tuple[float, dict[str, Any]] | None = None
        self._track_history: tuple[TrackDependency, ...] = ()
        self._ci_queue_history: tuple[CIQueueEntry, ...] = ()
        self._outcomes_history = TelemetryHistory()
        self.shutdown_event = threading.Event()
        if telemetry_service is None or type(telemetry_service) is TelemetryService:
            self.telemetry_service.warm_prime(stop_event=self.shutdown_event)
        self._sse_lock = threading.Lock()
        self._sse_connections: set[socket.socket] = set()

    def _register_stream(self, connection: socket.socket) -> bool:
        with self._sse_lock:
            if (
                self.shutdown_event.is_set()
                or len(self._sse_connections) >= self.config.max_sse_clients
            ):
                return False
            self._sse_connections.add(connection)
            return True

    def _unregister_stream(self, connection: socket.socket) -> None:
        with self._sse_lock:
            self._sse_connections.remove(connection)

    def _stop_streams(self) -> None:
        with self._sse_lock:
            self.shutdown_event.set()
            for connection in self._sse_connections:
                try:
                    # Close the stream even if its thread is inside a collector.
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def _spend_usd(self) -> float | None:
        budget = self.telemetry_service.get_budget()
        return budget.spend_usd if budget.available else None

    def get_analytics(self) -> AnalyticsSnapshot:
        """Return analytics without ever raising; errors are scrubbed."""
        try:
            return self.analytics_engine.snapshot()
        except Exception:
            return AnalyticsSnapshot(error="Analytics collection failed", generated_utc=utc_now())

    def _drain_repo_slug(self) -> str:
        return self._snapshot_drain_slug.get(self._latest_drain_slug)

    def _capacity_history(
        self, drain: DrainSnapshot, ready: int | None, telemetry: SystemTelemetry
    ) -> tuple[TelemetrySample, ...]:
        if any(sample.workers_busy is not None for sample in telemetry.history):
            return telemetry.history
        live = drain.available and drain.state == "running" and not drain.stale
        slots = drain.workers_configured if live else 0
        throttled = sum(w.state in {"mem_throttled", "throttled"} for w in drain.active_workers)
        busy = sum(
            w.state not in {"", "idle", "idle_waiting", "stopped", "mem_throttled", "throttled"}
            for w in drain.active_workers
        )
        observed = slots > 0 and busy + throttled <= slots
        return self._outcomes_history.record(
            telemetry.cpu_pct,
            telemetry.mem_pct,
            telemetry.swap_pct,
            None,
            workers_busy=busy if observed else None,
            workers_throttled=throttled if observed else None,
            workers_idle=slots - busy - throttled if observed else None,
            ready_backlog=ready,
        )

    def get_outcomes(self) -> dict[str, Any]:
        """Share a short-lived snapshot across JSON and CSV requests."""
        with self._outcomes_lock:
            now = time.monotonic()
            if self._outcomes_cache and now - self._outcomes_cache[0] < 10:
                return self._outcomes_cache[1]
            try:
                data = self._build_outcomes(dt.datetime.now(dt.UTC))
            except Exception:
                data = OutcomesSnapshot(generated_utc=utc_now()).to_dict()
                data["error"] = "Outcomes collection failed"
            self._outcomes_cache = (time.monotonic(), data)
            return data

    def _build_outcomes(self, now: dt.datetime) -> dict[str, Any]:
        cfg = self.config
        start = now - _OUTCOME_WINDOW
        generated_utc = now.isoformat().replace("+00:00", "Z")
        beads = load_beads_via_bd(cfg.repo_dir, cfg.beads_dir)
        if beads is None:
            return {
                **OutcomesSnapshot(generated_utc=generated_utc).to_dict(),
                "error": "Beads collection failed",
            }
        drain = read_drain_snapshot(cfg.state_dir, now_utc=now, max_recent_runs=0)
        drain = replace(drain, repo_slug=cfg.repo_slug or drain.repo_slug)
        slug_token = self._snapshot_drain_slug.set(drain.repo_slug)
        try:
            feed = self.pr_service.get_snapshot(drain)
        except Exception:
            feed = PRFeedSnapshot()
        finally:
            self._snapshot_drain_slug.reset(slug_token)
        try:
            telemetry = self.telemetry_service.get_system_telemetry()
        except Exception:
            telemetry = SystemTelemetry()

        issues = {
            row["id"]: row
            for row in beads
            if isinstance(row, dict)
            and _text(row.get("id"))
            and not row["id"].startswith("gc-wisp-")
            and row.get("ephemeral") is not True
        }
        in_window = {
            key
            for key, row in issues.items()
            if row.get("status") != "closed"
            or (
                (closed := _parse_ts(_text(row.get("closed_at")))) is not None
                and start <= closed <= now
            )
        }
        raw = read_run_lines(cfg.state_dir / "drain-runs.jsonl")
        records = [row for row in raw if (ts := _run_completion(row)[0]) and start <= ts <= now]
        runs_by_bead = defaultdict(list)
        for row in raw:
            if (key := _text(row.get("bead_id"))) and row.get("outcome") != "skip":
                runs_by_bead[key].append(row)
        # Older Beads rows may omit a close date. A dated merge establishes window membership.
        in_window.update(
            key
            for row in records
            if (key := _text(row.get("bead_id"))) in issues
            and not issues[key].get("closed_at")
            and row.get("outcome") != "skip"
            and _text(row.get("merge_sha"))
        )
        runs = sorted((_outcome_run(row) for row in raw), key=lambda run: run.ts_utc)
        index = build_beads_index(issues.values())
        quality_scope = [
            row
            for key, row in issues.items()
            if key in in_window or row.get("issue_type") in ("epic", "convoy")
        ]
        autonomy = read_autonomy_metrics(cfg.state_dir, quality_scope)
        active_ids = in_window | {run.bead_id for run in runs if _in_window(run.ts_utc, start, now)}
        chair = read_chair_metrics(cfg.state_dir, bead_ids=active_ids, start_utc=start, end_utc=now)
        visual = read_visual_metrics(cfg.state_dir, bead_ids=active_ids)
        audit = audit_a4_gc_optimal(state_dir=cfg.state_dir)
        outcomes, economic_outcomes, human_events = _shipped_outcomes(
            drain,
            issues,
            in_window,
            runs_by_bead,
            index.parent,
            autonomy.levels_by_bead,
            start,
            now,
        )

        # Older closures stay in the dependency graph, but do not enter the flow sample.
        flow = build_flow_capacity(
            (row if key in in_window else {**row, "labels": []} for key, row in issues.items()),
            runs=runs,
            prs=feed.prs,
            drain=drain,
            now_utc=now,
            merged_at={row.bead_id: row.merged_ts or None for row in outcomes},
            track_history=self._track_history,
            ci_queue_history=self._ci_queue_history,
        )
        ready, _, owner, ci, _, exhausted = flow.queue_aging
        history = self._capacity_history(drain, ready.depth if feed.available else None, telemetry)
        util = compute_fleet_utilization(
            history,
            workers_configured=drain.workers_configured,
            max_sample_gap_s=DRAIN_STALE_AFTER_S,
        )
        constraint = (
            _binding_constraint(
                ready,
                owner,
                ci,
                exhausted,
                drain.workers_configured,
                drain.shepherd_workers,
                util,
            )
            if feed.available and drain.available and not drain.stale
            else ""
        )
        self._track_history = flow.track_history
        if feed.available:
            self._ci_queue_history = flow.ci_queue_history
        convoys = tuple(c for c in flow.convoys if c.convoy_id in in_window)
        shipped_convoys = [
            c.convoy_id
            for c in convoys
            if c.planned_original > 0
            and c.shipped_original == c.planned_original
            and (issues[c.convoy_id].get("status") == "closed" or c.lead_time_s is not None)
        ]
        convoy_leads = [c.lead_time_s for c in convoys if c.lead_time_s is not None]
        infra = None
        if cfg.host_monthly_cost_usd is not None:
            infra = InfraAllocation(
                host_monthly_cost_usd=cfg.host_monthly_cost_usd,
                workspace_share=1.0,
                window_hours=_OUTCOME_WINDOW.total_seconds() / 3600,
                active_wall_s=_occupied_run_seconds(raw, start, now),
            )
        cash_observed = bool(records) or infra is not None
        econ = build_outcomes_econ(
            records,
            economic_outcomes,
            beads=index,
            shipped_convoy_ids=shipped_convoys,
            infra=infra,
            human_events=human_events,
            human_hourly_rate_usd=cfg.human_hourly_rate_usd,
            convoy_lead_time_s=median(convoy_leads) if convoy_leads else None,
            reviews=(
                review
                for key, reviews in feed.review_index.items()
                if key in active_ids
                for review in reviews
            ),
        )
        convoys = tuple(
            replace(
                c,
                convoy_autonomy_pct=autonomy.convoy_autonomy_pct.get(c.convoy_id),
                c_direct_convoy_usd=econ.c_direct_by_convoy_usd.get(c.convoy_id),
            )
            for c in convoys
        )
        timings = {row.bead_id: row for row in flow.outcomes}
        for i, row in enumerate(outcomes):
            row = replace(
                row,
                c_direct_usd=econ.c_direct_by_outcome_usd.get(row.outcome_id),
                c_llm_usd=econ.c_llm_by_outcome_usd.get(row.outcome_id),
            )
            if timing := timings.get(row.bead_id):
                row = replace(
                    row,
                    unblocked_ts=timing.unblocked_ts,
                    started_ts=timing.started_ts,
                    stage_timings=timing.stage_timings,
                )
            effort = econ.effort_by_outcome_id.get(row.outcome_id)
            if effort and effort.tier:
                row = replace(
                    row,
                    complexity_tier=effort.tier,
                    outcome_points=OUTCOME_POINTS[effort.tier],
                )
            outcomes[i] = row
        stages = _outcome_stages(outcomes, convoys)
        cohorts = Counter(
            row.cohort for row in economic_outcomes if row.outcome_id in econ.effort_by_outcome_id
        )
        lead = stages[0]
        plan = sum(c.planned_original for c in convoys)
        spend, mix = econ.spend_yield, econ.investment
        band = asdict(econ.net_human_hours_saved) if econ.savings_sample_size else {}
        human = econ.h_proxy_min_per_outcome
        attempted = {
            row.bead_id
            for row in drain.attempted
            if row.outcome != "skip" and _in_window(row.ts_utc, start, now)
        }
        attempted.update(
            _text(row.get("bead_id")) for row in records if row.get("outcome") != "skip"
        )
        attempted.discard("")
        bounced = {
            row.bead_id
            for row in drain.attempted
            if row.outcome in ("draft", "drafted") and _in_window(row.ts_utc, start, now)
        }
        bounced.update(
            _text(row.get("bead_id"))
            for row in records
            if row.get("outcome") in ("draft", "drafted")
        )
        bounced.discard("")
        flags = {flag for row in outcomes for flag in row.gate_flags}
        config_checks = (
            audit.a4_gc_optimal,
            audit.hindsight_disabled,
            audit.jev_gates_off,
            audit.retired_model_entries == 0 if audit.retired_model_entries is not None else None,
            audit.runtime_compliant,
        )
        scorecard = ExecutiveScorecard(
            speed=replace(
                flow.speed,
                bead_lead_p50_s=lead.p50_s,
                bead_lead_p90_s=lead.p90_s,
                bead_lead_p95_s=lead.p95_s,
                n=lead.n,
            ),
            quality=ScorecardQuality(
                draft_bounce_pct=100 * len(bounced) / len(attempted) if attempted else None
            ),
            autonomy=ScorecardAutonomy(
                tar_pct=autonomy.tar_pct,
                ftar_pct=autonomy.ftar_pct,
                ladder={str(level): count for level, count in autonomy.ladder.items()},
                manual_line_share_pct=autonomy.manual_line_share_pct,
                gate_relaxed="GATE_RELAXED" in flags,
            ),
            economics=ScorecardEconomics(
                c_direct_per_outcome_usd=econ.c_direct_usd / econ.shipped_outcomes
                if econ.shipped_outcomes and cash_observed
                else None,
                c_direct_per_convoy_usd=econ.c_direct_per_convoy_usd if cash_observed else None,
                h_proxy_min_per_outcome=human,
                c_total_est_per_outcome_usd=econ.c_total_estimate.base_usd / econ.shipped_outcomes
                if econ.shipped_outcomes and cash_observed
                else None,
                net_shipped_yield_pct=spend.net_shipped_yield_pct,
                rework_multiplier=spend.rework_multiplier,
                unattributed_spend_pct=spend.unattributed_spend_pct,
                hours_saved_band=band,
                fragmentation_warning=BEAD_FRAGMENTATION_WARNING in (*econ.alerts, *flags),
            ),
            investment=ScorecardInvestment(
                features_pct=mix.combined_pct["feature"],
                bugs_pct=mix.combined_pct["bug"],
                debt_pct=mix.combined_pct["debt"],
                ktlo_pct=mix.combined_pct["ktlo"],
                unclassified_pct=mix.combined_pct["unclassified"],
                prod_maint_pct=mix.product_maintenance_pct,
                factory_tax_pct=mix.factory_internal_tax_pct,
                treadmill_alert="TREADMILL_ALERT" in flags,
            ),
            capacity=replace(
                flow.capacity,
                convoy_say_do_pct=100 * sum(c.shipped_original for c in convoys) / plan
                if plan
                else None,
                scope_creep_pct=100 * sum(c.added_creep for c in convoys) / plan if plan else None,
                binding_constraint=constraint,
                busy_util_pct=util.busy_util_pct,
                starvation_pct=util.starvation_pct,
            ),
            governance=ScorecardGovernance(
                a4_config_pct=0.0
                if False in config_checks
                else 100.0
                if all(config_checks)
                else None,
                retired_model_calls=audit.retired_model_calls,
                chair_disagreement_pct=chair.chair_disagreement_pct,
                chair_skew=chair.chair_skew,
                harness_exception_pct=chair.harness_exception_pct,
            ),
        )
        data = OutcomesSnapshot(
            generated_utc=generated_utc,
            scorecard=scorecard,
            stage_funnel=stages,
            outcomes=tuple(outcomes),
            convoys=convoys,
            queue_aging=flow.queue_aging if feed.available else (),
            config_compliance=audit,
            wave_babysitting=read_wave_babysitting(cfg.state_dir, start_utc=start, end_utc=now),
            pr_feed_available=feed.available,
        ).to_dict()
        data.update(
            utilization_history=[_utilization_sample(s, drain.workers_configured) for s in history],
            utilization_slot_seconds={
                "busy": util.busy_slot_seconds,
                "busy_observed": util.busy_observed_slot_seconds,
                "starved": util.starved_slot_seconds,
                "starvation_observed": util.starvation_observed_slot_seconds,
            },
            economics=asdict(econ),
            chairs=chair.to_dict(),
            visual=visual.to_dict(),
            flow_efficiency={"processing_s": flow.processing_s, "delivery_s": flow.delivery_s},
            metric_weights={
                "quality.draft_bounce_pct": len(attempted),
                "autonomy.tar_pct": autonomy.factory_shipped,
                "autonomy.ftar_pct": autonomy.factory_shipped,
                "autonomy.manual_line_share_pct": autonomy.all_shipped,
                "economics.h_proxy_min_per_outcome": econ.shipped_outcomes,
                "economics.net_shipped_yield_pct": econ.c_llm_usd,
                "capacity.convoy_say_do_pct": plan,
                "capacity.scope_creep_pct": plan,
                "investment.prod_maint_pct": econ.c_total_estimate.base_usd,
                "investment.factory_tax_pct": econ.c_total_estimate.base_usd,
                "governance.chair_disagreement_pct": chair.paired_rounds,
                "governance.harness_exception_pct": chair.drain_run_count,
            },
        )
        for key in ("effort_by_outcome_id", "c_direct_by_outcome_usd", "c_llm_by_outcome_usd"):
            data["economics"].pop(key)
        if not cash_observed:
            data["economics"]["c_direct_usd"] = None
        if not records:
            data["economics"]["spend_yield"] = {}
        data["economics"].update(
            combined_mix_n=sum(cohorts.values()),
            human_mix_n=cohorts["human"],
            agent_mix_n=cohorts["agent_gc"] + cohorts["agent_bb"],
        )
        return data

    def build_snapshot(self) -> FleetSnapshot:
        """Collect each section independently and preserve unavailable sections."""
        config = self.config
        # Exception messages from collectors can contain local paths or credentials.
        try:
            drain = read_drain_snapshot(config.state_dir)
        except Exception:
            drain = DrainSnapshot(state="error", error="Drain state collection failed")
        self._latest_drain_slug = drain.repo_slug
        inferred_owner, inferred_name = parse_coder_base_path(config.base_path)
        workspace = WorkspaceIdentity(
            workspace_id=config.workspace_id,
            workspace_name=config.workspace_name or inferred_name or socket.gethostname(),
            owner=config.workspace_owner or inferred_owner,
            hostname=socket.gethostname(),
            repo_slug=config.repo_slug or drain.repo_slug,
            state_dir=str(config.state_dir),
        )
        # Concurrent HTTP and SSE requests each join PRs to their own drain snapshot.
        drain_slug_token = self._snapshot_drain_slug.set(drain.repo_slug)
        try:
            prs = self.pr_service.get_snapshot(drain)
        except Exception:
            prs = PRFeedSnapshot(repo_slug=config.repo_slug, error="PR feed collection failed")
        finally:
            self._snapshot_drain_slug.reset(drain_slug_token)
        try:
            beads = self.telemetry_service.get_beads_backlog()
        except Exception:
            beads = BeadsBacklog(error="Beads backlog collection failed")
        try:
            budget = self.telemetry_service.get_budget()
        except Exception:
            budget = BudgetSnapshot(error="Budget collection failed")
        try:
            telemetry = self.telemetry_service.get_system_telemetry()
        except Exception:
            telemetry = SystemTelemetry(error="System telemetry collection failed")
        self._capacity_history(drain, beads.factory_ready if beads.available else None, telemetry)
        return FleetSnapshot(
            generated_utc=utc_now(),
            workspace=workspace,
            drain=drain,
            prs=prs,
            beads=beads,
            budget=budget,
            telemetry=telemetry,
            analytics=self.get_analytics(),
        )

    def snapshot_payload(self) -> dict[str, Any]:
        """Return the scrubbed, size-bounded snapshot used by /api/snapshot and SSE."""
        snapshot = self.build_snapshot()
        base = replace(snapshot, analytics=None, drain=replace(snapshot.drain, recent_runs=()))
        payload = cast("dict[str, Any]", scrub_json(base.to_dict()))
        metrics = payload["drain"]["metrics"]
        # Lane labels come from run data and can redact to the same key.
        by_lane: Counter[str] = Counter()
        for lane, count in metrics["by_lane"].items():
            by_lane[scrub_text(lane)] += count
        metrics["by_lane"] = dict(by_lane)

        prs = payload["prs"]
        review_index: dict[str, list[dict[str, Any]]] = {}
        for bead_id, reviews in prs["review_index"].items():
            review_index.setdefault(scrub_text(bead_id), []).extend(reviews)
        prs["review_index"] = review_index

        analytics = self._get_analytics_preview(snapshot.analytics)
        if analytics is not None:
            payload["analytics"] = analytics.summary

        # Reserve room for the analytics totals before adding the newest runs.
        remaining = _snapshot_budget(payload)
        recent_runs, remaining = _fit_rows(
            (_sized_row(run.to_dict()) for run in reversed(snapshot.drain.recent_runs)), remaining
        )
        payload["drain"]["recent_runs"] = recent_runs[::-1]
        if analytics is not None:
            payload["analytics"] = analytics.with_detail(remaining)
        return payload

    def _get_analytics_preview(
        self, snapshot: AnalyticsSnapshot | None
    ) -> _SnapshotAnalytics | None:
        if snapshot is None:
            return None
        with self._analytics_preview_lock:
            preview = self._analytics_preview
            if preview is None or preview.source is not snapshot:
                preview = self._analytics_preview = _SnapshotAnalytics(snapshot)
            return preview

    def _read_static(self, name: str) -> bytes | None:
        if name in ("", ".", "..") or any(char in name for char in ("/", "\\", "\x00")):
            return None
        try:
            # Open relative to a pinned directory and refuse symlinks at open time.
            directory_fd = os.open(self.static_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
                try:
                    if stat.S_ISREG(os.fstat(fd).st_mode):
                        with open(fd, "rb", closefd=False) as stream:
                            return stream.read()
                finally:
                    os.close(fd)
            finally:
                os.close(directory_fd)
        except OSError:
            return None
        return None

    def _snapshot_events(self) -> Iterator[bytes]:
        previous_digest = b""
        while not self.shutdown_event.is_set():
            snapshot = self.snapshot_payload()
            stable = {name: value for name, value in snapshot.items() if name != "generated_utc"}
            for name in ("prs", "beads", "budget", "telemetry"):
                stable[name] = {
                    key: value for key, value in snapshot[name].items() if key != "checked_utc"
                }
            if isinstance(snapshot.get("analytics"), dict):
                stable["analytics"] = {
                    key: value
                    for key, value in snapshot["analytics"].items()
                    if key != "generated_utc"
                }
            digest = hashlib.sha256(
                json.dumps(stable, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).digest()
            if digest != previous_digest:
                previous_digest = digest
                yield format_sse_event("snapshot", snapshot)
            else:
                yield SSE_KEEPALIVE
            if self.shutdown_event.wait(self.config.sse_poll_interval_s):
                return

    def _log_events(self, lines: int, bead: str, level: str, offset: int | None) -> Iterator[bytes]:
        reader = _LogStreamReader(self.config.state_dir, offset)
        while not self.shutdown_event.is_set():
            entries = reader.read(lines, bead, level)
            if entries:
                for index, entry in enumerate(entries, start=1):
                    # Publish the complete-record offset after the last event so
                    # reconnecting mid-batch can replay the whole batch.
                    checkpoint = reader.offset if index == len(entries) else None
                    yield format_sse_event("log", entry.to_dict(), event_id=checkpoint)
            else:
                yield SSE_KEEPALIVE
            if self.shutdown_event.wait(self.config.sse_poll_interval_s):
                return


class FactoryDashboardServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, config: DashboardConfig, app: DashboardApp) -> None:
        self.app = app
        super().__init__((config.host, config.port), _DashboardHandler)

    def shutdown(self) -> None:
        self.app._stop_streams()
        super().shutdown()


def scrub_json(value: object) -> object:
    """Recursively scrub string values while retaining JSON schema keys."""
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, dict):
        return {key: scrub_json(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [scrub_json(item) for item in value]
    return value


def _scrub_outcomes_text(value: str) -> str:
    return scrub_text(scrub_secret(value, os.environ.get("GH_TOKEN", "")))


def scrub_outcomes(value: Any, *, scrub: Callable[[str], str] = _scrub_outcomes_text) -> Any:
    """Scrub data keys as well as values, including optional extension objects."""
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, dict):
        return {scrub(key): scrub_outcomes(item, scrub=scrub) for key, item in value.items()}
    if isinstance(value, list):
        return [scrub_outcomes(item, scrub=scrub) for item in value]
    if isinstance(value, float):
        return _number(value)
    return value


def _in_window(value: object, start: dt.datetime, now: dt.datetime) -> bool:
    ts = _parse_ts(_text(value))
    return ts is not None and start <= ts <= now


def _occupied_run_seconds(
    rows: Iterable[dict[str, object]], start: dt.datetime, now: dt.datetime
) -> float:
    """Measure the union of logged run intervals inside the host billing window."""
    window_start, window_end = start.timestamp(), now.timestamp()
    intervals = []
    for row in rows:
        completed, _ = _run_completion(row)
        wall_s = _number(row.get("wall_s"))
        if completed is None or wall_s is None or wall_s <= 0:
            continue
        end = completed.timestamp()
        begin, end = max(end - wall_s, window_start), min(end, window_end)
        if begin < end:
            intervals.append((begin, end))

    occupied = 0.0
    covered_until = window_start
    for begin, end in sorted(intervals):
        if end > covered_until:
            occupied += end - max(begin, covered_until)
            covered_until = end
    return occupied


def _outcome_run(row: dict[str, object]) -> RunRecord:
    return RunRecord(
        ts_utc=_run_completion(row)[1],
        bead_id=_text(row.get("bead_id")),
        title=_text(row.get("title")),
        status=_text(row.get("status")),
        outcome=_text(row.get("outcome")),
        lane=_text(row.get("lane")),
        wall_s=_number(row.get("wall_s")) or 0.0,
        merge_sha=_text(row.get("merge_sha")),
    )


def _shipped_outcomes(
    drain: DrainSnapshot,
    issues: dict[str, dict[str, Any]],
    in_window: set[str],
    runs: dict[str, list[dict[str, object]]],
    parents: dict[str, str],
    levels: dict[str, Any],
    start: dt.datetime,
    now: dt.datetime,
) -> tuple[list[OutcomeRecord], list[EconomicOutcome], list[HumanEvent]]:
    attempted = {row.bead_id: row.to_dict() for row in drain.attempted}
    polish = defaultdict(list)
    for row in drain.draft_polish:
        polish[row.bead_id].append(row)
    outcomes, economic, events = [], [], []
    for key in sorted(in_window):
        issue = issues[key]
        if issue.get("status") != "closed" or issue.get("issue_type") not in ("task", "bug"):
            continue
        group = runs.get(key, [])
        labels = _labels(issue)
        manual = bool(labels & _MANUAL_LINES)
        shipped, _, merged = _classify(
            issue, group, attempted.get(key, {}), polish[key], manual=manual
        )
        if not shipped:
            continue
        level = levels.get(key, "")
        url = _text(merged.get("pr_url"))
        pr = url.partition("/pull/")[2].split("/", 1)[0]
        title = _text(issue.get("title"))
        convoy = parents.get(key, "")
        lane = _text(merged.get("lane"))
        cohort = "human" if manual or level == "L4" else "agent_gc" if merged or level else ""
        signals = InvestmentSignals(tuple(sorted(labels)), _text(issue.get("issue_type")), title)
        if convoy:
            parent = issues[convoy]
            bucket = classify_investment(
                InvestmentSignals(
                    tuple(sorted(_labels(parent))),
                    _text(parent.get("issue_type")),
                    _text(parent.get("title")),
                )
            )
            signals = replace(signals, parent_bucket=bucket)
        economic.append(
            EconomicOutcome(
                key,
                bead_id=key,
                convoy_id=convoy,
                shipped=True,
                merged=bool(merged),
                cohort=cohort,
                investment=signals,
                effort_tier=_text(issue.get("effort_tier")),
                lane=lane,
            )
        )
        retries = {
            row.last_retry_id or row.last_retry_ts_utc
            for row in polish[key]
            if _in_window(row.last_retry_ts_utc, start, now)
        }
        events.extend(
            HumanEvent(f"{key}:retry:{retry}", "retry", outcome_id=key) for retry in retries
        )
        if level == "L3":
            events.append(HumanEvent(f"{key}:manual", "manual_merge", outcome_id=key))
        flags = merged.get("gate_flags")
        outcomes.append(
            OutcomeRecord(
                outcome_id=key,
                bead_id=key,
                repo_slug=drain.repo_slug,
                title=title,
                lane=lane,
                pr_url=url,
                pr_number=int(pr) if pr.isascii() and pr.isdecimal() and len(pr) <= 12 else None,
                convoy_id=convoy,
                work_line=next(
                    (
                        label
                        for label in (
                            "ops-manual",
                            "pursuits-manual",
                            "pursuits-code",
                            "factory-ready",
                            "amco-followup",
                        )
                        if label in labels
                    ),
                    "",
                ),
                autonomy_level=level,
                cohort=cohort,
                invest_bucket=classify_investment(signals),
                created_ts=_text(issue.get("created_at")),
                merged_ts=_run_completion(merged)[1],
                merge_sha=_text(merged.get("merge_sha")),
                h_proxy_min=2.0 * len(retries) + (15.0 if level == "L3" else 0.0),
                gate_flags=tuple(flag for flag in flags if isinstance(flag, str))
                if isinstance(flags, list)
                else (),
            )
        )
    return outcomes, economic, events


def _outcome_stages(
    outcomes: Iterable[OutcomeRecord], convoys: Iterable[ConvoyOutcomeRollup]
) -> tuple[StageTiming, ...]:
    samples: dict[str, list[float]] = {
        name: []
        for name in ("bead_lead_time", "ready_to_claim_queue_wait", "active_delivery_cycle")
    }
    for row in outcomes:
        for stage in row.stage_timings:
            if stage.duration_s is not None:
                samples[stage.stage_name].append(stage.duration_s)
    samples["convoy_lead_time"] = [c.lead_time_s for c in convoys if c.lead_time_s is not None]
    return tuple(_stage(name, values) for name, values in samples.items())


def _utilization_sample(sample: TelemetrySample, slots: int) -> dict[str, Any]:
    util = compute_fleet_utilization((sample,), workers_configured=slots)
    counts = (sample.workers_busy, sample.workers_idle, sample.workers_throttled)
    return {
        "ts_utc": sample.ts_utc,
        "busy_util_pct": util.busy_util_pct,
        "starvation_pct": util.starvation_pct,
        "ready_backlog": sample.ready_backlog,
        "slots": sum(n for n in counts if n is not None) if None not in counts else slots,
    }


def outcomes_csv(data: dict[str, Any], view: str) -> bytes:
    """Export typed columns or one row per scorecard metric."""
    output = io.StringIO(newline="")
    writer = csv.writer(output)

    def cell(value: Any) -> str:
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False, sort_keys=True)
        if isinstance(value, str) and (
            value.startswith(("\t", "\r", "\n"))
            or value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))
        ):
            value = "'" + value
        return csv_safe(value)

    if view == "scorecard":
        writer.writerow(("pillar", "metric", "value"))
        for pillar, metrics in data["scorecard"].items():
            for metric, value in metrics.items():
                writer.writerow((cell(pillar), cell(metric), cell(value)))
    else:
        fields_type = OutcomeRecord if view == "outcomes" else ConvoyOutcomeRollup
        columns = [field.name for field in fields(fields_type)]
        if "workspaces" in data:
            columns.insert(0, "workspace_slug")
        writer.writerow(columns)
        for row in data[view]:
            writer.writerow(cell(row.get(column)) for column in columns)
    return output.getvalue().encode("utf-8")


SNAPSHOT_MAX_TASKS = 100
SNAPSHOT_MAX_RUNS_PER_TASK = 5
SNAPSHOT_MAX_EPICS = 100
SNAPSHOT_MAX_BUCKETS = 48


def _json_size(value: object) -> int:
    # The HTTP JSON encoder escapes non-ASCII characters, so each character is one byte.
    return len(json.dumps(value))


def _snapshot_budget(payload: dict[str, Any]) -> int:
    remaining = MAX_SNAPSHOT_BYTES - _json_size(payload)
    if remaining >= 0:
        return remaining

    # Drop the oldest samples until the snapshot fits. Only the final sample lacks a separator.
    telemetry = payload["telemetry"]
    history = telemetry["history"]
    dropped = 0
    while dropped < len(history) and remaining < 0:
        remaining += _json_size(history[dropped])
        dropped += 1
        if dropped < len(history):
            remaining += len(", ")
    telemetry["history"] = history[dropped:]
    if remaining >= 0:
        return remaining

    # Historical metadata can exhaust the budget even before any runs are added.
    # Keep the scalar totals and prioritize the current worker and PR previews.
    sections = [
        payload[name] for name in ("workspace", "drain", "prs", "beads", "budget", "telemetry")
    ]
    sections.append(payload["drain"]["metrics"])
    fields = [
        (
            key in {"active_workers", "active_shepherd_prs", "prs", "disks"},
            _json_size(value) - 2,
            section,
            key,
        )
        for section in sections
        for key, value in section.items()
        if key != "metrics" and isinstance(value, (list, dict, str)) and value
    ]
    for _, saved, section, key in sorted(fields, key=lambda field: (field[0], -field[1])):
        section[key] = type(section[key])()
        remaining += saved
        if remaining >= 0:
            break
    return remaining


def _sized_row(data: dict[str, Any]) -> tuple[dict[str, Any], int]:
    row = cast("dict[str, Any]", scrub_json(data))
    return row, _json_size(row)


def _fit_rows(
    rows: Iterable[tuple[dict[str, Any], int]], remaining: int
) -> tuple[list[dict[str, Any]], int]:
    """Fill a previously budgeted empty array with a prefix of its rows."""
    kept = []
    for row, size in rows:
        size += len(", ") if kept else 0
        if size > remaining:
            break
        kept.append(row)
        remaining -= size
    return kept, remaining


def _budget_outcomes(data: dict[str, Any]) -> dict[str, Any]:
    """Leave room for summary metrics and the most recent detail on the Fleet wire."""
    if _json_size(data) <= MAX_SNAPSHOT_BYTES:
        return data
    data["details_truncated"] = True
    outcomes, convoys = data["outcomes"], data["convoys"]
    data["outcomes"], data["convoys"] = [], []
    data.get("economics", {}).pop("c_direct_by_convoy_usd", None)
    for queue in data["queue_aging"]:
        queue["pr_urls"] = [url for url in queue["pr_urls"][:30] if len(url) <= 2048]
    remaining = MAX_SNAPSHOT_BYTES - _json_size(data)
    data["convoys"], remaining = _fit_rows(((row, _json_size(row)) for row in convoys), remaining)
    outcomes.sort(key=lambda row: row["merged_ts"] or row["created_ts"], reverse=True)
    data["outcomes"], _ = _fit_rows(((row, _json_size(row)) for row in outcomes), remaining)
    return data


class _SnapshotAnalytics:
    """Cache scrubbed detail and byte costs for one analytics engine result."""

    def __init__(self, source: AnalyticsSnapshot) -> None:
        self.source = source
        self.summary = cast(
            "dict[str, Any]",
            scrub_json(
                replace(source, tasks=(), epics=(), hourly=(), daily=(), monthly=()).to_dict()
            ),
        )
        self.summary.update(
            tasks_total=len(source.tasks),
            tasks_merged=sum(task.merged for task in source.tasks),
            epics_total=len(source.epics),
            truncated=False,
        )
        # Fit aggregates before individual tasks. Select rows and attempts on the
        # typed snapshot so conversion never walks the full attempt history.
        detail = {
            "hourly": source.hourly[-SNAPSHOT_MAX_BUCKETS:],
            "daily": source.daily[-SNAPSHOT_MAX_BUCKETS:],
            "monthly": source.monthly[-SNAPSHOT_MAX_BUCKETS:],
            "epics": source.epics[:SNAPSHOT_MAX_EPICS],
            "tasks": source.tasks[:SNAPSHOT_MAX_TASKS],
        }
        self.rows: dict[str, list[tuple[dict[str, Any], int]]] = {}
        for key, rows in detail.items():
            remaining = MAX_SNAPSHOT_BYTES
            kept = self.rows[key] = []
            for row in rows:
                if isinstance(row, TaskCostRollup) and len(row.runs) > SNAPSHOT_MAX_RUNS_PER_TASK:
                    data = replace(row, runs=row.runs[-SNAPSHOT_MAX_RUNS_PER_TASK:]).to_dict()
                    data["runs_truncated"] = True
                    self.summary["truncated"] = True
                else:
                    data = row.to_dict()
                data, size = _sized_row(data)
                remaining -= size + (len(", ") if kept else 0)
                if remaining < 0:
                    break
                kept.append((data, size))
            if len(kept) < len(getattr(source, key)):
                self.summary["truncated"] = True

    def with_detail(self, remaining: int) -> dict[str, Any]:
        payload = self.summary.copy()
        for key, rows in self.rows.items():
            kept, remaining = _fit_rows(rows, remaining)
            payload[key] = kept
            if len(kept) < len(rows):
                # Changing false to true reduces the serialized size by one byte.
                payload["truncated"] = True
        return payload


def _parse_int(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None


class _DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    default_request_version = "HTTP/1.0"

    @property
    def _app(self) -> DashboardApp:
        return cast(FactoryDashboardServer, self.server).app

    def handle_expect_100(self) -> bool:
        # All routes can respond immediately without reading a request body.
        return True

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        # Always close the connection since no handler consumes a request body.
        self.close_connection = True
        if self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
        policy = self._app.policy
        status, host, detail = validate_host_headers(self.headers.get_all("Host") or [], policy)
        if status is not None:
            self._problem(status, host, detail)
            return False
        if self.command not in _ALLOWED_METHODS:
            self._problem(405, "method_not_allowed", "Only read-only methods are supported.")
            return False
        self.base_path = resolve_base_path(host, self.headers.get("X-Forwarded-Prefix"), policy)
        return True

    def end_headers(self) -> None:
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        super().end_headers()

    def _start_response(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Connection", "close")

    def _send_body(
        self,
        status: int,
        content_type: str,
        body: bytes,
        *,
        headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self._start_response(status)
        if status == 405:
            self.send_header("Allow", _ALLOW)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data: object) -> None:
        self._send_body(200, "application/json", json.dumps(data).encode("utf-8"))

    def _problem(self, status: int, problem_type: str, detail: str) -> None:
        body = {
            "type": problem_type,
            "title": HTTPStatus(status).phrase,
            "status": status,
            "detail": detail,
        }
        self._send_body(status, "application/problem+json", json.dumps(body).encode("utf-8"))

    def _not_found(self) -> None:
        self._problem(404, "not_found", "The requested resource was not found.")

    def do_OPTIONS(self) -> None:
        self._start_response(204)
        self.send_header("Allow", _ALLOW)
        self.end_headers()

    def do_GET(self) -> None:
        app = self._app
        path, separator, query = self.path.partition("?")
        if self.base_path and path == self.base_path:
            # The bundled page uses relative asset URLs and needs the trailing slash.
            target = "/" + separator + quote(query, safe="!$&'()*+,;=:@/?%")
            self._start_response(307)
            self.send_header("Location", rewrite_location_header(target, self.base_path))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.base_path and path.startswith(self.base_path + "/"):
            path = path[len(self.base_path) :]

        if path == "/":
            index = app._read_static("index.html")
            html = index if index is not None else _PLACEHOLDER
            self._send_body(
                200,
                "text/html; charset=utf-8",
                html.replace(b"{{BASE_PATH}}", self.base_path.encode()),
            )
        elif path.startswith("/static/"):
            name = unquote(path.removeprefix("/static/"))
            content = app._read_static(name)
            if content is None:
                self._not_found()
            else:
                content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
                self._send_body(200, content_type, content)
        elif path == "/api/health":
            self._json(
                {"ok": True, "version": __version__, "schema_version": SNAPSHOT_SCHEMA_VERSION}
            )
        elif path == "/api/snapshot":
            self._json(app.snapshot_payload())
        elif path == "/api/analytics":
            self._json(scrub_json(app.get_analytics().to_dict()))
        elif path == "/api/analytics.csv":
            self._analytics_csv(query)
        elif path == "/api/outcomes":
            data = scrub_outcomes(app.get_outcomes())
            self._json(_budget_outcomes(data))
        elif path == "/api/outcomes.csv":
            views = parse_qs(query, keep_blank_values=True).get("view", ["outcomes"])
            if len(views) != 1 or views[0] not in OUTCOMES_CSV_VIEWS:
                self._problem(
                    400, "invalid_view", "view must be one of: " + ", ".join(OUTCOMES_CSV_VIEWS)
                )
                return
            view = views[0]
            data = scrub_outcomes(app.get_outcomes())
            if error := data.get("error"):
                self._problem(503, "outcomes_unavailable", error)
                return
            self._send_body(
                200,
                "text/csv; charset=utf-8",
                outcomes_csv(data, view),
                headers=(
                    ("Content-Disposition", f'attachment; filename="outcomes-{view}.csv"'),
                    ("Cache-Control", "no-store"),
                ),
            )
        elif path == "/api/reviews":
            index = app.pr_service.list_reviews()
            self._json(
                {
                    bead: [summary.to_dict() for summary in summaries]
                    for bead, summaries in index.items()
                }
            )
        elif path.startswith("/api/reviews/"):
            self._bead_reviews(unquote(path.removeprefix("/api/reviews/")))
        elif path in ("/api/logs", "/api/logs/stream"):
            self._logs(query, stream=path.endswith("/stream"))
        elif path == "/api/events":
            self._serve_events(app._snapshot_events())
        else:
            self._not_found()

    do_HEAD = do_GET

    def _analytics_csv(self, query: str) -> None:
        view = parse_qs(query, keep_blank_values=True).get("view", ["tasks"])[0]
        if view not in CSV_VIEWS:
            self._problem(400, "invalid_view", "view must be one of: " + ", ".join(CSV_VIEWS))
            return
        body = analytics_to_csv(self._app.get_analytics(), view).encode("utf-8")
        self._start_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="analytics-{view}.csv"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _bead_reviews(self, bead_id: str) -> None:
        try:
            bead_id = validate_bead_id(bead_id)
        except ValueError:
            self._problem(400, "invalid_bead_id", "A valid bead ID is required.")
            return
        artifacts = self._app.pr_service.get_bead_reviews(bead_id)
        if artifacts:
            self._json([artifact.to_dict() for artifact in artifacts])
        else:
            self._not_found()

    def _logs(self, query: str, *, stream: bool) -> None:
        params = parse_qs(query, keep_blank_values=True)
        lines = _parse_int(params.get("lines", [""])[0])
        bead = params.get("bead", [""])[0]
        level = params.get("level", ["ALL"])[0]
        app = self._app
        if stream:
            offset = _parse_int(self.headers.get("Last-Event-ID", ""))
            self._serve_events(
                app._log_events(100 if lines is None else lines, bead, level, offset)
            )
            return
        offset = _parse_int(params.get("cursor", [""])[0])
        state_dir = app.config.state_dir
        if offset is None:
            tail = read_log_tail(
                state_dir, lines=200 if lines is None else lines, bead=bead, level=level
            )
        else:
            tail = read_log_delta(state_dir, offset, bead=bead, level=level)
        self._json(tail.to_dict())

    def _event_headers(self) -> None:
        self._start_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

    def _serve_events(self, events: Iterator[bytes]) -> None:
        if self.command == "HEAD":
            self._event_headers()
            return
        app = self._app
        if not app._register_stream(self.connection):
            self._problem(503, "sse_unavailable", "No event stream slots are available.")
            return
        try:
            # Bound writes to disconnected or slow clients while keeping frames unbuffered.
            self.connection.settimeout(1.0)
            self._event_headers()
            for frame in events:
                if app.shutdown_event.is_set():
                    break
                self.wfile.write(frame)
        except OSError:
            pass  # Client disconnected or stopped reading.
        finally:
            app._unregister_stream(self.connection)


def create_server(
    config: DashboardConfig, *, app: DashboardApp | None = None
) -> FactoryDashboardServer:
    """Bind a dashboard server to the configured address."""
    return FactoryDashboardServer(config, app if app is not None else DashboardApp(config))
