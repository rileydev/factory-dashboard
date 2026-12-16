from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from factory_dashboard.outcomes_quality import (
    audit_a4_gc_optimal,
    read_autonomy_metrics,
    read_chair_metrics,
    read_visual_metrics,
)


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


def write_runs(path: Path, *runs: dict[str, object], torn_row: bool = False) -> None:
    path.joinpath("drain-runs.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in runs) + ("{torn json}\n" if torn_row else ""),
        encoding="utf-8",
    )


def issue(bead_id: str, **fields: object) -> dict[str, object]:
    return {
        "id": bead_id,
        "status": "closed",
        "issue_type": "task",
        "labels": ["factory-ready"],
        **fields,
    }


def run(bead_id: str, outcome: str = "merged", **fields: object) -> dict[str, object]:
    return {"bead_id": bead_id, "outcome": outcome, **fields}


def artifact(path: Path, bead_id: str, name: str) -> Path:
    directory = path / "reviews" / bead_id
    directory.mkdir(parents=True, exist_ok=True)
    return directory / name


def test_autonomy_joins_shipment_work_lines_convoys_and_draft_history(tmp_path: Path) -> None:
    write_runs(
        tmp_path,
        run("first", merge_sha="abcd"),
        run("first", "skip"),
        run("auto", "draft"),
        run("auto", merge_sha="abcd", is_resume=True),
        run("nudged", "drafted"),
        run("nudged", merge_sha="abcd", is_resume=True),
        run("gate", merge_sha="abcd"),
        run("click", merge_sha="abcd"),
        run("takeover", "draft"),
        run("resumed", merge_sha="abcd", is_resume=True),
        run("open", merge_sha="abcd"),
        run("duplicate", "fail", human_override=True),
        run("pruned", "fail"),
        torn_row=True,
    )
    write_json(
        tmp_path / "drain-attempted.json",
        {
            "first": {"outcome": "merged"},
            "only-draft": {"outcome": "draft"},
            "manual": {"outcome": "merged"},
            "pruned": {"outcome": "draft"},
            "only-skipped": {"outcome": "skip"},
            "bad": {"outcome": ["draft"]},
            "malformed": "draft",
        },
    )
    write_json(
        tmp_path / "draft-polish-state.json",
        {
            "15": {"bead_id": "auto", "passes": 1, "last_status": "promoted"},
            "team/repo#2": {
                "bead_id": "nudged",
                "passes": 3,
                "last_status": "promoted",
                "last_retry_id": "40",
            },
            "16": {"bead_id": "gate", "last_status": "promoted", "last_retry_id": "41"},
            "17": {"bead_id": "takeover", "last_status": "merged_external"},
        },
    )
    rows = [
        issue("first", close_reason="Merged via Gas City", assignee="harold", parent="epic"),
        issue("auto", labels=["pursuits-code"], parent_id="epic"),
        issue("nudged", labels=["amco-followup"], issue_type="bug"),
        issue("gate", close_reason="Operator gate override"),
        issue("click", close_reason="PR merged manually after review"),
        issue("takeover", close_reason="Gate override: implemented direct-to-main"),
        issue("resumed"),
        issue("open", status="open"),
        issue("duplicate", close_reason="Duplicate issue"),
        issue("manual", labels=["ops-manual", "pursuits-manual"]),
        issue("human", labels=["ops-manual"], close_reason="Implemented on main", assignee="alice"),
        issue("other", labels=["invest:feature"], close_reason="Shipped to production"),
        issue("epic", issue_type="epic", parent="convoy"),
        issue(
            "convoy",
            issue_type="convoy",
            dependencies=[
                {"type": "tracks", "depends_on_id": "nudged"},
                {"type": "tracks", "depends_on_id": "first"},
            ],
        ),
        issue(
            "other-convoy",
            issue_type="convoy",
            dependencies=[{"type": "tracks", "depends_on_id": "first"}],
        ),
        None,
    ]

    result = read_autonomy_metrics(tmp_path, rows, previous_manual_line_share_pct=10)
    assert result.levels_by_bead == {
        "first": "L0",
        "auto": "L1",
        "nudged": "L2",
        "gate": "L3",
        "click": "L3",
        "takeover": "L4",
    }
    assert result.ladder == {"L0": 1, "L1": 1, "L2": 1, "L3": 2, "L4": 1}
    assert (result.factory_shipped, result.unattributed_shipped, result.all_shipped) == (7, 1, 10)
    assert result.tar_pct == pytest.approx(200 / 7)
    assert result.ftar_pct == pytest.approx(100 / 7)
    assert result.dprr_pct == pytest.approx(100 / 6)
    assert result.convoy_autonomy_pct == {
        "epic": 100,
        "convoy": pytest.approx(200 / 3),
        "other-convoy": 100,
    }
    assert result.manual_shipped == 2
    assert result.manual_line_share_pct == 20
    assert result.manual_line_share_alert
    assert result.bounced == 5
    assert result.draft_bounce_pct == pytest.approx(500 / result.attempted)
    assert (result.polish_passes_p50, result.polish_passes_p90) == pytest.approx((1, 2.6))
    assert not read_autonomy_metrics(
        tmp_path, rows, previous_manual_line_share_pct=10.01
    ).manual_line_share_alert


