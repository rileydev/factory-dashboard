from __future__ import annotations

import datetime as dt
import json
import os
import urllib.parse
from pathlib import Path

import pytest

from factory_dashboard import analytics as an
from factory_dashboard.analytics import (
    AnalyticsEngine,
    analytics_to_csv,
    build_analytics,
    build_beads_index,
    read_run_lines,
)
from factory_dashboard.models import TimeBucketMetrics

NOW = dt.datetime(2026, 12, 16, 12, 30, tzinfo=dt.UTC)


def rec(bead: str, end: str, wall: float = 600, cost: float = 1.0, **kw: object) -> dict:
    return {"bead_id": bead, "ts_utc": end, "wall_s": wall, "cost_usd": cost, **kw}


def test_reader_tolerates_bad_lines(tmp_path: Path) -> None:
    p = tmp_path / "r.jsonl"
    p.write_bytes(b'{"bead_id":"a"}\nnot json\n[1]\n\n{"bead_id":"b"}\n{"bead_')
    assert [r["bead_id"] for r in read_run_lines(p)] == ["a", "b"]


def test_reader_missing_dir_and_symlink(tmp_path: Path) -> None:
    assert read_run_lines(tmp_path / "none") == []
    assert read_run_lines(tmp_path) == []
    real = tmp_path / "r"
    real.write_text('{"bead_id":"a"}\n')
    link = tmp_path / "l"
    link.symlink_to(real)
    assert read_run_lines(link) == []


def test_reader_refuses_symlinked_state_directory(tmp_path: Path) -> None:
    target = tmp_path / "other-workspace"
    target.mkdir()
    runs = target / "drain-runs.jsonl"
    runs.write_text('{"bead_id":"other-workspace-task"}\n')
    state_dir = tmp_path / "state"
    state_dir.symlink_to(target, target_is_directory=True)

    assert read_run_lines(runs) == [{"bead_id": "other-workspace-task"}]
    assert read_run_lines(state_dir / runs.name) == []


def test_reader_size_cap_reads_tail(tmp_path: Path) -> None:
    p = tmp_path / "r.jsonl"
    p.write_text("".join(json.dumps({"bead_id": f"b{i}"}) + "\n" for i in range(100)))
    got = read_run_lines(p, max_bytes=200)
    assert got and got[-1]["bead_id"] == "b99"
    assert all(str(r["bead_id"]).startswith("b") for r in got)
    assert len(got) < 100


def test_exact_mode() -> None:
    snap = build_analytics(
        [
            rec("a", "2026-12-16T10:00:00Z", cost=5, exact_cost_usd=2.0),
            rec("b", "2026-12-16T10:00:00Z", cost=5, exact_cost_usd=1.0),
        ],
        litellm_spend_usd=10,
        now=NOW,
    )
    assert snap.attribution_mode == "exact"
    assert snap.total_attributed_cost_usd == 3.0
    assert snap.total_raw_cost_usd == 10.0
    assert snap.unattributed_spend_usd == 7.0


def test_concurrency_weighted_overlap() -> None:
    snap = build_analytics(
        [
            rec("a", "2026-12-16T10:10:00Z", wall=600, cost=4),
            rec("b", "2026-12-16T10:10:00Z", wall=600, cost=4),
            rec("c", "2026-12-16T11:10:00Z", wall=600, cost=3),
        ],
        litellm_spend_usd=5,
        now=NOW,
    )
    assert snap.attribution_mode == "concurrency_weighted"
    by = {t.bead_id: t for t in snap.tasks}
    assert by["a"].attributed_cost_usd == pytest.approx(2.0)
    assert by["c"].attributed_cost_usd == pytest.approx(3.0)
    assert snap.total_attributed_cost_usd == pytest.approx(7.0)
    assert snap.unattributed_spend_usd == 0.0


@pytest.mark.parametrize(
    "second_fields",
    [
        {"end_ts": "2026-12-16T10:10:00Z", "ts_utc": "2026-12-16T12:10:00Z"},
        {},
        {"end_ts": "invalid"},
        {"end_ts": "0001-01-01T00:00:00+14:00"},
    ],
    ids=["recorded-end", "historical-row", "invalid-end", "unrepresentable-end"],
)
def test_end_ts_controls_overlap_and_time_buckets(second_fields: dict[str, str]) -> None:
    completion = "2026-12-16T10:10:00Z"
    snap = build_analytics(
        [
            rec("a", "2026-12-16T11:10:00Z", wall=60, cost=2, end_ts=completion),
            rec("b", completion, wall=60, cost=2, **second_fields),
        ],
        now=NOW,
    )

    assert snap.total_raw_cost_usd == 4.0
    assert snap.total_attributed_cost_usd == 2.0
    assert {task.last_ts_utc for task in snap.tasks} == {completion}
    assert [bucket for bucket in snap.hourly if bucket.runs] == [
        TimeBucketMetrics(
            "2026-12-16T10:00Z", runs=2, wall_s=120, raw_cost_usd=4, attributed_cost_usd=2
        )
    ]


