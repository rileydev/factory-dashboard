from datetime import date

import pytest

from factory_dashboard.analytics import BeadsIndex
from factory_dashboard.models import ReviewSummary
from factory_dashboard.outcomes_econ import (
    BEAD_FRAGMENTATION_WARNING,
    UNCLASSIFIED_INVESTMENT_WARNING,
    CIJob,
    CostSensitivity,
    EconomicOutcome,
    EffortAssessment,
    FragmentationBaseline,
    HumanEvent,
    InfraAllocation,
    InvestmentBucket,
    InvestmentSignals,
    PercentileBand,
    build_outcomes_econ,
    classify_investment,
)


def test_fractional_drain_spend_is_conserved_across_all_five_buckets() -> None:
    round_one = ReviewSummary("external", 1, "chair", "REVISE")
    snapshot = build_outcomes_econ(
        records=[
            {
                "bead_id": "external",
                "ts_utc": "2026-12-16T12:00:00Z",
                "exact_cost_usd": 3.25,
                "phase_costs_usd": {"review": 0.75},
            },
            {
                "bead_id": "external",
                "ts_utc": "2026-12-16T13:00:00Z",
                "exact_cost_usd": 1.50,
                "phase_costs_usd": {"review": 0.50},
            },
            {"bead_id": "empty", "outcome": "zero_diff", "exact_cost_usd": 0.75},
            {"bead_id": "crash", "outcome": "harness_crash", "exact_cost_usd": 1.25},
            {"bead_id": "stopped", "outcome": "abandoned", "exact_cost_usd": 2.50},
        ],
        live_merged_bead_ids={"external"},
        reviews=[round_one, round_one, ReviewSummary("external", 2, "chair", "APPROVE")],
    )

    spend = snapshot.spend_yield
    buckets = (
        spend.y_first_pass_usd,
        spend.y_rework_usd,
        spend.y_zerodiff_usd,
        spend.y_harness_usd,
        spend.y_abandoned_usd,
    )
    assert buckets == (3.25, 1.50, 0.75, 1.25, 2.50)
    assert sum(buckets) == snapshot.c_llm_usd == 9.25
    assert spend.net_shipped_yield_pct == pytest.approx(100 * 4.75 / 9.25)
    assert spend.rework_multiplier == pytest.approx(4.75 / 3.25)
    assert spend.review_rounds == 2
    assert spend.cost_per_review_round_usd == 0.625
    assert spend.estimated_cost_per_review_round_usd is None
    assert spend.unpriced_review_beads == 0


@pytest.mark.parametrize(
    ("outcome", "reason", "harness", "zerodiff", "rework"),
    [
        ("fail", "Builder exception: no changes staged", 2, 0, 0),
        ("fail", "Draft polish exception: missing worktree", 2, 0, 0),
        ("draft", "Draft p2 zero diff", 0, 2, 0),
        ("fail", "Fast checks: Zero staged changes vs abc123.", 0, 2, 0),
        ("fail", "Fast checks: tests failed", 0, 0, 2),
    ],
)
def test_first_reviewable_attempt_after_an_unsuccessful_run(
    outcome: str, reason: str, harness: float, zerodiff: float, rework: float
) -> None:
    snapshot = build_outcomes_econ(
        records=[
            {
                "bead_id": "a",
                "ts_utc": "2026-12-16T13:00:00Z",
                "outcome": "merged",
                "is_resume": True,
                "exact_cost_usd": 3,
            },
            {
                "bead_id": "a",
                "ts_utc": "2026-12-16T12:00:00Z",
                "outcome": outcome,
                "status": "fail",
                "failure_reason": reason,
                "exact_cost_usd": 2,
            },
        ]
    )

    spend = snapshot.spend_yield
    assert spend.y_harness_usd == harness
    assert spend.y_zerodiff_usd == zerodiff
    assert spend.y_rework_usd == rework
    assert spend.y_first_pass_usd == 3
    assert spend.y_abandoned_usd == 0
    assert spend.net_shipped_yield_pct == 100 * (3 + rework) / 5
    assert spend.rework_multiplier == (3 + rework) / 3


