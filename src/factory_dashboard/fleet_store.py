"""Persistent outcome and capacity history on the always-on Fleet host."""

from __future__ import annotations

import datetime as dt
import json
import logging
import math
import os
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from itertools import batched
from pathlib import Path
from typing import Any

from factory_dashboard.models import DEFAULT_HUMAN_HOURLY_RATE_USD

logger = logging.getLogger(__name__)
SCHEMA_VERSION = 6
SAMPLE_INTERVAL_S = 60
OUTCOME_RETENTION = dt.timedelta(days=365)
CAPACITY_RETENTION = dt.timedelta(days=90)
ROLLING_WINDOWS = (14, 30, 90)

type Row = Mapping[str, Any]
type ConvoyKey = tuple[str, str]

_PHASE3_SCHEMA = (
    """
    CREATE TABLE waste_events (
        event_id TEXT PRIMARY KEY NOT NULL, repo_slug TEXT NOT NULL, ts_utc TEXT NOT NULL,
        category TEXT, spend_bucket TEXT, bead_id TEXT, pr_number INTEGER, cash_usd REAL,
        c_direct_usd REAL, steering_min REAL, dwell_s REAL, direction TEXT, b2_uri TEXT,
        linked_bead_id TEXT
    )
    """,
    "CREATE INDEX waste_events_ts ON waste_events(ts_utc)",
    """
    CREATE TABLE quality_reports (
        repo_slug TEXT PRIMARY KEY NOT NULL, generated_utc TEXT NOT NULL, summary TEXT NOT NULL
    )
    """,
)

INTERVENTION_FIELDS = (
    "intervention_id",
    "deployed_ts",
    "repo_scope",
    "category",
    "pack_sha",
    "effective_config_sha",
    "linked_bead_id",
    "hypothesis",
)
_INTERVENTION_IDENTITY = ("deployed_ts", "repo_scope", "pack_sha", "effective_config_sha")
_INTERVENTION_VERDICT = (
    "verdict",
    "delta_c_direct_pct",
    "delta_h_proxy_pct",
    "delta_rework_mult",
    "quality_non_regression_ok",
    "verified_savings_usd_mo",
)

_SCHEMA = (
    """
    CREATE TABLE outcomes (
        outcome_id TEXT PRIMARY KEY NOT NULL, repo_slug TEXT NOT NULL,
        bead_id TEXT, pr_number INTEGER, convoy_id TEXT, work_line TEXT,
        invest_bucket TEXT, cohort TEXT, lane TEXT, complexity_tier TEXT,
        outcome_points REAL, created_ts TEXT, unblocked_ts TEXT, started_ts TEXT,
        pr_created_ts TEXT, merged_ts TEXT, released_ts TEXT, merge_sha TEXT,
        autonomy_level TEXT, l2_subtype TEXT, l3_subtype TEXT, h_proxy_min REAL,
        c_llm_usd REAL, c_ci_usd REAL, c_infra_usd REAL, rework_passes INTEGER,
        review_rounds INTEGER, ci_cycles INTEGER, pack_sha TEXT, effective_config_sha TEXT,
        gate_flags TEXT, survived_7d INTEGER, survived_30d INTEGER,
        unplanned_line_survival_30d REAL, cfr_flag_30d INTEGER, test_del_warning INTEGER,
        first_seen_utc TEXT NOT NULL, merged_ts_source TEXT, c_direct_usd REAL,
        first_pass_usd REAL, rework_usd REAL, steering_min REAL, steering_actions INTEGER,
        survived_90d INTEGER, unplanned_line_survival_90d REAL, skip_marker_delta INTEGER
    )
    """,
    "CREATE INDEX outcomes_merged ON outcomes(merged_ts)",
    "CREATE INDEX outcomes_repo_merged ON outcomes(repo_slug, merged_ts)",
    "CREATE INDEX outcomes_convoy ON outcomes(repo_slug, convoy_id, merged_ts)",
    """
    CREATE TABLE stage_timings (
        outcome_id TEXT NOT NULL REFERENCES outcomes(outcome_id) ON DELETE CASCADE,
        stage_name TEXT NOT NULL, duration_s REAL, cost_usd REAL,
        source TEXT NOT NULL CHECK (source IN ('exact', 'timeline', 'coarse')),
        PRIMARY KEY (outcome_id, stage_name, source)
    )
    """,
    """
    CREATE TABLE failure_attributions (
        id TEXT PRIMARY KEY NOT NULL, repo_slug TEXT NOT NULL,
        failure_type TEXT CHECK (
            failure_type IN ('revert', 'hotfix', 'escaped_bug', 'main_ci_break')
        ),
        failure_ref TEXT, originating_outcome_id TEXT REFERENCES outcomes(outcome_id)
            ON DELETE CASCADE,
        weight REAL,
        attribution_tier TEXT CHECK (attribution_tier IN ('A', 'B', 'C_explicit', 'C_szz')),
        detected_ts TEXT
    )
    """,
    "CREATE INDEX failure_origin ON failure_attributions(originating_outcome_id)",
    """
    CREATE TABLE capacity_samples (
        ts_utc TEXT NOT NULL, workspace_slug TEXT NOT NULL,
        workers_configured INTEGER, workers_busy INTEGER, workers_throttled INTEGER,
        workers_idle INTEGER, shepherd_active INTEGER, ready_backlog INTEGER,
        draft_hold_auto INTEGER, draft_hold_exhausted INTEGER, human_queue_depth INTEGER,
        mem_pct REAL, disk_pct REAL,
        PRIMARY KEY (ts_utc, workspace_slug)
    )
    """,
    "CREATE INDEX capacity_workspace ON capacity_samples(workspace_slug, ts_utc)",
    """
    CREATE TABLE convoy_forecasts (
        snapshot_date TEXT NOT NULL, repo_slug TEXT NOT NULL, convoy_id TEXT NOT NULL,
        planned_original INTEGER, descoped INTEGER, added_creep INTEGER, shipped INTEGER,
        remaining_pts REAL, predicted_completion_utc TEXT, actual_completion_utc TEXT,
        total INTEGER, observed_utc TEXT NOT NULL, forecast_at_25pct_utc TEXT,
        forecast_at_25pct_observed_utc TEXT,
        completion_source INTEGER NOT NULL DEFAULT 0, below_25pct_utc TEXT, past_25pct_utc TEXT,
        observed_completion_utc TEXT,
        PRIMARY KEY (repo_slug, convoy_id, snapshot_date)
    )
    """,
    """
    CREATE TABLE governance_audits (
        ts_utc TEXT NOT NULL, repo_slug TEXT NOT NULL, runson_jobs_ok INTEGER,
        runson_jobs_bad INTEGER, gh_hosted_min REAL, protected_violations INTEGER,
        secret_hits INTEGER, socket_alerts INTEGER, a4_config_ok INTEGER,
        chair_disagreement_pct REAL, chair_skew REAL, flaky_ci_rate REAL,
        flaky_visual_rate REAL, override_cfr REAL, clean_cfr REAL,
        PRIMARY KEY (repo_slug, ts_utc)
    )
    """,
    """
    CREATE TABLE interventions (
        intervention_id TEXT PRIMARY KEY NOT NULL, deployed_ts TEXT, repo_scope TEXT,
        category TEXT, pack_sha TEXT, effective_config_sha TEXT, linked_bead_id TEXT,
        hypothesis TEXT, verdict TEXT CHECK (
            verdict IN ('PENDING', 'ACCEPTED', 'FALSE_ECONOMY_REJECT', 'INCONCLUSIVE')
        ), delta_c_direct_pct REAL, delta_h_proxy_pct REAL, delta_rework_mult REAL,
        quality_non_regression_ok INTEGER, verified_savings_usd_mo REAL
    )
    """,
    """
    CREATE TABLE effort_calibrations (
        repo_slug TEXT NOT NULL, bead_id TEXT NOT NULL, predicted_tier TEXT,
        operator_hours REAL, calibrated_ts TEXT NOT NULL,
        PRIMARY KEY (repo_slug, bead_id, calibrated_ts)
    )
    """,
)