def test_three_way_overlap() -> None:
    snap = build_analytics(
        [
            rec("a", "2026-12-16T10:10:00Z", wall=600, cost=3),
            rec("b", "2026-12-16T10:10:00Z", wall=600, cost=3),
            rec("c", "2026-12-16T10:10:00Z", wall=600, cost=3),
        ],
        litellm_spend_usd=3,
        now=NOW,
    )
    by = {t.bead_id: t for t in snap.tasks}
    for bead in "abc":
        assert by[bead].attributed_cost_usd == pytest.approx(1.0)
    assert snap.total_attributed_cost_usd == pytest.approx(3.0)
    assert snap.unattributed_spend_usd == pytest.approx(0.0)


def test_reader_fifo_does_not_block(tmp_path: Path) -> None:
    fifo = tmp_path / "drain-runs.jsonl"
    os.mkfifo(fifo)
    assert read_run_lines(fifo) == []


def test_reader_tail_on_line_boundary(tmp_path: Path) -> None:
    lines = [json.dumps({"bead_id": f"b{i}"}) + "\n" for i in range(3)]
    p = tmp_path / "r.jsonl"
    p.write_text("".join(lines))
    cap = len(lines[1]) + len(lines[2])
    assert [r["bead_id"] for r in read_run_lines(p, max_bytes=cap)] == ["b1", "b2"]
    got = read_run_lines(p, max_bytes=cap + 3)
    assert [r["bead_id"] for r in got] == ["b1", "b2"]


def test_resumed_single_attempt_not_first_try() -> None:
    snap = build_analytics(
        [rec("a", "2026-12-16T10:00:00Z", is_resume=True, merge_sha="abc")], now=NOW
    )
    assert snap.tasks[0].merged and not snap.tasks[0].first_try_merged


def test_secret_in_pr_url_scrubbed_in_json_and_csv(monkeypatch: pytest.MonkeyPatch) -> None:
    key = "sk key/with+chars=1234"
    monkeypatch.setenv("LITELLM_API_KEY", key)
    encoded = urllib.parse.quote(key, safe="")
    snap = build_analytics(
        [
            rec("a", "2026-12-16T10:00:00Z", pr_url=f"https://x/pr?k={key}"),
            rec("a", "2026-12-16T11:00:00Z", pr_url=f"https://x/pr?k={encoded}"),
        ],
        now=NOW,
    )
    dumped = json.dumps(snap.to_dict())
    text = analytics_to_csv(snap, "tasks")
    for blob in (dumped, text):
        assert key not in blob and encoded not in blob
        assert "[REDACTED]" in blob


def test_partial_overlap_and_mixed_exact_and_no_interval() -> None:
    snap = build_analytics(
        [
            rec("a", "2026-12-16T10:10:00Z", wall=600, cost=2),
            rec("b", "2026-12-16T10:15:00Z", wall=600, cost=2),  # half overlap
            rec("x", "2026-12-16T09:00:00Z", cost=9, exact_cost_usd=1.0),
            rec("z", "garbage", wall=0, cost=1.5),
        ],
        now=NOW,
    )
    by = {t.bead_id: t for t in snap.tasks}
    assert by["a"].attributed_cost_usd == pytest.approx(2 * 0.75)
    assert by["b"].attributed_cost_usd == pytest.approx(2 * 0.75)
    assert by["x"].attributed_cost_usd == 1.0
    assert by["z"].attributed_cost_usd == 1.5
    assert snap.unattributed_spend_usd is None


@pytest.mark.parametrize(
    ("records", "spend", "unattributed"),
    [([], None, None), ([], -1, 0.0), ([{"no": "bead"}], 3, 3.0)],
)
def test_empty_snapshot(
    records: list[dict[str, object]], spend: float | None, unattributed: float | None
) -> None:
    snap = build_analytics(records, litellm_spend_usd=spend, now=NOW)
    assert snap.attribution_mode == "empty"
    assert snap.unattributed_spend_usd == unattributed
    assert snap.available
    for view, count, first, last in (
        ("hourly", 48, "2026-12-14T13:00Z", "2026-12-16T12:00Z"),
        ("daily", 30, "2026-11-17", "2026-12-16"),
        ("monthly", 12, "2026-01", "2026-12"),
    ):
        buckets = getattr(snap, view)
        assert len(buckets) == count
        assert buckets[0].bucket == first and buckets[-1].bucket == last
        assert all(bucket == TimeBucketMetrics(bucket.bucket) for bucket in buckets)
        assert analytics_to_csv(snap, view).splitlines()[1:] == [
            f"{bucket.bucket},0,0,0,0,0" for bucket in buckets
        ]


