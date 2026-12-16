from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

import pytest

from factory_dashboard.drain_reader import (
    infer_worker_model,
    read_drain_snapshot,
    read_wave_babysitting,
)
from factory_dashboard.models import (
    AttemptedBead,
    DraftPolishEntry,
    DrainMetrics,
    DrainSnapshot,
    RunRecord,
    ShepherdPR,
    WaveBabysittingStats,
    WorkerSlot,
)

NOW = dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.UTC)
FRESH = "2026-12-15T11:59:40Z"
REPO = "example/factory"
PR_URL = f"https://github.com/{REPO}/pull/42"


def write_json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def write_status(state_dir: Path, **fields: object) -> None:
    write_json(
        state_dir / "drain-status.json", {"state": "running", "updated_utc": FRESH, **fields}
    )


def test_wave_babysitting_reads_stop_reasons_and_can_scope_a_wave(tmp_path: Path) -> None:
    (tmp_path / "drain.log").write_bytes(
        b"[2026-12-15T11:57:00Z] STOP (paused) c=2\n"
        b"[2026-12-15T11:58:00Z] START v4 repo=team/repo\n"
        b"[2026-12-15T11:59:00Z] drain.pause requested\n"
        b"[2026-12-15T11:59:10Z] STOP (paused (/state/drain.pause)) c=2\n"
        b"[2026-12-15T11:59:15Z] STOP (budget_stop ($11/$10)) c=1\n"
        b"[2026-12-15T11:59:20Z] WARN last wave had circuit_breaker_stop \xff\n"
        b"[2026-12-15T11:59:30Z] STOP (circuit_breaker_stop (3)) c=1\n"
        b"[2026-12-15T11:59:40Z] STOP (interrupted) c=0\n"
        b"[2026-12-15T12:00:00Z] budget_stop\n"
        b"circuit_breaker_stop\n"
    )
    assert read_wave_babysitting(tmp_path) == WaveBabysittingStats(2, 2, 2)
    assert read_wave_babysitting(
        tmp_path, start_utc=NOW - dt.timedelta(minutes=2), end_utc=NOW
    ) == WaveBabysittingStats(1, 1, 1)
    assert read_wave_babysitting(
        tmp_path,
        start_utc=NOW.replace(tzinfo=None) - dt.timedelta(minutes=2),
        end_utc=NOW.replace(tzinfo=None),
    ) == WaveBabysittingStats(1, 1, 1)


def test_wave_babysitting_refuses_symlinked_files_directories_and_fifos(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "drain.log").write_text("STOP (paused)\n", encoding="utf-8")
    (tmp_path / "alias").symlink_to(source, target_is_directory=True)
    link = tmp_path / "drain.log"
    link.symlink_to(source / "drain.log")
    assert read_wave_babysitting(tmp_path) == WaveBabysittingStats()
    assert read_wave_babysitting(tmp_path / "alias") == WaveBabysittingStats()
    link.unlink()
    os.mkfifo(link)
    assert read_wave_babysitting(tmp_path) == WaveBabysittingStats()
    assert read_wave_babysitting(tmp_path / "missing") == WaveBabysittingStats()