def test_autonomy_needs_evidence_and_matches_the_merged_pr(tmp_path: Path) -> None:
    write_runs(
        tmp_path,
        run("first", merge_sha="abc", pr_url="https://github.com/team/repo/pull/5"),
        run("no-sha", merge_sha=" "),
        run("multiple", "fail"),
        run("multiple", merge_sha="abc"),
        run("drafted", "draft"),
        run("drafted", merge_sha="abc", promotion_source="polisher", is_resume=True),
        run(
            "late-retry",
            merge_sha="abc",
            is_resume=True,
            ts_utc="2026-12-16T12:00:00Z",
            pr_url="https://github.com/team/repo/pull/10",
        ),
        run("external", "merged_external"),
        run("reconciled", merge_sha="def", docs_sync="reconciled"),
        run("human-code", merge_sha="abc", human_code_edit=True, human_override=True),
        run("not-closed", merge_sha="abc"),
        run("unproven", "draft", failure_reason="Manual promotion required"),
    )
    write_json(
        tmp_path / "draft-polish-state.json",
        {
            "other/repo#5": {"bead_id": "first", "passes": 1, "last_retry_id": "1"},
            "8": {"bead_id": "never-attempted-here", "passes": 2, "last_status": "promoted"},
            "10": {
                "bead_id": "late-retry",
                "last_status": "promoted",
                "last_retry_id": "2",
                "last_retry_ts_utc": "2026-12-16T12:01:00Z",
            },
        },
    )
    result = read_autonomy_metrics(
        tmp_path,
        [
            issue("first", close_reason="Merged via Gas City"),
            issue("no-sha"),
            issue("multiple"),
            issue("drafted"),
            issue("late-retry"),
            issue("external"),
            issue("reconciled"),
            issue("human-code"),
            issue("not-closed", status="in_progress"),
            issue("unproven"),
            issue("legacy", close_reason="Merged via Gas City"),
            issue("implement", close_reason="Fixed on main", assignee="operator"),
            issue("steered", close_reason="Merged after /retry"),
            issue("manual-close", close_reason="Closed manually without merging"),
            issue("pending", close_reason="Operator gate override requested"),
        ],
    )
    assert result.levels_by_bead == {
        "first": "L0",
        "drafted": "L1",
        "late-retry": "L1",
        "external": "L3",
        "reconciled": "L3",
        "human-code": "L4",
        "implement": "L4",
        "steered": "L2",
    }
    assert result.unattributed_shipped == 2
    assert result.bounced == 2


