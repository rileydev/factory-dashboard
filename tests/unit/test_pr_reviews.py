from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from factory_dashboard.models import DraftPolishEntry, DrainSnapshot, ShepherdPR
from factory_dashboard.pr_reviews import (
    PRReviewsService,
    fetch_open_factory_prs,
    list_review_summaries,
    read_bead_reviews,
    validate_bead_id,
)


def _review(verdict: str = "APPROVE", body: str = "ok") -> str:
    return f"# Review\n- Timestamp: 2026-12-15T10:00:00Z\n- Verdict: {verdict}\n\n" + body + "\n"


def _write(state: Path, bead: str, name: str, text: str) -> Path:
    d = state / "reviews" / bead
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(text)
    return p


class FakeRunner:
    def __init__(self, payload: Any = None, rc: int = 0, exc: Exception | None = None):
        self.payload = payload if payload is not None else []
        self.rc = rc
        self.exc = exc
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        if self.exc:
            raise self.exc
        out = self.payload if isinstance(self.payload, str) else json.dumps(self.payload)
        return subprocess.CompletedProcess(cmd, self.rc, out, "boom" if self.rc else "")


def _pr(number: int, bead: str, **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "number": number,
        "title": f"t{number}",
        "url": f"https://x/{number}",
        "headRefName": f"hta/gc/{bead}",
        "headRefOid": "abc",
        "isDraft": False,
        "labels": [],
        "statusCheckRollup": [],
        "mergeStateStatus": "CLEAN",
        "updatedAt": "2026-12-15T00:00:00Z",
    }
    base.update(kw)
    return base


@pytest.mark.parametrize(
    "bad", ["", "..", "a/b", "a\\b", "../x", "a..b", ".hidden", "-x", "a" * 65, "a b", "fd-03\n"]
)
def test_validate_rejects(bad: str) -> None:
    with pytest.raises(ValueError):
        validate_bead_id(bad)


def test_validate_accepts() -> None:
    assert validate_bead_id("fd-03") == "fd-03"
    assert validate_bead_id("a.b_c-1") == "a.b_c-1"


def test_read_missing_dir(tmp_path: Path) -> None:
    assert read_bead_reviews(tmp_path, "fd-03") == ()
    assert list_review_summaries(tmp_path) == {}


