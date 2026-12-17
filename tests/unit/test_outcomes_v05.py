from __future__ import annotations

import datetime as dt
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from factory_dashboard import fleet_aggregator as fleet
from factory_dashboard.fleet_github import (
    GitHubActionRun,
    GitHubPullRequest,
    GitHubRepoSnapshot,
    _comment,
    _commit,
)
from factory_dashboard.models import FleetTarget, OutcomesSnapshot
from factory_dashboard.outcomes_econ import (
    DEFAULT_RUNSON_RATES,
    reconcile_llm_spend,
    runson_job_cost,
)
from factory_dashboard.outcomes_flow import exact_funnel, first_commit_time, human_response_samples
from factory_dashboard.outcomes_quality import (
    exact_autonomy,
    flaky_trees,
    github_steering,
    retired_invocations,
    runtime_jobs,
    socket_verdict,
)

NOW = dt.datetime(2026, 12, 17, 1, tzinfo=dt.UTC)
START = NOW - dt.timedelta(days=30)
BASE = NOW - dt.timedelta(days=1)
REPO = "owner/repo"
OWNER = {"login": "owner", "type": "User"}
BOT = {"login": "mergify[bot]", "type": "Bot"}
HEAD = "a" * 40
MERGE = "b" * 40


def at(seconds: float) -> str:
    return (BASE + dt.timedelta(seconds=seconds)).isoformat()


def commit(sha: str = HEAD, *, message: str = "feature\n\nX-GC-Actor: factory-drain") -> Any:
    return _commit(
        {
            "sha": sha,
            "commit": {"message": message, "author": {"date": at(15)}, "tree": {"sha": "tree-1"}},
        }
    )


def pr(number: int = 1, **kwargs: Any) -> GitHubPullRequest:
    data = {
        "number": number,
        "created_at": at(40),
        "updated_at": at(170),
        "closed_at": at(160),
        "merged_at": at(160),
        "head_ref_name": f"hta/gc/w-{number}",
        "head_sha": HEAD,
        "merge_commit_sha": MERGE,
        "merged_by": BOT["login"],
        "additions": 10,
        "deletions": 4,
        "changed_files": 1,
        "data": {"merged_by": BOT, "draft": False},
        "timeline": (),
        "comments": (),
        "commits": (commit(),),
        "files": ({"filename": "src/module.py"},),
    }
    return GitHubPullRequest(**(data | kwargs))


def event(kind: str, seconds: int, **kwargs: Any) -> dict[str, Any]:
    return {"event": kind, "created_at": at(seconds), **kwargs}


def comment(body: str, seconds: int) -> Any:
    return _comment({"body": body, "created_at": at(seconds), "user": OWNER})


def attempt(**kwargs: Any) -> dict[str, Any]:
    return {
        "bead_id": "w-1",
        "outcome": "merged",
        "promotion_source": "builder",
        "pushed_shas": [HEAD],
        "pr_url": f"https://github.com/{REPO}/pull/1",
        "ts_utc": at(155),
        "wall_s": 150,
        "exact_cost_usd": 10,
        "phase_costs_usd": {"review": 4},
        "model_costs_usd": {"model-a": 10},
        "models_used": ["model-a"],
        "pack_sha": "pack",
        "effective_config_sha": "config",
        "gate_flags": "rlean2,vis1,cov80,runson1",
        "review_rounds": 1,
        "visual_rounds": 0,
        "phase_timings_s": {
            "build": 25,
            "local_checks": 15,
            "visual_qa": 0,
            "r_lean_review": 10,
            "ci_wait": 50,
            "ci_fix": 10,
        },
        "ci_cycles": [{"wait_s": 50, "fix_s": 10}],
        **kwargs,
    }


def job(
    id: int,
    *,
    label: str = "runs-on=123/runner=4cpu-linux-x64/image=ubuntu24-full-x64",
    runner: str = "runs-on--runner",
    seconds: float = 70,
    head: str = HEAD,
    conclusion: str = "success",
    **kwargs: Any,
) -> dict[str, Any]:
    return {
        "id": id,
        "labels": [label],
        "runner_name": runner,
        "head_sha": head,
        "started_at": at(60),
        "completed_at": at(60 + seconds),
        "status": "completed",
        "conclusion": conclusion,
        "name": "test",
        **kwargs,
    }


def workspace() -> dict[str, Any]:
    result = OutcomesSnapshot(generated_utc=NOW.isoformat()).to_dict()
    result.update(
        repo_slug=REPO,
        outcomes=[
            {
                "bead_id": "w-1",
                "outcome_id": "w-1",
                "repo_slug": REPO,
                "pr_number": 1,
                "created_ts": at(0),
                "unblocked_ts": at(10),
                "started_ts": at(30),
                "merged_ts": at(158),
                "autonomy_level": "L0",
                "h_proxy_min": 0.0,
                "c_llm_usd": 10.0,
                "c_direct_usd": 12.0,
                "gate_flags": [],
                "stage_timings": [{"stage_name": "bead_lead_time", "duration_s": 158}],
            }
        ],
        stage_funnel=[{"stage_name": "bead_lead_time", "n": 1, "source": "coarse", "p50_s": 158}],
        economics={
            "c_llm_usd": 15,
            "c_ci_usd": 0,
            "c_direct_usd": 18,
            "c_infra_used_usd": 3,
            "h_proxy_min": 0,
            "shipped_outcomes": 1,
            "shipped_convoys": 1,
            "weighted_outcome_points": 2,
            "c_total_estimate": {"low_usd": 18, "base_usd": 18, "high_usd": 18},
        },
        metric_weights={"autonomy.tar_pct": 1},
    )
    result["scorecard"]["autonomy"].update(ladder={"L0": 1}, tar_pct=100, ftar_pct=100)
    result["scorecard"]["speed"]["n"] = 1
    return result