@pytest.mark.parametrize(
    ("outcome", "pr_url", "first_pass"),
    [
        ("external_blocker", "", 7),
        ("abstained", "", 7),
        ("external_blocker", "https://github.com/example/repo/pull/1", 3),
    ],
)
def test_first_pass_after_a_blocked_attempt(outcome: str, pr_url: str, first_pass: int) -> None:
    snapshot = build_outcomes_econ(
        records=[
            {
                "bead_id": "a",
                "ts_utc": "2026-12-16T12:00:00Z",
                "outcome": outcome,
                "status": "abstained",
                "pr_url": pr_url,
                "exact_cost_usd": 3,
            },
            {
                "bead_id": "a",
                "ts_utc": "2026-12-16T13:00:00Z",
                "outcome": "merged",
                "status": "pass",
                "is_resume": True,
                "exact_cost_usd": 7,
            },
        ]
    )

    spend = snapshot.spend_yield
    assert spend.y_first_pass_usd == first_pass
    assert spend.y_rework_usd == 10 - first_pass
    assert spend.y_abandoned_usd == 0


def test_drain_reviewable_draft_and_resume_without_in_window_history() -> None:
    snapshot = build_outcomes_econ(
        records=[
            {"bead_id": "a", "outcome": "draft", "status": "fail", "exact_cost_usd": 2},
            {"bead_id": "a", "outcome": "merged", "is_resume": True, "exact_cost_usd": 3},
            {"bead_id": "b", "outcome": "merged", "is_resume": True, "exact_cost_usd": 4},
        ]
    )

    assert snapshot.spend_yield.y_first_pass_usd == 2
    assert snapshot.spend_yield.y_rework_usd == 7


def test_resumed_zero_diff_draft_preserves_prior_work_outside_the_window() -> None:
    snapshot = build_outcomes_econ(
        records=[
            {
                "bead_id": "fd-t6k",
                "ts_utc": "2026-12-16T17:50:46Z",
                "outcome": "draft",
                "status": "abstained",
                "is_resume": True,
                "failure_reason": "Draft p1 zero diff",
                "cost_usd": 1.1042,
                "wall_s": 211.5,
            },
            {
                "bead_id": "fd-t6k",
                "ts_utc": "2026-12-16T18:01:41Z",
                "outcome": "merged",
                "status": "pass",
                "is_resume": True,
                "cost_usd": 2.2361,
                "wall_s": 293.3,
            },
        ]
    )

    assert snapshot.spend_yield.y_zerodiff_usd == pytest.approx(1.1042)
    assert snapshot.spend_yield.y_rework_usd == pytest.approx(2.2361)
    assert snapshot.spend_yield.y_first_pass_usd == 0
    assert snapshot.spend_yield.rework_multiplier is None


@pytest.mark.parametrize(
    ("reason", "pr_url", "first_pass"),
    [
        ("Draft polish exception: missing worktree", "https://github.com/example/repo/pull/2", 0),
        ("Builder exception: missing worktree", "", 5.9078),
    ],
)
def test_first_pass_after_resumed_harness_crash(
    reason: str, pr_url: str, first_pass: float
) -> None:
    spend = build_outcomes_econ(
        records=[
            {
                "bead_id": "a",
                "ts_utc": "2026-12-15T23:04:29Z",
                "outcome": "fail",
                "status": "fail",
                "is_resume": True,
                "pr_url": pr_url,
                "failure_reason": reason,
                "exact_cost_usd": 2,
            },
            {
                "bead_id": "a",
                "ts_utc": "2026-12-15T23:25:43Z",
                "outcome": "merged",
                "status": "pass",
                "is_resume": True,
                "pr_url": "https://github.com/example/repo/pull/2",
                "exact_cost_usd": 5.9078,
            },
        ]
    ).spend_yield

    assert spend.y_harness_usd == 2
    assert spend.y_first_pass_usd == first_pass
    assert spend.y_rework_usd == 5.9078 - first_pass
    assert spend.first_pass_efficiency_pct == pytest.approx(100 * first_pass / (2 + 5.9078))


@pytest.mark.parametrize("review_price", [None, -1, 0])
def test_review_cost_requires_attributable_phase_pricing(review_price: float | None) -> None:
    record = {"bead_id": "a", "outcome": "merged", "exact_cost_usd": 12}
    records = (
        [record]
        if review_price is None
        else [{**record, "phase_costs_usd": {"review": review_price}}]
    )
    snapshot = build_outcomes_econ(
        records=records,
        reviews=[ReviewSummary("a", 1, "chair", "APPROVE")],
    )

    assert snapshot.c_llm_usd == 12
    assert snapshot.spend_yield.review_rounds == 1
    assert snapshot.spend_yield.unpriced_review_beads == (0 if review_price == 0 else 1)
    assert snapshot.spend_yield.cost_per_review_round_usd == (0 if review_price == 0 else None)
    assert snapshot.spend_yield.estimated_cost_per_review_round_usd == (
        None if review_price == 0 else 12
    )