def test_read_rejects_traversal(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        read_bead_reviews(tmp_path, "../etc")


def test_parse_chairs_and_counts(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "b1",
        "round-11-chair2-opus.md",
        _review("REQUEST_CHANGES", "[P0] a\n[p1] b\n[P1] c\n[P2] d"),
    )
    _write(tmp_path, "b1", "round-1-chair1-astra.md", _review("APPROVE", "- [P2] nit [P2]"))
    _write(tmp_path, "b1", "round-2-chair1-astra.md", "no header\n")
    _write(tmp_path, "b1", "notes.md", "ignored")
    arts = read_bead_reviews(tmp_path, "b1")
    assert [a.summary.filename for a in arts] == [
        "round-1-chair1-astra.md",
        "round-2-chair1-astra.md",
        "round-11-chair2-opus.md",
    ]
    first, second, last = arts
    assert first.summary.verdict == "APPROVE"
    assert first.summary.ts_utc == "2026-12-15T10:00:00Z"
    assert first.summary.p2_count == 2
    assert first.summary.chair == "chair1-astra"
    assert second.summary.verdict == ""
    assert last.summary.verdict == "REQUEST_CHANGES"
    assert (last.summary.p0_count, last.summary.p1_count, last.summary.p2_count) == (1, 2, 1)
    assert last.body_md.startswith("[P0] a")


def test_header_markers_not_counted(tmp_path: Path) -> None:
    _write(tmp_path, "b1", "round-1-c.md", "- Verdict: APPROVE [P0]\n\nbody\n")
    (a,) = read_bead_reviews(tmp_path, "b1")
    assert a.summary.p0_count == 0


@pytest.mark.parametrize("verdict", ["APPROVE", "REQUEST_CHANGES"])
def test_v43_review_header(tmp_path: Path, verdict: str) -> None:
    timestamp = "2026-12-15T10:00:00Z"
    body = "- Verdict: APPROVE\n[P0] a\n[P1] b\n[P2] c"
    _write(
        tmp_path,
        "fd-03",
        "round-12-chair2-opus.md",
        f"# R_lean fd-03 r12 chair2-opus ({timestamp}) {verdict}\n\n{body}\n",
    )

    (artifact,) = read_bead_reviews(tmp_path, "fd-03")
    summary = artifact.summary
    assert (summary.bead_id, summary.round_num, summary.chair) == ("fd-03", 12, "chair2-opus")
    assert (summary.verdict, summary.ts_utc) == (verdict, timestamp)
    assert (summary.p0_count, summary.p1_count, summary.p2_count) == (1, 1, 1)
    assert artifact.body_md == body
    assert list_review_summaries(tmp_path) == {"fd-03": (summary,)}


def test_v43_review_header_in_body_is_not_metadata(tmp_path: Path) -> None:
    header = "# R_lean b1 r1 chair1-astra (2026-12-15T10:00:00Z) APPROVE"
    _write(tmp_path, "b1", "round-1-chair1-astra.md", f"# Review\n\n{header}\n")

    (artifact,) = read_bead_reviews(tmp_path, "b1")

    assert artifact.summary.verdict == artifact.summary.ts_utc == ""
    assert artifact.body_md == header


def test_symlink_file_refused(tmp_path: Path) -> None:
    real = tmp_path / "real.md"
    real.write_text(_review())
    d = tmp_path / "reviews" / "b1"
    d.mkdir(parents=True)
    (d / "round-1-c.md").symlink_to(real)
    assert read_bead_reviews(tmp_path, "b1") == ()


def test_symlink_bead_dir_refused(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    (other / "round-1-c.md").write_text(_review())
    (tmp_path / "reviews").mkdir()
    (tmp_path / "reviews" / "b1").symlink_to(other, target_is_directory=True)
    assert read_bead_reviews(tmp_path, "b1") == ()
    assert list_review_summaries(tmp_path) == {}


def test_symlink_reviews_and_state_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    _write(real, "b1", "round-1-c.md", _review())
    link_state = tmp_path / "state"
    link_state.symlink_to(real, target_is_directory=True)
    assert read_bead_reviews(link_state, "b1") == ()
    st = tmp_path / "st"
    st.mkdir()
    (st / "reviews").symlink_to(real / "reviews", target_is_directory=True)
    assert read_bead_reviews(st, "b1") == ()
    assert list_review_summaries(st) == {}


def test_list_summaries_skips_invalid_and_empty(tmp_path: Path) -> None:
    _write(tmp_path, "b1", "round-1-c.md", _review())
    _write(tmp_path, "b2", "junk.txt", "x")
    _write(tmp_path, ".bad", "round-1-c.md", _review())
    (tmp_path / "reviews" / "afile").write_text("x")
    out = list_review_summaries(tmp_path)
    assert list(out) == ["b1"]
    assert out["b1"][0].bead_id == "b1"


def test_fetch_command_and_filter() -> None:
    r = FakeRunner(
        [
            _pr(2, "fd-02"),
            _pr(1, "fd-01", headRefName="other/fd-01"),
            _pr(3, "x", headRefName="hta/gc/"),
        ]
    )
    prs = fetch_open_factory_prs("o/r", "hta/gc/", runner=r)
    assert [p.bead_id for p in prs] == ["fd-02"]
    cmd = r.calls[0]
    assert cmd[:7] == ["gh", "pr", "list", "--repo", "o/r", "--state", "open"]
    assert "--limit" in cmd and "100" in cmd and "--json" in cmd
    assert prs[0].branch == "hta/gc/fd-02"
    assert prs[0].head_sha == "abc"
    assert prs[0].merge_state_status == "CLEAN"


def test_fetch_default_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    r = FakeRunner([_pr(1, "a")])
    monkeypatch.setattr(subprocess, "run", r)
    assert len(fetch_open_factory_prs("o/r")) == 1


def test_created_at_is_requested_and_retained_in_feed(tmp_path: Path) -> None:
    created = "2026-12-14T09:30:00Z"
    runner = FakeRunner([_pr(1, "a", createdAt=created), _pr(2, "b"), _pr(3, "c", createdAt=None)])
    service = PRReviewsService(tmp_path, "o/r", runner=runner)

    snapshot = service.get_snapshot()

    (cmd,) = runner.calls
    assert "createdAt" in cmd[cmd.index("--json") + 1].split(",")
    assert [pr.created_at for pr in snapshot.prs] == [created, "", ""]
    assert snapshot.to_dict()["prs"][0]["created_at"] == created


def _chk(**kw: Any) -> dict[str, Any]:
    return kw


@pytest.mark.parametrize(
    ("rollup", "expected"),
    [
        ([], "none"),
        ([_chk(name="a", status="COMPLETED", conclusion="SUCCESS")], "passed"),
        (
            [
                _chk(name="a", status="COMPLETED", conclusion="SUCCESS"),
                _chk(name="b", status="COMPLETED", conclusion="SKIPPED"),
                _chk(name="c", status="COMPLETED", conclusion="NEUTRAL"),
            ],
            "passed",
        ),
        ([_chk(name="a", status="IN_PROGRESS", conclusion="")], "pending"),
        ([_chk(name="a", status="QUEUED")], "pending"),
        ([_chk(name="a", status="COMPLETED", conclusion="FAILURE")], "failed"),
        ([_chk(name="a", status="COMPLETED", conclusion="TIMED_OUT")], "failed"),
        ([_chk(name="a", status="COMPLETED", conclusion="CANCELLED")], "failed"),
        ([_chk(name="a", status="COMPLETED", conclusion="ACTION_REQUIRED")], "failed"),
        (
            [
                _chk(name="a", status="IN_PROGRESS"),
                _chk(name="b", status="COMPLETED", conclusion="FAILURE"),
            ],
            "failed",
        ),
        ([_chk(context="ci/x", state="SUCCESS")], "passed"),
        ([_chk(context="ci/x", state="PENDING")], "pending"),
        ([_chk(context="ci/x", state="EXPECTED")], "pending"),
        ([_chk(context="ci/x", state="ERROR")], "failed"),
        ([_chk(context="ci/x", state="FAILURE")], "failed"),
        ([_chk(name="a", status="COMPLETED", conclusion="STALE")], "none"),
        (["junk", 3], "none"),
    ],
)
def test_ci_state(rollup: list[Any], expected: str) -> None:
    prs = fetch_open_factory_prs("o/r", runner=FakeRunner([_pr(1, "a", statusCheckRollup=rollup)]))
    assert prs[0].ci_state == expected


def test_advisory_vercel_ignored() -> None:
    rollup = [
        _chk(name="CI", status="COMPLETED", conclusion="SUCCESS"),
        _chk(context="Vercel – preview", state="FAILURE"),
    ]
    (pr,) = fetch_open_factory_prs(
        "o/r", runner=FakeRunner([_pr(1, "a", statusCheckRollup=rollup)])
    )
    assert pr.ci_state == "passed"
    assert [c.advisory for c in pr.checks] == [False, True]
    only = [_chk(context="vercel", state="FAILURE")]
    (pr2,) = fetch_open_factory_prs("o/r", runner=FakeRunner([_pr(1, "a", statusCheckRollup=only)]))
    assert pr2.ci_state == "none"
    (pr3,) = fetch_open_factory_prs(
        "o/r",
        advisory_status_contexts=(),
        runner=FakeRunner([_pr(1, "a", statusCheckRollup=only)]),
    )
    assert pr3.ci_state == "failed"


def test_null_rollup() -> None:
    (pr,) = fetch_open_factory_prs("o/r", runner=FakeRunner([_pr(1, "a", statusCheckRollup=None)]))
    assert pr.checks == () and pr.ci_state == "none"


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        ([], "none"),
        (["merge-queue"], "eligible"),
        (["merge-queue", "merge-queue-queued"], "queued"),
        (["merge-queue-checking", "merge-queue-queued"], "checking"),
        (["merge-queue-dequeued"], "dequeued"),
    ],
)
def test_mergify(labels: list[str], expected: str) -> None:
    (pr,) = fetch_open_factory_prs(
        "o/r", runner=FakeRunner([_pr(1, "a", labels=[{"name": n} for n in labels])])
    )
    assert pr.mergify_state == expected