def write_rows(path: Path, *rows: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def populated_workspace(tmp_path: Path) -> dict[str, Any]:
    data = workspace()
    write_rows(
        tmp_path / "drain-runs.jsonl",
        attempt(),
        attempt(
            bead_id="w-2",
            pr_url=f"https://github.com/{REPO}/pull/2",
            outcome="failed",
            wall_s=75,
            exact_cost_usd=5,
            models_used={"gpt-6.1-sol": 2},
            review_rounds=1,
            phase_costs_usd={"review": 1},
        ),
    )
    write_rows(
        tmp_path / "review-history.jsonl",
        {"bead_id": "w-1", "ts_utc": at(51), "round": 1, "run_id": "a"},
        {"bead_id": "w-1", "ts_utc": at(71), "round": 2, "run_id": "a"},
    )
    write_rows(
        tmp_path / "reviews" / "w-1" / "visual-history.jsonl",
        {"ts_utc": at(85), "tree_sha": "tree-1", "verdict": "FAIL", "round_num": 1},
        {"ts_utc": at(86), "tree_sha": "tree-1", "verdict": "PASS", "round_num": 2},
    )
    fleet.add_workspace_outcome_evidence(
        data,
        tmp_path,
        REPO,
        NOW,
        load_litellm_spend=lambda start, end: {
            "start_utc": start.isoformat(),
            "end_utc": end.isoformat(),
            "spend_usd": 15,
            "complete": True,
        },
    )
    return data


def populated_snapshot() -> GitHubRepoSnapshot:
    first = pr(
        timeline=(
            event("labeled", 75, label={"name": "needs-owner"}),
            event("labeled", 80, label={"name": "needs-retry"}),
            event(
                "reviewed",
                90,
                id=3,
                user=OWNER,
                body="Reviewed the requested change",
                state="approved",
            ),
            event("enqueued", 140),
        ),
        comments=(
            comment("<!-- gc-bot:v1 kind=qa bead=w-1 --> checks passed", 76),
            comment("Owner contract clarification: use the audited value.", 95),
            comment("/retry", 100),
            comment("Thanks!", 110),
        ),
        files=({"filename": "src/moved.py", "previous_filename": ".github/workflows/a.yml"},),
    )
    rejected = pr(2, merged_at=None, head_sha="c" * 40, merge_commit_sha="")
    human = pr(
        3,
        head_ref_name="topic",
        head_sha="d" * 40,
        merge_commit_sha="e" * 40,
        commits=(commit("d" * 40, message="change"),),
    )
    stale = pr(
        4,
        merged_at=None,
        closed_at="",
        created_at=(NOW - dt.timedelta(days=8)).isoformat(),
        updated_at=(NOW - dt.timedelta(days=8)).isoformat(),
        data={"draft": True},
        head_sha="f" * 40,
    )
    superseded = replace(rejected, number=5, data={"labels": [{"name": "superseded"}]})
    jobs = (
        job(1),
        job(2, conclusion="failure"),
        job(3, label="ubuntu-latest", runner="Github Actions 1", seconds=0.1),
        job(4, head=rejected.head_sha),
    )
    return GitHubRepoSnapshot(
        REPO,
        (first, rejected, human, superseded),
        (
            GitHubActionRun({"path": "workflows/ci.yml", "head_sha": HEAD}, jobs[:3]),
            GitHubActionRun({"name": "other", "pull_requests": [{"number": 2}]}, jobs[3:]),
        ),
        {
            MERGE: (
                {
                    "name": "Socket Security",
                    "app": {"slug": "socket-security"},
                    "conclusion": "success",
                },
            )
        },
        (
            {"id": 1, "published_at": at(250), "commit_shas": [MERGE, human.merge_commit_sha]},
            {"id": 2, "published_at": at(300), "commit_shas": [MERGE, human.merge_commit_sha]},
            {"id": 3, "published_at": at(255), "prerelease": True, "commit_shas": [MERGE]},
        ),
        (
            {"id": 4, "sha": MERGE, "statuses": [{"state": "success", "created_at": at(220)}]},
            {
                "id": 5,
                "sha": human.merge_commit_sha,
                "statuses": [{"state": "failure", "created_at": at(215)}],
            },
        ),
        open_pull_requests=(stale,),
        deployments_present=True,
    )


def rollup(
    tmp_path: Path,
    snapshot: GitHubRepoSnapshot | None,
    data: dict[str, Any] | None = None,
    rate: float = 150,
) -> dict[str, Any]:
    source = populated_workspace(tmp_path) if data is None else data
    result = fleet._aggregate_outcomes([("ws", "available", source)])
    fleet._apply_phase2(
        result,
        {"ws": source},
        [snapshot] if snapshot else [],
        {"ws": REPO},
        dict(DEFAULT_RUNSON_RATES),
        NOW,
        rate,
    )
    return result


def test_phase2_uses_workspace_and_shared_github_evidence(tmp_path: Path) -> None:
    result = rollup(tmp_path, populated_snapshot(), rate=120)
    score = result["scorecard"]
    row = result["outcomes"][0]
    stages = {item["stage_name"]: item for item in row["stage_timings"]}
    assert {
        name: stages[name]["duration_s"]
        for name in (
            "queue_wait",
            "build",
            "local_checks",
            "visual_qa",
            "r_lean_review",
            "draft_hold_wait",
            "ci_wait_and_fix",
            "merge_queue",
        )
    } == {
        "queue_wait": 20,
        "build": 25,
        "local_checks": 15,
        "visual_qa": 0,
        "r_lean_review": 10,
        "draft_hold_wait": 0,
        "ci_wait_and_fix": 60,
        "merge_queue": 20,
    }
    assert row["funnel_reconciliation"]["reconciled"]
    assert row["funnel_reconciliation"]["processing_s"] == 60
    assert stages["merge_to_release"]["duration_s"] == 90
    assert row["deployed_ts"] == at(220)
    assert row["gate_flags"] == ["rlean2", "vis1", "cov80", "runson1"]
    assert row["review_rounds"] == row["visual_rounds"] == 2 and row["ci_cycles"] == 1
    assert row["pack_sha"] == "pack" and row["effective_config_sha"] == "config"
    assert row["model_costs_usd"] == {"model-a": 10}
    assert row["l2_subtype"] == "L2-retry"
    assert score["autonomy"]["ladder"]["L2"] == 1
    assert score["autonomy"]["hspao"] == 3
    assert result["steering"]["productive_spec"] == result["steering"]["friction_retry"] == 1
    assert score["autonomy"]["spec_clarity_debt_pct"] == pytest.approx(100 / 3)
    assert result["human_response_latency"]["human_retry"]["p95_s"] == 20
    assert result["human_response_latency"]["needs_owner"]["p90_s"] == 20
    assert score["governance"]["runson_runtime_pct"] == 75
    assert score["governance"]["gh_hosted_minutes"] == pytest.approx(0.1 / 60)
    assert score["governance"]["protected_path_pct"] == 0
    assert score["governance"]["socket_clean_pct"] == 100
    assert score["governance"]["retired_model_calls"] == 2
    assert result["governance"]["flaky_ci_alert"] and result["governance"]["flaky_visual_alert"]
    assert result["governance"]["gh_hosted_minutes_alert"]
    assert result["governance"]["protected_path_violations"][0]["paths"] == [
        ".github/workflows/a.yml"
    ]
    economy = result["economics"]
    ci = 105 / 3600 * 0.17
    assert economy["c_ci_usd"] == pytest.approx(3 * ci)
    assert row["c_ci_usd"] == pytest.approx(2 * ci)
    assert score["economics"]["h_proxy_min_per_outcome"] == 32
    assert economy["c_total_estimate"]["base_usd"] == pytest.approx(18 + 3 * ci + 64)
    assert economy["litellm_reconciliation_ok"]
    assert economy["review_cost_per_round_usd"] == pytest.approx(5 / 3)
    acceptance = economy["generated_work_acceptance"]
    assert acceptance["count_pct"] == 25
    assert acceptance["dollar_weighted_pct"] == pytest.approx(100 * (12 + 2 * ci) / (18 + 3 * ci))
    assert result["dora"]["releases"]["30"]["count"] == 1
    assert result["dora"]["releases"]["30"]["human"]["lead_time"]["p50_s"] == 235
    assert result["dora"]["deployments"]["7"]["agent"]["lead_time"]["p50_s"] == 205
    assert result["dora"]["deployments"]["7"]["human"]["count"] == 0
    assert result["dora"]["delivery"]["30"]["count"] == 1


def test_absent_deployments_fall_back_but_missing_statuses_do_not(tmp_path: Path) -> None:
    snapshot = populated_snapshot()
    no_deploys = replace(snapshot, deployments=(), deployments_present=False)
    result = rollup(tmp_path, no_deploys)
    assert result["dora"]["delivery"]["7"]["count"] == 1
    assert result["dora"]["deployments"]["7"]["count"] == 0
    assert result["outcomes"][0]["released_ts"] == at(250)
    missing_status = replace(
        snapshot, deployments=({"id": 6, "sha": MERGE},), incomplete_sections=("deployments",)
    )
    result = rollup(tmp_path, missing_status)
    assert result["dora"]["delivery"]["7"]["count"] == 0
    assert not result["dora"]["delivery"]["collection_complete"]


def test_missing_evidence_and_incomplete_sections_do_not_imply_zero(tmp_path: Path) -> None:
    untouched = rollup(tmp_path, None, workspace())
    assert "dora" not in untouched and "governance" not in untouched
    assert untouched["scorecard"]["autonomy"]["ladder"]["L0"] == 1
    data = populated_workspace(tmp_path)
    del data["economics"]["phase2_evidence"]["litellm_spend"]
    drain_only = rollup(tmp_path, None, data)
    assert drain_only["economics"]["litellm_reconciliation_ok"] is None
    assert drain_only["outcomes"][0]["promotion_source"] == "builder"
    incomplete = replace(
        populated_snapshot(),
        action_runs=(),
        open_pull_requests=None,
        incomplete_sections=("action_runs", "pull_requests", "open_pull_requests"),
    )
    result = rollup(tmp_path, incomplete, data)
    assert result["scorecard"]["governance"]["gh_hosted_minutes"] is None
    assert result["economics"]["c_ci_usd"] is None
    assert result["economics"]["generated_work_acceptance"]["count_pct"] is None
    assert result["economics"]["generated_work_acceptance"]["dollar_weighted_pct"] is None


def test_partial_run_evidence_and_runtime_without_timestamps(tmp_path: Path) -> None:
    snapshot = populated_snapshot()
    action_runs = (
        GitHubActionRun(
            {
                "updated_at": at(170),
                "head_sha": HEAD,
                "pull_requests": [{"number": 1}, {"number": 2}],
            },
            (
                job(6, completed_at=""),
                job(7, runner="GitHub", completed_at=""),
                job(8, conclusion="skipped"),
                job(9, runner="", conclusion="cancelled"),
                job(10, status="in_progress"),
                job(11, seconds=0.25),
                job(11, seconds=0.25),
            ),
        ),
    )
    result = rollup(tmp_path, replace(snapshot, action_runs=action_runs))
    assert result["governance"]["jobs_observed"] == 3
    assert result["governance"]["untimed_non_runson_jobs"] == 1
    assert result["scorecard"]["governance"]["gh_hosted_minutes"] is None
    assert result["economics"]["priced_ci_usd"] == pytest.approx(60 / 3600 * 0.17)
    assert result["economics"]["unpriced_ci_jobs"] == 1
    assert result["outcomes"][0].get("c_ci_usd") is None
    assert result["economics"]["generated_work_acceptance"]["dollar_weighted_pct"] is None
    assert len(tuple(runtime_jobs(populated_snapshot(), START, NOW))) == 4


def test_normal_runs_on_rollup_reports_exact_zero(tmp_path: Path) -> None:
    snapshot = replace(populated_snapshot(), action_runs=(GitHubActionRun({}, (job(1),)),))
    result = rollup(tmp_path, snapshot)
    assert result["scorecard"]["governance"]["gh_hosted_minutes"] == 0.0
    assert not result["governance"]["gh_hosted_minutes_alert"]


@pytest.mark.parametrize("unknown_pr", [[], [{"number": 100}]])
def test_unattributed_ci_leaves_dollar_acceptance_unverified(
    tmp_path: Path, unknown_pr: list[dict[str, int]]
) -> None:
    snapshot = populated_snapshot()
    unassigned = GitHubActionRun({"pull_requests": unknown_pr}, (job(30, head="f1" * 20),))
    result = rollup(tmp_path, replace(snapshot, action_runs=(*snapshot.action_runs, unassigned)))
    economics = result["economics"]
    assert economics["unattributed_ci_jobs"] == 1
    assert economics["ci_cost_complete"]
    assert economics["c_ci_usd"] == pytest.approx(4 * 105 / 3600 * 0.17)
    acceptance = economics["generated_work_acceptance"]
    assert acceptance["count_complete"]
    assert not acceptance["cost_complete"]
    assert acceptance["dollar_weighted_pct"] is None


@pytest.mark.parametrize("gap", [None, "llm", "infra", "ci"])
def test_acceptance_uses_pre_window_costs_for_terminal_prs(tmp_path: Path, gap: str | None) -> None:
    old = START - dt.timedelta(days=10)
    data = workspace()
    if gap != "infra":
        data["economics"]["c_infra_used_usd"] = 0
    rejected = pr(2, merged_at=None, merge_commit_sha="", head_sha="c" * 40)
    write_rows(
        tmp_path / "drain-runs.jsonl",
        attempt(
            ts_utc=old.isoformat(), outcome="failed", exact_cost_usd=None if gap == "llm" else 90
        ),
        attempt(),
        attempt(
            bead_id="w-2",
            pr_url=f"https://github.com/{REPO}/pull/2",
            ts_utc=(old + dt.timedelta(days=1)).isoformat(),
            outcome="failed",
        ),
    )
    fleet.add_workspace_outcome_evidence(data, tmp_path, REPO, NOW)
    evidence = data["economics"]["phase2_evidence"]
    assert evidence["exact_cost_usd"] == 10
    assert evidence["total_attempts"] == 1
    older_job = job(
        10,
        started_at=old.isoformat(),
        completed_at=(old + dt.timedelta(seconds=70)).isoformat(),
    )
    pull = pr(created_at=old.isoformat())
    snapshot = replace(
        populated_snapshot(),
        pull_requests=(pull, rejected),
        action_runs=(GitHubActionRun({"pull_requests": [{"number": 1}]}, (older_job,)),),
        action_runs_since=START if gap == "ci" else old - dt.timedelta(days=1),
        open_pull_requests=(),
    )
    result = rollup(tmp_path, snapshot, data)
    economy = result["economics"]
    assert economy["c_ci_usd"] == 0
    acceptance = economy["generated_work_acceptance"]
    assert acceptance["count_pct"] == 50
    assert acceptance["cost_complete"] == (gap is None)
    older_ci = 105 / 3600 * 0.17
    if gap is None:
        assert acceptance["dollar_weighted_pct"] == pytest.approx(
            100 * (100 + older_ci) / (110 + older_ci)
        )
    else:
        assert acceptance["dollar_weighted_pct"] is None


@pytest.mark.parametrize("spend", ["missing", "old_payload", "exact_zero", "legacy_zero"])
def test_acceptance_distinguishes_missing_attempt_spend_from_zero(
    tmp_path: Path, spend: str
) -> None:
    data = workspace()
    data["economics"]["c_infra_used_usd"] = 0
    rejected = pr(2, merged_at=None, merge_commit_sha="", head_sha="c" * 40)
    failed = attempt(
        bead_id="w-2",
        pr_url=f"https://github.com/{REPO}/pull/2",
        outcome="failed",
    )
    del failed["exact_cost_usd"]
    if spend == "exact_zero":
        failed["exact_cost_usd"] = 0.0
    if spend == "legacy_zero":
        failed["cost_usd"] = 0.0
    write_rows(tmp_path / "drain-runs.jsonl", attempt(), failed)
    fleet.add_workspace_outcome_evidence(data, tmp_path, REPO, NOW)
    evidence = data["economics"]["phase2_evidence"]["attempts"][1]
    priced = spend in ("exact_zero", "legacy_zero")
    assert ("c_llm_usd" in evidence) == priced
    if spend == "old_payload":
        evidence["c_llm_usd"] = 0.0
    snapshot = replace(
        populated_snapshot(), pull_requests=(pr(), rejected), action_runs=(), open_pull_requests=()
    )
    result = rollup(tmp_path, snapshot, data)
    acceptance = result["economics"]["generated_work_acceptance"]
    assert acceptance["count_pct"] == 50
    assert acceptance["cost_complete"] == priced
    assert acceptance["dollar_weighted_pct"] == (100 if priced else None)


@pytest.mark.parametrize(
    ("fields", "level"),
    [
        ({"human_override": True}, "L3"),
        ({"draft_status": "merged_external"}, "L3"),
        ({"docs_sync": "reconciled"}, "L3"),
        ({"human_code_edit": True}, "L4"),
    ],
)
def test_workspace_intervention_survives_bot_merge(
    tmp_path: Path, fields: dict[str, Any], level: str
) -> None:
    data = workspace()
    write_rows(tmp_path / "drain-runs.jsonl", attempt(**fields))
    fleet.add_workspace_outcome_evidence(data, tmp_path, REPO, NOW)
    evidence = data["economics"]["phase2_evidence"]["attempts"][0]
    assert {field: evidence[field] for field in fields} == fields
    outcome = rollup(tmp_path, populated_snapshot(), data)["outcomes"][0]
    assert (outcome["autonomy_level"], outcome["autonomy_source"]) == (level, "coarse")


@pytest.mark.parametrize("timeline_override", [False, True])
def test_hspao_counts_recorded_overrides_once(tmp_path: Path, timeline_override: bool) -> None:
    data = workspace()
    data["outcomes"][0].update(autonomy_level="L3", h_proxy_min=15)
    data["scorecard"]["autonomy"]["ladder"] = {"L3": 1}
    write_rows(
        tmp_path / "drain-runs.jsonl",
        attempt(human_override=True, ts_utc=at(150)),
        attempt(human_override=True),
    )
    fleet.add_workspace_outcome_evidence(data, tmp_path, REPO, NOW)
    pull = pr(data={"merged_by": OWNER}) if timeline_override else pr()
    snapshot = replace(populated_snapshot(), pull_requests=(pull,), action_runs=())
    result = rollup(tmp_path, snapshot, data)
    assert result["scorecard"]["autonomy"]["hspao"] == 1.0
    assert result["steering"]["friction_other"] == 1
    assert result["outcomes"][0]["h_proxy_min"] == 15


@pytest.mark.parametrize(
    ("provisional", "pull", "runs", "expected"),
    [
        ("L1", pr(), [attempt()], ("L0", "", "exact")),
        ("L0", pr(), [attempt(is_resume=True, promotion_source="polisher")], ("L1", "", "exact")),
        (
            "L0",
            pr(comments=(comment("/clarify the retry contract", 50),)),
            [attempt()],
            ("L2", "L2-spec", "exact"),
        ),
        ("L0", pr(comments=(comment("/retry", 50),)), [attempt()], ("L2", "L2-retry", "exact")),
        ("L0", pr(data={"merged_by": OWNER}), [attempt()], ("L3", "L3-merge", "exact")),
        (
            "L0",
            pr(data={"merged_by": OWNER}),
            [attempt(gate_flags="gate_override")],
            ("L3", "L3-gate", "exact"),
        ),
        (
            "L0",
            pr(commits=(commit(message="feat(factory): human"),)),
            [attempt(gate_override=True)],
            ("L4", "", "exact"),
        ),
        ("L0", pr(commits=(commit("c" * 40),)), [attempt()], ("L4", "", "exact")),
        ("L1", pr(incomplete_sections=("commits",)), [attempt()], ("L1", "", "coarse")),
        ("L4", pr(), [], ("L4", "", "coarse")),
        ("L3", pr(), [], ("L3", "", "coarse")),
        ("L2", pr(), [attempt()], ("L2", "", "coarse")),
        (
            "L0",
            pr(comments=(comment("please make the text larger", 50),)),
            [attempt()],
            ("L2", "", "exact"),
        ),
        (
            "L0",
            pr(timeline=(event("labeled", 60, actor=OWNER, label={"name": "gate-override"}),)),
            [attempt()],
            ("L3", "L3-gate", "exact"),
        ),
    ],
)
def test_autonomy_precedence(provisional: str, pull: Any, runs: Any, expected: Any) -> None:
    assert (
        exact_autonomy(provisional, pull, runs, github_steering(REPO, pull, START, NOW)) == expected
    )


@pytest.mark.parametrize(
    ("author", "committer"),
    [({"login": "mergify[bot]"}, {"login": "GitHub"}), (OWNER, {"login": "web-flow"})],
)
def test_base_branch_update_is_not_a_takeover(author: Any, committer: Any) -> None:
    sync = _commit(
        {
            "sha": "c" * 40,
            "author": author,
            "committer": committer,
            "parents": [{"sha": HEAD}, {"sha": "d" * 40}],
            "commit": {"message": "Merge branch 'main' into hta/gc/w-1"},
        }
    )
    pull = pr(data={"merged_by": BOT, "base": {"ref": "main"}}, commits=(commit(), sync))
    assert exact_autonomy("L0", pull, [attempt()], ()) == ("L0", "", "exact")
    edit = _commit(
        sync.data | {"author": OWNER, "parents": [{"sha": HEAD}], "commit": {"message": "edit"}}
    )
    assert exact_autonomy("L0", replace(pull, commits=(commit(), edit)), [attempt()], ()) == (
        "L4",
        "",
        "exact",
    )


def test_truncated_attempts_do_not_make_unmatched_factory_sha_a_takeover(tmp_path: Path) -> None:
    data = populated_workspace(tmp_path)
    data["economics"]["phase2_evidence"]["attempts_truncated"] = True
    snapshot = populated_snapshot()
    pull = pr(commits=(commit("c" * 40), commit()))
    snapshot = replace(snapshot, pull_requests=(pull, *snapshot.pull_requests[1:]))
    result = rollup(tmp_path, snapshot, data)
    row = result["outcomes"][0]
    assert (row["autonomy_level"], row["autonomy_source"]) == ("L0", "coarse")
    assert not row["funnel_reconciliation"]["reconciled"]


def test_funnel_requires_each_attempt_to_measure_each_stage(tmp_path: Path) -> None:
    data = populated_workspace(tmp_path)
    evidence = data["economics"]["phase2_evidence"]
    evidence["attempts"].append(attempt(phase_timings_s={"build": 0}, ci_cycles=[]))
    result = rollup(tmp_path, populated_snapshot(), data)
    row = result["outcomes"][0]
    stages = {stage["stage_name"]: stage for stage in row["stage_timings"]}
    assert stages["local_checks"]["duration_s"] == 15
    assert stages["local_checks"]["source"] == "partial"
    assert stages["build"]["source"] == "exact"
    assert row["funnel_reconciliation"]["unattributed_s"] == 0
    assert result["exact_flow"]["reconciled_n"] == 0
    assert "local_checks" not in {stage["stage_name"] for stage in result["stage_funnel"]}


@pytest.mark.parametrize(
    "phases, cycles, complete",
    [
        ({"ci_wait": 60}, 1, False),
        ({"ci_fix": 60}, 1, False),
        ({}, [{"wait_s": 60}], False),
        ({}, [{"wait_s": 60, "fix_s": 0}], True),
        ({"ci_wait_and_fix": 60}, 1, True),
    ],
)
def test_funnel_requires_a_complete_ci_duration(
    tmp_path: Path, phases: dict[str, int], cycles: int | list[dict[str, int]], complete: bool
) -> None:
    data = populated_workspace(tmp_path)
    first = data["economics"]["phase2_evidence"]["attempts"][0]
    del first["phase_timings_s"]["ci_wait"], first["phase_timings_s"]["ci_fix"]
    first["phase_timings_s"].update(phases)
    first["ci_cycles"] = cycles
    result = rollup(tmp_path, populated_snapshot(), data)
    assert (
        "ci_wait_and_fix" in {stage["stage_name"] for stage in result["stage_funnel"]}
    ) == complete
    assert result["outcomes"][0]["funnel_reconciliation"]["reconciled"] is complete


def test_draft_hold_subtracts_only_the_intersection_with_polish() -> None:
    row = workspace()["outcomes"][0]
    row["unblocked_ts"] = at(0)
    pull = pr(
        timeline=(
            event("ready_for_review", 90),
            event("convert_to_draft", 100),
            event("ready_for_review", 120),
            event("enqueued", 140),
        )
    )
    stages, diagnostic = exact_funnel(
        row,
        [attempt(outcome="draft", ts_utc=at(110), is_resume=True, wall_s=40)],
        pull,
        None,
    )
    assert next(stage.duration_s for stage in stages if stage.stage_name == "draft_hold_wait") == 40
    assert diagnostic["unattributed_s"] == -40
    assert not diagnostic["reconciled"]
    incomplete, details = exact_funnel(
        row,
        [attempt(outcome="draft", phase_timings_s={}, ci_cycles=1)],
        pr(),
        None,
    )
    assert [stage.stage_name for stage in incomplete] == ["queue_wait"]
    assert details["processing_s"] is None


def test_latency_pairs_responses_only_once_and_requires_request() -> None:
    pull = pr(
        timeline=(
            event("labeled", 60, label={"name": "needs-owner"}),
            event("unlabeled", 65, label={"name": "needs-owner"}, actor=BOT),
            event("unlabeled", 70, label={"name": "needs-owner"}, actor=OWNER),
        ),
        comments=(comment("### `NEEDS_OWNER`\nUse /retry after resolving needs-owner", 80),),
    )
    assert human_response_samples(
        pull,
        [BASE, BASE + dt.timedelta(seconds=95), BASE + dt.timedelta(seconds=99)],
        [],
        START,
        NOW,
    ) == {"needs_owner": [10, 15], "human_retry": [15]}


def test_bare_human_retry_closes_owner_wait(tmp_path: Path) -> None:
    pull = pr(
        timeline=(event("labeled", 75, label={"name": "needs-owner"}),),
        comments=(comment("/retry", 100),),
    )
    snapshot = populated_snapshot()
    result = rollup(tmp_path, replace(snapshot, pull_requests=(pull, *snapshot.pull_requests[1:])))
    assert result["human_response_latency"]["needs_owner"]["n"] == 1
    assert result["human_response_latency"]["needs_owner"]["p50_s"] == 25


@pytest.mark.parametrize("response", ["/retry", "Owner contract clarification: use audited data."])
def test_owner_wait_resolved_before_window_is_not_counted(tmp_path: Path, response: str) -> None:
    opened, requested, answered = (
        START - dt.timedelta(days=3),
        START - dt.timedelta(days=2),
        START - dt.timedelta(days=1),
    )
    pull = pr(
        created_at=opened.isoformat(),
        timeline=(
            event("labeled", 75, label={"name": "needs-owner"}, created_at=requested.isoformat()),
        ),
        comments=(
            _comment({"body": response, "created_at": answered.isoformat(), "user": OWNER}),
            comment("/retry", 100),
        ),
    )
    snapshot = populated_snapshot()
    result = rollup(tmp_path, replace(snapshot, pull_requests=(pull, *snapshot.pull_requests[1:])))
    assert result["human_response_latency"]["needs_owner"]["n"] == 0
    assert result["steering"]["friction_retry"] == 1
    assert result["steering"]["productive_spec"] == 0


def test_reconciliation_rates_and_bad_inputs() -> None:
    rates = dict(DEFAULT_RUNSON_RATES)
    assert runson_job_cost("runs-on=123/runner=8cpu-linux-x64", 10, rates) == pytest.approx(
        60 / 3600 * 0.34
    )
    label = "runs-on=123/runner=example"
    assert runson_job_cost(label, 100, rates) == pytest.approx(135 / 3600 * 0.085)
    assert runson_job_cost(label, 100, rates | {"example": 1}) == pytest.approx(135 / 3600)
    spend = {
        "start_utc": START.isoformat(),
        "end_utc": NOW.isoformat(),
        "complete": True,
        "spend_usd": 20,
    }
    assert reconcile_llm_spend(19, spend, START, NOW) == (5, True)
    assert reconcile_llm_spend(18, spend, START, NOW) == (10, False)
    assert reconcile_llm_spend(19, spend, BASE, NOW) == (None, None)
    assert reconcile_llm_spend(None, spend, START, NOW) == (None, None)
    assert reconcile_llm_spend(0, spend | {"spend_usd": 0}, START, NOW) == (0, True)
    assert reconcile_llm_spend(1, spend | {"spend_usd": 0}, START, NOW) == (None, False)
    assert reconcile_llm_spend(1, spend | {"spend_usd": "20"}, START, NOW) == (None, None)
    assert retired_invocations(["gpt-6.1-sol", {"gpt-6.3-astra": 4}]) == 5
    assert retired_invocations({"gpt-6.1-sol": -2}) is None
    assert retired_invocations({"reviewer": "gpt-6.1-sol"}) == 1
    assert retired_invocations([]) == 0
    assert retired_invocations(None) is None
    assert flaky_trees([("tree-1", "test", "success"), ("tree-1", "lint", "failure")]) == (0, 0)
    assert first_commit_time(pr(incomplete_sections=("commits",))) is None
    with pytest.raises(ValueError, match="Rates|rates"):
        fleet.FleetAggregator(lambda: ((), "", ""), runson_rates={"fallback": -1})


def test_socket_uses_latest_matching_conclusion() -> None:
    matching = {"app": {"slug": "socket-security"}, "name": "security"}
    pull = pr()
    snapshot = replace(
        populated_snapshot(),
        check_runs={
            HEAD: (
                matching | {"id": 1, "conclusion": "success"},
                matching | {"id": 2, "conclusion": "failure"},
                {"id": 3, "conclusion": "success", "app": {"slug": "unrelated"}},
            )
        },
    )
    assert socket_verdict(pull, snapshot) is False
    assert socket_verdict(pull, replace(snapshot, check_runs={HEAD: (matching,)})) is None
    assert socket_verdict(pull, replace(snapshot, check_runs={})) is None


def test_wire_evidence_is_bounded_and_preserves_totals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fleet, "_EVIDENCE_BUDGET", 100)
    data = populated_workspace(tmp_path)
    evidence = data["economics"]["phase2_evidence"]
    assert evidence["attempts_truncated"]
    assert evidence["exact_cost_usd"] == 15
    assert evidence["total_attempts"] == 2
    no_records = workspace()
    fleet.add_workspace_outcome_evidence(no_records, tmp_path / "missing", REPO, NOW)
    assert "phase2_evidence" not in no_records["economics"]
    fleet.add_workspace_outcome_evidence({"error": "missing"}, tmp_path, REPO, NOW)