def test_missing_history_and_single_first_try(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    empty = read_autonomy_metrics(missing, [])
    assert empty.tar_pct is empty.ftar_pct is empty.dprr_pct is None
    assert empty.manual_line_share_pct is empty.draft_bounce_pct is None
    write_runs(tmp_path, run("first", merge_sha="abc"))
    result = read_autonomy_metrics(tmp_path, [issue("first")])
    assert result.tar_pct == result.ftar_pct == 100
    assert result.dprr_pct is None


def test_archived_direct_to_main_takeover_without_assignee(tmp_path: Path) -> None:
    result = read_autonomy_metrics(
        tmp_path,
        [
            issue(
                "fd-csn",
                close_reason="Landed shared v0.2 Fleet DTOs & validators on main (b4d3cba492)",
            ),
            issue("via-pr", close_reason="Landed Fleet validators on main via PR #12"),
        ],
    )
    assert result.factory_shipped == 2
    assert result.levels_by_bead == {"fd-csn": "L4"}


@pytest.mark.parametrize(
    ("bead_id", "number", "status", "retry_id", "close_reason"),
    [
        (
            "fd-k3t",
            13,
            "review_held",
            "7761705479",
            "Merged PR #13 via Mergify after pass-7 audit (760 tests, 97.32% cov)",
        ),
        (
            "fd-yuf",
            14,
            "review_held",
            "7761705763",
            "Merged PR #14 via Mergify after pass-7 audit (619 tests, 96.87% cov)",
        ),
        (
            "fd-4k9",
            16,
            "zero_diff",
            "",
            "Merged PR #16 via Mergify (872 tests, 97.21% cov, chair2-opus APPROVE)",
        ),
    ],
)
def test_archived_external_promotions_outrank_retry_credit(
    tmp_path: Path, bead_id: str, number: int, status: str, retry_id: str, close_reason: str
) -> None:
    url = f"https://github.com/rileydev/factory-dashboard/pull/{number}"
    write_runs(tmp_path, run(bead_id, "draft", pr_url=url, merge_sha=""))
    write_json(tmp_path / "drain-attempted.json", {bead_id: {"outcome": "draft", "pr_url": url}})
    write_json(
        tmp_path / "draft-polish-state.json",
        {
            f"rileydev/factory-dashboard#{number}": {
                "bead_id": bead_id,
                "last_status": status,
                "last_retry_id": retry_id,
            }
        },
    )
    result = read_autonomy_metrics(tmp_path, [issue(bead_id, close_reason=close_reason)])
    assert result.levels_by_bead == {bead_id: "L3"}


def test_external_promotion_uses_the_closed_pr_and_preserves_polisher_credit(
    tmp_path: Path,
) -> None:
    url = "https://github.com/team/repo/pull/13"
    write_runs(
        tmp_path,
        run("different-pr", "draft", pr_url=url),
        run("polisher", "draft", pr_url=url),
        run("drain", "draft", pr_url=url),
        run("drain", pr_url=url, merge_sha="abcd", promotion_source="polisher", is_resume=True),
    )
    write_json(
        tmp_path / "draft-polish-state.json",
        {
            "team/repo#13": {"bead_id": "polisher", "last_status": "promoted"},
            "another/repo#13": {"bead_id": "different-pr", "last_status": "review_held"},
        },
    )
    result = read_autonomy_metrics(
        tmp_path,
        [
            issue("different-pr", close_reason="Merged PR #14 via Mergify"),
            issue("polisher", close_reason="Merged PR #13 via Mergify"),
            issue("drain", close_reason=f"Merged via Gas City ({url})"),
        ],
    )
    assert result.levels_by_bead == {"polisher": "L1", "drain": "L1"}


def test_autonomy_uses_shipped_pr_evidence_and_keeps_prior_attempts(tmp_path: Path) -> None:
    old_url = "https://github.com/team/repo/pull/13"
    shipped_url = "https://github.com/team/repo/pull/14"
    write_runs(
        tmp_path,
        run("unmatched", pr_url=old_url, merge_sha="abc"),
        run("external", pr_url=old_url, merge_sha="abc"),
        run("external", "draft", pr_url=shipped_url),
        run("polished", "draft", pr_url=old_url, human_code_edit=True),
        run("polished", pr_url=shipped_url, merge_sha="abc", promotion_source="polisher"),
        run("multiple", "fail", pr_url=old_url),
        run("multiple", pr_url=shipped_url, merge_sha="abc"),
        run("other-repo", merge_sha="abc", pr_url="https://github.com/other/repo/pull/14"),
    )
    write_json(
        tmp_path / "drain-attempted.json",
        {
            "external": {"outcome": "merged", "pr_url": old_url},
            "polished": {"outcome": "merged", "pr_url": old_url, "human_override": True},
        },
    )
    result = read_autonomy_metrics(
        tmp_path,
        [
            *(
                issue(bead_id, close_reason="Merged PR #14 via Mergify")
                for bead_id in ("unmatched", "external", "polished", "multiple")
            ),
            issue("other-repo", close_reason=f"Merged {shipped_url} via Mergify"),
        ],
    )
    assert result.levels_by_bead == {"external": "L3", "polished": "L1"}
    assert result.unattributed_shipped == 3


def test_autonomy_infers_the_shipped_pr_before_applying_interventions(tmp_path: Path) -> None:
    earlier = "https://github.com/team/repo/pull/13"
    shipped = "https://github.com/team/repo/pull/14"
    write_runs(
        tmp_path,
        run("polished", "draft", pr_url=earlier, human_override=True),
        run("polished", merge_sha="abc", pr_url=shipped, promotion_source="polisher"),
        run("rebuilt", "draft", pr_url=earlier, human_code_edit=True),
        run("rebuilt", merge_sha="def", pr_url=shipped),
        run("steered", merge_sha="ghi", pr_url=shipped, human_override=True),
        run("prior-attempt", merge_sha="jkl", pr_url=shipped),
    )
    write_json(
        tmp_path / "drain-attempted.json",
        {"prior-attempt": {"outcome": "draft", "pr_url": earlier, "human_override": True}},
    )
    result = read_autonomy_metrics(
        tmp_path,
        [
            issue(bead_id, close_reason="Merged via Gas City")
            for bead_id in ("polished", "rebuilt", "steered", "prior-attempt")
        ],
    )
    assert result.levels_by_bead == {"polished": "L1", "steered": "L3"}
    assert result.unattributed_shipped == 2


@pytest.mark.parametrize(
    ("close_reason", "level"),
    [
        ("Merged PR #14, replacing PR #13 that required an operator gate override", "L1"),
        ("Merged PR #14, replacing PR #13 that needed /retry and manual code edit", "L1"),
        ("Merged PR #14 by operator, replacing PR #13", "L3"),
        ("Merged PR #14 after an operator gate override on PR #14", "L3"),
        ("Merged PR #14 after /retry", "L2"),
        ("Merged PR #14 after /retry, replacing PR #13 that needed an override", "L2"),
        ("Merged PR #14 after an operator override on https://github.com/other/repo/pull/14", "L1"),
    ],
)
def test_autonomy_attributes_close_reason_interventions_to_the_shipment(
    tmp_path: Path, close_reason: str, level: str
) -> None:
    write_runs(
        tmp_path,
        run("fd-1", "draft", pr_url="https://github.com/team/repo/pull/13", human_override=True),
        run(
            "fd-1",
            merge_sha="abc",
            pr_url="https://github.com/team/repo/pull/14",
            promotion_source="polisher",
        ),
    )
    result = read_autonomy_metrics(tmp_path, [issue("fd-1", close_reason=close_reason)])
    assert result.levels_by_bead == {"fd-1": level}
    assert result.tar_pct == (100 if level == "L1" else 0)


@pytest.mark.parametrize("title", ["add env override support", "add manual merge button"])
def test_autonomy_excludes_pr_title_from_intervention_signals(tmp_path: Path, title: str) -> None:
    url = "https://github.com/team/repo/pull/14"
    write_runs(tmp_path, run("fd-1", merge_sha="abc", pr_url=url))
    result = read_autonomy_metrics(tmp_path, [issue("fd-1", close_reason=f"Merged {url}: {title}")])
    assert result.levels_by_bead == {"fd-1": "L0"}


def test_direct_to_main_with_abandoned_draft_is_takeover(tmp_path: Path) -> None:
    write_runs(tmp_path, run("takeover", "draft", pr_url="https://github.com/team/repo/pull/4"))
    result = read_autonomy_metrics(
        tmp_path,
        [
            issue(
                "takeover",
                assignee="operator",
                close_reason="Landed fix on main (b4d3cba492); abandoned draft PR #4",
            ),
        ],
    )
    assert result.levels_by_bead == {"takeover": "L4"}


@pytest.mark.parametrize(
    ("close_reason", "level"),
    [
        ("Merged PR #14, replacing https://github.com/team/repo/pull/13", None),
        ("Merged PR #13, replacing https://github.com/team/repo/pull/14", "L0"),
        ("Merged PR #13 (supersedes https://github.com/team/repo/pull/14)", "L0"),
        ("Merged https://github.com/team/repo/pull/13 after closing PR #14", "L0"),
        ("Merged via Gas City (https://github.com/team/repo/pull/13)", "L0"),
        ("Merged PR #13 (https://github.com/team/repo/pull/14)", None),
        ("Merged PR #13 and PR #14", None),
        ("Merged PR #13; also merged PR #14", None),
        ("Merged after reviewing https://github.com/team/repo/pull/13", None),
    ],
)
def test_autonomy_attributes_the_shipped_pr_from_the_close_reason(
    tmp_path: Path, close_reason: str, level: str | None
) -> None:
    write_runs(
        tmp_path, run("fd-1", merge_sha="abc", pr_url="https://github.com/team/repo/pull/13")
    )
    result = read_autonomy_metrics(tmp_path, [issue("fd-1", close_reason=close_reason)])
    assert result.factory_shipped == 1
    assert result.levels_by_bead.get("fd-1") == level
    assert result.unattributed_shipped == int(level is None)


def test_autonomy_leaves_competing_local_merges_unattributed(tmp_path: Path) -> None:
    write_runs(
        tmp_path,
        run("fd-1", merge_sha="abc", pr_url="https://github.com/team/repo/pull/13"),
        run(
            "fd-1",
            merge_sha="def",
            pr_url="https://github.com/team/repo/pull/14",
            promotion_source="polisher",
        ),
    )
    result = read_autonomy_metrics(tmp_path, [issue("fd-1", close_reason="Merged via Gas City")])
    assert result.factory_shipped == result.unattributed_shipped == 1
    assert not result.levels_by_bead


def test_manual_release_closures_enter_both_counts_and_trigger_alert(tmp_path: Path) -> None:
    rows = [
        *(issue(f"factory-{index}", close_reason="Merged via Gas City") for index in range(25)),
        issue(
            "fd-09",
            labels=["ops-manual"],
            close_reason="v0.1.0 released and wired into rileydev/coder-templates#110",
        ),
        issue(
            "fd-nbg",
            labels=["ops-manual"],
            close_reason="Tagged & released v0.2.0 (089bf24e), deployed Always-On Fleet Dashboard",
        ),
        issue(
            "fd-3z2",
            labels=["ops-manual"],
            close_reason="v0.3.0 tagged, GitHub Release published",
        ),
        issue("cleanup", labels=["ops-manual"], close_reason="Workflow cleanup: duplicate task"),
        issue("pending", labels=["pursuits-manual"], close_reason="Deployment pending"),
    ]
    result = read_autonomy_metrics(tmp_path, rows, previous_manual_line_share_pct=0)
    assert (result.factory_shipped, result.manual_shipped, result.all_shipped) == (25, 3, 28)
    assert result.manual_line_share_pct == pytest.approx(300 / 28)
    assert result.manual_line_share_alert


def test_chair_calibration_counts_only_comparable_rounds(tmp_path: Path) -> None:
    def review(round_num: int, chair: str, verdict: str, body: str = "") -> None:
        path = artifact(tmp_path, "fd-1", f"round-{round_num}-{chair}.md")
        header = (
            f"# R_lean fd-1 r{round_num} {chair} (2026-12-16T13:00:00Z) {verdict}"
            if chair == "chair1-astra"
            else f"Review\n- Verdict: {verdict}"
        )
        path.write_text(f"{header}\n\n{body}", encoding="utf-8")

    review(1, "chair1-astra", "REQUEST_CHANGES", "[P0] first\n[P1] second")
    review(1, "chair2-opus", "APPROVE", "[P2] third")
    review(2, "chair1-astra", "REQUEST_CHANGES", "[p1] fourth")
    review(2, "chair2-opus", "APPROVE")
    review(3, "chair1-astra", "APPROVE")
    review(3, "chair2-opus", "APPROVE")
    review(4, "chair1-astra", "REQUEST_CHANGES", "[P1] unpaired")
    review(4, "chair2-opus", "UNKNOWN")
    review(5, "builder", "APPROVE", "[P1] ignored")
    write_runs(
        tmp_path,
        run("fd-1", "fail", failure_reason="Draft polish exception: unsupported fixture"),
        run("fd-1", "draft", failure_reason="Unit test failed"),
        run("fd-1", "fail", harness_exception=True),
        run("fd-1", "skip", harness_exception=True),
        run("outside", "harness_exception"),
    )
    result = read_chair_metrics(tmp_path, bead_ids=iter(["fd-1", "../outside"]))
    assert (result.paired_rounds, result.disagreed_rounds) == (3, 2)
    assert result.chair_disagreement_pct == pytest.approx(200 / 3)
    assert result.chair_skew == 1
    assert result.directional_rejections == {"chair1-astra": 2}
    assert result.findings_by_chair == {
        "chair1-astra": {"P0": 1, "P1": 3, "P2": 0},
        "chair2-opus": {"P0": 0, "P1": 0, "P2": 1},
    }
    assert not result.rubber_stamp_warning
    assert result.harness_exception_count == 2
    assert result.harness_exception_pct == pytest.approx(200 / 3)
    assert read_chair_metrics(tmp_path).harness_exception_pct == 75
    empty = read_chair_metrics(tmp_path, bead_ids=[])
    assert empty.chair_disagreement_pct is empty.chair_skew is empty.harness_exception_pct is None
    assert not empty.rubber_stamp_warning


def test_chair_calibration_counts_finding_entries_instead_of_severity_mentions(
    tmp_path: Path,
) -> None:
    artifact(tmp_path, "fd-k3t", "round-14-chair2-opus.md").write_text(
        "# R_lean fd-k3t r14 chair2-opus (2026-12-16T06:13:02Z) APPROVE\n\n"
        "## FLEET-3 review (Chair 2): approved, with four minor [P2] notes\n\n"
        "I found no [P0] or [P1] defects.\n\n"
        "**[P2] findings only; verdict APPROVE.**\n\n"
        "**`[P2]` notes (non-blocking)**\n\n"
        "```markdown\n- [P0] Example of a finding\n```\n\n"
        "- **[P2]**\n  - Total-bytes cap ends long log streams.\n"
        "### [P2] Timeouts are per socket read\n"
        "1. **`[P2]` Upstream headers pass through.**\n"
        "[p2] Short secrets cause false 502s. The previous [P1] is fixed.\n"
    )
    result = read_chair_metrics(tmp_path)
    assert result.findings_by_chair == {"chair2-opus": {"P0": 0, "P1": 0, "P2": 4}}


def test_chair_balanced_disagreement(tmp_path: Path) -> None:
    for chair, verdicts in {
        "chair1": ["REQUEST_CHANGES", "APPROVE"],
        "chair2": ["APPROVE", "REQUEST_CHANGES"],
    }.items():
        for round_num, verdict in enumerate(verdicts, start=1):
            artifact(tmp_path, "fd-1", f"round-{round_num}-{chair}.md").write_text(
                f"- Verdict: {verdict}\n"
            )
    result = read_chair_metrics(tmp_path)
    assert result.chair_disagreement_pct == 100
    assert result.chair_skew == 0.5
    assert not result.rubber_stamp_warning


@pytest.mark.parametrize(("approved", "warn"), [(23, False), (24, True), (25, True)])
def test_rubber_stamp_warning_uses_chair_one_first_round_only(
    tmp_path: Path, approved: int, warn: bool
) -> None:
    for index in range(25):
        bead = f"fd-{index}"
        verdict = "APPROVE" if index < approved else "REQUEST_CHANGES"
        artifact(tmp_path, bead, "round-1-chair1-astra.md").write_text(f"- Verdict: {verdict}\n")
        if index < approved:
            artifact(tmp_path, bead, "round-1-chair2-opus.md").write_text("- Verdict: APPROVE\n")
        artifact(tmp_path, bead, "round-2-chair1-astra.md").write_text(
            "- Verdict: REQUEST_CHANGES\n"
        )
    result = read_chair_metrics(tmp_path)
    assert result.chair_skew is None
    assert result.paired_rounds == approved
    assert result.rubber_stamp_warning is warn


def test_visual_uses_gate_schema_observed_denominators_and_ordered_retries(tmp_path: Path) -> None:
    def visual(directory_id: str, round_num: int, **fields: object) -> None:
        write_json(artifact(tmp_path, directory_id, f"visual-round-{round_num}.json"), fields)

    visual(
        "healed",
        1,
        verdict="FAIL",
        deterministic_ok=False,
        vlm_verdict="SKIPPED",
        totals={"axe_blocking": 2},
    )
    visual(
        "healed",
        2,
        verdict="PASS",
        deterministic_ok=True,
        vlm_verdict="PASS",
        totals={"axe_blocking": 0},
    )
    visual(
        "stale",
        1,
        verdict="FAIL",
        deterministic_ok=True,
        vlm_verdict="FAIL",
        ts_utc="2026-12-16T13:01:00Z",
        totals={"axe_blocking": -2},
    )
    visual(
        "stale",
        2,
        verdict="PASS",
        deterministic_ok=True,
        vlm_verdict="PASS",
        ts_utc="2026-12-16T13:00:00Z",
        totals={"axe_blocking": True},
    )
    visual("gap", 1, verdict="FAIL", deterministic_ok=False, vlm_verdict="SKIPPED")
    visual("gap", 3, verdict="PASS", deterministic_ok=True, vlm_verdict="PASS")
    visual("clean", 1, verdict="PASS", vlm_verdict="PASS", totals="bad")
    visual("mismatch", 1, verdict="PASS", bead_id="other")
    visual("unexpected", 1, verdict="SKIPPED", totals={"axe_blocking": 100})
    artifact(tmp_path, "broken", "visual-round-1.json").write_bytes(b"\xff")

    result = read_visual_metrics(tmp_path)
    assert result.rounds == 7
    assert result.deterministic_pass_pct == pytest.approx(400 / 6)
    assert result.vlm_pass_pct == 80
    assert result.self_heal_pct == pytest.approx(100 / 3)
    assert result.axe_blocking_count == 2
    assert read_visual_metrics(tmp_path, bead_ids=["healed"]).self_heal_pct == 100
    assert read_visual_metrics(tmp_path, bead_ids=["clean"]).self_heal_pct is None
    empty = read_visual_metrics(tmp_path, bead_ids=[])
    assert empty.vlm_pass_pct is empty.deterministic_pass_pct is None


def test_review_and_visual_readers_refuse_symlinks_and_nonregular_files(tmp_path: Path) -> None:
    state = tmp_path / "state"
    outside = tmp_path / "elsewhere"
    review = artifact(outside, "fd-1", "round-1-chair1.md")
    review.write_text("- Verdict: APPROVE\n")
    visual = artifact(outside, "fd-1", "visual-round-1.json")
    write_json(visual, {"verdict": "PASS"})
    state.mkdir()
    (state / "reviews").symlink_to(outside / "reviews", target_is_directory=True)
    assert not read_chair_metrics(state).findings_by_chair
    assert read_visual_metrics(state).rounds == 0
    (state / "reviews").unlink()
    blocked_review = artifact(state, "fd-2", review.name)
    blocked_review.symlink_to(review)
    artifact(state, "fd-2", visual.name).symlink_to(visual)
    os.mkfifo(artifact(state, "fd-2", "visual-round-2.json"))
    (state / "reviews/fd-1").symlink_to(outside / "reviews/fd-1", target_is_directory=True)
    assert not read_chair_metrics(state).findings_by_chair
    assert read_visual_metrics(state).rounds == 0


ROSTER = """
[providers.claude.option_defaults]
model = "claude-sonnet-5-5"
[providers.claude-opus.option_defaults]
model = "claude-opus-5-5"
[providers.codex.option_defaults]
model = "gpt-6.2-sol"
[providers.codex-docs.option_defaults]
model = "gpt-6.2-sol"
[providers.codex-astra.option_defaults]
model = "gpt-6.2-astra"
[workspace.env]
HINDSIGHT_DISABLED = "1"
"""


def test_a4_audit_checks_isolation_for_each_required_provider(tmp_path: Path) -> None:
    city = tmp_path / "city.toml"
    roster = ROSTER.split("[workspace.env]")[0]
    isolated = 'HINDSIGHT_DISABLED = "1"\nHTA_JEV_GATES_ENABLED = "off"\n'
    unused = "[providers.unused.env]\n"
    city.write_text(roster + unused + isolated)

    result = audit_a4_gc_optimal(city, environ={})
    assert result.a4_gc_optimal is True
    assert result.hindsight_disabled is result.jev_gates_off is None
    assert not result.compliant

    active_envs = "".join(
        f"[providers.{alias}.env]\n{isolated}"
        for alias in ("claude", "claude-opus", "codex", "codex-docs")
    )
    city.write_text(roster + active_envs + unused + isolated)
    result = audit_a4_gc_optimal(city, environ={})
    assert result.hindsight_disabled is result.jev_gates_off is None
    assert not result.compliant

    city.write_text(
        roster
        + active_envs
        + '[providers.codex-astra.env]\nHINDSIGHT_DISABLED = "1"\n'
        + unused
        + 'HINDSIGHT_DISABLED = "0"\nHTA_JEV_GATES_ENABLED = "on"\n'
    )
    assert audit_a4_gc_optimal(city, environ={"HTA_JEV_GATES_ENABLED": "off"}).compliant
    assert not audit_a4_gc_optimal(city, environ={}).compliant

    city.write_text(roster + active_envs + "[providers.codex-astra.env]\n" + isolated)
    assert audit_a4_gc_optimal(city, environ={}).compliant


def test_a4_audit_checks_locked_roles_unit_environment_and_retired_model_usage(
    tmp_path: Path,
) -> None:
    city = tmp_path / "city.toml"
    city.write_text(ROSTER)
    unit = tmp_path / "drain.service"
    unit.write_text(
        "[Unit]\nEnvironment=HINDSIGHT_DISABLED=0\n"
        "[Service]\nEnvironment=HTA_JEV_GATES_ENABLED=on\nEnvironment=\n"
        'Environment="HTA_JEV_GATES_ENABLED=off" HINDSIGHT_DISABLED=1\n'
    )
    write_runs(tmp_path, run("fd-1", models_used=["gpt-6.2-sol"]))
    good = audit_a4_gc_optimal(city, unit_path=unit, environ={}, state_dir=tmp_path)
    assert (good.a4_gc_optimal, good.hindsight_disabled, good.jev_gates_off) == (True, True, True)
    assert good.retired_model_entries == good.retired_model_calls == 0
    assert good.compliant

    write_runs(tmp_path, run("fd-1", models_used={"builder": "gpt-6.1-sol:high"}))
    retired_run = audit_a4_gc_optimal(city, unit_path=unit, environ={}, state_dir=tmp_path)
    assert retired_run.retired_model_entries == 0
    assert retired_run.retired_model_calls == 1
    assert not retired_run.compliant

    city.write_text(
        ROSTER.replace("gpt-6.2-astra", "gpt-6.3-astra")
        + 'UNRELATED_PASSWORD = "synthetic-test-secret"\n'
        + '[providers.other.option_defaults]\nmodel = "litellm/claude-fable-5-2"\n'
    )
    write_runs(
        tmp_path,
        run("fd-1", models_used={"builder": ["claude-haiku-5-5:medium", "gpt-6.1-sol:high"]}),
        run("fd-2", models_used={"gpt-6.2-sol": 1}),
    )
    drift = audit_a4_gc_optimal(
        city, unit_path=unit, environ={"HTA_JEV_GATES_ENABLED": "on"}, state_dir=tmp_path
    )
    assert drift.a4_gc_optimal is False
    assert drift.hindsight_disabled is True
    assert drift.jev_gates_off is False
    assert drift.retired_model_entries == drift.retired_model_calls == 2
    assert not drift.compliant
    assert "synthetic-test-secret" not in json.dumps(drift.to_dict())


def test_a4_default_paths_fail_closed_for_invalid_or_indirect_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        "factory_dashboard.outcomes_quality._user_unit_paths",
        lambda: (tmp_path / ".config/systemd/user",),
    )
    city = tmp_path / "gc-city/city.toml"
    city.parent.mkdir()
    city.write_text(ROSTER)
    with_env = audit_a4_gc_optimal(environ={"HTA_JEV_GATES_ENABLED": "off"})
    assert with_env.compliant
    assert with_env.retired_model_calls is None
    assert not audit_a4_gc_optimal(environ={}).compliant

    alias = tmp_path / "link"
    alias.symlink_to(city.parent, target_is_directory=True)
    assert audit_a4_gc_optimal(alias / "city.toml", environ={}).a4_gc_optimal is None
    link = tmp_path / "symlink.toml"
    link.symlink_to(city)
    assert not audit_a4_gc_optimal(link, environ={}).compliant
    invalid = tmp_path / "invalid.toml"
    invalid.write_text('synthetic-test-secret = "')
    assert "synthetic-test-secret" not in repr(audit_a4_gc_optimal(invalid, environ={}))
    unit = tmp_path / "invalid.service"
    unit.write_text('[Service]\nEnvironment="synthetic-test-secret')
    assert audit_a4_gc_optimal(city, unit_path=unit, environ={}).a4_gc_optimal is None
    unit_link = tmp_path / "unit-link.service"
    unit_link.symlink_to(unit)
    assert not audit_a4_gc_optimal(city, unit_path=unit_link, environ={}).compliant