def test_badges() -> None:
    labels = [{"name": "external-blocker"}, "needs-owner"]
    (pr,) = fetch_open_factory_prs(
        "o/r", runner=FakeRunner([_pr(1, "a", labels=labels, isDraft=True)])
    )
    assert pr.has_external_blocker and pr.has_needs_owner and pr.is_draft
    (pr2,) = fetch_open_factory_prs("o/r", runner=FakeRunner([_pr(1, "a")]))
    assert not pr2.has_external_blocker and not pr2.has_needs_owner


@pytest.mark.parametrize(
    "runner",
    [
        FakeRunner(rc=1),
        FakeRunner(exc=FileNotFoundError("gh")),
        FakeRunner(exc=subprocess.TimeoutExpired("gh", 1)),
        FakeRunner("not json"),
        FakeRunner({"a": 1}),
    ],
)
def test_fetch_errors(runner: FakeRunner) -> None:
    with pytest.raises(RuntimeError):
        fetch_open_factory_prs("o/r", runner=runner)


def test_service_ttl_cache(tmp_path: Path) -> None:
    now = [0.0]
    r = FakeRunner([_pr(1, "a")])
    svc = PRReviewsService(tmp_path, "o/r", cache_ttl_s=10, runner=r, clock=lambda: now[0])
    assert svc.get_snapshot().available
    now[0] = 9.0
    svc.get_snapshot()
    assert len(r.calls) == 1
    now[0] = 10.0
    svc.get_snapshot()
    assert len(r.calls) == 2