@dataclass(frozen=True)
class FleetSample:
    """One observation of the currently available workspace feeds."""

    capacity: tuple[Row, ...] = ()
    outcomes: tuple[Row, ...] = ()
    convoys: tuple[Row, ...] = ()
    waste_events: tuple[Row, ...] = ()
    interventions: tuple[Row, ...] = ()


def _instant(value: Any) -> dt.datetime | None:
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, dt.datetime):
        try:
            return (
                value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)
            )
        except OverflowError:
            return None
    return None


def _utc(value: dt.datetime) -> str:
    return value.astimezone(dt.UTC).isoformat(timespec="microseconds")


def _now(value: dt.datetime | None) -> dt.datetime:
    if value is None:
        return dt.datetime.now(dt.UTC)
    if (instant := _instant(value)) is None:
        raise ValueError("invalid observation timestamp")
    return instant


def _count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def convoy_progress(convoy: Row) -> tuple[int | None, int | None]:
    shipped = _count(convoy.get("shipped"))
    total = _count(convoy.get("total"))
    if total is None and (planned := _count(convoy.get("planned_original"))) is not None:
        added = _count(convoy.get("added_creep")) or 0
        descoped = _count(convoy.get("descoped")) or 0
        total = _count(max(0, planned + added - descoped))
    return shipped, total


def convoy_completion(convoy: Row, now: dt.datetime) -> dt.datetime | None:
    for field in ("completed_ts", "closed_ts", "actual_completion_utc"):
        at = _instant(convoy.get(field))
        if at is not None and at <= now:
            return at
    return None


def convoy_eta(convoy: Row) -> dt.datetime | None:
    return _instant(convoy.get("predicted_completion_utc")) or _instant(convoy.get("eta_utc"))


def _sqlite_value(column: str, affinity: str, value: Any) -> str | int | float | None:
    if column.endswith("_ts") or column == "ts_utc":
        return _utc(parsed) if (parsed := _instant(value)) is not None else None
    if column == "gate_flags" and isinstance(value, (tuple, list)):
        return json.dumps([flag for flag in value if isinstance(flag, str)])
    if affinity == "TEXT":
        return value if isinstance(value, str) and value else None
    if affinity == "INTEGER":
        return int(value) if isinstance(value, int) and -(2**63) <= value < 2**63 else None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            number = float(value)
        except OverflowError:
            return None
        if math.isfinite(number):
            return number
    return None