def test_fleet_aggregator_reads_snapshot_once_per_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = tmp_path / "token"
    github.write_text("github_pat_test\n")
    github.chmod(0o600)
    collector = fleet.FleetGitHubCollector(github)
    reads = []
    monkeypatch.setattr(
        collector, "get_snapshot", lambda slug: reads.append(slug) or populated_snapshot()
    )
    source = populated_workspace(tmp_path)

    # The aggregator uses UTC wall time, so pin it for this test at the
    # workspace's reporting instant.
    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:
            return NOW

    monkeypatch.setattr(fleet.dt, "datetime", Clock)
    aggregator = fleet.FleetAggregator(
        lambda: (
            (FleetTarget(slug="ws", app_url="https://coder.example/workspace/"),),
            "static",
            "",
        ),
        github_collector=collector,
        runson_rates={"4cpu": 0.2},
    )
    aggregator.github_repositories = (REPO,)
    monkeypatch.setattr(aggregator, "_read_workspace", lambda *_: source)
    result = aggregator.get_outcomes()
    assert result["economics"]["c_ci_usd"] == pytest.approx(3 * 105 / 3600 * 0.2)
    assert aggregator.get_outcomes() is result
    assert reads == [REPO]


def test_rollup_preserves_coverage_flags_and_partial_positive_evidence(tmp_path: Path) -> None:
    data = populated_workspace(tmp_path)
    result = fleet._aggregate_outcomes([("ws", "available", data)])
    fleet._apply_phase2(
        result,
        {"ws": data},
        [populated_snapshot()],
        {"ws": REPO},
        dict(DEFAULT_RUNSON_RATES),
        NOW,
        150,
        github_complete=False,
    )
    assert result["economics"]["c_ci_usd"] is None
    assert result["governance"]["gh_hosted_minutes_alert"]
    assert result["scorecard"]["governance"]["gh_hosted_minutes"] > 0
    assert result["scorecard"]["speed"]["dora_releases_30d"] is None
    assert not result["dora"]["delivery"]["collection_complete"]