def test_a4_runtime_audit_requires_complete_model_coverage(tmp_path: Path) -> None:
    city = tmp_path / "city.toml"
    city.write_text(ROSTER)
    env = {"HTA_JEV_GATES_ENABLED": "off"}
    assert audit_a4_gc_optimal(city, environ=env).compliant

    covered = run("fd-1", models_used=["gpt-6.2-sol"])
    missing = run("fd-2")
    for rows in ((), (missing,), (missing, covered), (covered, missing)):
        write_runs(tmp_path, *rows)
        result = audit_a4_gc_optimal(city, environ=env, state_dir=tmp_path)
        assert result.retired_model_calls is None
        assert result.runtime_compliant is None
        assert not result.compliant

    retired = run("fd-3", models_used=["gpt-6.1-sol"])
    for rows in ((missing, retired), (retired, missing)):
        write_runs(tmp_path, *rows)
        result = audit_a4_gc_optimal(city, environ=env, state_dir=tmp_path)
        assert result.retired_model_calls is None
        assert result.runtime_compliant is False
        assert not result.compliant

    (tmp_path / "drain-runs.jsonl").write_text("{torn\n" + json.dumps(retired) + "\n")
    result = audit_a4_gc_optimal(tmp_path / "missing.toml", environ=env, state_dir=tmp_path)
    assert result.retired_model_calls is None
    assert result.runtime_compliant is False

    write_runs(tmp_path, covered, torn_row=True)
    result = audit_a4_gc_optimal(city, environ=env, state_dir=tmp_path)
    assert result.retired_model_calls is None
    assert not result.compliant

    write_runs(tmp_path, run("fd-1", models_used=["gpt-6.2-sol", None]))
    result = audit_a4_gc_optimal(city, environ=env, state_dir=tmp_path)
    assert result.retired_model_calls is None
    assert not result.compliant

    write_runs(tmp_path, run("fd-1", models_used=[]))
    result = audit_a4_gc_optimal(city, environ=env, state_dir=tmp_path)
    assert result.retired_model_calls == 0
    assert result.compliant