ISSUES = [
    {"id": "E-1", "title": "Epic one", "status": "open", "issue_type": "epic"},
    {
        "id": "C-1",
        "title": "Convoy",
        "status": "open",
        "issue_type": "convoy",
        "dependencies": [{"type": "tracks", "depends_on_id": "t-2"}],
    },
    {
        "id": "t-1",
        "title": "Live title",
        "status": "closed",
        "issue_type": "task",
        "dependencies": [{"type": "parent-child", "depends_on_id": "E-1"}],
    },
    {"id": "t-2", "status": "in-progress", "issue_type": "task"},
    {"id": "t-3", "status": "blocked", "parent": "E-1"},
    {"id": "t-4", "status": "open", "dependencies": ["E-1", 5, {"type": "x"}]},
    {"id": "t-5", "status": "open", "parent": "t-1"},  # parent not an epic
    "junk",
]


def test_beads_join_and_epics() -> None:
    idx = build_beads_index(ISSUES)
    assert idx.parent == {"t-1": "E-1", "t-2": "C-1", "t-3": "E-1"}
    snap = build_analytics(
        [
            rec("t-1", "2026-12-16T09:00:00Z", status="draft", cost=1),
            rec("t-1", "2026-12-16T10:00:00Z", status="draft", cost=1, merge_sha="abc"),
            rec("t-2", "2026-12-16T11:00:00Z", status="draft", cost=2, title="T2"),
            rec("t-9", "2026-12-16T11:30:00Z", status="pass", outcome="merged", merge_sha="f"),
            rec("t-8", "2026-12-16T11:40:00Z", status="draft", cost=1),
            rec("t-3", "2026-12-16T11:45:00Z", cost=1, outcome="merged"),
        ],
        idx,
        now=NOW,
        project_slug="p",
    )
    by = {t.bead_id: t for t in snap.tasks}
    assert by["t-1"].live_status == "closed" and by["t-1"].has_merge_evidence
    assert by["t-1"].merged
    assert by["t-1"].title == "Live title"
    assert by["t-1"].attempts == 2 and not by["t-1"].first_try_merged
    assert [r.ts_utc for r in by["t-1"].runs] == sorted(r.ts_utc for r in by["t-1"].runs)
    assert by["t-1"].epic_title == "Epic one" and by["t-1"].project_slug == "p"
    assert by["t-2"].live_status == "in_progress" and not by["t-2"].merged
    assert by["t-2"].title == "T2" and by["t-2"].epic_id == "C-1"
    assert by["t-9"].live_status == "closed" and by["t-9"].first_try_merged
    assert by["t-8"].live_status == "draft"
    assert by["t-3"].live_status == "blocked"
    assert by["t-3"].has_merge_evidence and not by["t-3"].merge_sha
    epics = {e.epic_id: e for e in snap.epics}
    assert epics["E-1"].total_tasks == 2 and epics["E-1"].merged_tasks == 1
    assert epics["E-1"].cost_per_merged_task_usd == pytest.approx(epics["E-1"].attributed_cost_usd)
    assert epics["C-1"].cost_per_merged_task_usd is None
    assert epics["E-1"].status == "open"


@pytest.mark.parametrize(
    ("run_fields", "close_reason", "expected"),
    [
        ({}, "", True),
        ({}, "Merged via Gas City (https://example.com/pr/1)", True),
        ({"outcome": "draft", "merge_sha": ""}, "Manually closed after review", False),
        ({"outcome": "draft"}, "", False),
        ({"merge_sha": ""}, "", False),
        ({"merge_sha": "  "}, "", False),
        ({"is_resume": True}, "", False),
        ({"human_override": True}, "", False),
        ({"human_override": False, "promotion_source": "builder"}, "", True),
        ({"promotion_source": "external"}, "", False),
        ({"draft_status": "merged_external"}, "", False),
        ({"docs_sync": "reconciled"}, "", False),
        ({"failure_reason": "gate_override"}, "", False),
        ({}, "Merged manually", False),
        ({}, "Operator gate override", False),
        ({}, "PR merged manually after review", False),
    ],
)
def test_first_try_requires_unassisted_drain_merge(
    run_fields: dict[str, object], close_reason: str, expected: bool
) -> None:
    index = build_beads_index([{"id": "t-1", "status": "closed", "close_reason": close_reason}])
    fields = {"outcome": "merged", "merge_sha": "abc", **run_fields}
    record = rec("t-1", "2026-12-16T09:00:00Z", **fields)

    (task,) = build_analytics([record], index, now=NOW).tasks

    assert task.merged  # Existing rollups count a closed bead even without merge evidence.
    assert task.first_try_merged is expected


