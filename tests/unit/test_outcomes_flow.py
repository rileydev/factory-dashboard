"""Offline tests for the V04-1 Flow and Capacity engine."""

from __future__ import annotations

import datetime as dt
from dataclasses import replace

import pytest

from factory_dashboard.models import (
    DraftPolishEntry,
    DrainSnapshot,
    FactoryPR,
    RunRecord,
    ShepherdPR,
    TelemetrySample,
)
from factory_dashboard.outcomes_flow import (
    FleetUtilization,
    TrackDependency,
    build_flow_capacity,
    compute_fleet_utilization,
)

BASE = dt.datetime(2026, 12, 16, 12, tzinfo=dt.UTC)
NOW = BASE + dt.timedelta(days=1)


def _ts(minutes: float) -> str:
    return (BASE + dt.timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def _bead(bead_id: str, **fields: object) -> dict[str, object]:
    return {
        "id": bead_id,
        "status": "open",
        "issue_type": "task",
        "created_at": _ts(0),
        "labels": ["factory-ready"],
        **fields,
    }


def _edge(kind: str, bead_id: str, minutes: float = 0) -> dict[str, str]:
    return {"type": kind, "depends_on_id": bead_id, "created_at": _ts(minutes)}


def _run(bead_id: str, minutes: float, outcome: str, wall_s: float) -> RunRecord:
    return RunRecord(_ts(minutes), bead_id, "", "pass", outcome, wall_s=wall_s)


def _pr(number: int, *, minutes: float = 0, **fields: object) -> FactoryPR:
    base = FactoryPR(number, f"pr-{number}", "", f"https://example.org/pull/{number}", "hta/gc/x")
    return replace(base, created_at=_ts(minutes), **fields)


def test_flow_quantiles_use_merge_or_close_and_exclude_nonfactory_beads() -> None:
    rows = [
        _bead("dep-1", status="closed", closed_at=_ts(5), labels=[]),
        _bead("dep-2", status="closed", closed_at="2026-12-16T13:12:00+01:00", labels=[]),
        _bead("dep-old", status="closed", closed_at=_ts(0), labels=[]),
        _bead(
            "a",
            status="closed",
            started_at=_ts(16),
            closed_at=_ts(38),
            dependencies=[
                _edge("blocks", "dep-1"),
                {"dependency_type": "blocks", "id": "dep-2"},
                _edge("related", "missing"),
            ],
        ),
        _bead(
            "b",
            issue_type="bug",
            status="closed",
            created_at=_ts(1),
            started_at=_ts(8),
            closed_at=_ts(22),
            labels=["pursuits-code"],
            dependencies=[_edge("blocks", "dep-old")],
        ),
        _bead(
            "c",
            status="closed",
            created_at=_ts(2),
            started_at=_ts(7),
            closed_at=_ts(28),
            labels=["amco-followup"],
        ),
        _bead("in-progress", status="in_progress", started_at=_ts(2)),
        *[
            _bead(label, status="closed", closed_at=_ts(9), labels=["factory-ready", label])
            for label in ("ops-manual", "pursuits-manual", "factory-parked")
        ],
        _bead("gc-wisp-123", status="closed", closed_at=_ts(18)),
        _bead("ephemeral", status="closed", closed_at=_ts(18), ephemeral=True),
        _bead("chore", issue_type="chore", status="closed", closed_at=_ts(18)),
    ]
    result = build_flow_capacity(
        rows,
        runs=[
            _run("a", 18, "draft", 60),
            _run("a", 36, "merged", 240),
            _run("c", 25, "merged", 150),
            _run("c", 30, "failed", float("nan")),
            _run("c", 40, "failed", -1),
            _run("c", 1500, "merged", 90),
            _run("c", 1, "merged", 1000),
            _run("missing", 27, "merged", 100),
        ],
        merged_at={"a": _ts(34), "c": _ts(-1)},
        drain=DrainSnapshot(repo_slug="rileydev/factory-dashboard"),
        now_utc=NOW,
    )
    assert [record.bead_id for record in result.outcomes] == ["a", "b", "c"]
    a, b, c = result.outcomes
    assert a.repo_slug == "rileydev/factory-dashboard"
    assert (a.created_ts, a.unblocked_ts, a.started_ts, a.merged_ts) == (
        _ts(0),
        _ts(12),
        _ts(16),
        _ts(34),
    )
    assert [stage.duration_s for stage in a.stage_timings] == [2040, 240, 1080]
    assert b.merged_ts == ""
    assert [stage.duration_s for stage in b.stage_timings] == [1260, 420]
    assert c.merged_ts == _ts(25)
    assert result.speed.n == 3
    assert result.speed.bead_lead_p50_s == 1380
    assert result.speed.bead_lead_p90_s == pytest.approx(1908)
    assert result.speed.bead_lead_p95_s == pytest.approx(1974)
    assert result.speed.flow_efficiency_pct == pytest.approx(330 / 2700 * 100)
    _, wait, cycle, convoy = result.stage_timings
    assert (wait.n, wait.p50_s, wait.p90_s, wait.p95_s) == pytest.approx((4, 270, 384, 402))
    assert (cycle.n, cycle.p50_s, cycle.p90_s, cycle.p95_s) == (2, 1080, 1080, 1080)
    assert convoy.n == 0


def test_flow_leaves_unknown_or_inconsistent_dependent_timing_out_of_samples() -> None:
    rows = [
        None,
        {"title": "missing ID"},
        _bead(
            "missing-blocker",
            status="closed",
            closed_at=_ts(11),
            started_at=_ts(1),
            dependencies=[_edge("blocks", "gone")],
        ),
        _bead(
            "still-open",
            status="closed",
            closed_at=_ts(11),
            started_at=_ts(1),
            dependencies=[_edge("blocks", "reopened")],
        ),
        _bead("reopened", status="open", closed_at=_ts(0), labels=[]),
        _bead(
            "before-unblocked",
            status="closed",
            closed_at=_ts(11),
            started_at=_ts(1),
            dependencies=[_edge("blocks", "blocker"), False, {"type": "blocks"}],
        ),
        _bead("blocker", status="closed", closed_at=_ts(2), labels=[]),
        _bead(
            "bad-times",
            status="closed",
            created_at="bad date",
            closed_at=_ts(16),
            started_at=_ts(3),
        ),
        _bead("bad-order", status="closed", created_at=_ts(3), closed_at=_ts(1), started_at=_ts(2)),
        _bead("future", status="closed", closed_at=_ts(2000), started_at=_ts(2000)),
    ]
    result = build_flow_capacity(rows, now_utc=NOW)
    assert result.speed.n == 3
    assert result.speed.flow_efficiency_pct is None
    assert result.stage_timings[1].n == 0
    assert result.stage_timings[1].p90_s is None
    assert result.stage_timings[2].n == 0
    records = {record.bead_id: record for record in result.outcomes}
    assert records["before-unblocked"].unblocked_ts == _ts(2)
    assert records["missing-blocker"].unblocked_ts == records["still-open"].unblocked_ts == ""
    assert records["bad-order"].started_ts == records["future"].started_ts == ""


@pytest.mark.parametrize(
    ("attempt_end", "wall_s", "expected"),
    [(50, 1200, 10), (8, 60, 10), (11, 180, 20), (22, 180, 20)],
)
def test_flow_efficiency_clips_attempts_at_unblock_and_merge(
    attempt_end: float, wall_s: float, expected: float
) -> None:
    result = build_flow_capacity(
        [
            _bead("dependency", status="closed", closed_at=_ts(10)),
            _bead(
                "a",
                status="closed",
                closed_at=_ts(25),
                dependencies=[_edge("blocks", "dependency")],
            ),
        ],
        runs=(_run("a", 15, "draft", 60), _run("a", attempt_end, "failed", wall_s)),
        merged_at={"a": _ts(20)},
        now_utc=NOW,
    )
    assert result.speed.flow_efficiency_pct == expected


def test_convoy_freeze_includes_boundary_and_retains_removed_scope() -> None:
    shipped = _bead(
        "a",
        status="closed",
        close_reason="Merged via Gas City (https://example.org/pull/1)",
        effort_tier="M",
    )
    unlinked = _bead("b", effort_tier="S")
    deleted = _bead("c", effort_tier="L")
    original = [_edge("tracks", "a", 2), _edge("tracks", "b", 60), _edge("tracks", "c", 30)]
    initial = build_flow_capacity(
        [_bead("convoy", issue_type="convoy", dependencies=original), shipped, unlinked, deleted],
        now_utc=BASE + dt.timedelta(minutes=60),
    )
    assert initial.convoys[0].planned_original == 3
    assert initial.convoys[0].shipped_original == 1
    assert initial.convoys[0].remaining_pts == 5
    assert initial.track_history[1] == TrackDependency("convoy", "b", _ts(60), planned_points=1)
    final_deps = [original[0], original[2], _edge("tracks", "d", 61), _edge("tracks", "d", 66)]
    final = build_flow_capacity(
        [
            _bead(
                "convoy",
                issue_type="convoy",
                status="closed",
                closed_at=_ts(120),
                dependencies=final_deps,
            ),
            shipped,
            unlinked,
            _bead("d", status="closed"),
            _bead("late-epic", issue_type="epic", dependencies=[_edge("tracks", "d", 80)]),
        ],
        merged_at={"d": _ts(90)},
        track_history=(*initial.track_history, TrackDependency("convoy", "bad", "")),
        outcome_points={"c": 8, "bad": -1},
        now_utc=NOW,
    )
    convoy, epic = final.convoys
    assert (convoy.planned_original, convoy.shipped_original, convoy.shipped) == (3, 1, 2)
    assert (convoy.added_creep, convoy.descoped) == (1, 2)
    assert convoy.say_do_pct == convoy.scope_creep_pct == pytest.approx(100 / 3)
    assert convoy.weighted_say_do_pct == pytest.approx(200 / 7)
    assert convoy.lead_time_s == 7200
    assert convoy.eta_utc == ""
    assert epic.scope_creep_pct is None
    assert epic.lead_time_s == 5400
    assert final.capacity.scope_creep_pct == pytest.approx(200 / 3)
    assert final.capacity.convoy_say_do_pct == pytest.approx(100 / 3)
    assert final.stage_timings[-1].n == 2
    assert final.stage_timings[-1].p95_s == 7110

    restored = build_flow_capacity(
        [
            _bead(
                "convoy", issue_type="convoy", dependencies=[*final_deps, _edge("tracks", "b", 121)]
            ),
            shipped,
            unlinked,
            _bead("d"),
        ],
        track_history=final.track_history,
        now_utc=NOW,
    )
    assert (restored.convoys[0].planned_original, restored.convoys[0].descoped) == (3, 1)
    assert restored.convoys[0].added_creep == 1
    assert restored.convoys[0].weighted_say_do_pct == pytest.approx(200 / 7)


def test_convoy_freeze_excludes_unlinked_work_and_counts_its_readdition_as_creep() -> None:
    def snapshot(minutes: float, links: list[dict[str, str]], history: tuple[TrackDependency, ...]):
        return build_flow_capacity(
            [_bead("convoy", issue_type="convoy", dependencies=links), _bead("a"), _bead("b")],
            track_history=history,
            now_utc=BASE + dt.timedelta(minutes=minutes),
        )

    a = _edge("tracks", "a", 10)
    b = _edge("tracks", "b", 10)
    initial = snapshot(10, [a, b], ())
    before_freeze = snapshot(40, [b], initial.track_history)
    frozen = snapshot(65, [b], before_freeze.track_history)
    assert (frozen.convoys[0].planned_original, frozen.convoys[0].descoped) == (1, 0)
    assert frozen.convoys[0].added_creep == 0

    restored = snapshot(75, [b, _edge("tracks", "a", 70)], frozen.track_history)
    assert (restored.convoys[0].planned_original, restored.convoys[0].descoped) == (1, 0)
    assert restored.convoys[0].added_creep == 1


@pytest.mark.parametrize("use_close_reason", [False, True])
def test_convoy_unlinking_preserves_credit_for_work_delivered_while_tracked(
    use_close_reason: bool,
) -> None:
    delivered = _bead("delivered", status="closed", closed_at=_ts(72), effort_tier="S")
    merges = {"closed-late": _ts(77), "merged-late": _ts(90)}
    if use_close_reason:
        delivered["close_reason"] = "Merged via Gas City (https://example.org/pull/1)"
    else:
        merges["delivered"] = _ts(70)
    pending = [_bead(key, effort_tier="S") for key in ("closed-late", "merged-late")]
    convoy = _bead(
        "convoy",
        issue_type="convoy",
        dependencies=[
            _edge("tracks", key, 10) for key in ("delivered", "closed-late", "merged-late")
        ],
    )
    initial = build_flow_capacity(
        [convoy, delivered, *pending], merged_at=merges, now_utc=BASE + dt.timedelta(minutes=75)
    )
    assert initial.convoys[0].shipped_original == 1

    unlinked = {**convoy, "dependencies": []}
    after_removal = build_flow_capacity(
        [unlinked, delivered, *pending],
        merged_at=merges,
        track_history=initial.track_history,
        now_utc=BASE + dt.timedelta(minutes=80),
    )
    assert after_removal.convoys[0].shipped_original == 1
    assert after_removal.convoys[0].descoped == 3

    result = build_flow_capacity(
        [
            unlinked,
            delivered,
            {**pending[0], "status": "closed", "closed_at": _ts(85)},
            {**pending[1], "status": "closed", "closed_at": _ts(91)},
        ],
        merged_at=merges,
        track_history=after_removal.track_history,
        now_utc=BASE + dt.timedelta(minutes=95),
    )
    rollup = result.convoys[0]
    assert (rollup.planned_original, rollup.shipped_original, rollup.shipped) == (3, 1, 1)
    assert rollup.descoped == 3
    assert rollup.say_do_pct == rollup.weighted_say_do_pct == pytest.approx(100 / 3)
    assert result.capacity.convoy_say_do_pct == pytest.approx(100 / 3)


def test_convoy_merged_bead_remains_pending_until_closed() -> None:
    convoy = _bead("convoy", issue_type="convoy", dependencies=[_edge("tracks", "a")])
    bead = _bead("a", effort_tier="S")
    merges = {"a": _ts(70)}
    result = build_flow_capacity([convoy, bead], merged_at=merges, now_utc=NOW)
    rollup = result.convoys[0]
    assert (rollup.planned_original, rollup.shipped_original, rollup.remaining_pts) == (1, 0, 1)
    assert rollup.say_do_pct == 0

    bead.update(status="closed", closed_at=_ts(80))
    result = build_flow_capacity([convoy, bead], merged_at=merges, now_utc=NOW)
    rollup = result.convoys[0]
    assert (rollup.planned_original, rollup.shipped_original, rollup.remaining_pts) == (1, 1, 0)
    assert rollup.say_do_pct == 100


@pytest.mark.parametrize("with_added_work", [False, True])
def test_fully_shipped_open_convoy_contributes_lead_time(with_added_work: bool) -> None:
    links = [_edge("tracks", "a", 10)]
    rows = [_bead("a", status="closed", closed_at=_ts(180))]
    merges = {"a": _ts(170)}
    expected = 180 * 60
    if with_added_work:
        links.append(_edge("tracks", "b", 120))
        rows.append(_bead("b"))
        pending = build_flow_capacity(
            [_bead("convoy", issue_type="convoy", dependencies=links), *rows],
            merged_at=merges,
            now_utc=BASE + dt.timedelta(minutes=190),
        )
        assert pending.convoys[0].say_do_pct == 100
        assert pending.convoys[0].lead_time_s is None
        assert pending.stage_timings[-1].n == 0
        rows[1].update(status="closed", closed_at=_ts(240))
        merges["b"] = _ts(230)
        expected = 240 * 60
    convoy = _bead("convoy", issue_type="convoy", dependencies=links)
    result = build_flow_capacity([convoy, *rows], merged_at=merges, now_utc=NOW)
    assert result.convoys[0].lead_time_s == expected
    stage = result.stage_timings[-1]
    assert (stage.stage_name, stage.n) == ("convoy_lead_time", 1)
    assert stage.p50_s == stage.p90_s == stage.p95_s == expected

    retained = build_flow_capacity([convoy, *rows], track_history=result.track_history, now_utc=NOW)
    assert retained.convoys[0].lead_time_s == expected


def test_convoy_lead_time_retains_last_shipment_after_added_work_is_unlinked() -> None:
    original = _edge("tracks", "a", 10)
    added = _edge("tracks", "b", 70)
    convoy = _bead("convoy", issue_type="convoy", dependencies=[original, added])
    shipped = _bead("a", status="closed", closed_at=_ts(45))
    added_shipment = _bead("b", status="closed", closed_at=_ts(120))
    completed = build_flow_capacity(
        [convoy, shipped, added_shipment],
        merged_at={"a": _ts(44), "b": _ts(119)},
        now_utc=BASE + dt.timedelta(minutes=120),
    )
    assert completed.convoys[0].lead_time_s == 7200

    after_unlink = build_flow_capacity(
        [{**convoy, "dependencies": [original]}, shipped, added_shipment],
        track_history=completed.track_history,
        now_utc=BASE + dt.timedelta(minutes=125),
    )
    rollup = after_unlink.convoys[0]
    assert (rollup.shipped_original, rollup.shipped, rollup.added_creep) == (1, 2, 1)
    assert rollup.lead_time_s == 7200
    assert after_unlink.stage_timings[-1] == completed.stage_timings[-1]


@pytest.mark.parametrize(("delivered_at", "expected"), [(70, 100), (180, 0), (240, 100)])
def test_convoy_relink_checks_delivery_against_each_track_interval(
    delivered_at: int, expected: int
) -> None:
    bead = _bead("a", effort_tier="S")
    convoy = _bead("convoy", issue_type="convoy", dependencies=[_edge("tracks", "a", 10)])

    if delivered_at < 90:
        bead.update(status="closed", closed_at=_ts(delivered_at))
    frozen = build_flow_capacity(
        [convoy, bead], merged_at={"a": _ts(delivered_at)}, now_utc=BASE + dt.timedelta(minutes=90)
    )
    unlinked = build_flow_capacity(
        [{**convoy, "dependencies": []}, bead],
        track_history=frozen.track_history,
        now_utc=BASE + dt.timedelta(minutes=120),
    )
    bead.update(status="closed", closed_at=_ts(delivered_at))
    relinked = build_flow_capacity(
        [{**convoy, "dependencies": [_edge("tracks", "a", 240)]}, bead],
        merged_at={"a": _ts(delivered_at)} if delivered_at >= 90 else {},
        track_history=unlinked.track_history,
        now_utc=BASE + dt.timedelta(minutes=250),
    )
    rollup = relinked.convoys[0]
    assert (rollup.planned_original, rollup.added_creep, rollup.descoped) == (1, 0, 0)
    assert rollup.shipped_original == rollup.shipped == int(expected == 100)
    assert rollup.say_do_pct == rollup.weighted_say_do_pct == expected
    assert rollup.lead_time_s == (delivered_at * 60 if expected == 100 else None)


@pytest.mark.parametrize("last_seen_minutes", [59, 60, 90])
def test_convoy_preserves_known_planned_points_after_unshipped_bead_is_deleted(
    last_seen_minutes: int,
) -> None:
    links = [_edge("tracks", "a"), _edge("tracks", "b")]
    convoy = _bead("convoy", issue_type="convoy", dependencies=links)
    shipped = _bead("a", status="closed", closed_at=_ts(50), effort_tier="S")
    pending = _bead("b", effort_tier="M")
    initial = build_flow_capacity(
        [convoy, shipped, pending],
        merged_at={"a": _ts(49)},
        now_utc=BASE + dt.timedelta(minutes=58),
    )
    assert initial.convoys[0].weighted_say_do_pct == pytest.approx(100 / 3)

    before_deletion = build_flow_capacity(
        [convoy, shipped, {**pending, "effort_tier": "L"}],
        track_history=initial.track_history,
        now_utc=BASE + dt.timedelta(minutes=last_seen_minutes),
    )
    assert before_deletion.convoys[0].weighted_say_do_pct == 20

    after_deletion = build_flow_capacity(
        [{**convoy, "dependencies": links[:1]}, shipped],
        track_history=before_deletion.track_history,
        now_utc=BASE + dt.timedelta(minutes=max(61, last_seen_minutes + 1)),
    )
    rollup = after_deletion.convoys[0]
    assert (rollup.planned_original, rollup.descoped) == (2, 1)
    assert rollup.weighted_say_do_pct == 20
    assert rollup.lead_time_s is None
    assert after_deletion.stage_timings[-1].n == 0


@pytest.mark.parametrize("delete_bead", [False, True])
def test_convoy_remembers_confirmed_shipment_when_evidence_disappears(delete_bead: bool) -> None:
    convoy = _bead("convoy", issue_type="convoy", dependencies=[_edge("tracks", "a", 10)])
    bead = _bead("a", status="closed", closed_at=_ts(72), effort_tier="S")
    drain = DrainSnapshot(recent_runs=(_run("a", 70, "merged", 60),))
    initial = build_flow_capacity(
        [convoy, bead], drain=drain, now_utc=BASE + dt.timedelta(minutes=75)
    )
    assert initial.convoys[0].say_do_pct == initial.convoys[0].weighted_say_do_pct == 100

    result = build_flow_capacity(
        [{**convoy, "dependencies": []}] if delete_bead else [convoy, bead],
        drain=drain if delete_bead else replace(drain, recent_runs=()),
        track_history=initial.track_history,
        now_utc=BASE + dt.timedelta(minutes=80),
    )
    rollup = result.convoys[0]
    assert (rollup.planned_original, rollup.shipped_original, rollup.shipped) == (1, 1, 1)
    assert rollup.descoped == int(delete_bead)
    assert rollup.say_do_pct == rollup.weighted_say_do_pct == 100
    assert result.capacity.convoy_say_do_pct == 100


def test_convoy_requires_delivery_evidence_and_retains_cancelled_work_in_plan() -> None:
    result = build_flow_capacity(
        [
            _bead(
                "convoy",
                issue_type="convoy",
                dependencies=[
                    _edge("tracks", key) for key in ("duplicate", "cancelled", "merge", "merge-sha")
                ],
            ),
            _bead("duplicate", status="closed", closed_at=_ts(80), close_reason="Duplicate"),
            _bead("cancelled", status="closed", closed_at=_ts(80), close_reason="Cancelled"),
            _bead("merge", status="closed", closed_at=_ts(80)),
            _bead("merge-sha", status="closed", closed_at=_ts(80)),
        ],
        runs=[
            _run("duplicate", 79, "draft", 60),
            _run("cancelled", 1500, "merged", 60),
            _run("merge", 75, "merged", 60),
            replace(_run("merge-sha", 79, "failed", 60), merge_sha="abc"),
        ],
        now_utc=NOW,
    )
    convoy = result.convoys[0]
    assert (convoy.planned_original, convoy.shipped_original, convoy.shipped) == (4, 2, 2)
    assert convoy.descoped == 0
    assert convoy.say_do_pct == result.capacity.convoy_say_do_pct == 50


@pytest.mark.parametrize(
    ("points_per_day", "expected_seconds"), [(None, 600), (1000, 600), (432, 800)]
)
def test_eta_uses_longest_open_chain_and_throughput(
    points_per_day: float | None, expected_seconds: float
) -> None:
    rows = [
        _bead(
            "epic",
            issue_type="epic",
            dependencies=[_edge("tracks", key) for key in ("a", "b", "c")],
        ),
        _bead("a", effort_tier="S", dependencies=[_edge("blocks", "outside")]),
        _bead(
            "b", effort_tier="M", dependencies=[_edge("blocks", "a"), _edge("blocks", "shipped")]
        ),
        _bead("c", effort_tier="S"),
        _bead("outside", labels=[]),
        _bead("shipped", status="closed", started_at=_ts(10), closed_at=_ts(14)),
    ]
    result = build_flow_capacity(
        rows,
        drain=DrainSnapshot(recent_runs=(_run("shipped", 10 + 200 / 60, "merged", 50),)),
        rolling_7d_pts_per_day=points_per_day,
        now_utc=NOW.replace(tzinfo=None),
    )
    assert result.convoys[0].remaining_pts == 4
    assert dt.datetime.fromisoformat(result.convoys[0].eta_utc) == NOW + dt.timedelta(
        seconds=expected_seconds
    )


@pytest.mark.parametrize("blocker", ["a", "missing"])
def test_eta_with_cyclic_or_incomplete_graph_is_unknown(blocker: str) -> None:
    rows = [
        _bead("epic", issue_type="epic", dependencies=[_edge("tracks", "a")]),
        _bead("a", effort_tier="S", dependencies=[_edge("blocks", blocker)]),
    ]
    result = build_flow_capacity(rows, rolling_7d_pts_per_day=1, now_utc=NOW)
    assert result.convoys[0].eta_utc == ""


def test_unknown_convoy_creation_and_unrepresentable_eta_leave_metrics_unset() -> None:
    rows = [
        _bead("epic", issue_type="epic", created_at="", dependencies=[_edge("tracks", "a")]),
        _bead("a", effort_tier="S"),
    ]
    result = build_flow_capacity(rows, rolling_7d_pts_per_day=1e-10, now_utc=NOW)
    assert result.convoys[0].planned_original == 0
    assert result.convoys[0].say_do_pct is None
    assert result.convoys[0].eta_utc == ""


def test_live_queues_count_disjoint_prs_and_age_from_source_timestamps() -> None:
    rows = [
        _bead("ready", dependencies=[_edge("blocks", "closed")]),
        _bead("closed", status="closed", labels=[], closed_at=_ts(30)),
        _bead("ready-age-unknown", dependencies=[_edge("blocks", "no-time")]),
        _bead("no-time", status="closed", labels=[]),
        _bead("assigned", assignee="gascity"),
        _bead("blocked", dependencies=[_edge("blocks", "ready")]),
        _bead("is-blocked", is_blocked=True),
        _bead("active"),
        _bead("pr-3"),
    ]
    prs = [
        _pr(1, minutes=49, is_draft=True, draft_polish_passes=2, draft_polish_status="in_progress"),
        _pr(2, minutes=40, is_draft=True, labels=("external-blocker",)),
        _pr(3, minutes=42, is_draft=True, labels=("needs-owner",)),
        _pr(4, minutes=44),
        _pr(5, minutes=50),
        _pr(6, minutes=45, is_draft=True),
        _pr(7, minutes=48, is_draft=True, draft_polish_status="zero_diff"),
        _pr(8, is_draft=True, draft_polish_passes=2),
    ]
    drain = DrainSnapshot(
        repo_slug="o/r",
        active_beads=("active",),
        workers_configured=5,
        shepherd_workers=4,
        draft_polish=(
            DraftPolishEntry("o/r#6", 6, "pr-6", passes=2),
            DraftPolishEntry("other/r#6", 6, "pr-6", last_status="in_progress"),
            DraftPolishEntry("6", 6, "pr-6", last_status="in_progress"),
        ),
        active_shepherd_prs=(
            ShepherdPR("pr-5", "ci_wait_1", 5, ts_utc=_ts(53)),
            ShepherdPR(
                "no-pr-feed", "queued", 10, elapsed_s=60, pr_url="https://example.org/pull/10"
            ),
            ShepherdPR("pr-3", "queued", 3, ts_utc=_ts(48)),
        ),
    )
    result = build_flow_capacity(rows, prs=prs, drain=drain, now_utc=BASE + dt.timedelta(hours=1))
    queues = {queue.queue: queue for queue in result.queue_aging}
    assert {key: queue.depth for key, queue in queues.items()} == {
        "ready_backlog": 2,
        "draft_hold": 5,
        "human_review": 2,
        "ci_merge_queue": 2,
        "auto_polishing": 1,
        "exhausted_or_blocked": 4,
    }
    assert queues["ready_backlog"].oldest_age_s == queues["ready_backlog"].p90_age_s == 1800
    assert queues["draft_hold"].oldest_age_s == 3600
    assert queues["human_review"].p90_age_s == pytest.approx(1068)
    assert queues["ci_merge_queue"].p90_age_s == pytest.approx(384)
    assert queues["ci_merge_queue"].pr_urls == (prs[4].url, "https://example.org/pull/10")
    assert queues["auto_polishing"].pr_urls == (prs[0].url,)
    assert queues["exhausted_or_blocked"].oldest_age_s == 3600
    assert result.capacity.binding_constraint == "HEALTHY"


def test_ci_queue_keeps_entry_time_through_state_changes_and_resets_after_exit() -> None:
    waiting = ShepherdPR("pr-1", "ci_wait_1", 1, ts_utc=_ts(0))
    drain = DrainSnapshot(shepherd_workers=2, active_shepherd_prs=(waiting,))
    initial = build_flow_capacity([], drain=drain, now_utc=BASE + dt.timedelta(minutes=18))
    merging = replace(waiting, state="merge_queue", ts_utc=_ts(19))
    result = build_flow_capacity(
        [],
        drain=replace(drain, active_shepherd_prs=(merging,)),
        ci_queue_history=initial.ci_queue_history,
        now_utc=BASE + dt.timedelta(minutes=29),
    )
    ci = next(queue for queue in result.queue_aging if queue.queue == "ci_merge_queue")
    assert ci.depth == 1
    assert ci.oldest_age_s == ci.p90_age_s == 29 * 60
    assert result.capacity.binding_constraint == "CI_MERGIFY_BOUND"

    exited = build_flow_capacity(
        [], ci_queue_history=result.ci_queue_history, now_utc=BASE + dt.timedelta(minutes=30)
    )
    assert exited.ci_queue_history == ()
    reentered = build_flow_capacity(
        [],
        drain=replace(drain, active_shepherd_prs=(replace(waiting, ts_utc=_ts(31)),)),
        ci_queue_history=exited.ci_queue_history,
        now_utc=BASE + dt.timedelta(minutes=32),
    )
    assert reentered.ci_queue_history[0].entered_at == _ts(31)
    assert reentered.capacity.binding_constraint == "HEALTHY"


@pytest.mark.parametrize("ts_utc", ["", _ts(90)])
def test_ci_queue_ages_from_first_observation_without_usable_timing(ts_utc: str) -> None:
    waiting = ShepherdPR("pr-1", "ci_wait_1", 1, ts_utc=ts_utc)
    drain = DrainSnapshot(shepherd_workers=2, active_shepherd_prs=(waiting,))
    initial = build_flow_capacity([], drain=drain, now_utc=BASE)
    assert initial.capacity.binding_constraint == "HEALTHY"

    merging = replace(waiting, state="merge_queue")
    result = build_flow_capacity(
        [],
        drain=replace(drain, active_shepherd_prs=(merging,)),
        ci_queue_history=initial.ci_queue_history,
        now_utc=BASE + dt.timedelta(minutes=30),
    )
    ci = next(queue for queue in result.queue_aging if queue.queue == "ci_merge_queue")
    assert ci.depth == 1
    assert ci.oldest_age_s == ci.p90_age_s == 30 * 60
    assert result.ci_queue_history[0].entered_at == _ts(0)
    assert result.capacity.binding_constraint == "CI_MERGIFY_BOUND"


def test_needs_owner_drafts_still_count_toward_blocked_worker_threshold() -> None:
    prs = [
        _pr(1, minutes=55, is_draft=True, labels=("external-blocker", "needs-owner")),
        _pr(2, minutes=55, is_draft=True, has_external_blocker=True, has_needs_owner=True),
    ]
    result = build_flow_capacity(
        [],
        prs=prs,
        drain=DrainSnapshot(workers_configured=2),
        now_utc=BASE + dt.timedelta(hours=1),
    )
    queues = {queue.queue: queue for queue in result.queue_aging}
    for name in ("draft_hold", "exhausted_or_blocked", "human_review"):
        assert queues[name].depth == 2
        assert queues[name].p90_age_s == 300
        assert queues[name].pr_urls == tuple(pr.url for pr in prs)
    assert queues["auto_polishing"].depth == 0
    assert result.capacity.binding_constraint == "HUMAN_BANDWIDTH_BOUND"


@pytest.mark.parametrize(
    ("busy", "throttled", "ready", "owner_age", "exhausted", "ci_age", "shepherds", "expected"),
    [
        (17, 3, 41, 240, 0, 20, 2, "HEALTHY"),
        (18, 0, 40, 0, 0, 0, 2, "HEALTHY"),
        (18, 0, 41, 0, 0, 20, 2, "CAPACITY_BOUND"),
        (16, 4, 0, 0, 0, 0, 2, "MEM_BOUND"),
        (0, 0, 0, 241, 0, 0, 2, "HUMAN_BANDWIDTH_BOUND"),
        (0, 0, 0, 0, 20, 0, 2, "HUMAN_BANDWIDTH_BOUND"),
        (18, 0, 41, 241, 0, 30, 1, "HUMAN_BANDWIDTH_BOUND"),
        (0, 0, 0, 0, 0, 21, 2, "CI_MERGIFY_BOUND"),
        (0, 0, 0, 0, 0, 1, 1, "CI_MERGIFY_BOUND"),
        (0, 0, 0, 0, 0, 0, 0, "HEALTHY"),
    ],
)
def test_constraint_thresholds_and_precedence(
    busy: int,
    throttled: int,
    ready: int,
    owner_age: int,
    exhausted: int,
    ci_age: int,
    shepherds: int,
    expected: str,
) -> None:
    drain = DrainSnapshot(
        workers_configured=20,
        shepherd_workers=shepherds,
        active_shepherd_prs=(ShepherdPR("ci", "queued", 123, ts_utc=_ts(1440 - ci_age)),)
        if ci_age
        else (),
    )
    prs = [_pr(1, minutes=1440 - owner_age, has_needs_owner=True)]
    prs += [_pr(i + 2, is_draft=True, has_external_blocker=True) for i in range(exhausted)]
    result = build_flow_capacity(
        [_bead(f"ready-{i}") for i in range(ready)],
        prs=prs,
        drain=drain,
        now_utc=NOW,
        telemetry_history=[
            TelemetrySample(
                _ts(1440),
                workers_busy=busy,
                workers_throttled=throttled,
                workers_idle=20 - busy - throttled,
                ready_backlog=ready,
            )
        ],
    )
    assert result.capacity.binding_constraint == expected
    assert result.capacity.busy_util_pct == busy * 5
    assert result.capacity.starvation_pct == ((20 - busy) * 5 if ready else 0.0)


def test_fleet_utilization_integrates_slot_time_and_ignores_unknown_observations() -> None:
    history = [
        TelemetrySample(
            _ts(0), workers_busy=2, workers_idle=1, workers_throttled=1, ready_backlog=2
        ),
        TelemetrySample(
            _ts(1), workers_busy=1, workers_idle=1, workers_throttled=0, ready_backlog=0
        ),
        TelemetrySample(_ts(4), cpu_pct=3),
        TelemetrySample(_ts(9)),
        TelemetrySample("not a timestamp", workers_busy=100),
    ]
    util = compute_fleet_utilization(reversed(history))
    assert util.busy_util_pct == 50
    assert util.starvation_pct == 20
    assert util.mem_throttled_pct == 10
    assert (util.busy_slot_seconds, util.busy_observed_slot_seconds) == (300, 600)
    assert (util.starved_slot_seconds, util.starvation_observed_slot_seconds) == (120, 600)
    assert compute_fleet_utilization(history[2:]) == FleetUtilization()
    assert compute_fleet_utilization([]) == FleetUtilization()


def test_fleet_utilization_uses_configured_capacity_and_handles_partial_counts() -> None:
    sample = TelemetrySample(_ts(0), workers_busy=2, workers_throttled=1)
    util = compute_fleet_utilization([sample], workers_configured=4)
    assert (util.busy_util_pct, util.starvation_pct, util.mem_throttled_pct) == (50, None, 25)
    assert util.starvation_observed_slot_seconds == 0
    assert compute_fleet_utilization([sample]) == FleetUtilization()
    assert compute_fleet_utilization([sample], workers_configured=1) == FleetUtilization()
    assert (
        compute_fleet_utilization([replace(sample, workers_idle=-1)], workers_configured=4)
        == FleetUtilization()
    )
    util = compute_fleet_utilization([replace(sample, ready_backlog=0)], workers_configured=4)
    assert (util.busy_util_pct, util.starvation_pct, util.mem_throttled_pct) == (50, 0, 25)
    assert util.starvation_observed_slot_seconds == 4


def test_fleet_utilization_excludes_sampling_gaps_and_unobserved_slots() -> None:
    history = [
        TelemetrySample(_ts(0), workers_busy=1, ready_backlog=0),
        TelemetrySample(_ts(1), workers_busy=1, ready_backlog=0),
        TelemetrySample(_ts(6), ready_backlog=0),
        TelemetrySample(_ts(7), ready_backlog=0),
    ]
    util = compute_fleet_utilization(history, workers_configured=1, max_sample_gap_s=120)
    assert (util.busy_slot_seconds, util.busy_observed_slot_seconds) == (60, 60)
    assert (util.starved_slot_seconds, util.starvation_observed_slot_seconds) == (0, 60)


def test_complete_utilization_samples_preserve_historical_capacity_after_resize() -> None:
    result = build_flow_capacity(
        [_bead(f"ready-{index}") for index in range(9)],
        drain=DrainSnapshot(workers_configured=4),
        telemetry_history=[
            TelemetrySample(_ts(0), workers_busy=2, workers_throttled=0, workers_idle=0),
            TelemetrySample(_ts(1), workers_busy=4, workers_throttled=0, workers_idle=0),
            TelemetrySample(_ts(2)),
        ],
        now_utc=NOW,
    )
    assert result.capacity.busy_util_pct == 100
    assert result.capacity.binding_constraint == "CAPACITY_BOUND"