@pytest.mark.parametrize(
    ("directives", "compliant"),
    [
        ("UnsetEnvironment=HINDSIGHT_DISABLED\n", False),
        ('UnsetEnvironment="HINDSIGHT_DISABLED=1"\n', False),
        ("UnsetEnvironment=HINDSIGHT_DISABLED=0\n", True),
        ("UnsetEnvironment=HINDSIGHT_DISABLED\nUnsetEnvironment=\n", True),
        ("UnsetEnvironment=HINDSIGHT_DISABLED\nUnsetEnvironment=UNRELATED\n", False),
    ],
)
def test_a4_audit_accounts_for_effective_systemd_unsets(
    tmp_path: Path, directives: str, compliant: bool
) -> None:
    city = tmp_path / "city.toml"
    city.write_text(ROSTER)
    unit = tmp_path / "drain.service"
    unit.write_text(
        "[Unit]\nUnsetEnvironment=HTA_JEV_GATES_ENABLED\n"
        "[Service]\n" + directives + "Environment=HTA_JEV_GATES_ENABLED=off HINDSIGHT_DISABLED=1\n"
    )
    result = audit_a4_gc_optimal(city, unit_path=unit, environ={"HINDSIGHT_DISABLED": "1"})
    assert result.hindsight_disabled is compliant
    assert result.jev_gates_off is True
    assert result.compliant is compliant