def test_reads_v4_status(tmp_path: Path) -> None:
    status_fields = {
        "state": "running",
        "stop_reason": "",
        "updated_utc": FRESH,
        "repo_slug": REPO,
        "workers_configured": 4,
        "shepherd_workers": 2,
        "min_avail_mem_mb": 8192,
        "beads_claimed": 12,
        "beads_merged": 6,
        "beads_drafted": 3,
        "beads_abstained": 2,
        "beads_failed": 1,
        "consecutive_failures": 1,
        "active_beads": ["fd-07", "fd-08"],
        "active_migrations": ["fd-08"],
    }
    write_status(
        tmp_path,
        **status_fields,
        active_workers={
            "w2": {
                "bead_id": "fd-08",
                "state": "review_1",
                "lane": "critical",
                "ts_utc": "2026-12-15T11:59:30Z",
                "pr_number": 43,
            },
            "w1": {
                "bead_id": "fd-07",
                "state": "building",
                "lane": "quick",
                "model": "gpt-6.2-sol:xhigh",
                "ts_utc": "2026-12-15T11:58:00Z",
                "avail_mem_mb": 8192.5,
            },
        },
        active_shepherd_prs={
            "fd-06": {"state": "ci_wait_1", "pr_number": 44, "ts_utc": FRESH},
            "fd-05": {
                "state": "ci_fix_2",
                "pr_number": 42,
                "pr_url": PR_URL,
                "head_sha": "d34db33f",
                "lane": "thorough",
                "adopted": True,
                "ts_utc": "2026-12-15T11:59:00+00:00",
            },
            "fd-invalid": {"pr_number": 0},
        },
    )

    snapshot = read_drain_snapshot(tmp_path, now_utc=NOW)

    assert snapshot.available is True
    assert snapshot.error == ""
    assert snapshot.stale is False
    result = snapshot.to_dict()
    assert {key: result[key] for key in status_fields} == status_fields
    assert snapshot.active_workers == (
        WorkerSlot(
            worker_id="w1",
            bead_id="fd-07",
            state="building",
            lane="quick",
            model="gpt-6.2-sol:xhigh",
            ts_utc="2026-12-15T11:58:00Z",
            elapsed_s=120.0,
            avail_mem_mb=8192.5,
        ),
        WorkerSlot(
            worker_id="w2",
            bead_id="fd-08",
            state="review_1",
            lane="critical",
            model="chair1-astra+chair2-opus",
            ts_utc="2026-12-15T11:59:30Z",
            elapsed_s=30.0,
            pr_number=43,
        ),
    )
    assert snapshot.active_shepherd_prs == (
        ShepherdPR(
            bead_id="fd-05",
            state="ci_fix_2",
            pr_number=42,
            pr_url=PR_URL,
            head_sha="d34db33f",
            lane="thorough",
            adopted=True,
            ts_utc="2026-12-15T11:59:00+00:00",
            elapsed_s=60.0,
        ),
        ShepherdPR("fd-06", "ci_wait_1", 44, ts_utc=FRESH, elapsed_s=20.0),
    )


def test_reads_attempted_and_both_draft_polish_key_formats(tmp_path: Path) -> None:
    write_status(tmp_path)
    write_json(
        tmp_path / "drain-attempted.json",
        {
            "fd-01": {"outcome": "merged", "ts_utc": "2026-12-15T11:55:00Z"},
            "fd-04": {"outcome": "fail", "ts_utc": FRESH, "detail": "unit tests failed"},
            "fd-03": {"outcome": "draft", "ts_utc": FRESH, "pr_url": PR_URL},
        },
    )
    polish_fields = {
        "bead_id": "fd-03",
        "passes": 2,
        "last_status": "interrupted",
        "last_polish_utc": "2026-12-15T11:59:00Z",
        "last_retry_ts_utc": "2026-12-15T11:58:00Z",
        "last_retry_id": "retry-5",
        "last_gh_ts_utc": "2026-12-15T11:57:00Z",
        "head_sha": "d34db33f",
        "updated_utc": FRESH,
    }
    qualified_key = f"{REPO}#42"
    write_json(
        tmp_path / "draft-polish-state.json",
        {
            qualified_key: polish_fields,
            "19": {"bead_id": "fd-02", "passes": 1},
            "#3": {"bead_id": "bad-key"},
            f"{REPO}#0": {"bead_id": "bad-pr"},
            "nonnumeric": {"bead_id": "bad-legacy-key"},
        },
    )

    snapshot = read_drain_snapshot(tmp_path, now_utc=NOW)

    assert snapshot.attempted == (
        AttemptedBead("fd-03", "draft", FRESH, pr_url=PR_URL),
        AttemptedBead("fd-04", "fail", FRESH, detail="unit tests failed"),
        AttemptedBead("fd-01", "merged", "2026-12-15T11:55:00Z"),
    )
    legacy, qualified = snapshot.draft_polish
    assert legacy == DraftPolishEntry(key="19", pr_number=19, bead_id="fd-02", passes=1)
    assert qualified.to_dict() == {"key": qualified_key, "pr_number": 42, **polish_fields}