def test_review_round_estimate_uses_attributed_spend_and_distinct_rounds() -> None:
    snapshot = build_outcomes_econ(
        records=[
            {"bead_id": bead, "ts_utc": "2026-12-16T12:00:00Z", "wall_s": 60, "cost_usd": 24}
            for bead in ("reviewed", "unreviewed")
        ],
        reviews=[
            ReviewSummary("reviewed", 1, "chair1", "REVISE"),
            ReviewSummary("reviewed", 1, "chair2", "APPROVE"),
            ReviewSummary("reviewed", 2, "chair1", "APPROVE"),
        ],
    )

    assert snapshot.c_llm_usd == 24
    assert snapshot.spend_yield.review_rounds == 2
    assert snapshot.spend_yield.unpriced_review_beads == 1
    assert snapshot.spend_yield.cost_per_review_round_usd is None
    assert snapshot.spend_yield.estimated_cost_per_review_round_usd == 6


def test_review_round_estimate_is_available_with_partial_pricing() -> None:
    snapshot = build_outcomes_econ(
        records=[
            {"bead_id": "a", "exact_cost_usd": 3, "phase_costs_usd": {"review": 1}},
            {"bead_id": "a", "exact_cost_usd": 2},
        ],
        reviews=[ReviewSummary(bead, 1, "chair", "APPROVE") for bead in ("a", "b")],
    )

    assert snapshot.spend_yield.review_rounds == 2
    assert snapshot.spend_yield.unpriced_review_beads == 2
    assert snapshot.spend_yield.cost_per_review_round_usd is None
    assert snapshot.spend_yield.estimated_cost_per_review_round_usd == 2.5


@pytest.mark.parametrize("reviews", [[], [ReviewSummary("a", 1, "chair", "APPROVE")]])
def test_review_round_cost_requires_matching_spend(reviews: list[ReviewSummary]) -> None:
    snapshot = build_outcomes_econ(
        records=[{"bead_id": "b", "exact_cost_usd": 10}],
        reviews=reviews,
    )

    assert snapshot.spend_yield.review_rounds == len(reviews)
    assert snapshot.spend_yield.unpriced_review_beads == len(reviews)
    assert snapshot.spend_yield.cost_per_review_round_usd is None
    assert snapshot.spend_yield.estimated_cost_per_review_round_usd is None


def test_infra_amortization_and_human_cost_sensitivity() -> None:
    snapshot = build_outcomes_econ(
        records=[{"bead_id": "a", "exact_cost_usd": 4.50, "wall_s": 3600}],
        outcomes=[
            EconomicOutcome(
                "a", bead_id="a", convoy_id="c", shipped=True, effort_tier="M", cohort="agent_gc"
            )
        ],
        shipped_convoy_ids={"c"},
        ci_jobs=[CIJob("linux", duration_s=25, outcome_id="a")],
        runson_rates={"linux": 60.0},
        infra=InfraAllocation(
            host_monthly_cost_usd=5840, workspace_share=0.5, window_hours=3, average_concurrency=2
        ),
        human_events=[
            HumanEvent("comment", "comment", "a"),
            HumanEvent("override", "override", "a"),
        ],
    )

    assert snapshot.spend_yield.y_rework_usd == 0.0
    assert snapshot.c_ci_usd == 1.0
    assert snapshot.c_infra_used_usd == 2.0
    assert snapshot.c_infra_idle_tax_usd == 10.0
    assert snapshot.c_direct_usd == 7.50
    assert snapshot.c_direct_by_convoy_usd == {"c": 7.50}
    assert snapshot.c_direct_by_outcome_usd == {"a": 7.50}
    assert snapshot.c_llm_by_outcome_usd == {"a": 4.50}
    assert snapshot.c_direct_per_outcome_point_usd == 3.75
    assert snapshot.h_proxy_min == 30
    assert snapshot.human_hourly_rate_usd == 150
    assert snapshot.c_human_estimate == CostSensitivity(45, 75, 112.50)
    assert snapshot.c_total_estimate == CostSensitivity(52.50, 82.50, 120)
    assert snapshot.net_human_hours_saved == PercentileBand(3, 5.75, 8.5)
    assert snapshot.compute_leverage_roi == PercentileBand(60, 115, 170)