@pytest.mark.parametrize("tip", [MERGE, "9" * 40])
def test_successful_redeployment_counts_without_repeating_change_lead_time(
    tmp_path: Path, tip: str
) -> None:
    snapshot = populated_snapshot()
    deployment, failed = snapshot.deployments
    deployment = dict(deployment, sha=tip, commit_shas=[MERGE])
    redeploy = dict(
        deployment, id=6, commit_shas=[], statuses=[{"state": "success", "created_at": at(240)}]
    )
    result = rollup(tmp_path, replace(snapshot, deployments=(deployment, failed, redeploy)))
    assert result["dora"]["deployments"]["30"]["agent"]["count"] == 2
    assert result["dora"]["deployments"]["30"]["agent"]["lead_time"]["n"] == 1


def test_release_membership_gap_marks_delivery_count_incomplete(tmp_path: Path) -> None:
    snapshot = replace(
        populated_snapshot(),
        releases=({"id": 1, "published_at": at(250), "commit_shas": ["older-merge"]},),
        deployments=(),
        deployments_present=False,
        incomplete_sections=("releases",),
    )
    result = rollup(tmp_path, snapshot)
    assert result["dora"]["releases"]["30"]["count"] == 0
    assert not result["dora"]["releases"]["collection_complete"]
    assert not result["dora"]["delivery"]["collection_complete"]