def test_service_join(tmp_path: Path) -> None:
    _write(tmp_path, "a", "round-1-chair1-x.md", _review())
    r = FakeRunner([_pr(7, "a"), _pr(8, "b")])
    svc = PRReviewsService(tmp_path, "o/r", runner=r)
    drain = DrainSnapshot(
        repo_slug="o/r",
        active_shepherd_prs=(ShepherdPR(bead_id="a", state="polishing", pr_number=7),),
        draft_polish=(
            DraftPolishEntry(key="o/r#8", pr_number=8, bead_id="b", passes=3, last_status="retry"),
        ),
    )
    snap = svc.get_snapshot(drain)
    assert snap.available and snap.error == ""
    p7, p8 = snap.prs
    assert p7.shepherd_state == "polishing" and len(p7.reviews) == 1
    assert p8.draft_polish_passes == 3 and p8.draft_polish_status == "retry"
    assert p8.shepherd_state == "" and p8.reviews == ()
    assert "a" in snap.review_index
    assert svc.list_reviews() == snap.review_index
    assert len(svc.get_bead_reviews("a")) == 1
    # shepherd fallback by bead id
    drain2 = DrainSnapshot(active_shepherd_prs=(ShepherdPR(bead_id="b", state="s", pr_number=0),))
    assert svc.get_snapshot(drain2).prs[1].shepherd_state == "s"
    # no drain
    assert svc.get_snapshot().prs[0].shepherd_state == ""


def test_shepherd_join_skips_other_repo(tmp_path: Path) -> None:
    svc = PRReviewsService(tmp_path, "o/r", runner=FakeRunner([_pr(7, "a"), _pr(8, "b")]))
    drain = DrainSnapshot(
        repo_slug="other/r",
        active_shepherd_prs=(ShepherdPR(bead_id="b", state="polishing", pr_number=7),),
    )

    snap = svc.get_snapshot(drain)

    assert snap.available
    assert [(pr.number, pr.shepherd_state) for pr in snap.prs] == [(7, ""), (8, "")]


def test_polish_key_is_repo_qualified(tmp_path: Path) -> None:
    svc = PRReviewsService(tmp_path, "o/r", runner=FakeRunner([_pr(7, "a")]))
    drain = DrainSnapshot(
        repo_slug="o/r",
        draft_polish=(
            DraftPolishEntry(key="other/r#7", pr_number=7, bead_id="a", passes=9),
            DraftPolishEntry(key="o/r#7", pr_number=7, bead_id="a", passes=1),
            DraftPolishEntry(key="7", pr_number=7, bead_id="a", passes=3, last_status="retry"),
        ),
    )
    (pr,) = svc.get_snapshot(drain).prs
    assert (pr.draft_polish_passes, pr.draft_polish_status) == (1, "")
    only_other = DrainSnapshot(
        draft_polish=(DraftPolishEntry(key="other/r#7", pr_number=7, bead_id="a", passes=9),)
    )
    assert svc.get_snapshot(only_other).prs[0].draft_polish_passes == 0


@pytest.mark.parametrize(
    ("repo_slug", "bead_id", "expected"),
    [
        ("o/r", "b", (3, "retry")),
        ("o/r", "a", (0, "")),
        ("other/r", "b", (0, "")),
        ("", "b", (0, "")),
    ],
)
def test_legacy_polish_requires_matching_repo_and_bead(
    tmp_path: Path, repo_slug: str, bead_id: str, expected: tuple[int, str]
) -> None:
    svc = PRReviewsService(tmp_path, "o/r", runner=FakeRunner([_pr(8, "b")]))
    drain = DrainSnapshot(
        repo_slug=repo_slug,
        draft_polish=(
            DraftPolishEntry(key="8", pr_number=8, bead_id=bead_id, passes=3, last_status="retry"),
        ),
    )

    (pr,) = svc.get_snapshot(drain).prs

    assert (pr.draft_polish_passes, pr.draft_polish_status) == expected