def test_a4_audit_uses_effective_environment_file_values(tmp_path: Path) -> None:
    city = tmp_path / "city.toml"
    city.write_text(ROSTER)
    unit = tmp_path / "drain.service"
    overrides = tmp_path / "override.env"
    overrides.write_text("HINDSIGHT_DISABLED=0\n")
    settings = "Environment=HTA_JEV_GATES_ENABLED=off HINDSIGHT_DISABLED=1\n"
    unit.write_text(
        f"[Service]\n# trailing slash \\\nEnvironmentFile={overrides}\nEnvironmentFile\n{settings}"
    )
    result = audit_a4_gc_optimal(city, unit_path=unit, environ={})
    assert result.hindsight_disabled is False
    assert result.jev_gates_off is True
    assert not result.compliant

    enabled = tmp_path / "enabled.env"
    enabled.write_text('HINDSIGHT_DISABLED="1"\n')
    unit.write_text(
        f"[Service]\nEnvironmentFile={overrides}\nEnvironmentFile={enabled}\n{settings}"
    )
    assert audit_a4_gc_optimal(city, unit_path=unit, environ={}).compliant


def test_a4_audit_applies_drop_ins_in_filename_order(tmp_path: Path) -> None:
    city = tmp_path / "city.toml"
    city.write_text(ROSTER)
    unit = tmp_path / "gc-factory-drain.service"
    unit.write_text("[Service]\nEnvironment=HTA_JEV_GATES_ENABLED=off\n")
    drop_ins = tmp_path / "gc-factory-drain.service.d"
    drop_ins.mkdir()
    (drop_ins / "80-ignored.conf").write_text("Environment=HINDSIGHT_DISABLED=0\n")
    (drop_ins / "20-isolation.conf").write_text("[Service]\nEnvironment=HTA_JEV_GATES_ENABLED=on\n")
    (drop_ins / "99-backup.conf~").write_text("[Service]\nEnvironment=HINDSIGHT_DISABLED=0\n")
    result = audit_a4_gc_optimal(city, unit_path=unit, environ={})
    assert result.jev_gates_off is False
    assert result.hindsight_disabled is True
    assert not result.compliant

    prefix = tmp_path / "gc-factory-.service.d"
    prefix.mkdir()
    (prefix / "90-isolation.conf").write_text("[Service]\nEnvironment=HTA_JEV_GATES_ENABLED=off\n")
    assert audit_a4_gc_optimal(city, unit_path=unit, environ={}).compliant