def test_drain_only_ci_flake_and_mixed_llm_attribution(tmp_path: Path) -> None:
    data = workspace()
    write_rows(
        tmp_path / "drain-runs.jsonl",
        attempt(
            outcome="draft",
            cost_usd=100,
            exact_cost_usd=2,
            ts_utc=at(90),
            tree_sha="tree",
            ci_cycles=[{"verdict": "FAIL"}, {"verdict": "PASS"}],
        ),
        attempt(
            exact_cost_usd=None,
            cost_usd=4,
            wall_s=5,
            models_used=None,
            gate_flags="GATE_RELAXED",
        ),
    )
    fleet.add_workspace_outcome_evidence(data, tmp_path, REPO, NOW)
    evidence = data["economics"]["phase2_evidence"]
    assert evidence["exact_cost_usd"] == 2
    assert evidence["exact_cost_attempts"] == 1
    assert [row["c_llm_usd"] for row in evidence["attempts"]] == [2, 4]
    result = rollup(tmp_path, None, data)
    assert result["governance"]["flaky_ci_source"] == "drain"
    assert result["governance"]["flaky_ci_pct"] == 100
    assert result["scorecard"]["autonomy"]["gate_relaxed"]
    assert result["scorecard"]["governance"]["retired_model_calls"] is None
    green = GitHubActionRun({"path": "other-ci", "head_sha": HEAD}, (job(1), job(2)))
    result = rollup(tmp_path, replace(populated_snapshot(), action_runs=(green,)), data)
    assert result["governance"]["flaky_ci_alert"]
    assert result["governance"]["flaky_ci_by_source"] == {
        "drain": {"pct": 100.0, "n": 1, "alert": True},
        "github": {"pct": 0.0, "n": 1, "alert": False},
    }


