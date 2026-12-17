"""Warehouse transactions, retention, UTC boundaries, and sampler lifecycle."""

from __future__ import annotations

import datetime as dt
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from factory_dashboard import fleet_store
from factory_dashboard.fleet_store import CapacitySampler, FleetOutcomeStore, FleetSample

NOW = dt.datetime(2026, 12, 17, 10, tzinfo=dt.UTC)
DAY = dt.timedelta(days=1)
HOUR = dt.timedelta(hours=1)
REPO = "owner/project"


@pytest.fixture
def store(tmp_path: Path) -> FleetOutcomeStore:
    return FleetOutcomeStore(tmp_path / "warehouse.sqlite3")


def test_schema_version_and_wal_are_persistent(store: FleetOutcomeStore) -> None:
    reopened = FleetOutcomeStore(store.path)
    with closing(sqlite3.connect(reopened.path)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("SELECT version FROM schema_version").fetchall() == [(6,)]
        assert set(db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")) == {
            ("schema_version",),
            ("outcomes",),
            ("stage_timings",),
            ("failure_attributions",),
            ("capacity_samples",),
            ("convoy_forecasts",),
            ("governance_audits",),
            ("interventions",),
            ("effort_calibrations",),
            ("waste_events",),
            ("quality_reports",),
        }
        db.execute("INSERT INTO schema_version VALUES (7)")
        db.commit()
    assert store.path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(ValueError, match="unsupported.*7"):
        FleetOutcomeStore(store.path)


def test_governance_intervention_and_effort_rows_survive_reopen(store: FleetOutcomeStore) -> None:
    timestamp = NOW.isoformat()
    audit = (timestamp, REPO, 5, 0)
    intervention = ("retry-budget", timestamp, REPO, "PENDING")
    calibration = (REPO, "fd-123", "M", 1.5, timestamp)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(
            "INSERT INTO governance_audits (ts_utc, repo_slug, runson_jobs_ok, runson_jobs_bad) "
            "VALUES (?, ?, ?, ?)",
            audit,
        )
        db.execute(
            "INSERT INTO interventions (intervention_id, deployed_ts, repo_scope, verdict) "
            "VALUES (?, ?, ?, ?)",
            intervention,
        )
        db.execute(
            "INSERT INTO effort_calibrations "
            "(repo_slug, bead_id, predicted_tier, operator_hours, calibrated_ts) "
            "VALUES (?, ?, ?, ?, ?)",
            calibration,
        )

    reopened = FleetOutcomeStore(store.path)
    with closing(sqlite3.connect(reopened.path)) as db:
        assert db.execute(
            "SELECT ts_utc, repo_slug, runson_jobs_ok, runson_jobs_bad FROM governance_audits"
        ).fetchall() == [audit]
        assert db.execute(
            "SELECT intervention_id, deployed_ts, repo_scope, verdict FROM interventions"
        ).fetchall() == [intervention]
        assert db.execute(
            "SELECT repo_slug, bead_id, predicted_tier, operator_hours, calibrated_ts "
            "FROM effort_calibrations"
        ).fetchall() == [calibration]


@pytest.mark.parametrize("suffix", ["", "-journal", "-wal", "-shm"])
def test_rejects_linked_database_and_sidecars(tmp_path: Path, suffix: str) -> None:
    db = tmp_path / "fleet.db"
    victim = tmp_path / "victim"
    # A broken link is unsafe too.
    db.with_name(db.name + suffix).symlink_to(victim)
    with pytest.raises(ValueError, match="unsafe.*file"):
        FleetOutcomeStore(db)
    assert not victim.exists()


def test_rejects_linked_parent_and_rechecks_path(store: FleetOutcomeStore) -> None:
    root = store.path.parent
    real = root / "real"
    real.mkdir()
    link = root / "linked"
    link.symlink_to(real, target_is_directory=True)
    (real / "nested").mkdir()
    with pytest.raises(ValueError, match="unsafe.*directory"):
        FleetOutcomeStore(link / "nested" / "fleet.db")
    wal = store.path.with_name(store.path.name + "-wal")
    wal.symlink_to(real / "victim")
    with pytest.raises(ValueError, match="unsafe.*file"):
        store.capacity_samples()


def test_matured_cohorts_and_rolling_aggregates_use_utc_and_ignore_unmerged(
    store: FleetOutcomeStore,
) -> None:
    cutoff = NOW - 30 * DAY
    tz = dt.timezone(dt.timedelta(hours=5, minutes=30))
    rows = [
        {
            "outcome_id": str(index),
            "repo_slug": REPO,
            "cohort": "agent_gc",
            "merged_ts": timestamp,
            "c_llm_usd": 10,
            "outcome_points": 2,
            "survived_7d": True,
            "survived_30d": survived,
            "cfr_flag_30d": not survived,
        }
        for index, (timestamp, survived) in enumerate(
            [
                (cutoff.astimezone(tz).isoformat(), True),
                (cutoff + dt.timedelta(microseconds=1), False),
                (NOW - DAY, False),
                (NOW + DAY, False),
                (NOW - 60 * DAY, False),
                ("bad timestamp", False),
            ]
        )
    ]
    store.upsert_outcomes(rows, now=NOW)
    store.upsert_outcomes(
        [{"outcome_id": "0", "repo_slug": REPO, "invest_bucket": "feature"}], now=NOW + DAY
    )
    matured = store.matured_cohort(30, now=NOW, repo_slug=REPO, cohort="agent_gc")
    assert [row["outcome_id"] for row in matured] == ["0", "4"]
    assert matured[0]["first_seen_utc"].startswith("2026-12-17")
    assert matured[0]["invest_bucket"] == "feature"
    assert store.matured_cohort(30, now=NOW, cohort="human") == []
    with pytest.raises(ValueError, match="nonnegative"):
        store.matured_cohort(-1, now=NOW)

    windows = store.rolling_aggregates(now=NOW, repo_slug=REPO)
    assert {days: rows[0]["merged_n"] for days, rows in windows.items()} == {14: 1, 30: 3, 90: 4}
    assert windows[30][0]["matured_30d_n"] == 1
    assert windows[30][0]["survival_30d"] == 1
    assert windows[90][0]["cfr_30d"] == 0.5
    assert windows[90][0]["c_llm_usd"] == 40
    assert windows[90][0]["outcome_points"] == 8
    assert windows[90][0]["c_ci_usd"] is None


def test_writes_are_atomic_and_stage_data_survives_sparse_updates(store: FleetOutcomeStore) -> None:
    row = {
        "repo_slug": REPO,
        "outcome_id": "one",
        "merged_ts": NOW - DAY,
        "c_ci_usd": float("nan"),
        "gate_flags": ["gate", 1],
        "stage_timings": [
            {"stage_name": "build", "source": "exact", "duration_s": 12},
            {"stage_name": "build", "source": "partial", "duration_s": 18},
            {"stage_name": "", "source": "coarse", "duration_s": 26},
        ],
    }
    capacity = {"workspace_slug": "alpha", "workers_busy": 1}
    with pytest.raises(ValueError, match="forecast"):
        store.record_sample(FleetSample((capacity,), (row,), ({},)), now=NOW)
    assert store.capacity_samples() == []
    assert store.matured_cohort(0, now=NOW) == []

    store.record_sample(FleetSample((capacity,), (row,)), now=NOW)
    store.record_sample(FleetSample(({**capacity, "workers_busy": 2},), (row,)), now=NOW)
    assert [row["workers_busy"] for row in store.capacity_samples(workspace_slug="alpha")] == [2]
    assert store.capacity_samples(since=NOW + HOUR) == []
    with pytest.raises(ValueError, match="outcomes repo_slug"):
        store.upsert_outcomes([row, {"outcome_id": "bad"}], now=NOW)
    outcome = store.matured_cohort(0, now=NOW)[0]
    assert outcome["gate_flags"] == '["gate"]'
    assert outcome["c_ci_usd"] is None
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("SELECT stage_name, duration_s FROM stage_timings").fetchall() == [
            ("build", 12.0)
        ]


def test_reclassifying_an_outcome_clears_incompatible_autonomy_subtypes(
    store: FleetOutcomeStore,
) -> None:
    outcome = {"repo_slug": REPO, "outcome_id": "one"}
    store.record_sample(
        FleetSample(
            outcomes=(
                {
                    **outcome,
                    "cohort": "agent_gc",
                    "merged_ts": NOW - 30 * DAY,
                    "autonomy_level": "L2",
                    "l2_subtype": "L2-retry",
                },
            ),
        ),
        now=NOW,
    )
    store.record_sample(
        FleetSample(
            outcomes=(
                {**outcome, "autonomy_level": "L3", "l2_subtype": "", "l3_subtype": "L3-merge"},
            ),
        ),
        now=NOW + HOUR,
    )
    store.upsert_outcomes([{**outcome, "autonomy_level": "L3"}], now=NOW + 2 * HOUR)
    (row,) = store.matured_cohort(30, now=NOW + 2 * HOUR)
    assert (row["autonomy_level"], row["l2_subtype"], row["l3_subtype"]) == ("L3", None, "L3-merge")
    assert row["cohort"] == "agent_gc"

    store.upsert_outcomes([{**outcome, "autonomy_level": "L4"}], now=NOW + 3 * HOUR)
    (row,) = store.matured_cohort(30, now=NOW + 3 * HOUR)
    assert (row["autonomy_level"], row["l2_subtype"], row["l3_subtype"]) == ("L4", None, None)


def test_prune_cascades_and_preserves_exact_retention_boundaries(store: FleetOutcomeStore) -> None:
    old = {
        "outcome_id": "expired",
        "repo_slug": REPO,
        "merged_ts": NOW - 366 * DAY,
        "stage_timings": [{"stage_name": "build", "source": "exact", "duration_s": 12}],
    }
    store.upsert_outcomes(
        [
            old,
            {**old, "outcome_id": "boundary", "merged_ts": NOW - 365 * DAY},
            {"outcome_id": "timestamp_unknown", "repo_slug": REPO},
        ],
        now=NOW - 366 * DAY,
    )
    sample = FleetSample(capacity=({"workspace_slug": "alpha"},))
    for days in (91, 90, 1):
        store.record_sample(sample, now=NOW - days * DAY)
    with closing(sqlite3.connect(store.path)) as db:
        db.execute(
            "INSERT INTO failure_attributions (id, repo_slug, originating_outcome_id)"
            " VALUES ('failure', ?, 'expired')",
            (REPO,),
        )
        db.commit()
    assert store.prune(now=NOW) == (2, 1)
    assert [row["outcome_id"] for row in store.matured_cohort(30, now=NOW)] == ["boundary"]
    assert len(store.capacity_samples()) == 2
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("SELECT outcome_id FROM stage_timings").fetchall() == [("boundary",)]
        assert db.execute("SELECT id FROM failure_attributions").fetchall() == []
    store.maintain(now=NOW)
    assert store.prune(now=NOW) == (0, 0)


def test_maintenance_compacts_reclaimed_space(store: FleetOutcomeStore) -> None:
    store.upsert_outcomes(
        [{"outcome_id": "large", "repo_slug": REPO, "bead_id": "x" * (2 * 1024**2)}],
        now=NOW - 366 * DAY,
    )
    size = store.path.stat().st_size
    store.maintain(now=NOW)
    assert store.path.stat().st_size < size / 2


def _convoy(*, shipped: int = 1, **evidence: object) -> dict[str, object]:
    return {
        "repo_slug": REPO,
        "convoy_id": "wave",
        "planned_original": 4,
        "shipped": shipped,
        **evidence,
    }


@pytest.mark.parametrize("field", ["completed_ts", "closed_ts"])
def test_forecast_error_uses_first_quarter_eta_and_explicit_completion(
    store: FleetOutcomeStore, field: str
) -> None:
    eta = NOW + 7 * DAY
    actual = NOW + 6 * DAY
    store.upsert_convoy_forecasts([_convoy(shipped=0, eta_utc=NOW + 30 * DAY)], now=NOW - DAY)
    store.upsert_convoy_forecasts([_convoy(eta_utc=eta)], now=NOW)
    store.upsert_convoy_forecasts([_convoy(shipped=2, eta_utc=NOW + 3 * DAY)], now=NOW + HOUR)
    store.upsert_convoy_forecasts([_convoy(shipped=3, eta_utc=NOW + 5 * DAY)], now=NOW + DAY)
    assert store.forecast_mape(REPO, "wave") is None
    done = _convoy(shipped=3, **{field: actual})
    store.upsert_convoy_forecasts([done], now=NOW + 7 * DAY)
    assert store.forecast_mape(REPO, "wave") == pytest.approx(1 / 6)
    history = store.forecast_snapshots(REPO, "wave")
    assert len(history) == 4
    assert history[1]["shipped"] == 2
    assert dt.datetime.fromisoformat(history[1]["forecast_at_25pct_utc"]) == eta
    assert dt.datetime.fromisoformat(history[1]["forecast_at_25pct_observed_utc"]) == NOW
    assert dt.datetime.fromisoformat(history[1]["observed_utc"]) == NOW + HOUR
    assert history[2]["forecast_at_25pct_utc"] is None
    assert history[2]["forecast_at_25pct_observed_utc"] is None
    assert dt.datetime.fromisoformat(history[1]["actual_completion_utc"]) == actual


@pytest.mark.parametrize("field", ["completed_ts", "closed_ts"])
@pytest.mark.parametrize(
    ("total", "remaining_pts"), [(6, None), (4, 1.5)], ids=["unshipped-work", "remaining-points"]
)
def test_forecast_updates_an_explicit_completion_after_correction_and_reclose(
    store: FleetOutcomeStore, field: str, total: int, remaining_pts: float | None
) -> None:
    eta = NOW + 4 * DAY
    store.record_sample(FleetSample(convoys=(_convoy(eta_utc=eta),)), now=NOW)
    initial = _convoy(shipped=4, **{field: eta})
    store.record_sample(FleetSample(convoys=(initial,)), now=eta)
    assert store.forecast_mape(REPO, "wave") == 0.0

    corrected = NOW + 6 * DAY
    store.record_sample(
        FleetSample(convoys=(_convoy(shipped=4, **{field: corrected}),)), now=corrected
    )
    assert store.forecast_mape(REPO, "wave") == pytest.approx(1 / 3)
    assert {row["actual_completion_utc"] for row in store.forecast_snapshots(REPO, "wave")} == {
        corrected.isoformat(timespec="microseconds")
    }

    reopened = _convoy(shipped=4, total=total, remaining_pts=remaining_pts)
    store.record_sample(FleetSample(convoys=(reopened,)), now=corrected - DAY)
    assert store.forecast_mape(REPO, "wave") == pytest.approx(1 / 3)

    store.record_sample(FleetSample(convoys=(reopened,)), now=corrected + DAY)
    assert store.forecast_mape(REPO, "wave") is None
    assert all(
        row["actual_completion_utc"] is None and row["completion_source"] == 0
        for row in store.forecast_snapshots(REPO, "wave")
    )
    partial = {"outcome_id": "partial", "repo_slug": REPO, "convoy_id": "wave"}
    store.upsert_outcomes([{**partial, "merged_ts": corrected + 2 * DAY}], now=corrected + 2 * DAY)
    assert store.forecast_mape(REPO, "wave") is None

    reclosed = NOW + 9 * DAY
    store.record_sample(
        FleetSample(convoys=(_convoy(shipped=total, total=total, **{field: reclosed}),)),
        now=reclosed,
    )
    # Late delivery of an older observation must not restore the old completion.
    store.record_sample(FleetSample(convoys=(initial,)), now=reclosed - DAY)
    assert store.forecast_mape(REPO, "wave") == pytest.approx(5 / 9)
    history = store.forecast_snapshots(REPO, "wave")
    assert {row["actual_completion_utc"] for row in history} == {
        reclosed.isoformat(timespec="microseconds")
    }
    assert history[-1]["observed_completion_utc"] == reclosed.isoformat(timespec="microseconds")


def test_forecast_uses_latest_merge_only_when_all_adjusted_convoy_work_ships(
    store: FleetOutcomeStore,
) -> None:
    base = {"repo_slug": REPO, "convoy_id": "wave"}
    store.upsert_convoy_forecasts([_convoy(shipped=0)], now=NOW - 2 * DAY)
    store.upsert_convoy_forecasts([_convoy(eta_utc=NOW + 2 * DAY)], now=NOW - DAY)
    store.record_sample(
        FleetSample(
            outcomes=(
                {**base, "outcome_id": "earlier", "merged_ts": NOW - DAY},
                {**base, "outcome_id": "latest", "merged_ts": NOW - HOUR},
                {**base, "outcome_id": "other-repo", "repo_slug": "other/repo", "merged_ts": NOW},
                {**base, "outcome_id": "other-convoy", "convoy_id": "other", "merged_ts": NOW},
            ),
            convoys=(_convoy(shipped=4, added_creep=2, descoped=1),),
        ),
        now=NOW,
    )
    assert store.forecast_mape(REPO, "wave") is None
    store.upsert_convoy_forecasts([_convoy(shipped=5, added_creep=2, descoped=1)], now=NOW + DAY)
    assert (
        dt.datetime.fromisoformat(
            store.forecast_snapshots(REPO, "wave")[-1]["actual_completion_utc"]
        )
        == NOW - HOUR
    )
    store.record_sample(
        FleetSample(
            outcomes=({**base, "outcome_id": "late-evidence", "merged_ts": NOW},),
        ),
        now=NOW + DAY + HOUR,
    )
    assert store.forecast_mape(REPO, "wave") == pytest.approx(2.0)


@pytest.mark.parametrize("correction_path", ["full_sample", "outcome_only", "sparse_upsert"])
@pytest.mark.parametrize("explicit", [False, True])
def test_forecast_recomputes_merge_completion_after_github_correction(
    store: FleetOutcomeStore, explicit: bool, correction_path: str
) -> None:
    eta = NOW + 4 * DAY
    outcome = {"repo_slug": REPO, "convoy_id": "wave", "merged_ts_source": "github"}
    older = {**outcome, "outcome_id": "older", "merged_ts": NOW + 3 * DAY}
    latest = {**outcome, "outcome_id": "latest", "merged_ts": eta}
    done = _convoy(shipped=4)
    store.record_sample(FleetSample(convoys=(_convoy(eta_utc=eta),)), now=NOW)
    store.record_sample(
        FleetSample(
            outcomes=(older, latest),
            convoys=({**done, "completed_ts": eta} if explicit else done,),
        ),
        now=eta,
    )
    assert store.forecast_mape(REPO, "wave") == 0.0

    correction = {**latest, "merged_ts": NOW + 2 * DAY}
    if correction_path == "sparse_upsert":
        del correction["convoy_id"]
        store.upsert_outcomes([correction], now=eta + DAY)
    else:
        store.record_sample(
            FleetSample(
                outcomes=(correction,),
                convoys=(done,) if correction_path == "full_sample" else (),
            ),
            now=eta + DAY,
        )
    actual = eta if explicit else NOW + 3 * DAY
    history = store.forecast_snapshots(REPO, "wave")
    assert len(history) == (3 if correction_path == "full_sample" else 2)
    assert all(dt.datetime.fromisoformat(row["actual_completion_utc"]) == actual for row in history)
    assert store.forecast_mape(REPO, "wave") == pytest.approx(0.0 if explicit else 1 / 3)

    store.record_sample(
        FleetSample(outcomes=({**latest, "merged_ts_source": "workspace"},)), now=eta + 2 * DAY
    )
    assert store.forecast_snapshots(REPO, "wave") == history


@pytest.mark.parametrize("with_transition", [False, True], ids=["first_seen_done", "transition"])
@pytest.mark.parametrize("move_path", ["full_sample", "outcome_only", "upsert"])
def test_forecast_drops_merge_completion_when_its_last_outcome_moves(
    store: FleetOutcomeStore, with_transition: bool, move_path: str
) -> None:
    eta = NOW + 4 * DAY
    done = _convoy(shipped=4)
    merged = {"outcome_id": "move", "repo_slug": REPO, "convoy_id": "wave", "merged_ts": eta}
    if with_transition:
        store.record_sample(FleetSample(convoys=(_convoy(eta_utc=eta),)), now=NOW)
    transition = eta + HOUR
    store.record_sample(FleetSample(outcomes=(merged,), convoys=(done,)), now=transition)
    store.record_sample(FleetSample(convoys=(done,)), now=transition + HOUR)
    assert {row["completion_source"] for row in store.forecast_snapshots(REPO, "wave")} == {2}

    store = FleetOutcomeStore(store.path)
    moved = {**merged, "convoy_id": "other"}
    if move_path == "upsert":
        store.upsert_outcomes([moved], now=eta + DAY)
    else:
        store.record_sample(
            FleetSample(outcomes=(moved,), convoys=(done,) if move_path == "full_sample" else ()),
            now=eta + DAY,
        )
    # Another complete observation must neither invent nor change the transition.
    store.record_sample(FleetSample(convoys=(done,)), now=eta + 2 * DAY)
    history = store.forecast_snapshots(REPO, "wave")
    expected = transition.isoformat(timespec="microseconds") if with_transition else None
    assert {row["actual_completion_utc"] for row in history} == {expected}
    assert {row["completion_source"] for row in history} == {int(with_transition)}
    expected_mape = pytest.approx(1 / 97) if with_transition else None
    assert store.forecast_mape(REPO, "wave") == expected_mape


@pytest.mark.parametrize("with_initial_merge", [False, True], ids=["observed", "merged"])
@pytest.mark.parametrize("with_convoy", [False, True], ids=["outcome_only", "full_sample"])
def test_forecast_clears_inferred_completion_until_reopened_convoy_ships(
    store: FleetOutcomeStore, with_initial_merge: bool, with_convoy: bool
) -> None:
    eta = NOW + 3 * DAY
    outcome = {"repo_slug": REPO, "convoy_id": "wave"}
    initial = {**outcome, "outcome_id": "initial", "merged_ts": eta}
    store.record_sample(FleetSample(convoys=(_convoy(eta_utc=eta),)), now=NOW)
    store.record_sample(
        FleetSample(
            outcomes=(initial,) if with_initial_merge else (), convoys=(_convoy(shipped=4),)
        ),
        now=eta,
    )
    assert store.forecast_mape(REPO, "wave") == 0.0

    store.record_sample(FleetSample(convoys=(_convoy(shipped=4, added_creep=2),)), now=eta + DAY)
    assert store.forecast_mape(REPO, "wave") is None
    partial_merge = eta + 3 * DAY
    store.record_sample(
        FleetSample(
            outcomes=({**outcome, "outcome_id": "partial", "merged_ts": partial_merge},),
            convoys=(_convoy(shipped=5, added_creep=2),) if with_convoy else (),
        ),
        now=partial_merge,
    )
    assert store.forecast_mape(REPO, "wave") is None
    history = store.forecast_snapshots(REPO, "wave")
    assert all(
        row["actual_completion_utc"] is None and row["completion_source"] == 0 for row in history
    )

    completed = eta + 4 * DAY
    store.record_sample(
        FleetSample(
            outcomes=({**outcome, "outcome_id": "final", "merged_ts": completed},),
            convoys=(_convoy(shipped=6, added_creep=2),),
        ),
        now=completed,
    )
    assert store.forecast_mape(REPO, "wave") == pytest.approx(4 / 7)
    assert all(
        dt.datetime.fromisoformat(row["actual_completion_utc"]) == completed
        for row in store.forecast_snapshots(REPO, "wave")
    )


def test_forecast_observes_a_completion_transition_across_database_reopens(
    store: FleetOutcomeStore,
) -> None:
    eta = NOW + HOUR
    done = _convoy(shipped=4, total=4)
    store.upsert_convoy_forecasts([_convoy(shipped=0)], now=NOW - 2 * HOUR)
    store.upsert_convoy_forecasts([_convoy(eta_utc=eta)], now=NOW - HOUR)
    store = FleetOutcomeStore(store.path)
    store.upsert_convoy_forecasts([done], now=NOW)
    store.upsert_convoy_forecasts([done], now=NOW + DAY)
    history = store.forecast_snapshots(REPO, "wave")
    assert len(history) == 2
    assert all(dt.datetime.fromisoformat(row["actual_completion_utc"]) == NOW for row in history)
    assert store.forecast_mape(REPO, "wave") == pytest.approx(1.0)

    explicit = NOW - HOUR / 2
    store.upsert_convoy_forecasts([{**done, "completed_ts": explicit}], now=NOW + 2 * DAY)
    assert (
        dt.datetime.fromisoformat(
            store.forecast_snapshots(REPO, "wave")[0]["actual_completion_utc"]
        )
        == explicit
    )
    assert store.forecast_mape(REPO, "wave") == pytest.approx(3.0)


@pytest.mark.parametrize("actual", [NOW, NOW - HOUR])
def test_forecast_mape_requires_positive_time_from_milestone_to_completion(
    store: FleetOutcomeStore, actual: dt.datetime
) -> None:
    store.upsert_convoy_forecasts([_convoy(shipped=0)], now=NOW - HOUR)
    store.upsert_convoy_forecasts([_convoy(eta_utc=NOW + DAY)], now=NOW)
    store.upsert_convoy_forecasts([_convoy(shipped=4, completed_ts=actual)], now=NOW + DAY)
    (snapshot, _) = store.forecast_snapshots(REPO, "wave")
    assert snapshot["actual_completion_utc"]
    assert snapshot["forecast_at_25pct_utc"]
    assert store.forecast_mape(REPO, "wave") is None


@pytest.mark.parametrize(("shipped", "total"), [(3, 4), (2, 5)])
def test_forecast_first_seen_past_quarter_has_no_mape(
    store: FleetOutcomeStore, shipped: int, total: int
) -> None:
    actual = NOW + DAY
    store.upsert_convoy_forecasts([_convoy(shipped=shipped, total=total, eta_utc=actual)], now=NOW)
    store.upsert_convoy_forecasts(
        [_convoy(shipped=total, total=total, completed_ts=actual)], now=actual
    )
    first, last = store.forecast_snapshots(REPO, "wave")
    assert first["predicted_completion_utc"] == last["actual_completion_utc"]
    assert first["forecast_at_25pct_utc"] is None
    assert store.forecast_mape(REPO, "wave") is None


def test_forecast_accepts_eta_when_first_seen_at_exactly_one_quarter(
    store: FleetOutcomeStore,
) -> None:
    actual = NOW + DAY
    store.upsert_convoy_forecasts([_convoy(eta_utc=actual)], now=NOW)
    store.upsert_convoy_forecasts([_convoy(shipped=4, completed_ts=actual)], now=actual)
    assert store.forecast_mape(REPO, "wave") == 0.0


@pytest.mark.parametrize("observe_quarter", [False, True])
def test_forecast_cannot_backfill_quarter_eta_after_progress_has_passed_it(
    store: FleetOutcomeStore, observe_quarter: bool
) -> None:
    actual = NOW + DAY
    store.upsert_convoy_forecasts([_convoy(shipped=0)], now=NOW - 2 * HOUR)
    if observe_quarter:
        store.upsert_convoy_forecasts([_convoy()], now=NOW - HOUR)
    store.upsert_convoy_forecasts([_convoy(shipped=3, eta_utc=actual)], now=NOW)
    store = FleetOutcomeStore(store.path)
    # A stale workspace report at quarter progress cannot reopen the milestone.
    store.upsert_convoy_forecasts([_convoy(eta_utc=actual)], now=NOW + HOUR)
    store.upsert_convoy_forecasts([_convoy(shipped=4, completed_ts=actual)], now=actual)
    history = store.forecast_snapshots(REPO, "wave")
    assert all(row["forecast_at_25pct_utc"] is None for row in history)
    assert store.forecast_mape(REPO, "wave") is None


def test_forecast_keeps_earlier_progress_when_same_day_snapshot_is_replaced(
    store: FleetOutcomeStore,
) -> None:
    store.upsert_convoy_forecasts([_convoy(shipped=0, total=5)], now=NOW - 2 * HOUR)
    store.upsert_convoy_forecasts([_convoy(shipped=2, total=5)], now=NOW - HOUR)
    store.upsert_convoy_forecasts([_convoy(shipped=2, total=5, eta_utc=NOW + DAY)], now=NOW)
    store.upsert_convoy_forecasts(
        [_convoy(shipped=5, total=5, completed_ts=NOW + DAY)], now=NOW + DAY
    )
    assert store.forecast_mape(REPO, "wave") == 0.0


def _remove_phase3_schema(db: sqlite3.Connection) -> None:
    """Construct an older schema from the test's fully populated fixture."""
    for name in (
        "c_direct_usd",
        "first_pass_usd",
        "rework_usd",
        "steering_min",
        "steering_actions",
        "survived_90d",
        "unplanned_line_survival_90d",
        "skip_marker_delta",
    ):
        db.execute(f"ALTER TABLE outcomes DROP COLUMN {name}")
    db.execute("DROP TABLE waste_events")
    db.execute("DROP TABLE quality_reports")
    db.execute("ALTER TABLE interventions DROP COLUMN roi_evaluated_ts")
    db.execute("ALTER TABLE interventions DROP COLUMN roi_result")


def test_v5_upgrade_preserves_observed_deployment(store: FleetOutcomeStore) -> None:
    deployment = {
        "intervention_id": "v5",
        "repo_scope": REPO,
        "pack_sha": "new",
        "deployed_ts": NOW - DAY,
    }
    store.record_sample(FleetSample(interventions=(deployment,)), now=NOW)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("ALTER TABLE interventions DROP COLUMN roi_evaluated_ts")
        db.execute("ALTER TABLE interventions DROP COLUMN roi_result")
        db.execute("UPDATE schema_version SET version = 5")

    upgraded = FleetOutcomeStore(store.path)
    _, _, (stored,), _ = upgraded.phase3_evidence(NOW)
    assert stored["intervention_id"] == "v5"
    assert stored["pack_sha"] == "new" and stored["verdict"] == "PENDING"
    assert stored["roi_result"] is None and stored["roi_evaluated_ts"] is None


def test_v1_upgrade_preserves_merge_time_and_discards_unverified_forecast(
    store: FleetOutcomeStore,
) -> None:
    outcome = {"repo_slug": REPO, "outcome_id": "v1", "merged_ts": NOW - 10 * DAY}
    store.upsert_outcomes([outcome], now=NOW)
    store.upsert_convoy_forecasts([_convoy(shipped=0)], now=NOW - DAY)
    store.upsert_convoy_forecasts(
        [_convoy(eta_utc=NOW + DAY), _convoy(shipped=3, convoy_id="late", eta_utc=NOW + DAY)],
        now=NOW,
    )
    store.upsert_convoy_forecasts(
        [_convoy(shipped=4), _convoy(shipped=4, convoy_id="late")], now=NOW + DAY
    )
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("ALTER TABLE outcomes DROP COLUMN merged_ts_source")
        db.execute("ALTER TABLE convoy_forecasts DROP COLUMN below_25pct_utc")
        db.execute("ALTER TABLE convoy_forecasts DROP COLUMN past_25pct_utc")
        db.execute("ALTER TABLE convoy_forecasts DROP COLUMN observed_completion_utc")
        _remove_phase3_schema(db)
        db.execute("UPDATE schema_version SET version = 1")
        db.execute(
            """UPDATE convoy_forecasts SET forecast_at_25pct_utc = predicted_completion_utc,
                   forecast_at_25pct_observed_utc = observed_utc
               WHERE convoy_id = 'late' AND shipped = 3"""
        )

    migrated = FleetOutcomeStore(store.path)
    migrated.upsert_outcomes([{**outcome, "merged_ts": NOW - 5 * DAY}], now=NOW)
    (row,) = migrated.matured_cohort(7, now=NOW)
    assert row["merged_ts_source"] is None
    corrected = NOW - 9 * DAY
    migrated.upsert_outcomes(
        [{**outcome, "merged_ts": corrected, "merged_ts_source": "github"}], now=NOW
    )
    (row,) = migrated.matured_cohort(7, now=NOW)
    assert dt.datetime.fromisoformat(row["merged_ts"]) == corrected
    assert row["merged_ts_source"] == "github"
    assert migrated.forecast_mape(REPO, "late") is None
    assert migrated.forecast_mape(REPO, "wave") == 0.0


def test_v2_upgrade_keeps_only_forecasts_with_verifiable_quarter_progress(
    store: FleetOutcomeStore,
) -> None:
    actual = NOW + DAY
    store.upsert_convoy_forecasts(
        [_convoy(shipped=0, convoy_id=key) for key in ("wave", "late", "replaced")],
        now=NOW - DAY,
    )
    store.upsert_convoy_forecasts(
        [
            _convoy(shipped=2, total=5, eta_utc=actual),
            _convoy(shipped=3, convoy_id="late", eta_utc=actual),
            _convoy(convoy_id="replaced", eta_utc=actual),
        ],
        now=NOW,
    )
    store.upsert_convoy_forecasts([_convoy(shipped=2, convoy_id="replaced")], now=NOW + HOUR)
    store.upsert_convoy_forecasts(
        [
            _convoy(shipped=5, total=5, completed_ts=actual),
            _convoy(shipped=4, convoy_id="late"),
            _convoy(shipped=4, convoy_id="replaced"),
        ],
        now=actual,
    )
    assert store.forecast_mape(REPO, "replaced") == 0.0
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("ALTER TABLE convoy_forecasts DROP COLUMN past_25pct_utc")
        db.execute("ALTER TABLE convoy_forecasts DROP COLUMN observed_completion_utc")
        _remove_phase3_schema(db)
        db.execute("UPDATE schema_version SET version = 2")
        db.execute(
            """UPDATE convoy_forecasts SET forecast_at_25pct_utc = predicted_completion_utc,
                forecast_at_25pct_observed_utc = observed_utc
            WHERE convoy_id = 'late' AND shipped = 3"""
        )

    migrated = FleetOutcomeStore(store.path)
    assert migrated.forecast_mape(REPO, "wave") == 0.0
    assert migrated.forecast_mape(REPO, "late") is None
    assert migrated.forecast_mape(REPO, "replaced") is None
    migrated.upsert_convoy_forecasts([_convoy(convoy_id="late", eta_utc=actual)], now=NOW + HOUR)
    assert all(
        row["forecast_at_25pct_utc"] is None for row in migrated.forecast_snapshots(REPO, "late")
    )


def test_v3_upgrade_preserves_observed_completion_and_clears_stale_inference(
    store: FleetOutcomeStore,
) -> None:
    completed = NOW + DAY
    store.upsert_convoy_forecasts(
        [_convoy(eta_utc=completed), _convoy(convoy_id="reopened", eta_utc=completed)], now=NOW
    )
    store.upsert_convoy_forecasts(
        [_convoy(shipped=4), _convoy(shipped=4, convoy_id="reopened")], now=completed
    )
    store.upsert_convoy_forecasts(
        [_convoy(shipped=4, total=6, convoy_id="reopened")], now=completed + DAY
    )
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("ALTER TABLE convoy_forecasts DROP COLUMN observed_completion_utc")
        _remove_phase3_schema(db)
        db.execute("UPDATE schema_version SET version = 3")
        db.execute(
            "UPDATE convoy_forecasts SET actual_completion_utc = ?, completion_source = 2 "
            "WHERE convoy_id = 'reopened'",
            (completed.isoformat(timespec="microseconds"),),
        )

    migrated = FleetOutcomeStore(store.path)
    assert migrated.forecast_mape(REPO, "reopened") is None
    merged = {"outcome_id": "move", "repo_slug": REPO, "convoy_id": "wave"}
    migrated.upsert_outcomes([{**merged, "merged_ts": completed - HOUR}], now=completed)
    assert migrated.forecast_mape(REPO, "wave") == pytest.approx(1 / 23)
    migrated.upsert_outcomes([{**merged, "convoy_id": "other"}], now=completed + DAY)
    assert migrated.forecast_mape(REPO, "wave") == 0.0


def test_missing_progress_or_completion_evidence_does_not_invent_mape(
    store: FleetOutcomeStore,
) -> None:
    store.upsert_convoy_forecasts(
        [
            _convoy(shipped=0, total=0, eta_utc=NOW + DAY),
            _convoy(shipped=4, convoy_id="already-done", completed_ts=NOW + DAY),
            _convoy(shipped=4, convoy_id="no-forecast", closed_ts=NOW),
        ],
        now=NOW,
    )
    assert store.forecast_mape(REPO, "wave") is None
    assert store.forecast_mape(REPO, "already-done") is None
    assert store.forecast_mape(REPO, "no-forecast") is None
    assert store.forecast_snapshots(REPO, "already-done")[-1]["actual_completion_utc"] is None


def test_wal_reader_and_concurrent_sample_retries(store: FleetOutcomeStore) -> None:
    sample = FleetSample(capacity=({"workspace_slug": "alpha", "workers_idle": 2},))
    with closing(sqlite3.connect(store.path)) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM capacity_samples").fetchone() == (0,)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: store.record_sample(sample, now=NOW), range(8)))
        assert reader.execute("SELECT COUNT(*) FROM capacity_samples").fetchone() == (0,)
    reopened = FleetOutcomeStore(store.path)
    assert len(reopened.capacity_samples()) == 1
    assert reopened.capacity_samples()[0]["workers_idle"] == 2


def test_sampler_retries_and_interrupts_its_sleep(
    store: FleetOutcomeStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class StopEvent(threading.Event):
        waits = 0

        def wait(self, timeout: float | None = None) -> bool:
            self.waits += 1
            assert timeout is not None and 58 < timeout <= 60
            if self.waits == 1:
                return False
            waiting.set()
            return super().wait(timeout)

    waiting = threading.Event()
    stop = StopEvent()
    calls = []

    def collect(shutdown_event: threading.Event) -> FleetSample:
        assert shutdown_event is stop
        calls.append(1)
        if len(calls) == 1:
            raise OSError("sensitive detail")
        return FleetSample(capacity=({"workspace_slug": "alpha", "workers_busy": 2},))

    def busy(**kwargs: object) -> None:
        raise sqlite3.OperationalError("private path")

    monkeypatch.setattr(store, "maintain", busy)
    sampler = CapacitySampler(store, collect, stop)
    sampler.start()
    try:
        assert waiting.wait(timeout=2)
        assert len(store.capacity_samples()) == 1
    finally:
        stop.set()
        sampler.join(timeout=2)

    assert not sampler.is_alive()
    assert len(calls) == 2
    assert "Fleet warehouse sample failed (OSError)" in caplog.text
    assert "Fleet warehouse maintenance failed (OperationalError)" in caplog.text
    assert "sensitive detail" not in caplog.text
    assert "private path" not in caplog.text


def test_sampler_skips_a_sample_if_stopped_during_collection(store: FleetOutcomeStore) -> None:
    stop = threading.Event()

    def collect(shutdown_event: threading.Event) -> FleetSample:
        shutdown_event.set()
        return FleetSample(capacity=({"workspace_slug": "late"},))

    sampler = CapacitySampler(store, collect, stop)
    sampler.run()
    assert store.capacity_samples() == []
    assert fleet_store.SAMPLE_INTERVAL_S == 60