def _upsert(
    db: sqlite3.Connection,
    table: str,
    rows: Iterable[Row],
    *,
    keep: tuple[str, ...] = (),
    merge_update: str | None = None,
) -> None:
    # The table names are fixed by callers. SQL identifiers come from our schema
    # and feed values are bound as parameters.
    schema = db.execute(f"PRAGMA table_info({table})").fetchall()
    keys = tuple(col["name"] for col in schema if col["pk"])
    for row in rows:
        values = {}
        for col in schema:
            name = col["name"]
            value = _sqlite_value(name, col["type"], row.get(name))
            if value is not None:
                values[name] = value
        level = values.get("autonomy_level")
        if table == "outcomes" and level in ("L0", "L1", "L2", "L3", "L4"):
            # An explicit classification invalidates subtypes for other levels.
            for tier, subtype in (("L2", "l2_subtype"), ("L3", "l3_subtype")):
                if level != tier:
                    values[subtype] = None
        if any(key not in values for key in keys):
            raise ValueError(f"missing {table} key: {', '.join(keys)}")
        assignments = ", ".join(
            f"{name} = excluded.{name}" for name in values if name not in keys and name not in keep
        )
        if merge_update is not None and "merged_ts" in values:
            assignments = ", ".join(filter(None, (assignments, merge_update)))
        update = f"DO UPDATE SET {assignments}" if assignments else "DO NOTHING"
        db.execute(
            f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' for _ in values)}) "
            f"ON CONFLICT ({', '.join(keys)}) {update}",
            tuple(values.values()),
        )