@pytest.mark.parametrize("in_window", [True, False])
def test_drain_audits_use_attempt_window_even_without_spend(
    tmp_path: Path, in_window: bool
) -> None:
    data = workspace()
    completed = START if in_window else START - dt.timedelta(seconds=1)
    unpriced = attempt(
        outcome="failed",
        ts_utc=completed.isoformat(),
        models_used=["gpt-6.1-sol"],
        tree_sha="retried-tree",
        ci_cycles=[{"verdict": "FAIL"}, {"verdict": "PASS"}],
        review_rounds=3,
        phase_costs_usd={},
        model_costs_usd={},
    )
    del unpriced["exact_cost_usd"]
    write_rows(tmp_path / "drain-runs.jsonl", unpriced, attempt())
    fleet.add_workspace_outcome_evidence(data, tmp_path, REPO, NOW)

    # The earlier attempt on the shipped bead is sent for lifetime attribution.
    attempts = data["economics"]["phase2_evidence"]["attempts"]
    assert len(attempts) == 2
    assert "c_llm_usd" not in attempts[0]

    result = rollup(tmp_path, None, data)
    governance = result["governance"]
    assert governance["retired_model_usage_complete"]
    assert result["scorecard"]["governance"]["retired_model_calls"] == int(in_window)
    assert governance["retired_model_alert"] == in_window
    assert governance["flaky_ci_by_source"]["drain"] == {
        "pct": 100.0 if in_window else None,
        "n": int(in_window),
        "alert": in_window,
    }
    assert result["economics"].get("review_cost_per_round_usd") == (None if in_window else 4.0)