def test_buckets() -> None:
    snap = build_analytics(
        [
            rec("a", "2026-12-16T12:10:00Z", wall=0, cost=1, merge_sha="s"),
            rec("b", "2026-12-14T11:10:00Z", wall=0, cost=1),  # outside 48h
            rec("c", "2025-12-05T11:10:00+00:00", wall=0, cost=1),  # 12th month
            rec("d", "2020-01-01T00:00:00Z", wall=0, cost=1),  # out of range
        ],
        now=NOW,
    )
    assert len(snap.hourly) == 48 and len(snap.daily) == 30 and len(snap.monthly) == 12
    assert snap.hourly[-1].bucket == "2026-12-16T12:00Z"
    assert snap.hourly[-1].runs == 1 and snap.hourly[-1].merged_runs == 1
    assert sum(b.runs for b in snap.hourly) == 1
    assert snap.daily[-1].bucket == "2026-12-16" and snap.daily[-1].runs == 1
    assert sum(b.runs for b in snap.daily) == 2
    assert snap.monthly[0].bucket == "2026-01"
    assert snap.monthly[-1].bucket == "2026-12"
    assert snap.monthly[-1].runs == 2
    assert sum(b.runs for b in snap.monthly) == 2


def test_monthly_year_wrap() -> None:
    now = dt.datetime(2026, 2, 3, tzinfo=dt.UTC)
    snap = build_analytics([rec("a", "2026-02-01T00:00:00Z")], now=now)
    assert snap.monthly[0].bucket == "2025-03"
    assert snap.monthly[-1].bucket == "2026-02"


def test_csv_formula_and_secret_safety(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "supersecretvalue")
    snap = build_analytics(
        [
            rec(
                "t-1",
                "2026-12-16T10:00:00Z",
                title="=HYPERLINK(1)",
                cost=1.5,
                failure_reason="token supersecretvalue sk-abcdefghijkl",
            ),
            rec("t-2", "2026-12-16T10:30:00Z", title="@x", wall=0),
            rec("t-3", "2026-12-16T10:40:00Z", title="+1", wall=0),
            rec("t-4", "2026-12-16T10:50:00Z", title="-1", wall=0),
            rec("t-5", "2026-12-16T10:55:00Z", title="\tx", wall=0),
        ],
        build_beads_index(ISSUES + [{"id": "t-1", "status": "open"}]),
        now=NOW,
    )
    text = analytics_to_csv(snap, "tasks")
    assert "'=HYPERLINK(1)" in text and "'@x" in text and "'+1" in text and "'-1" in text
    assert "'\tx" in text
    assert text.splitlines()[0].startswith("bead_id,title")
    assert "1.5" in text
    leaky = rec("a", "2026-12-16T10:00:00Z", title="Bearer abcdefgh12345 supersecretvalue")
    assert "supersecretvalue" not in analytics_to_csv(build_analytics([leaky], now=NOW))
    assert "supersecretvalue" not in repr(snap)
    assert "sk-abcdefghijkl" not in repr(snap)
    assert "[REDACTED]" in repr(snap)


@pytest.mark.parametrize("secret", ["!", "z!", "z~!"])
def test_short_configured_secret_in_exports(monkeypatch: pytest.MonkeyPatch, secret: str) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", secret)
    encoded = urllib.parse.quote(secret, safe="")
    snap = build_analytics(
        [rec("t-1", "2026-12-16T10:00:00Z", title=f"token {secret} {encoded}")], now=NOW
    )
    expected_title = "token [REDACTED] [REDACTED]"
    assert expected_title in json.dumps(snap.to_dict())
    assert expected_title in analytics_to_csv(snap, "tasks")


def test_csv_views_and_errors() -> None:
    snap = build_analytics([rec("t-1", "2026-12-16T10:00:00Z")], build_beads_index(ISSUES), now=NOW)
    assert analytics_to_csv(snap, "epics").startswith("epic_id,")
    assert "E-1" in analytics_to_csv(snap, "epics")
    for view, n in (("hourly", 48), ("daily", 30), ("monthly", 12)):
        assert len(analytics_to_csv(snap, view).splitlines()) == n + 1
    with pytest.raises(ValueError):
        analytics_to_csv(snap, "bogus")
    assert an.csv_safe(None) == "" and an.csv_safe(True) == "true"
    assert an.csv_safe(0.0) == "0" and an.csv_safe(3) == "3"