def test_a4_audit_uses_drop_in_search_path_and_merges_service_directives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    city = tmp_path / "gc-city/city.toml"
    city.parent.mkdir()
    city.write_text(ROSTER)
    user, vendor = tmp_path / "user", tmp_path / "vendor"
    monkeypatch.setattr(
        "factory_dashboard.outcomes_quality._user_unit_paths", lambda: (user, vendor)
    )
    unit_name = "gc-factory-drain.service"
    user_d = user / (unit_name + ".d")
    vendor_d = vendor / (unit_name + ".d")
    user_d.mkdir(parents=True)
    vendor_d.mkdir(parents=True)
    generic_d = user / "service.d"
    generic_d.mkdir()
    (vendor / unit_name).write_text("[Service]\nEnvironment=HTA_JEV_GATES_ENABLED=off\n")
    settings = tmp_path / "drop-in.env"
    settings.write_text("GC_BUILDER_MODEL=gpt-6.1-sol\nHTA_JEV_GATES_ENABLED=on\n")
    (generic_d / "10-env.conf").write_text(f"[Service]\nEnvironmentFile={settings}\n")
    (vendor_d / "20-reset.conf").write_text("[Service]\nEnvironmentFile=\n")
    (generic_d / "20-reset.conf").write_text("[Service]\nUnsetEnvironment=HINDSIGHT_DISABLED\n")
    assert audit_a4_gc_optimal(environ={}).compliant

    (user_d / "20-reset.conf").write_text("[Service]\n# Shadows the vendor reset\n")
    result = audit_a4_gc_optimal(environ={})
    assert result.jev_gates_off is False
    assert result.hindsight_disabled is True
    assert result.retired_model_entries == 1
    assert not result.compliant