def test_direct_cost_by_outcome_allocates_only_linked_work() -> None:
    snapshot = build_outcomes_econ(
        records=[
            {"bead_id": "a", "exact_cost_usd": 10, "wall_s": 3600},
            {"bead_id": "b", "exact_cost_usd": 20, "wall_s": 7200},
            {"bead_id": "open", "exact_cost_usd": 30, "wall_s": 3600},
        ],
        outcomes=[
            EconomicOutcome("shipment-a", bead_id="a", shipped=True),
            EconomicOutcome("shipment-b", bead_id="b", shipped=True),
            EconomicOutcome("shipment-c", bead_id="c", shipped=True),
        ],
        infra=InfraAllocation(host_monthly_cost_usd=730, workspace_share=1, window_hours=10),
    )

    assert snapshot.c_direct_usd == 64
    assert snapshot.c_infra_idle_tax_usd == 6
    assert snapshot.c_direct_by_outcome_usd == {"shipment-a": 11, "shipment-b": 22}
    assert snapshot.c_llm_by_outcome_usd == {"shipment-a": 10, "shipment-b": 20}


def test_pat_authored_drain_comments_do_not_count_as_human_time() -> None:
    bodies = [
        "### `R_lean` Feedback\n\n## Chair 1 (Astra high) Round 1\nFix this.",
        "### `EXTERNAL_BLOCKER` (`fd-5ka`)\n\n> Waiting for pilot.\n\n"
        "Labels: external-blocker, needs-owner; `/retry` to resume.",
        "### `NEEDS_OWNER` (`fd-5ka`)\n\n> Owner decision required.",
        "Draft polish pass 2/3 failed:\n> Draft p2 fail: tests failed",
    ]
    snapshot = build_outcomes_econ(
        human_events=[
            HumanEvent(str(index), "comment", actor_type="User", actor_login="operator", body=body)
            for index, body in enumerate(bodies)
        ]
    )

    assert snapshot.h_proxy_min == 0
    assert snapshot.c_human_estimate == CostSensitivity(0, 0, 0)


def test_steering_minutes_do_not_count_as_investment_items() -> None:
    snapshot = build_outcomes_econ(
        outcomes=[
            EconomicOutcome(
                "feature",
                shipped=True,
                cohort="agent_gc",
                investment=InvestmentSignals(labels=("invest:feature",)),
            ),
            EconomicOutcome("open-bug", investment=InvestmentSignals(issue_type="bug")),
        ],
        human_events=[
            *(HumanEvent(f"retry-{i}", "retry", outcome_id="open-bug") for i in range(9)),
            HumanEvent("plan", "planning", convoy_id="convoy"),
        ],
        beads=BeadsIndex({}, {"convoy": "feat: finish feature"}, {}),
    )

    assert snapshot.investment.combined_pct["feature"] == 100
    assert snapshot.investment.human_pct["bug"] is None
    assert snapshot.investment.c_total_est_by_bucket_usd["bug"] == 45
    assert snapshot.investment.c_total_est_by_bucket_usd["feature"] == 62.5
    assert snapshot.investment.c_total_est_by_bucket_usd["unclassified"] == 0
    assert snapshot.h_proxy_min == 43


def test_investment_mix_counts_shipped_human_work_and_distinct_sessions() -> None:
    direct_fix = HumanEvent("fix", "direct_fix", convoy_id="fd-convoy")
    interactive = HumanEvent(
        "interactive",
        "interactive",
        day_utc=date(2026, 12, 16),
        interactive_spend_usd=2,
        investment=InvestmentSignals(labels=("invest:debt",)),
    )
    snapshot = build_outcomes_econ(
        outcomes=[
            EconomicOutcome(
                "convoy", bead_id="fd-convoy", investment=InvestmentSignals(issue_type="bug")
            ),
            EconomicOutcome(
                "human",
                shipped=True,
                cohort="human",
                investment=InvestmentSignals(labels=("invest:feature",)),
            ),
        ],
        human_events=[direct_fix, direct_fix, interactive, interactive],
    )

    for bucket in ("feature", "bug", "debt"):
        assert snapshot.investment.human_pct[bucket] == pytest.approx(100 / 3)
        assert snapshot.investment.combined_pct[bucket] == pytest.approx(100 / 3)
    assert snapshot.h_proxy_min == 31