class FleetOutcomeStore:
    """Use short-lived connections so readers can run alongside the sampler."""

    def __init__(self, path: Path, *, human_rate: float = DEFAULT_HUMAN_HOURLY_RATE_USD) -> None:
        self.path = Path(path).absolute()
        self.human_rate = human_rate
        self._check_path()
        # Give newly created databases private permissions independently of umask.
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        os.close(fd)
        with self._connect() as db:
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise sqlite3.OperationalError("Fleet outcomes database requires SQLite WAL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY)")
            version = db.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
            if version is None:
                for statement in (*_SCHEMA, *_PHASE3_SCHEMA):
                    db.execute(statement)
                self._migrate_v5(db)
                db.execute("INSERT INTO schema_version VALUES (?)", (SCHEMA_VERSION,))
            elif version in (1, 2, 3, 4, 5):
                if version == 1:
                    self._migrate_v1(db)
                if version <= 2:
                    self._migrate_v2(db)
                if version <= 3:
                    self._migrate_v3(db)
                if version <= 4:
                    self._migrate_v4(db)
                self._migrate_v5(db)
                db.execute("INSERT INTO schema_version VALUES (?)", (SCHEMA_VERSION,))
            elif version != SCHEMA_VERSION:
                raise ValueError(f"unsupported Fleet outcomes schema version: {version}")

    @staticmethod
    def _migrate_v1(db: sqlite3.Connection) -> None:
        db.execute("ALTER TABLE outcomes ADD COLUMN merged_ts_source TEXT")
        db.execute("ALTER TABLE convoy_forecasts ADD COLUMN below_25pct_utc TEXT")
        db.execute(
            """
            UPDATE convoy_forecasts SET below_25pct_utc = observed_utc
            WHERE total > 0 AND shipped < (total - 1) / 4 + 1
            """
        )

    @staticmethod
    def _migrate_v2(db: sqlite3.Connection) -> None:
        db.execute("ALTER TABLE convoy_forecasts ADD COLUMN past_25pct_utc TEXT")
        db.execute(
            """
            UPDATE convoy_forecasts SET past_25pct_utc = observed_utc
            WHERE total > 0 AND (shipped > (total - 1) / 4 + 1 OR shipped >= total)
            """
        )
        # Daily replacement can erase the progress recorded with a legacy ETA.
        # Preserve a forecast only when the remaining snapshot verifies it.
        db.execute(
            """
            UPDATE convoy_forecasts AS milestone
            SET forecast_at_25pct_utc = NULL, forecast_at_25pct_observed_utc = NULL
            WHERE milestone.forecast_at_25pct_utc IS NOT NULL AND (
                milestone.forecast_at_25pct_observed_utc IS NOT milestone.observed_utc
                OR milestone.forecast_at_25pct_utc IS NOT milestone.predicted_completion_utc
                OR milestone.shipped IS NULL OR milestone.total IS NULL
                OR milestone.shipped != (milestone.total - 1) / 4 + 1
                OR milestone.shipped >= milestone.total
                OR (milestone.total % 4 != 0 AND NOT EXISTS (
                    SELECT 1 FROM convoy_forecasts AS earlier
                    WHERE earlier.repo_slug = milestone.repo_slug
                        AND earlier.convoy_id = milestone.convoy_id
                        AND earlier.below_25pct_utc < milestone.observed_utc
                ))
                OR EXISTS (
                    SELECT 1 FROM convoy_forecasts AS earlier
                    WHERE earlier.repo_slug = milestone.repo_slug
                        AND earlier.convoy_id = milestone.convoy_id
                        AND earlier.past_25pct_utc <= milestone.observed_utc
                )
            )
            """
        )

    @staticmethod
    def _migrate_v3(db: sqlite3.Connection) -> None:
        db.execute("ALTER TABLE convoy_forecasts ADD COLUMN observed_completion_utc TEXT")
        # Older schemas kept the observed transition only when it supplied the actual time.
        db.execute(
            """
            UPDATE convoy_forecasts SET observed_completion_utc = actual_completion_utc
            WHERE completion_source = 1
            """
        )
        db.execute(
            """
            WITH latest AS (
                SELECT repo_slug, convoy_id, MAX(snapshot_date) AS snapshot_date
                FROM convoy_forecasts GROUP BY repo_slug, convoy_id
            )
            UPDATE convoy_forecasts
            SET actual_completion_utc = NULL, completion_source = 0, observed_completion_utc = NULL
            WHERE completion_source IN (1, 2) AND (repo_slug, convoy_id) IN (
                SELECT repo_slug, convoy_id FROM convoy_forecasts
                JOIN latest USING (repo_slug, convoy_id, snapshot_date)
                WHERE shipped < total
            )
            """
        )

    @staticmethod
    def _migrate_v4(db: sqlite3.Connection) -> None:
        for name, affinity in (
            ("c_direct_usd", "REAL"),
            ("first_pass_usd", "REAL"),
            ("rework_usd", "REAL"),
            ("steering_min", "REAL"),
            ("steering_actions", "INTEGER"),
            ("survived_90d", "INTEGER"),
            ("unplanned_line_survival_90d", "REAL"),
            ("skip_marker_delta", "INTEGER"),
        ):
            db.execute(f"ALTER TABLE outcomes ADD COLUMN {name} {affinity}")
        for statement in _PHASE3_SCHEMA:
            db.execute(statement)

    @staticmethod
    def _migrate_v5(db: sqlite3.Connection) -> None:
        db.execute("ALTER TABLE interventions ADD COLUMN roi_evaluated_ts TEXT")
        db.execute("ALTER TABLE interventions ADD COLUMN roi_result TEXT")

    @staticmethod
    def _interventions(db: sqlite3.Connection) -> list[dict[str, Any]]:
        return [
            {**row, "roi_result": json.loads(row["roi_result"]) if row["roi_result"] else None}
            for row in db.execute("SELECT * FROM interventions")
        ]

    def phase3_evidence(
        self, now: dt.datetime
    ) -> tuple[
        list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]
    ]:
        """Read one committed snapshot of the warehouse's Phase 3 inputs."""
        with self._connect() as db:
            db.execute("BEGIN")
            return (
                [
                    dict(row)
                    for row in db.execute(
                        "SELECT * FROM outcomes WHERE merged_ts > ? AND merged_ts <= ?"
                        " ORDER BY merged_ts, outcome_id",
                        (_utc(now - OUTCOME_RETENTION), _utc(now)),
                    )
                ],
                [
                    dict(row)
                    for row in db.execute(
                        "SELECT * FROM waste_events WHERE ts_utc > ? AND ts_utc <= ?"
                        " ORDER BY ts_utc, event_id",
                        (_utc(now - dt.timedelta(days=120)), _utc(now)),
                    )
                ],
                self._interventions(db),
                [
                    json.loads(row["summary"])
                    for row in db.execute(
                        "SELECT summary FROM quality_reports WHERE generated_utc <= ?"
                        " ORDER BY repo_slug",
                        (_utc(now),),
                    )
                ],
            )

    def _check_path(self) -> None:
        # Check every component and each SQLite sidecar before opening an
        # operator-configured path. The state directory is owned by the Fleet service.
        for parent in reversed(self.path.parents):
            if not stat.S_ISDIR(parent.lstat().st_mode):
                raise ValueError(f"unsafe Fleet outcomes directory: {parent}")
        for path in (
            self.path,
            *(
                self.path.with_name(self.path.name + suffix)
                for suffix in ("-wal", "-shm", "-journal")
            ),
        ):
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(mode):
                raise ValueError(f"unsafe Fleet outcomes database file: {path}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self._check_path()
        uri = f"{self.path.as_uri()}?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    def upsert_outcomes(self, rows: Iterable[Row], *, now: dt.datetime | None = None) -> None:
        observed = _utc(_now(now))
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            affected = self._write_outcomes(db, rows, observed)
            self._refresh_convoy_merges(db, affected, observed)

    @staticmethod
    def _outcome_convoys(db: sqlite3.Connection, outcome_ids: set[str]) -> set[ConvoyKey]:
        return {
            (row["repo_slug"], row["convoy_id"])
            for ids in batched(outcome_ids, 500)
            for row in db.execute(
                "SELECT DISTINCT repo_slug, convoy_id FROM outcomes "
                f"WHERE outcome_id IN ({', '.join('?' for _ in ids)}) AND convoy_id IS NOT NULL",
                ids,
            )
        }

    def _write_outcomes(
        self, db: sqlite3.Connection, rows: Iterable[Row], observed: str
    ) -> set[ConvoyKey]:
        stages = []
        observed_rows = []
        outcome_ids = set()
        for row in rows:
            if not isinstance(row.get("repo_slug"), str) or not row["repo_slug"]:
                raise ValueError("missing outcomes repo_slug")
            if isinstance(outcome_id := row.get("outcome_id"), str):
                outcome_ids.add(outcome_id)
            merged = _instant(row.get("merged_ts"))
            source = "github" if row.get("merged_ts_source") == "github" else "workspace"
            observed_rows.append(
                {**row, "first_seen_utc": observed, "merged_ts_source": source if merged else None}
            )
            raw_stages = row.get("stage_timings")
            if isinstance(raw_stages, (list, tuple)):
                stages.extend(
                    {**stage, "outcome_id": row.get("outcome_id")}
                    for stage in raw_stages
                    if isinstance(stage, Mapping)
                    and stage.get("source") in ("exact", "timeline", "coarse")
                    and isinstance(stage.get("stage_name"), str)
                    and stage["stage_name"]
                )
        # Read persisted membership on both sides of the upsert. Updates can
        # omit the convoy ID or move an outcome to a different convoy.
        affected = self._outcome_convoys(db, outcome_ids)
        # Existing timestamps with unknown provenance can include GitHub evidence from v1.
        _upsert(
            db,
            "outcomes",
            observed_rows,
            keep=("first_seen_utc", "merged_ts", "merged_ts_source"),
            merge_update="""
                (merged_ts, merged_ts_source) = (
                    SELECT CASE WHEN replace_merge THEN excluded.merged_ts
                            ELSE outcomes.merged_ts END,
                        CASE WHEN replace_merge THEN excluded.merged_ts_source
                            ELSE outcomes.merged_ts_source END
                    FROM (SELECT excluded.merged_ts_source = 'github' OR outcomes.merged_ts IS NULL
                          OR outcomes.merged_ts_source = 'workspace' AS replace_merge)
                )
            """,
        )
        _upsert(db, "stage_timings", stages)
        return affected | self._outcome_convoys(db, outcome_ids)

    def matured_cohort(
        self,
        maturity_days: int,
        *,
        now: dt.datetime | None = None,
        repo_slug: str | None = None,
        cohort: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return merges at least maturity_days old, including the cutoff."""
        if maturity_days < 0:
            raise ValueError("maturity_days must be nonnegative")
        with self._connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    """
                    SELECT * FROM outcomes WHERE merged_ts <= ?
                        AND repo_slug = COALESCE(?, repo_slug)
                        AND (? IS NULL OR cohort = ?)
                    ORDER BY merged_ts DESC, outcome_id
                    """,
                    (_utc(_now(now) - dt.timedelta(days=maturity_days)), repo_slug, cohort, cohort),
                )
            ]

    def rolling_aggregates(
        self, *, now: dt.datetime | None = None, repo_slug: str | None = None
    ) -> dict[int, list[dict[str, Any]]]:
        """Summarize recent merges by repository and cohort, with 7d/30d quality maturity."""
        now = _now(now)
        with self._connect() as db:
            db.execute("BEGIN")
            return {
                days: [
                    dict(row)
                    for row in db.execute(
                        """
                        SELECT repo_slug, cohort, COUNT(*) AS merged_n,
                            SUM(outcome_points) AS outcome_points,
                            SUM(c_llm_usd) AS c_llm_usd, SUM(c_ci_usd) AS c_ci_usd,
                            SUM(c_infra_usd) AS c_infra_usd, SUM(h_proxy_min) AS h_proxy_min,
                            AVG(rework_passes) AS mean_rework_passes,
                            COUNT(CASE WHEN merged_ts <= :mature7 THEN 1 END) AS matured_7d_n,
                            COUNT(CASE WHEN merged_ts <= :mature30 THEN 1 END) AS matured_30d_n,
                            AVG(CASE WHEN merged_ts <= :mature7
                                THEN survived_7d END) AS survival_7d,
                            AVG(CASE WHEN merged_ts <= :mature30
                                THEN survived_30d END) AS survival_30d,
                            AVG(CASE WHEN merged_ts <= :mature30 THEN cfr_flag_30d END) AS cfr_30d,
                            AVG(CASE WHEN merged_ts <= :mature30
                                THEN unplanned_line_survival_30d END) AS line_survival_30d
                        FROM outcomes
                        WHERE merged_ts BETWEEN :start AND :end
                            AND repo_slug = COALESCE(:repo, repo_slug)
                        GROUP BY repo_slug, cohort
                        ORDER BY repo_slug, cohort
                        """,
                        {
                            "mature7": _utc(now - dt.timedelta(days=7)),
                            "mature30": _utc(now - dt.timedelta(days=30)),
                            "start": _utc(now - dt.timedelta(days=days)),
                            "end": _utc(now),
                            "repo": repo_slug,
                        },
                    )
                ]
                for days in ROLLING_WINDOWS
            }

    def capacity_samples(
        self, *, workspace_slug: str | None = None, since: dt.datetime | None = None
    ) -> list[dict[str, Any]]:
        """Read stored capacity, including samples taken before a workspace stopped."""
        with self._connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    """
                    SELECT * FROM capacity_samples WHERE ts_utc >= ?
                        AND workspace_slug = COALESCE(?, workspace_slug)
                    ORDER BY ts_utc, workspace_slug
                    """,
                    (_utc(_now(since)) if since is not None else "", workspace_slug),
                )
            ]

    def record_sample(self, sample: FleetSample, *, now: dt.datetime | None = None) -> None:
        """Atomically write one sampler pass, including outcomes used by forecasts."""
        now = _now(now)
        observed = _utc(now)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            affected = self._write_outcomes(db, sample.outcomes, observed)
            _upsert(
                db, "capacity_samples", ({**row, "ts_utc": observed} for row in sample.capacity)
            )
            _upsert(db, "waste_events", sample.waste_events)
            _upsert(
                db,
                "interventions",
                (
                    {**{key: row.get(key) for key in INTERVENTION_FIELDS}, "verdict": "PENDING"}
                    for row in sample.interventions
                ),
                keep=(*_INTERVENTION_IDENTITY, "verdict"),
            )
            for convoy in sample.convoys:
                self._write_forecast(db, convoy, now)
            self._refresh_convoy_merges(db, affected, observed)

    @staticmethod
    def _write_intervention_results(
        db: sqlite3.Connection, results: Iterable[Row], now: dt.datetime
    ) -> None:
        observed = _utc(now)
        assignments = ", ".join(f"{key} = ?" for key in _INTERVENTION_VERDICT)
        for row in results:
            if row["verdict"] == "PENDING" or row.get("_archived"):
                continue
            _upsert(
                db,
                "interventions",
                [{key: row.get(key) for key in INTERVENTION_FIELDS}],
                keep=_INTERVENTION_IDENTITY,
            )
            db.execute(
                f"UPDATE interventions SET {assignments}, roi_evaluated_ts = ?, roi_result = ?"
                " WHERE intervention_id = ?"
                " AND (roi_evaluated_ts IS NULL OR roi_evaluated_ts <= ?)",
                (
                    *(row[key] for key in _INTERVENTION_VERDICT),
                    observed,
                    json.dumps(row, allow_nan=False),
                    row["intervention_id"],
                    observed,
                ),
            )

    def record_intervention_results(self, results: Iterable[Row], *, now: dt.datetime) -> None:
        """Checkpoint mature comparisons while all of their evidence is still retained."""
        cutoff = now - OUTCOME_RETENTION
        complete = [
            row
            for row in results
            if row["verdict"] != "PENDING"
            and not row.get("_archived")
            and (at := _instant(row.get("deployed_ts"))) is not None
            and at - dt.timedelta(days=row["window_days"]) > cutoff
        ]
        if complete:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self._write_intervention_results(db, complete, now)

    def upsert_convoy_forecasts(
        self, rows: Iterable[Row], *, now: dt.datetime | None = None
    ) -> None:
        now = _now(now)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for convoy in rows:
                self._write_forecast(db, convoy, now)

    @staticmethod
    def _latest_convoy_snapshot(db: sqlite3.Connection, key: ConvoyKey) -> sqlite3.Row | None:
        return db.execute(
            """
            SELECT actual_completion_utc, completion_source, observed_completion_utc,
                observed_utc, shipped, total, remaining_pts FROM convoy_forecasts
            WHERE repo_slug = ? AND convoy_id = ?
            ORDER BY snapshot_date DESC LIMIT 1
            """,
            key,
        ).fetchone()

    @staticmethod
    def _inferred_convoy_completion(
        db: sqlite3.Connection, key: ConvoyKey, observed: str, transition: str | None
    ) -> tuple[str | None, int]:
        merged = db.execute(
            """
            SELECT MAX(merged_ts) FROM outcomes
            WHERE repo_slug = ? AND convoy_id = ? AND merged_ts <= ?
            """,
            (*key, observed),
        ).fetchone()[0]
        if merged is not None:
            return merged, 2
        return transition, 1 if transition is not None else 0

    @staticmethod
    def _set_convoy_completion(
        db: sqlite3.Connection, key: ConvoyKey, actual: str | None, source: int
    ) -> None:
        db.execute(
            """
            UPDATE convoy_forecasts SET actual_completion_utc = ?, completion_source = ?
            WHERE repo_slug = ? AND convoy_id = ?
            """,
            (actual, source, *key),
        )

    def _refresh_convoy_merges(
        self, db: sqlite3.Connection, keys: set[ConvoyKey], observed: str
    ) -> None:
        for key in keys:
            known = self._latest_convoy_snapshot(db, key)
            if (
                known is None
                or known["completion_source"] == 3
                or (known["remaining_pts"] or 0) > 0
            ):
                continue
            shipped, total = known["shipped"], known["total"]
            complete = total is not None and total > 0 and shipped is not None and shipped >= total
            if not complete and known["completion_source"] != 2:
                continue
            actual, source = self._inferred_convoy_completion(
                db, key, max(observed, known["observed_utc"]), known["observed_completion_utc"]
            )
            if (actual, source) != (known["actual_completion_utc"], known["completion_source"]):
                self._set_convoy_completion(db, key, actual, source)

    def _write_forecast(self, db: sqlite3.Connection, convoy: Row, now: dt.datetime) -> None:
        repo, convoy_id = convoy.get("repo_slug"), convoy.get("convoy_id")
        if not isinstance(repo, str) or not repo or not isinstance(convoy_id, str) or not convoy_id:
            raise ValueError("missing forecast repository or convoy ID")
        key = (repo, convoy_id)
        observed = _utc(now)
        shipped, total = convoy_progress(convoy)
        planned = _count(convoy.get("planned_original"))
        descoped = _count(convoy.get("descoped"))
        added = _count(convoy.get("added_creep"))
        remaining_pts = _sqlite_value("remaining_pts", "REAL", convoy.get("remaining_pts"))
        unfinished = (shipped is not None and total is not None and shipped < total) or (
            isinstance(remaining_pts, float) and remaining_pts > 0
        )
        complete = total is not None and total > 0 and shipped is not None and shipped >= total
        known = self._latest_convoy_snapshot(db, key)
        previous_completion = (
            (known["actual_completion_utc"], known["completion_source"]) if known else (None, 0)
        )
        actual, source = previous_completion
        transition = known["observed_completion_utc"] if known else None
        # Backfilled snapshots must not replace completion learned from newer observations.
        if known is None or observed >= known["observed_utc"]:
            if unfinished:
                transition = None
                actual, source = None, 0
            elif complete and transition is None:
                # Save the transition even when merge evidence supplies the actual time.
                previous = db.execute(
                    """
                    SELECT shipped < total OR remaining_pts > 0 FROM convoy_forecasts
                    WHERE repo_slug = ? AND convoy_id = ? AND observed_utc < ?
                        AND ((total > 0 AND shipped IS NOT NULL) OR remaining_pts > 0)
                    ORDER BY snapshot_date DESC LIMIT 1
                    """,
                    (*key, observed),
                ).fetchone()
                if previous is not None and previous[0]:
                    transition = observed
            if (explicit := convoy_completion(convoy, now)) is not None:
                actual, source = _utc(explicit), 3
            elif complete and not unfinished and source != 3:
                actual, source = self._inferred_convoy_completion(db, key, observed, transition)

        eta = convoy_eta(convoy)
        forecast = _utc(eta) if eta is not None else None
        # With indivisible work, the first whole count at or above 25% is the milestone.
        progress = 4 * shipped - total if shipped is not None and total else None
        past_quarter = complete or (progress is not None and progress > 3)
        milestone = None
        if (
            forecast is not None
            and (actual is None or observed < actual)
            and progress is not None
            and 0 <= progress <= 3
            and not past_quarter
            and db.execute(
                """
                SELECT (:exact OR EXISTS (
                    SELECT 1 FROM convoy_forecasts
                    WHERE repo_slug = :repo AND convoy_id = :convoy AND below_25pct_utc < :observed
                )) AND NOT EXISTS (
                    SELECT 1 FROM convoy_forecasts
                    WHERE repo_slug = :repo AND convoy_id = :convoy
                        AND (forecast_at_25pct_utc IS NOT NULL OR past_25pct_utc <= :observed)
                )
                """,
                {"repo": repo, "convoy": convoy_id, "observed": observed, "exact": progress == 0},
            ).fetchone()[0]
        ):
            milestone = forecast
        db.execute(
            """
            INSERT INTO convoy_forecasts (
                repo_slug, convoy_id, snapshot_date, planned_original, descoped, added_creep,
                shipped, remaining_pts, predicted_completion_utc, actual_completion_utc,
                total, observed_utc, forecast_at_25pct_utc, forecast_at_25pct_observed_utc,
                completion_source, below_25pct_utc, past_25pct_utc, observed_completion_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (repo_slug, convoy_id, snapshot_date) DO UPDATE SET
                planned_original = excluded.planned_original, descoped = excluded.descoped,
                added_creep = excluded.added_creep, shipped = excluded.shipped,
                remaining_pts = excluded.remaining_pts,
                predicted_completion_utc = excluded.predicted_completion_utc,
                total = excluded.total, observed_utc = excluded.observed_utc,
                observed_completion_utc = excluded.observed_completion_utc,
                forecast_at_25pct_utc = COALESCE(
                    convoy_forecasts.forecast_at_25pct_utc, excluded.forecast_at_25pct_utc
                ),
                forecast_at_25pct_observed_utc = COALESCE(
                    convoy_forecasts.forecast_at_25pct_observed_utc,
                    excluded.forecast_at_25pct_observed_utc
                ),
                below_25pct_utc = COALESCE(
                    convoy_forecasts.below_25pct_utc, excluded.below_25pct_utc
                ),
                past_25pct_utc = COALESCE(
                    convoy_forecasts.past_25pct_utc, excluded.past_25pct_utc
                )
            WHERE excluded.observed_utc >= convoy_forecasts.observed_utc
            """,
            (
                *key,
                now.date().isoformat(),
                planned,
                descoped,
                added,
                shipped,
                remaining_pts,
                forecast,
                actual,
                total,
                observed,
                milestone,
                observed if milestone is not None else None,
                source,
                observed if progress is not None and progress < 0 else None,
                observed if past_quarter else None,
                transition,
            ),
        )
        if (actual, source) != previous_completion:
            self._set_convoy_completion(db, key, actual, source)

    def forecast_snapshots(self, repo_slug: str, convoy_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    """
                    SELECT * FROM convoy_forecasts
                    WHERE repo_slug = ? AND convoy_id = ? ORDER BY snapshot_date
                    """,
                    (repo_slug, convoy_id),
                )
            ]

    def forecast_mape(self, repo_slug: str, convoy_id: str) -> float | None:
        """Absolute ETA error divided by the actual time remaining at the milestone."""
        with self._connect() as db:
            row = db.execute(
                """
                SELECT actual_completion_utc, forecast_at_25pct_utc,
                    forecast_at_25pct_observed_utc FROM convoy_forecasts
                WHERE repo_slug = ? AND convoy_id = ?
                    AND forecast_at_25pct_observed_utc IS NOT NULL
                    AND actual_completion_utc IS NOT NULL
                ORDER BY snapshot_date LIMIT 1
                """,
                (repo_slug, convoy_id),
            ).fetchone()
        if row is None:
            return None
        actual, forecast, observed = (dt.datetime.fromisoformat(value) for value in row)
        remaining = (actual - observed).total_seconds()
        return abs((actual - forecast).total_seconds()) / remaining if remaining > 0 else None

    def prune(self, *, now: dt.datetime | None = None) -> tuple[int, int]:
        """Delete expired outcomes and capacity history in one transaction."""
        now = _now(now)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._checkpoint_interventions(db, now)
            outcomes = db.execute(
                """
                DELETE FROM outcomes
                WHERE COALESCE(merged_ts, released_ts, created_ts, first_seen_utc) < ?
                """,
                (_utc(now - OUTCOME_RETENTION),),
            ).rowcount
            capacity = db.execute(
                "DELETE FROM capacity_samples WHERE ts_utc < ?", (_utc(now - CAPACITY_RETENTION),)
            ).rowcount
            db.execute(
                "DELETE FROM waste_events WHERE ts_utc < ?", (_utc(now - OUTCOME_RETENTION),)
            )
        return outcomes, capacity

    def _checkpoint_interventions(self, db: sqlite3.Connection, now: dt.datetime) -> None:
        from factory_dashboard.outcomes_roi import ROI_WINDOW_DAYS, evaluate_interventions

        cutoff = now - OUTCOME_RETENTION
        window = dt.timedelta(days=ROI_WINDOW_DAYS)
        registry = self._interventions(db)
        candidates: dict[str, dt.datetime] = {}
        for row in registry:
            if (deployed := _instant(row["deployed_ts"])) is None:
                continue
            checkpoint = row["roi_result"]
            span = dt.timedelta(days=checkpoint["window_days"]) if checkpoint else window
            start = deployed - span
            evaluated = _instant(row["roi_evaluated_ts"])
            # Reads checkpoint intact windows. Once pruning checkpoints a window
            # at its retention boundary, later runs must keep that verdict.
            if start <= cutoff and (evaluated is None or evaluated - OUTCOME_RETENTION < start):
                candidates[row["intervention_id"]] = deployed
        if not candidates:
            return
        rows = [
            dict(row)
            for row in db.execute(
                "SELECT * FROM outcomes WHERE merged_ts >= ? AND merged_ts <= ?"
                " ORDER BY merged_ts, outcome_id",
                (_utc(min(candidates.values()) - window), _utc(now)),
            )
        ]
        results = evaluate_interventions(
            registry,
            rows,
            now,
            human_rate=self.human_rate,
            intervention_ids=candidates.keys(),
        )
        self._write_intervention_results(db, results, now)

    def maintain(self, *, now: dt.datetime | None = None) -> None:
        """Prune daily and compact only after substantial space has been freed."""
        self.prune(now=now)
        with self._connect() as db:
            db.execute("PRAGMA wal_checkpoint(PASSIVE)")
            free = db.execute("PRAGMA freelist_count").fetchone()[0]
            pages = db.execute("PRAGMA page_count").fetchone()[0]
            if free >= 256 and free * 10 >= pages:
                db.execute("VACUUM")
                db.execute("PRAGMA wal_checkpoint(PASSIVE)")


class CapacitySampler(threading.Thread):
    """Collect immediately, then every minute, in a worker independent of HTTP."""

    def __init__(
        self,
        store: FleetOutcomeStore,
        collect: Callable[[threading.Event], FleetSample],
        shutdown_event: threading.Event,
    ) -> None:
        super().__init__(name="fleet-capacity", daemon=True)
        self.store = store
        self.collect = collect
        self.shutdown_event = shutdown_event

    def run(self) -> None:
        maintained: dt.date | None = None
        while not self.shutdown_event.is_set():
            started = time.monotonic()
            try:
                sample = self.collect(self.shutdown_event)
                if self.shutdown_event.is_set():
                    return
                now = dt.datetime.now(dt.UTC)
                self.store.record_sample(sample, now=now)
            except Exception as exc:
                # Collection and SQLite I/O are retried on the next tick.
                logger.warning("Fleet warehouse sample failed (%s)", type(exc).__name__)
            if self.shutdown_event.is_set():
                return
            now = dt.datetime.now(dt.UTC)
            if maintained != now.date():
                try:
                    self.store.maintain(now=now)
                    maintained = now.date()
                except (sqlite3.Error, OSError, ValueError) as exc:
                    logger.warning("Fleet warehouse maintenance failed (%s)", type(exc).__name__)
            self.shutdown_event.wait(max(0.0, SAMPLE_INTERVAL_S - (time.monotonic() - started)))
