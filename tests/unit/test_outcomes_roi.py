"""Offline coverage for Phase 3 econometrics and evidence attribution."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

import pytest

from factory_dashboard import outcomes_roi as roi
from factory_dashboard.fleet_aggregator import (
    _deployment_interventions,
    _drain_waste,
    _phase2_drain_details,
    add_workspace_outcome_evidence,
)
from factory_dashboard.fleet_github import GitHubRepoSnapshot
from factory_dashboard.fleet_store import FleetOutcomeStore, FleetSample
from factory_dashboard.models import OutcomesSnapshot

NOW = dt.datetime(2026, 12, 17, tzinfo=dt.UTC)
DAY = dt.timedelta(days=1)
REPO = "owner/repo"
DEPLOYED = NOW - 60 * DAY
GATES = ["rlean2", "vis1", "cov80", "runson1", "protected1", "secrets1", "socket1"]


def shipment(
    name: str,
    at: dt.datetime,
    **values: object,
) -> dict:
    return {
        "outcome_id": name,
        "bead_id": name,
        "repo_slug": REPO,
        "merged_ts": at.isoformat(),
        "invest_bucket": "feature",
        "work_line": "factory-ready",
        "cohort": "agent_gc",
        "lane": "thorough",
        "complexity_tier": "M",
        "autonomy_level": "L0",
        "survived_30d": True,
        "cfr_flag_30d": False,
        "test_del_warning": False,
        "gate_flags": GATES,
        "c_direct_usd": 100,
        "h_proxy_min": 10,
        "steering_min": 0,
        "rework_passes": 0,
        **values,
    }


def evidence(name: str, days: int, **values: object) -> dict:
    return {
        "event_id": name,
        "repo_slug": REPO,
        "bead_id": name,
        "pr_number": 12,
        "ts_utc": (NOW - days * DAY).isoformat(),
        **values,
    }


def test_erosion_uses_weighted_costs_and_independent_human_exposure() -> None:
    rows = [
        shipment("old", NOW - 20 * DAY),
        shipment("previous-week", NOW - 9 * DAY),
        shipment("bug", NOW - DAY, invest_bucket="bug", c_direct_usd=200),
        shipment("ktlo", NOW - 2 * DAY, invest_bucket="ktlo", rework_passes=1),
        shipment("next", NOW + DAY),
    ]
    events = [
        evidence("bug", 16, spend_bucket="rework", cash_usd=30, c_direct_usd=30),
        evidence("lost", 1, spend_bucket="abandoned", cash_usd=10, c_direct_usd=10),
        evidence("lost-new", -1, spend_bucket="harness", cash_usd=200, c_direct_usd=200),
    ]
    snapshot = roi.maintenance_erosion(rows, events, NOW)
    assert snapshot["prior"]["n"] == 1 and snapshot["n"] == 3
    assert snapshot["prod_maint_pct"] == pytest.approx(350 / 485 * 100)
    assert snapshot["factory_tax_pct"] == pytest.approx(40 / 485 * 100)
    assert snapshot["wow_pp"] == pytest.approx(100 * 350 / 360)
    assert snapshot["human_maint_steering_pct"] == pytest.approx(100 * 2 / 3)
    assert snapshot["treadmill_ratio"] == 1.5 and snapshot["severity"] == "critical"
    assert len(snapshot["trend"]) == 91
    assert snapshot["trend"][0]["prod_maint_pct"] is None


def test_erosion_warns_for_two_weeks_without_output_growth() -> None:
    rows = [
        shipment("old-1", NOW - 17 * DAY, h_proxy_min=0),
        shipment("old-2", NOW - 24 * DAY, h_proxy_min=0),
        shipment("next", NOW - 2 * DAY, invest_bucket="ktlo", h_proxy_min=0),
        shipment("earlier", NOW - 8 * DAY, invest_bucket="bug", h_proxy_min=0),
    ]
    output = roi.maintenance_erosion(rows, [], NOW)
    assert output["severity"] == "warning"
    assert output["wow_pp"] == 0
    assert output["treadmill_ratio"] is None


def test_human_maintenance_alert_includes_shipments_without_cash() -> None:
    rows = [
        shipment("ktlo", NOW - DAY, invest_bucket="ktlo", c_direct_usd=None, h_proxy_min=90),
        shipment("feature", NOW - DAY),
    ]
    output = roi.maintenance_erosion(rows, [], NOW)
    assert output["priced_n"] == 1
    assert output["prod_maint_pct"] == 0
    assert output["human_maint_steering_pct"] == pytest.approx(90)
    assert output["treadmill_alert"] and output["severity"] == "critical"


def test_ranked_clusters_separate_elapsed_retry_dwell_from_paid_steering() -> None:
    events = [
        evidence(
            f"polish-{i}",
            i,
            category="draft_polish",
            cash_usd=i * 10,
            pr_number=i,
            b2_uri="b2://sample/EXP-01/run",
            linked_bead_id="ct-33h",
        )
        for i in range(1, 5)
    ] + [
        evidence("retry-1", 4, category="human_retry", steering_min=2, dwell_s=3600),
        evidence(
            "retry-2",
            2,
            category="human_retry",
            steering_min=2,
            dwell_s=7200,
            b2_uri="javascript:alert(1)",
        ),
        evidence("chair-1", 1, category="chair_disagreement", direction="a"),
        evidence("chair-2", 2, category="chair_disagreement", direction="b"),
        evidence("harness-1", 1, category="harness_exception", cash_usd=1000),
        evidence("retry-old", 32, category="human_retry", steering_min=100),
    ]
    a, b = roi.ranked_insights(events, NOW)
    assert a["monthly_recoverable_usd"] == 100
    assert [r["pr_number"] for r in a["examples"]] == [4, 3, 2]
    assert a["b2_uris"] == ["b2://sample/EXP-01/run"] and a["linked_beads"] == ["ct-33h"]
    assert a["linked_bead_refs"] == [{"repo_slug": REPO, "bead_id": "ct-33h"}]
    assert b["monthly_recoverable_usd"] == 10 and b["dwell_s"] == 10800
    assert b["b2_uris"] == []


def test_linked_beads_keep_the_repository_of_each_event() -> None:
    events = [
        evidence("a", 1, category="draft_polish", cash_usd=5, linked_bead_id="fd-1"),
        evidence(
            "b", 2, category="draft_polish", cash_usd=9, linked_bead_id="fd-2", repo_slug="o/other"
        ),
    ]
    (cluster,) = roi.ranked_insights(events, NOW)
    assert cluster["linked_bead_refs"] == [
        {"repo_slug": "o/other", "bead_id": "fd-2"},
        {"repo_slug": REPO, "bead_id": "fd-1"},
    ]


def intervention(**fields: object) -> dict:
    return {
        "intervention_id": "test",
        "repo_scope": REPO,
        "deployed_ts": DEPLOYED.isoformat(),
        "pack_sha": "new",
        "effective_config_sha": "stable",
        **fields,
    }


def comparison(**post_overrides: object) -> list[dict]:
    result = []
    for tier, n_pre, n_post, old_cost in (("S", 12, 4, 20), ("L", 4, 12, 200)):
        for after, n, offset in ((False, n_pre, -2), (True, n_post, 2)):
            for i in range(n):
                row = shipment(
                    f"{tier}-{after}-{i}",
                    DEPLOYED + offset * DAY,
                    complexity_tier=tier,
                    c_direct_usd=old_cost * (0.75 if after else 1),
                    h_proxy_min=8 if after else 12,
                    pack_sha="new" if after else "old",
                    effective_config_sha="stable",
                    first_pass_usd=10,
                    rework_usd=2 if after else 5,
                    unplanned_line_survival_30d=0.98,
                )
                if after:
                    row.update(post_overrides)
                result.append(row)
    return result


def evaluate(outcomes: list[dict], *, now: dt.datetime = NOW, **fields: object) -> dict:
    (result,) = roi.evaluate_interventions(
        [intervention(**fields)],
        outcomes,
        now,
        bootstrap_draws=80,
    )
    return result


def test_bootstrap_matches_strata_and_uses_the_post_mix() -> None:
    rows = comparison()
    result = evaluate(rows)
    assert result["verdict"] == "ACCEPTED"
    assert (result["n_pre"], result["n_post"]) == (16, 16)
    assert [row["complexity_tier"] for row in result["strata"]] == ["L", "S"]
    assert result["delta_c_direct_pct"] == pytest.approx(-25)
    assert result["delta_h_proxy_pct"] == pytest.approx(-100 / 3)
    assert result["delta_rework_mult"] == pytest.approx(-0.3)
    assert result["quality_non_regression_ok"] is True
    expected = (155 * 0.25 + 4 * 2.5) * 16 * 30 / 14
    assert result["verified_savings_usd_mo"] == pytest.approx(expected)
    assert result["confidence_intervals"]["verified_savings_usd_mo"] == pytest.approx(
        [expected, expected]
    )
    assert evaluate(rows) == result


@pytest.mark.parametrize(
    ("changes", "verdict"),
    [
        ({"survived_30d": False, "cfr_flag_30d": True}, "FALSE_ECONOMY_REJECT"),
        ({"autonomy_level": "L3"}, "FALSE_ECONOMY_REJECT"),
        ({"l3_subtype": "L3-gate"}, "FALSE_ECONOMY_REJECT"),
        ({"skip_marker_delta": 3}, "FALSE_ECONOMY_REJECT"),
        ({"unplanned_line_survival_30d": 0.70}, "FALSE_ECONOMY_REJECT"),
        ({"gate_flags": [*GATES, "GATE_RELAXED"]}, "FALSE_ECONOMY_REJECT"),
        ({"test_del_warning": True}, "FALSE_ECONOMY_REJECT"),
        ({"gate_flags": GATES[:-1]}, "FALSE_ECONOMY_REJECT"),
        ({"gate_flags": []}, "INCONCLUSIVE"),
        ({"survived_30d": None}, "INCONCLUSIVE"),
        ({"c_direct_usd": None}, "INCONCLUSIVE"),
        ({"c_direct_usd": 200}, "INCONCLUSIVE"),
        ({"started_ts": (DEPLOYED - DAY).isoformat()}, "INCONCLUSIVE"),
        ({"effective_config_sha": "other"}, "INCONCLUSIVE"),
    ],
)
def test_matured_non_regression_gate_blocks_savings(changes: dict, verdict: str) -> None:
    row = evaluate(comparison(**changes))
    assert row["verdict"] == verdict
    assert row["verified_savings_usd_mo"] is None
    if verdict == "FALSE_ECONOMY_REJECT":
        assert row["quality_non_regression_ok"] is False


def test_unpriced_stratum_cannot_hide_an_observed_gate_failure() -> None:
    rows = comparison()
    for after in (False, True):
        for i in range(16):
            rows.append(
                shipment(
                    f"hidden-{after}-{i}",
                    DEPLOYED + (2 if after else -2) * DAY,
                    lane="quick",
                    c_direct_usd=None,
                    pack_sha="new" if after else "old",
                    effective_config_sha="stable",
                    **({"gate_flags": [*GATES, "GATE_RELAXED"]} if after else {}),
                )
            )
    result = evaluate(rows)
    assert result["verdict"] == "FALSE_ECONOMY_REJECT"
    assert result["quality_non_regression_ok"] is False
    assert result["verified_savings_usd_mo"] is None
    assert (result["n_pre"], result["n_post"]) == (16, 16)


@pytest.mark.parametrize(
    "classification",
    [{"complexity_tier": "unknown"}, {"complexity_tier": "unclassified"}, {"lane": None}],
)
@pytest.mark.parametrize(
    "failure",
    [
        {"gate_flags": [*GATES, "GATE_RELAXED"]},
        {"test_del_warning": True},
        {"skip_marker_delta": 6},
    ],
)
def test_unclassified_shipments_cannot_hide_an_integrity_failure(
    classification: dict, failure: dict
) -> None:
    rows = comparison()
    relaxed = [
        dict(
            row,
            outcome_id=f"unclassified-{row['outcome_id']}",
            **classification,
            **failure,
        )
        for row in rows
        if row["pack_sha"] == "new"
    ]
    result = evaluate(rows + relaxed)
    assert result["verdict"] == "FALSE_ECONOMY_REJECT"
    assert result["quality_non_regression_ok"] is False
    assert result["verified_savings_usd_mo"] is None
    assert (result["n_pre"], result["n_post"]) == (16, 16)
    assert (
        evaluate(rows + [dict(r, pack_sha="unrelated") for r in relaxed])["verdict"] == "ACCEPTED"
    )


@pytest.mark.parametrize(
    ("post_changes", "metric", "delta"),
    [
        ({"survived_30d": False}, "survival", -50),
        ({"autonomy_level": "L3"}, "takeover_rate", 50),
        ({"unplanned_line_survival_30d": 0.18}, "unplanned_line_survival", -40),
    ],
)
def test_unpriced_matched_outcomes_still_count_for_quality(
    post_changes: dict, metric: str, delta: float
) -> None:
    rows = comparison()
    unpriced = [
        dict(row, outcome_id=f"unpriced-{row['outcome_id']}", lane="quick", c_direct_usd=None)
        for row in rows
    ]
    assert (
        evaluate(rows + unpriced)["verified_savings_usd_mo"]
        == evaluate(rows)["verified_savings_usd_mo"]
    )
    for row in unpriced:
        if row["pack_sha"] == "new":
            row.update(post_changes)
    result = evaluate(rows + unpriced)
    assert result["verdict"] == "FALSE_ECONOMY_REJECT"
    assert result["quality_non_regression_ok"] is False
    assert result["verified_savings_usd_mo"] is None
    assert result["quality_deltas_pp"][metric] == pytest.approx(delta)
    assert (result["n_pre"], result["n_post"]) == (16, 16)


@pytest.mark.parametrize("registered_baseline", [False, True])
def test_rollback_ends_savings_but_keeps_the_historical_verdict(registered_baseline: bool) -> None:
    rows = comparison()
    first = intervention(intervention_id="first", pack_sha="old", deployed_ts=DEPLOYED - 8 * DAY)
    rollback = intervention(
        intervention_id="rollback", pack_sha="old", deployed_ts=DEPLOYED + 5 * DAY
    )
    rows += [
        dict(
            row,
            outcome_id=f"{row['outcome_id']}-r",
            merged_ts=(DEPLOYED + 6 * DAY).isoformat(),
            pack_sha="old",
            c_direct_usd=row["c_direct_usd"] / 0.75,
            h_proxy_min=12,
        )
        for row in rows
        if row["pack_sha"] == "new"
    ]
    registry = [intervention(), rollback]
    if registered_baseline:
        registry.append(first)
    ledger = roi.evaluate_interventions(registry, rows, NOW, bootstrap_draws=80)
    deployed = next(row for row in ledger if row["intervention_id"] == "test")
    assert deployed["verdict"] == "ACCEPTED"
    assert deployed["verified_savings_usd_mo"] > 0
    assert deployed["rolled_back_by"] == "rollback"
    assert deployed["current_savings_usd_mo"] is None
    data = roi.enrich_snapshot(
        {"workspaces": []}, rows, [], registry, [], NOW, roi.SecretAudit(1, 0, True)
    )
    assert data["verified_savings_usd_mo"] == sum(
        r["current_savings_usd_mo"] or 0 for r in data["interventions"]
    )
    assert data["verified_savings_usd_mo"] == 0
    assert not any(
        r["rolled_back_ts"] for r in data["interventions"] if r["intervention_id"] == "first"
    )


@pytest.mark.parametrize("other_rollback_day", [None, 5, 7])
@pytest.mark.parametrize("registered_baseline", [False, True])
def test_fleet_rollback_retires_only_the_restored_repos_savings(
    registered_baseline: bool, other_rollback_day: int | None
) -> None:
    other = "owner/other"
    rows = comparison()
    rows += [
        dict(
            r,
            repo_slug=other,
            outcome_id=f"other-{r['outcome_id']}",
            c_direct_usd=r["c_direct_usd"] * 2,
        )
        for r in rows
    ]
    registry = [
        intervention(repo_scope="*"),
        intervention(intervention_id="rollback", pack_sha="old", deployed_ts=DEPLOYED + 5 * DAY),
    ]
    if registered_baseline:
        registry.append(
            intervention(
                intervention_id="first",
                repo_scope="*",
                pack_sha="old",
                deployed_ts=DEPLOYED - 8 * DAY,
            )
        )
    if other_rollback_day is not None:
        registry.append(
            intervention(
                intervention_id="rollback-other",
                repo_scope=other,
                pack_sha="old",
                deployed_ts=DEPLOYED + other_rollback_day * DAY,
            )
        )
    fleet = roi.enrich_snapshot(
        {"workspaces": []}, rows, [], registry, [], NOW, roi.SecretAudit(1, 0, True)
    )
    deployed = next(r for r in fleet["interventions"] if r["intervention_id"] == "test")
    assert deployed["verdict"] == "ACCEPTED"
    repo_savings = (155 * 0.25 + 10) * 16 * 30 / 5
    other_days = other_rollback_day or (8 if registered_baseline else 14)
    other_savings = (310 * 0.25 + 10) * 16 * 30 / other_days
    assert deployed["repo_window_days"] == {REPO: 5, other: other_days}
    assert deployed["repo_savings_usd_mo"] == pytest.approx(
        {REPO: repo_savings, other: other_savings}
    )
    assert deployed["verified_savings_usd_mo"] == pytest.approx(repo_savings + other_savings)
    assert deployed["confidence_intervals"]["verified_savings_usd_mo"] == pytest.approx(
        [repo_savings + other_savings, repo_savings + other_savings]
    )
    if other_rollback_day is not None:
        assert deployed["current_savings_usd_mo"] is None
        assert deployed["rolled_back_by"] == "rollback-other"
        assert fleet["verified_savings_usd_mo"] == 0
    else:
        assert deployed["current_savings_usd_mo"] == pytest.approx(other_savings)
        assert deployed["rolled_back_by"] is None
        assert fleet["verified_savings_usd_mo"] == pytest.approx(other_savings)
    assert deployed["repo_rollbacks"][REPO]["intervention_id"] == "rollback"


def test_verified_fleet_savings_include_active_losses_after_partial_rollback() -> None:
    independent = DEPLOYED + 15 * DAY
    rows = [
        shipment(
            f"{repo}-{pack}-{i}",
            deployed + offset * DAY,
            repo_slug=repo,
            pack_sha=pack,
            effective_config_sha="stable",
            c_direct_usd=cost,
            unplanned_line_survival_30d=1,
        )
        for repo, deployed, new_pack, post_cost in (
            (REPO, DEPLOYED, "new", 50),
            ("owner/other", DEPLOYED, "new", 110),
            ("owner/independent", independent, "independent", 80),
        )
        for pack, offset, cost in (("old", -2, 100), (new_pack, 2, post_cost))
        for i in range(10)
    ]
    registry = [
        intervention(repo_scope="*"),
        intervention(intervention_id="rollback", pack_sha="old", deployed_ts=DEPLOYED + 5 * DAY),
        intervention(
            intervention_id="independent",
            repo_scope="owner/independent",
            pack_sha="independent",
            deployed_ts=independent,
        ),
    ]
    data = roi.enrich_snapshot(
        {"workspaces": []}, rows, [], registry, [], NOW, roi.SecretAudit(1, 0, True)
    )
    contributions = {
        row["intervention_id"]: row["current_savings_usd_mo"]
        for row in data["interventions"]
        if row["verdict"] == "ACCEPTED"
    }
    assert contributions == pytest.approx(
        {"test": -10 * 10 * 30 / 14, "independent": 20 * 10 * 30 / 14}
    )
    assert data["verified_savings_usd_mo"] == pytest.approx(sum(contributions.values()))


def test_rollback_cannot_hide_a_gate_failure_in_another_repo() -> None:
    other = "owner/other"
    rows = comparison()
    rows += [dict(row, repo_slug=other) for row in rows]
    rows.append(
        dict(
            rows[-1],
            outcome_id="relaxed",
            merged_ts=(DEPLOYED + 7 * DAY).isoformat(),
            gate_flags=[*GATES, "GATE_RELAXED"],
        )
    )
    rollback = intervention(
        intervention_id="rollback", pack_sha="old", deployed_ts=DEPLOYED + 5 * DAY
    )
    ledger = roi.evaluate_interventions(
        [intervention(repo_scope="*"), rollback], rows, NOW, bootstrap_draws=80
    )
    deployed = next(row for row in ledger if row["intervention_id"] == "test")
    assert deployed["repo_window_days"] == {REPO: 5, other: 14}
    assert deployed["verdict"] == "FALSE_ECONOMY_REJECT"
    assert deployed["verified_savings_usd_mo"] is None


def test_unreverted_deployment_keeps_counting() -> None:
    (row,) = roi.evaluate_interventions([intervention()], comparison(), NOW, bootstrap_draws=80)
    assert row["rolled_back_ts"] is None
    assert row["current_savings_usd_mo"] == row["verified_savings_usd_mo"] > 0


def test_line_survival_regression_is_evaluated_with_one_missing_reading() -> None:
    rows = comparison(unplanned_line_survival_30d=0.20)
    rows[-1].pop("unplanned_line_survival_30d")
    result = evaluate(rows)
    assert result["verdict"] == "FALSE_ECONOMY_REJECT"
    assert result["quality_deltas_pp"]["unplanned_line_survival"] == pytest.approx(-78)
    assert result["verified_savings_usd_mo"] is None


@pytest.mark.parametrize("missing", [1, 16])
def test_incomplete_line_survival_cannot_verify_savings(missing: int) -> None:
    rows = comparison()
    post = [row for row in rows if row["pack_sha"] == "new"]
    for row in post[:missing]:
        row["unplanned_line_survival_30d"] = None
    result = evaluate(rows)
    assert result["verdict"] == "INCONCLUSIVE"
    assert result["quality_non_regression_ok"] is None
    assert result["verified_savings_usd_mo"] is None


@pytest.mark.parametrize("level", ["L3", "L4"])
def test_autonomy_gate_rejects_nudges_becoming_takeovers_at_equal_qar(level: str) -> None:
    rows = comparison(autonomy_level=level)
    for row in rows:
        if row["pack_sha"] == "old":
            row["autonomy_level"] = "L2"
    result = evaluate(rows)
    assert result["verdict"] == "FALSE_ECONOMY_REJECT"
    assert result["quality_deltas_pp"]["qar"] == 0
    assert result["quality_deltas_pp"]["takeover_rate"] == 100
    assert result["quality_intervals_pp"]["takeover_rate"] == [100, 100]
    assert result["verified_savings_usd_mo"] is None


def test_takeover_non_regression_requires_the_upper_confidence_bound() -> None:
    rows = comparison()
    rows += [dict(row, outcome_id=f"{row['outcome_id']}-2") for row in rows]
    for row in rows:
        row["autonomy_level"] = "L2"
    rows[-1]["autonomy_level"] = "L4"
    (result,) = roi.evaluate_interventions([intervention()], rows, NOW)
    assert result["quality_deltas_pp"]["takeover_rate"] == pytest.approx(3.125)
    assert result["quality_intervals_pp"]["takeover_rate"][1] > 5
    assert result["verdict"] == "INCONCLUSIVE"
    assert result["verified_savings_usd_mo"] is None


def test_pending_and_unmatched_tiers_and_scopes() -> None:
    rows = comparison()
    pending = evaluate(rows, now=DEPLOYED + 20 * DAY)
    assert pending["verdict"] == "PENDING" and pending["verified_savings_usd_mo"] is None
    wrong_tier = [dict(r, complexity_tier="XL") if r["pack_sha"] == "new" else r for r in rows]
    assert evaluate(wrong_tier)["n_post"] == 0
    assert evaluate(rows, repo_scope="foreign/project")["verdict"] == "INCONCLUSIVE"
    assert evaluate(rows, repo_scope="*")["verdict"] == "ACCEPTED"
    assert roi.evaluate_interventions([intervention(repo_scope="unsafe")], rows, NOW) == []
    duplicate = intervention(intervention_id="redeploy", deployed_ts=DEPLOYED + DAY)
    (accepted,) = roi.evaluate_interventions(
        [intervention(), duplicate], rows, NOW, bootstrap_draws=80
    )
    assert accepted["intervention_id"] == "test" and accepted["verdict"] == "ACCEPTED"


@pytest.mark.parametrize("repeated", [False, True])
def test_repo_rollback_to_a_pack_that_a_fleet_deployment_superseded(repeated: bool) -> None:
    rows = comparison()
    first = intervention(intervention_id="first", pack_sha="old", deployed_ts=DEPLOYED - 8 * DAY)
    fleet = intervention(intervention_id="fleet", repo_scope="*")
    rollback = intervention(
        intervention_id="rollback", pack_sha="old", deployed_ts=DEPLOYED + 5 * DAY
    )
    rows += [
        dict(row, merged_ts=(DEPLOYED + 6 * DAY).isoformat(), pack_sha="old")
        for row in rows
        if row["pack_sha"] == "new"
    ]
    registry = [rollback, fleet, first]
    if repeated:
        registry.append(intervention(intervention_id="repeat", deployed_ts=DEPLOYED + DAY))
    ledger = roi.evaluate_interventions(registry, rows, NOW, bootstrap_draws=80)
    assert [row["intervention_id"] for row in ledger] == ["rollback", "fleet", "first"]
    assert ledger[0]["window_days"] == ledger[1]["window_days"] == 5
    assert ledger[0]["n_pre"] == ledger[0]["n_post"] == 16
    assert ledger[1]["verdict"] == "ACCEPTED"


def test_fleet_deployment_only_compares_repos_where_the_pack_changed() -> None:
    rows = comparison()
    rows += [dict(row, repo_slug="owner/other") for row in rows]
    first = intervention(intervention_id="first", deployed_ts=DEPLOYED - DAY)
    fleet = intervention(intervention_id="fleet", repo_scope="*")
    ledger = roi.evaluate_interventions([first, fleet], rows, NOW, bootstrap_draws=80)
    assert ledger[0]["intervention_id"] == "fleet"
    assert ledger[0]["window_days"] == 14
    assert {stratum["repo"] for stratum in ledger[0]["strata"]} == {"owner/other"}
    assert ledger[0]["verdict"] == "ACCEPTED"


@pytest.mark.parametrize(
    ("local", "scan", "expected"),
    [
        (roi.SecretAudit(1, 0, True), roi.SecretAudit(0, 0, False), None),
        (roi.SecretAudit(0, 0, False), roi.SecretAudit(1, 0, True), None),
        (roi.SecretAudit(1, 0, True), None, None),
        (roi.SecretAudit(1, 0, True), roi.SecretAudit(1, 0, True), 0),
        (roi.SecretAudit(0, 0, False), roi.SecretAudit(1, 1, False), 1),
    ],
)
def test_fleet_secret_audit_needs_complete_coverage_to_report_zero(
    local: roi.SecretAudit, scan: roi.SecretAudit | None, expected: int | None
) -> None:
    workspace: dict = {"repo_slug": REPO}
    if scan is not None:
        workspace["secret_audit"] = scan.to_dict()
    data = roi.enrich_snapshot({"workspaces": [workspace]}, [], [], [], [], NOW, local)
    assert data["secret_audit"]["fleet_violations"] == expected


@pytest.mark.parametrize("key", ["discovery_error", "error"])
def test_failed_discovery_cannot_publish_zero_secret_violations(key: str) -> None:
    clean = roi.SecretAudit(3, 0, True)
    data = roi.enrich_snapshot({"workspaces": [], key: "failed"}, [], [], [], [], NOW, clean)
    assert data["secret_audit"]["fleet_violations"] is None
    assert "secret_leaks" not in data["scorecard"].get("governance", {})
    # Observed violations still surface.
    leaky = roi.SecretAudit(3, 2, True)
    data = roi.enrich_snapshot({"workspaces": [], key: "failed"}, [], [], [], [], NOW, leaky)
    assert data["secret_audit"]["fleet_violations"] == 2
    assert data["scorecard"]["governance"]["secret_leaks"] == 2
    ok = roi.enrich_snapshot({"workspaces": []}, [], [], [], [], NOW, clean)
    assert ok["secret_audit"]["fleet_violations"] == 0


def test_continuous_secret_scan_ignores_symlinks_and_nonregular_files(tmp_path: Path) -> None:
    state = tmp_path / "state"
    reviews = state / "reviews" / "fd-1"
    reviews.mkdir(parents=True)
    outside = tmp_path / "unrelated.log"
    token = "ghp_" + "a" * 26
    jwt = "eyJabcdefgh.aBcDeFGhi.abcdefg"
    outside.write_text(token)
    (state / "drain.log").write_text("Authorization: Bearer " + token + "\n")
    (reviews / "round-1.md").write_text(jwt + "\nordinary message\n")
    (state / "other.log").symlink_to(outside)
    (state / "summaries").symlink_to(tmp_path)
    os.mkfifo(reviews / "stream.log")
    assert roi.audit_state(state) == roi.SecretAudit(2, 2, True)
    assert roi.audit_state(state / "summaries") == roi.SecretAudit(0, 0, False)
    assert roi.audit_state(tmp_path / "missing") == roi.SecretAudit(0, 0, False)
    assert roi.scrub_audit_text(f"{token} {jwt}") == "[REDACTED] [REDACTED]"


def test_bounded_audit_flags_incomplete_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "summary.md").write_text("abc" * 50)
    monkeypatch.setattr(roi, "MAX_ARTIFACT_BYTES", 40)
    monkeypatch.setattr(roi, "MAX_AUDIT_BYTES", 40)
    monkeypatch.setattr(roi, "MAX_LINE_BYTES", 20)
    assert roi.audit_state(tmp_path) == roi.SecretAudit(1, 0, False)


def test_correlate_raw_waste_evidence_and_capture_rollups(tmp_path: Path) -> None:
    ts = (NOW - DAY).isoformat()
    rows = [
        {"ts_utc": ts, "bead_id": "fd-42", "outcome": "merged", "exact_cost_usd": 12, "wall_s": 20},
        {
            "ts_utc": (NOW - DAY + dt.timedelta(minutes=1)).isoformat(),
            "bead_id": "fd-42",
            "outcome": "rework",
            "exact_cost_usd": 8,
            "wall_s": 10,
            "is_resume": True,
            "b2_uri": "b2://sample/EXP-01/a",
            "attempt_id": "retry",
        },
        {
            "ts_utc": ts,
            "bead_id": "fd-43",
            "outcome": "harness_exception",
            "cost_usd": 7,
            "wall_s": 10,
            "b2_uri": "javascript:alert(1)",
        },
    ]
    (tmp_path / "drain-runs.jsonl").write_text("\n".join(map(json.dumps, rows)) + "\n")
    (tmp_path / "review-history.jsonl").write_text(
        json.dumps(
            {
                "ts_utc": ts,
                "bead_id": "fd-42",
                "round": 1,
                "cash_usd": 5,
                "chair_verdicts": {"chair1": "REQUEST_CHANGES", "chair2": "APPROVE"},
            }
        )
        + "\n"
    )
    (tmp_path / "visual-history.jsonl").write_text(
        "\n".join(
            json.dumps(
                {
                    "ts_utc": ts,
                    "bead_id": "fd-42",
                    "tree_sha": "tree",
                    "verdict": verdict,
                    "cash_usd": 1,
                }
            )
            for verdict in ("failure", "success")
        )
        + "\n"
    )
    data = OutcomesSnapshot().to_dict()
    data.update(outcomes=[{"bead_id": "fd-42"}], economics={})
    add_workspace_outcome_evidence(data, tmp_path, REPO, NOW)
    report = data["economics"]["phase2_evidence"]
    events = _drain_waste(
        {"x": report, "mirror": report},
        {"x": REPO, "mirror": REPO},
        {("x", "fd-42"): {(REPO, 42)}, ("mirror", "fd-42"): {(REPO, 42)}},
    )
    indexed = {r["category"]: r for r in events}
    assert set(indexed) == {
        "attempt_spend",
        "draft_polish",
        "harness_exception",
        "chair_disagreement",
        "visual_flake",
    }
    assert len(events) == 5
    assert indexed["draft_polish"]["pr_number"] == 42
    assert indexed["draft_polish"]["b2_uri"] == "b2://sample/EXP-01/a"
    assert indexed["harness_exception"]["b2_uri"] is None
    assert indexed["chair_disagreement"]["direction"] == "chair1"
    assert indexed["visual_flake"]["cash_usd"] == 1
    row = {}
    _phase2_drain_details(row, [r for r in report["attempts"] if r["bead_id"] == "fd-42"], {})
    assert row["first_pass_usd"] == 12 and row["rework_usd"] == 8


def test_successful_deployment_observations_round_trip_warehouse(tmp_path: Path) -> None:
    when = DEPLOYED.isoformat()
    all_deployments = (
        {
            "id": 18,
            "statuses": [{"state": "success", "created_at": when}],
            "payload": json.dumps(
                {
                    "pack_sha": "new",
                    "effective_config_sha": "stable",
                    "linked_bead_id": "ct-33h",
                    "hypothesis": "Reduce retries",
                }
            ),
        },
        {
            "id": 19,
            "statuses": [{"state": "failure", "created_at": when}],
            "payload": {"pack_sha": "rolled-back"},
        },
        {
            "id": 20,
            "statuses": [{"state": "success", "created_at": when}],
            "payload": "broken JSON",
        },
        {
            "id": 21,
            "statuses": [{"state": "success", "created_at": when}],
            "transient_environment": True,
            "payload": {"pack_sha": "preview"},
        },
        {
            "id": 22,
            "statuses": [{"state": "success", "created_at": when}],
            "payload": {"pack_sha": "other", "repo_scope": "/unsafe"},
        },
    )
    observed = _deployment_interventions(
        [GitHubRepoSnapshot(REPO, (), (), {}, (), all_deployments)]
    )
    (deployed,) = observed
    assert deployed["linked_bead_id"] == "ct-33h"
    path = tmp_path / "outcomes.sqlite3"
    store = FleetOutcomeStore(path)
    sample = FleetSample(
        outcomes=tuple(comparison()),
        interventions=tuple(observed),
        waste_events=(evidence("waste", 1),),
    )
    store.record_sample(sample, now=NOW)
    store.record_sample(sample, now=NOW)
    rows, events, registry, reports = FleetOutcomeStore(path).phase3_evidence(NOW)
    assert len(rows) == 32 and len(events) == len(registry) == 1 and reports == []
    (result,) = roi.evaluate_interventions(registry, rows, NOW, bootstrap_draws=80)
    assert result["verdict"] == "ACCEPTED"