@pytest.mark.parametrize(
    ("signals", "expected"),
    [
        (InvestmentSignals(labels=(" INVEST:FEATURE ",), issue_type="bug"), "feature"),
        (InvestmentSignals(labels=("invest:bug",), issue_type="feature"), "bug"),
        (InvestmentSignals(labels=("invest:debt",), issue_type="feature"), "debt"),
        (InvestmentSignals(labels=("invest:ktlo",), issue_type="feature"), "ktlo"),
        (InvestmentSignals(issue_type="tech_debt", labels=("bug",)), "debt"),
        (InvestmentSignals(labels=("enhancement",), pr_title="fix: repair"), "feature"),
        (InvestmentSignals(commit_subject="fix(api)!: repair", parent_bucket="debt"), "bug"),
        (InvestmentSignals(parent_bucket="debt"), "debt"),
        (InvestmentSignals(paths=("./infra/build.py",), parent_bucket="feature"), "ktlo"),
        (InvestmentSignals(labels=("triaged",), paths=("src/api.py",)), "unclassified"),
        (InvestmentSignals(parent_bucket="feature", regression_age_days=6), "bug"),
    ],
)
def test_investment_signal_precedence(
    signals: InvestmentSignals, expected: InvestmentBucket
) -> None:
    assert classify_investment(signals) == expected


@pytest.mark.parametrize("link_from_beads", [False, True])
@pytest.mark.parametrize(
    ("signals", "bucket", "maintenance_pct"),
    [
        (InvestmentSignals(), "bug", 100),
        (InvestmentSignals(pr_title="refactor: simplify parser"), "debt", 0),
        (InvestmentSignals(paths=(".github/workflows/ci.yml",)), "ktlo", 100),
    ],
)
def test_linked_convoy_is_an_investment_fallback_for_shipped_children(
    link_from_beads: bool,
    signals: InvestmentSignals,
    bucket: InvestmentBucket,
    maintenance_pct: int,
) -> None:
    child = EconomicOutcome(
        "child",
        bead_id="fd-child",
        convoy_id="" if link_from_beads else "fd-parent",
        shipped=True,
        cohort="agent_gc",
        investment=signals,
    )
    parent = EconomicOutcome(
        "convoy", bead_id="fd-parent", investment=InvestmentSignals(labels=("invest:bug",))
    )
    snapshot = build_outcomes_econ(
        records=[{"bead_id": "fd-child", "exact_cost_usd": 10}],
        outcomes=iter((child, parent)),
        beads=BeadsIndex({}, {}, {"fd-child": "fd-parent"} if link_from_beads else {}),
    )

    assert snapshot.investment.combined_pct[bucket] == 100
    assert snapshot.investment.c_total_est_by_bucket_usd[bucket] == 10
    assert snapshot.investment.product_maintenance_pct == maintenance_pct
    assert UNCLASSIFIED_INVESTMENT_WARNING not in snapshot.alerts


@pytest.mark.parametrize(
    ("bucket", "shipped_beads"),
    [("bug", 1), ("debt", 1), ("ktlo", 1), ("feature", 0)],
)
def test_only_features_exclude_trivial_splits_without_a_shipped_convoy(
    bucket: InvestmentBucket, shipped_beads: int
) -> None:
    snapshot = build_outcomes_econ(
        records=[{"bead_id": "small", "exact_cost_usd": 10}],
        outcomes=[
            EconomicOutcome(
                "small",
                bead_id="small",
                shipped=True,
                cohort="agent_gc",
                investment=InvestmentSignals(labels=(f"invest:{bucket}",)),
                non_generated_files=1,
                non_test_net_loc=5,
            ),
        ],
    )

    assert snapshot.shipped_outcomes == snapshot.shipped_beads == shipped_beads
    assert snapshot.weighted_outcome_points == 0.5 * shipped_beads
    assert snapshot.savings_sample_size == shipped_beads
    assert snapshot.c_direct_per_bead_usd == (10 if shipped_beads else None)


def test_mix_warns_about_unclassified_work_and_xs_fragmentation() -> None:
    snapshot = build_outcomes_econ(
        outcomes=[
            EconomicOutcome(
                "a",
                bead_id="a",
                shipped=True,
                effort_tier="xs",
                cohort="agent_gc",
                investment=InvestmentSignals(labels=("invest:feature",)),
            ),
            EconomicOutcome(
                "b",
                bead_id="b",
                shipped=True,
                effort_tier="S",
                cohort="human",
                investment=InvestmentSignals(labels=("invest:bug",)),
            ),
            EconomicOutcome("unclassified", shipped=True),
        ],
    )

    assert snapshot.investment.combined_pct["unclassified"] == pytest.approx(100 / 3)
    assert snapshot.investment.agent_pct["feature"] == 100
    assert snapshot.investment.human_pct["bug"] == 100
    assert snapshot.xs_share_pct == 50
    assert UNCLASSIFIED_INVESTMENT_WARNING in snapshot.alerts
    assert BEAD_FRAGMENTATION_WARNING in snapshot.alerts