def test_recent_runs_skip_malformed_lines_and_metrics_use_all_valid_runs(tmp_path: Path) -> None:
    write_status(tmp_path)
    # Outcome names match gc-factory-drain v4's record_outcome payload.
    runs = [
        {"bead_id": "fd-01", "outcome": "merged", "lane": "quick", "wall_s": 10, "cost_usd": 0.25},
        {"bead_id": "fd-02", "outcome": "draft", "lane": "quick", "wall_s": 90, "cost_usd": 0.75},
        {"bead_id": "fd-03", "outcome": "fail", "lane": "critical", "wall_s": 50, "cost_usd": 1.5},
        {"bead_id": "fd-04", "outcome": "abstained", "lane": "thorough", "wall_s": 40},
        {"bead_id": "fd-05", "outcome": "external_blocker", "lane": "thorough", "wall_s": 30},
        {"bead_id": "fd-06", "outcome": "closed", "lane": "quick", "wall_s": 100},
        {"bead_id": "fd-09", "outcome": "skip", "lane": "quick", "wall_s": 80},
        {
            "bead_id": "fd-10",
            "ts_utc": FRESH,
            "title": "Use v4 drain state",
            "status": "pass",
            "outcome": "merged",
            "lane": "thorough",
            "cost_usd": 0.5,
            "wall_s": 20.0,
            "pr_url": PR_URL,
            "merge_sha": "d34db33f",
            "docs_sync": "not-run",
            "is_resume": True,
            "failure_reason": "",
        },
    ]
    lines = [json.dumps(run) for run in runs]
    lines[2:2] = ["", "{bad json}", "[]", '{"bead_id":"missing-outcome","status":"merged"}']
    lines.append('{"bead_id":"truncated","outcome":')
    (tmp_path / "drain-runs.jsonl").write_text("\n".join(lines), encoding="utf-8")

    snapshot = read_drain_snapshot(tmp_path, now_utc=NOW, max_recent_runs=2)

    assert [run.bead_id for run in snapshot.recent_runs] == ["fd-09", "fd-10"]
    assert snapshot.recent_runs[-1] == RunRecord(
        ts_utc=FRESH,
        bead_id="fd-10",
        title="Use v4 drain state",
        status="pass",
        outcome="merged",
        lane="thorough",
        cost_usd=0.5,
        wall_s=20.0,
        pr_url=PR_URL,
        merge_sha="d34db33f",
        docs_sync="not-run",
        is_resume=True,
    )
    assert snapshot.metrics == DrainMetrics(
        total_runs=8,
        merged_count=2,
        draft_count=1,
        failed_count=1,
        abstained_count=3,
        merge_rate=0.25,
        total_cost_usd=3.0,
        median_wall_s=45.0,
        by_lane={"quick": 4, "critical": 1, "thorough": 3},
    )

    no_recent = read_drain_snapshot(tmp_path, now_utc=NOW, max_recent_runs=0)
    assert no_recent.recent_runs == ()
    assert no_recent.metrics == snapshot.metrics


@pytest.mark.parametrize(
    ("state", "updated", "stale"),
    [
        ("running", "2026-12-15T11:57:59Z", True),
        ("running", "2026-12-15T11:58:00", False),
        ("stopped", "2026-12-15T11:57:59Z", False),
    ],
)
def test_stale_status_depends_on_age_and_state(
    tmp_path: Path, state: str, updated: str, stale: bool
) -> None:
    stop_reason = "operator stop" if state == "stopped" else ""
    write_status(tmp_path, state=state, updated_utc=updated, stop_reason=stop_reason)

    snapshot = read_drain_snapshot(tmp_path, now_utc=NOW)

    assert snapshot.available is True
    assert snapshot.state == state
    assert snapshot.stop_reason == stop_reason
    assert snapshot.stale is stale