@pytest.mark.parametrize(
    ("status", "is_blocked", "expected"),
    [
        ("open", True, "blocked"),
        ("open", False, "open"),
        ("blocked", False, "blocked"),
        ("in-progress", True, "in_progress"),
        ("closed", True, "closed"),
    ],
)
def test_engine_joins_blocked_beads_status(
    tmp_path: Path, status: str, is_blocked: bool, expected: str
) -> None:
    path = tmp_path / "drain-runs.jsonl"
    path.write_text(json.dumps(rec("a", "2026-12-16T10:00:00Z", status="draft")) + "\n")
    engine = AnalyticsEngine(
        path,
        beads_loader=lambda: [{"id": "a", "status": status, "is_blocked": is_blocked}],
        now=lambda: NOW,
    )

    snapshot = engine.snapshot()

    assert snapshot.available
    (task,) = snapshot.tasks
    assert task.live_status == expected
    assert task.merged == (expected == "closed")
    assert not task.has_merge_evidence


def test_engine_caching_and_failures(tmp_path: Path) -> None:
    p = tmp_path / "drain-runs.jsonl"
    p.write_text(json.dumps(rec("a", "2026-12-16T10:00:00Z")) + "\n")
    calls = {"beads": 0}
    t = [0.0]

    def beads() -> list[object]:
        calls["beads"] += 1
        return ISSUES

    eng = AnalyticsEngine(
        p,
        beads_loader=beads,
        litellm_spend_loader=lambda: 4.0,
        cache_ttl_s=10,
        clock=lambda: t[0],
        now=lambda: NOW,
    )
    first = eng.snapshot()
    assert eng.snapshot() is first and calls["beads"] == 1
    assert first.unattributed_spend_usd == 3.0
    t[0] = 11
    assert eng.snapshot() is not first and calls["beads"] == 2

    def boom() -> list[object]:
        raise RuntimeError("x")

    def boom_spend() -> float:
        raise RuntimeError("x")

    eng2 = AnalyticsEngine(p, beads_loader=boom, litellm_spend_loader=boom_spend, now=lambda: NOW)
    snap = eng2.snapshot()
    assert snap.available and snap.unattributed_spend_usd is None

    eng3 = AnalyticsEngine(p, beads_loader=lambda: [], now=lambda: NOW)
    eng3._build = lambda: (_ for _ in ()).throw(ValueError("bad"))  # type: ignore[method-assign]
    bad = eng3.snapshot()
    assert not bad.available and "ValueError" in bad.error


def test_load_beads_via_bd(monkeypatch: pytest.MonkeyPatch) -> None:
    class P:
        def __init__(self, rc: int, out: str) -> None:
            self.returncode, self.stdout = rc, out

    seen: dict[str, object] = {}

    def run_ok(*a: object, **k: object) -> P:
        assert a[0] == ["bd", "list", "--all", "--limit", "0", "--json"]
        seen.update(k)
        return P(0, '[{"id": "x"}]')

    monkeypatch.setenv("BEADS_DIR", "/inherited")
    monkeypatch.setattr(an.subprocess, "run", run_ok)
    assert an.load_beads_via_bd(Path("/repo"), Path("/beads")) == [{"id": "x"}]
    assert seen["cwd"] == "/repo" and seen["env"]["BEADS_DIR"] == "/beads"  # type: ignore[index]
    assert an.load_beads_via_bd(Path("/repo")) == [{"id": "x"}]
    assert "BEADS_DIR" not in seen["env"]  # type: ignore[operator]
    monkeypatch.setattr(an.subprocess, "run", lambda *a, **k: P(0, '{"issues": [{"id": "y"}]}'))
    assert an.load_beads_via_bd() == [{"id": "y"}]
    monkeypatch.setattr(an.subprocess, "run", lambda *a, **k: P(0, "[]"))
    assert an.load_beads_via_bd() == []
    monkeypatch.setattr(an.subprocess, "run", lambda *a, **k: P(1, ""))
    assert an.load_beads_via_bd() is None
    monkeypatch.setattr(an.subprocess, "run", lambda *a, **k: P(0, "{}"))
    assert an.load_beads_via_bd() is None

    def missing(*a: object, **k: object) -> P:
        raise FileNotFoundError

    monkeypatch.setattr(an.subprocess, "run", missing)
    assert an.load_beads_via_bd() is None