@pytest.mark.parametrize("indirection", ["directory", "file", "fifo"])
def test_a4_audit_reports_unreadable_drop_ins_as_unknown(tmp_path: Path, indirection: str) -> None:
    city = tmp_path / "city.toml"
    city.write_text(ROSTER)
    unit = tmp_path / "drain.service"
    unit.write_text("[Service]\nEnvironment=HTA_JEV_GATES_ENABLED=off\n")
    elsewhere = tmp_path / "other"
    elsewhere.mkdir()
    (elsewhere / "override.conf").write_text("[Service]\nEnvironment=HTA_JEV_GATES_ENABLED=on\n")
    drop_ins = tmp_path / "drain.service.d"
    if indirection == "directory":
        drop_ins.symlink_to(elsewhere, target_is_directory=True)
    else:
        drop_ins.mkdir()
        override = drop_ins / "override.conf"
        if indirection == "file":
            override.symlink_to(elsewhere / override.name)
        else:
            os.mkfifo(override)
    result = audit_a4_gc_optimal(city, unit_path=unit, environ={})
    assert result.hindsight_disabled is result.jev_gates_off is None
    assert not result.compliant


def test_a4_audit_counts_retired_model_entries_in_environment_files(tmp_path: Path) -> None:
    city = tmp_path / "city.toml"
    city.write_text(ROSTER)
    unit = tmp_path / "drain.service"
    settings = tmp_path / "drain.env"
    settings.write_text(
        '# GC_DOCS_MODEL=gpt-6.3-astra\nGC_BUILDER_MODEL="gpt-6.1-sol:high"\n'
        "GC_DOCS_MODEL=gpt-6.2-sol\nAPI_TOKEN=synthetic-test-secret\n"
    )
    unit.write_text(
        f"[Service]\nEnvironmentFile={settings}\nEnvironment=HTA_JEV_GATES_ENABLED=off\n"
    )

    result = audit_a4_gc_optimal(city, unit_path=unit, environ={})
    assert result.hindsight_disabled is result.jev_gates_off is True
    assert result.retired_model_entries == 1
    assert not result.compliant
    assert "gpt-6.1-sol" not in json.dumps(result.to_dict())
    assert "synthetic-test-secret" not in json.dumps(result.to_dict())


@pytest.mark.parametrize("filename", ["-link.env", "missing.env", "*.env", "multiline.env"])
def test_a4_audit_reports_unverifiable_environment_file_as_unknown(
    tmp_path: Path, filename: str
) -> None:
    city = tmp_path / "city.toml"
    city.write_text(ROSTER)
    unit = tmp_path / "drain.service"
    overrides = tmp_path / "override.env"
    overrides.write_text("HINDSIGHT_DISABLED=0\n")
    link = tmp_path / "link.env"
    link.symlink_to(overrides)
    (tmp_path / "multiline.env").write_text('UNRELATED="first line\nHINDSIGHT_DISABLED=0\n"\n')
    path = f"{'-' if filename.startswith('-') else ''}{tmp_path / filename.removeprefix('-')}"
    settings = f"[Service]\nEnvironmentFile={path}\nEnvironment=HTA_JEV_GATES_ENABLED=off\n"
    unit.write_text(settings)
    result = audit_a4_gc_optimal(city, unit_path=unit, environ={})
    assert result.hindsight_disabled is None
    assert result.jev_gates_off is None
    assert not result.compliant

    unit.write_text(settings + "EnvironmentFile=\n")
    assert audit_a4_gc_optimal(city, unit_path=unit, environ={}).compliant