def test_hours_saved_counts_only_shipped_unreverted_agent_outcomes_with_known_effort() -> None:
    snapshot = build_outcomes_econ(
        outcomes=[
            EconomicOutcome("a", shipped=True, cohort="agent_gc", effort_tier="M"),
            EconomicOutcome("b", shipped=True, cohort="agent_bb", lane="quick"),
            EconomicOutcome(
                "reverted", shipped=True, cohort="agent_gc", reverted=True, effort_tier="XL"
            ),
            EconomicOutcome("unreleased", merged=True, cohort="agent_bb", effort_tier="XL"),
            EconomicOutcome("unknown-effort", shipped=True, cohort="agent_gc"),
            EconomicOutcome("unknown-cohort", shipped=True, effort_tier="XL"),
        ],
    )

    assert snapshot.savings_sample_size == 2
    assert snapshot.net_human_hours_saved == PercentileBand(5, 9, 13)


def test_human_delivery_earns_no_hours_saved_or_compute_leverage() -> None:
    snapshot = build_outcomes_econ(
        records=[{"bead_id": "a", "exact_cost_usd": 10}],
        outcomes=[
            EconomicOutcome("a", bead_id="a", shipped=True, cohort="human", effort_tier="XL")
        ],
    )

    assert snapshot.shipped_outcomes == 1
    assert snapshot.savings_sample_size == 0
    assert snapshot.net_human_hours_saved == PercentileBand(0, 0, 0)
    assert snapshot.compute_leverage_roi == PercentileBand(0, 0, 0)


def test_partial_diff_uses_estimated_or_unknown_effort_and_never_creates_xs() -> None:
    snapshot = build_outcomes_econ(
        outcomes=[
            EconomicOutcome(
                "fallback",
                bead_id="a",
                shipped=True,
                cohort="agent_gc",
                non_generated_files=1,
                lane="critical",
            ),
            EconomicOutcome(
                "missing-loc", bead_id="b", shipped=True, cohort="agent_gc", non_generated_files=1
            ),
            EconomicOutcome(
                "missing-files", bead_id="c", shipped=True, cohort="agent_gc", non_test_net_loc=20
            ),
        ]
    )

    assert snapshot.effort_by_outcome_id == {
        "fallback": EffortAssessment("L", "estimated"),
        "missing-loc": EffortAssessment(None, "unknown"),
        "missing-files": EffortAssessment(None, "unknown"),
    }
    assert snapshot.weighted_outcome_points == 4
    assert snapshot.savings_sample_size == 1
    assert snapshot.xs_share_pct == 0
    assert BEAD_FRAGMENTATION_WARNING not in snapshot.alerts


def test_effort_confidence_distinguishes_measured_zero_loc_and_override() -> None:
    snapshot = build_outcomes_econ(
        outcomes=[
            EconomicOutcome(
                "xs", shipped=True, lane="critical", non_generated_files=1, non_test_net_loc=0
            ),
            EconomicOutcome("override", shipped=True, effort_tier="XL", lane="quick"),
        ]
    )

    assert snapshot.effort_by_outcome_id == {
        "xs": EffortAssessment("XS", "measured"),
        "override": EffortAssessment("XL", "override"),
    }


@pytest.mark.parametrize(("prior_cost", "warns"), [(12.0, True), (13.0, False)])
def test_beads_per_convoy_growth_warns_when_unit_cost_fails_to_improve(
    prior_cost: float, warns: bool
) -> None:
    snapshot = build_outcomes_econ(
        records=[{"bead_id": "a", "exact_cost_usd": 12.0}],
        outcomes=[
            EconomicOutcome(bead, bead_id=bead, convoy_id="c", shipped=True, effort_tier="M")
            for bead in ("a", "b", "d")
        ],
        shipped_convoy_ids={"c"},
        previous=FragmentationBaseline(beads_per_convoy=2, c_direct_per_convoy_usd=prior_cost),
    )

    assert snapshot.beads_per_convoy == 3
    assert (BEAD_FRAGMENTATION_WARNING in snapshot.alerts) is warns