def test_trailing_newline_filename_ignored(tmp_path: Path) -> None:
    _write(tmp_path, "b1", "round-1-chair.md\n", _review())
    assert read_bead_reviews(tmp_path, "b1") == ()


def test_fifo_and_dir_entries_skipped(tmp_path: Path) -> None:
    d = tmp_path / "reviews" / "b1"
    d.mkdir(parents=True)
    os.mkfifo(d / "round-1-fifo.md")
    (d / "round-2-dir.md").mkdir()
    assert read_bead_reviews(tmp_path, "b1") == ()


def test_slow_fetch_does_not_consume_ttl(tmp_path: Path) -> None:
    now = [0.0]

    class Slow(FakeRunner):
        def __call__(self, cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            now[0] += 20.0
            return super().__call__(cmd, **kw)

    r = Slow([_pr(1, "a")])
    svc = PRReviewsService(tmp_path, "o/r", cache_ttl_s=10, runner=r, clock=lambda: now[0])
    svc.get_snapshot()
    svc.get_snapshot()
    assert len(r.calls) == 1


def test_service_gh_failure(tmp_path: Path) -> None:
    _write(tmp_path, "a", "round-1-c.md", _review())
    svc = PRReviewsService(tmp_path, "o/r", runner=FakeRunner(rc=1))
    snap = svc.get_snapshot()
    assert not snap.available
    assert snap.repo_slug == "o/r"
    assert "gh pr list failed" in snap.error
    assert "a" in snap.review_index
    assert snap.checked_utc


def test_service_missing_slug(tmp_path: Path) -> None:
    r = FakeRunner([])
    snap = PRReviewsService(tmp_path, "", runner=r).get_snapshot()
    assert not snap.available and snap.error and not r.calls


def test_failure_not_cached(tmp_path: Path) -> None:
    r = FakeRunner(rc=1)
    svc = PRReviewsService(tmp_path, "o/r", runner=r, clock=lambda: 0.0)
    svc.get_snapshot()
    svc.get_snapshot()
    assert len(r.calls) == 2


def _drain(slug: str) -> DrainSnapshot:
    return DrainSnapshot(state="running", repo_slug=slug)


def test_slug_provider_is_resolved_once_per_snapshot(tmp_path: Path) -> None:
    r = FakeRunner([_pr(1, "a")])
    slugs = iter(("o/provided", "o/next"))
    svc = PRReviewsService(tmp_path, "", slug_provider=slugs.__next__, runner=r)
    snap = svc.get_snapshot(_drain("o/drain"))
    assert snap.available and snap.repo_slug == "o/provided"
    assert "o/provided" in r.calls[0]
    assert svc.get_snapshot().repo_slug == "o/next"


def test_explicit_slug_skips_provider(tmp_path: Path) -> None:
    r = FakeRunner([_pr(1, "a")])

    def slug_provider() -> str:
        pytest.fail("the explicit slug should bypass the provider")

    svc = PRReviewsService(tmp_path, "o/explicit", slug_provider=slug_provider, runner=r)
    snap = svc.get_snapshot(_drain("o/drain"))
    assert snap.repo_slug == "o/explicit"
    assert "o/explicit" in r.calls[0]


@pytest.mark.parametrize("drain_slug", ["", "o/drain"])
def test_empty_slug_without_provider_errors(tmp_path: Path, drain_slug: str) -> None:
    r = FakeRunner([])
    snap = PRReviewsService(tmp_path, "", runner=r).get_snapshot(_drain(drain_slug))
    assert not snap.available and snap.error == "repo_slug not configured" and not r.calls


def test_cache_is_keyed_by_slug(tmp_path: Path) -> None:
    r = FakeRunner([_pr(1, "a")])
    slugs = iter(("o/a", "o/a", "o/b"))
    svc = PRReviewsService(tmp_path, "", slug_provider=slugs.__next__, runner=r, clock=lambda: 0.0)
    svc.get_snapshot()
    svc.get_snapshot()
    assert len(r.calls) == 1
    snap = svc.get_snapshot()
    assert len(r.calls) == 2 and snap.repo_slug == "o/b" and "o/b" in r.calls[1]