@pytest.mark.parametrize("alive", [True, False])
def test_lock_liveness_can_make_fresh_running_status_stale(tmp_path: Path, alive: bool) -> None:
    write_status(tmp_path)
    (tmp_path / "drain.lock").write_text("1234\n", encoding="ascii")

    def pid_alive(pid: int) -> bool:
        assert pid == 1234
        return alive

    snapshot = read_drain_snapshot(tmp_path, now_utc=NOW, pid_alive_fn=pid_alive)

    assert snapshot.lock_pid == 1234
    assert snapshot.lock_alive is alive
    assert snapshot.stale is (not alive)


def test_pause_marker_sets_paused(tmp_path: Path) -> None:
    write_status(tmp_path)
    assert read_drain_snapshot(tmp_path, now_utc=NOW).paused is False

    (tmp_path / "drain.pause").touch()
    assert read_drain_snapshot(tmp_path, now_utc=NOW).paused is True


def test_missing_state_directory_or_status(tmp_path: Path) -> None:
    assert read_drain_snapshot(tmp_path / "missing", now_utc=NOW) == DrainSnapshot()
    assert read_drain_snapshot(tmp_path, now_utc=NOW) == DrainSnapshot()


@pytest.mark.parametrize("raw", ["{invalid", "[]", "{}"])
def test_invalid_status_returns_error(tmp_path: Path, raw: str) -> None:
    (tmp_path / "drain-status.json").write_text(raw, encoding="utf-8")

    assert read_drain_snapshot(tmp_path, now_utc=NOW) == DrainSnapshot(
        state="error", error="invalid drain-status.json"
    )


def test_refuses_symlinked_state_directory(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    write_status(target)
    state_dir = tmp_path / "state-dir"
    state_dir.symlink_to(target, target_is_directory=True)

    assert read_drain_snapshot(state_dir, now_utc=NOW) == DrainSnapshot(
        state="error", error="symlink state_dir refused"
    )


def test_refuses_symlinked_status_file(tmp_path: Path) -> None:
    target = tmp_path / "status.json"
    write_json(target, {"state": "running", "updated_utc": FRESH})
    (tmp_path / "drain-status.json").symlink_to(target)

    assert read_drain_snapshot(tmp_path, now_utc=NOW) == DrainSnapshot(
        state="error", error="symlink drain-status.json refused"
    )


def test_ignores_symlinks_for_every_optional_file(tmp_path: Path) -> None:
    write_status(tmp_path)
    targets = tmp_path / "targets"
    targets.mkdir()
    write_json(targets / "drain-attempted.json", {"fd-01": {"outcome": "merged", "ts_utc": FRESH}})
    write_json(targets / "draft-polish-state.json", {"42": {"bead_id": "fd-01"}})
    (targets / "drain-runs.jsonl").write_text(
        '{"bead_id":"fd-01","outcome":"merged","wall_s":80}\n', encoding="utf-8"
    )
    (targets / "drain.pause").touch()
    (targets / "drain.lock").write_text("1234\n", encoding="ascii")
    for target in targets.iterdir():
        (tmp_path / target.name).symlink_to(target)

    def unexpected_probe(pid: int) -> bool:
        pytest.fail(f"probed PID {pid} from a symlinked lock")

    assert read_drain_snapshot(
        tmp_path, now_utc=NOW, pid_alive_fn=unexpected_probe
    ) == DrainSnapshot(available=True, state="running", updated_utc=FRESH)


@pytest.mark.parametrize(
    ("lane", "state", "model"),
    [
        ("critical", "docs_sync", "gpt-6.2-sol:medium"),
        ("thorough", "review_1", "chair1-astra+chair2-opus"),
        ("critical", "review_2", "chair1-astra+chair2-opus"),
        ("quick", "review_1", "chair1-astra"),
        ("critical", "building", "gpt-6.2-sol:xhigh"),
        ("quick", "building", "claude-sonnet-5-5:medium"),
        ("quick", "full_sweep", "claude-sonnet-5-5:medium"),
        ("quick", "fast_verify_1", "claude-sonnet-5-5:medium"),
        ("thorough", "draft_polish_1", "gpt-6.2-sol:xhigh"),
        ("thorough", "claiming", ""),
    ],
)
def test_infer_worker_model(lane: str, state: str, model: str) -> None:
    assert infer_worker_model(lane, state) == model
