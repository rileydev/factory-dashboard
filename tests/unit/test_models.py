"""Unit tests for factory_dashboard.models."""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path

import pytest

from factory_dashboard import __version__
from factory_dashboard.models import (
    SNAPSHOT_SCHEMA_VERSION,
    AttemptedBead,
    BeadsBacklog,
    BudgetSnapshot,
    CheckStatus,
    DashboardConfig,
    DraftPolishEntry,
    DrainMetrics,
    DrainSnapshot,
    FactoryPR,
    FleetSnapshot,
    HttpSecurityPolicy,
    LogEntry,
    LogTail,
    PRFeedSnapshot,
    ReviewArtifact,
    ReviewSummary,
    RunRecord,
    ShepherdPR,
    SystemTelemetry,
    WorkerSlot,
    WorkspaceIdentity,
    to_plain,
    utc_now,
)


def test_version_and_schema_constants() -> None:
    assert __version__ == "0.1.0"
    assert SNAPSHOT_SCHEMA_VERSION == "factory-dashboard.snapshot.v1"


def test_utc_now_format() -> None:
    ts = utc_now()
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", ts)


def test_to_plain_primitives_and_collections() -> None:
    sample = {
        1: Path("/tmp/example"),
        "set": frozenset({"z.example.com", "a.example.com"}),
        "tuple": (Path("/a"), [1, "two"]),
        "cls": WorkerSlot,
        "none": None,
    }
    plain = to_plain(sample)
    assert plain == {
        "1": "/tmp/example",
        "set": ["a.example.com", "z.example.com"],
        "tuple": ["/a", [1, "two"]],
        "cls": WorkerSlot,
        "none": None,
    }


def test_dashboard_config_defaults_and_serialization() -> None:
    cfg = DashboardConfig()
    assert cfg.host == "127.0.0.1"
    assert cfg.port == 8374
    assert cfg.branch_prefix == "hta/gc"
    assert cfg.advisory_status_contexts == ("vercel",)
    assert cfg.state_dir.name == "gc-city"
    assert cfg.supervisor_toml.name == "supervisor.toml"

    d = cfg.to_dict()
    assert isinstance(d["state_dir"], str)
    assert isinstance(d["supervisor_toml"], str)
    assert d["advisory_status_contexts"] == ["vercel"]
    assert json.loads(json.dumps(d))["port"] == 8374


def test_http_security_policy_serialization_and_immutability() -> None:
    policy = HttpSecurityPolicy(
        allowed_hosts=frozenset({"coder.example.com", "alpha.example.com"}),
        configured_base_path="/@harold/factory-dashboard.main/apps/factory-dashboard",
    )
    d = policy.to_dict()
    assert d["allowed_hosts"] == ["alpha.example.com", "coder.example.com"]
    assert d["configured_base_path"].startswith("/@harold/")

    with pytest.raises(dataclasses.FrozenInstanceError):
        policy.configured_base_path = "/other"  # type: ignore[misc]


def test_nested_fleet_snapshot_round_trip() -> None:
    review_summary = ReviewSummary(
        bead_id="fd-01",
        round_num=1,
        chair="chair1-astra",
        verdict="APPROVE",
        ts_utc="2026-12-15T22:00:00Z",
        p0_count=0,
        p1_count=1,
        p2_count=2,
        filename="round-1-chair1-astra.md",
    )
    artifact = ReviewArtifact(summary=review_summary, body_md="Looks good.")
    assert artifact.to_dict()["body_md"] == "Looks good."

    worker = WorkerSlot(
        worker_id="builder-1",
        state="building",
        bead_id="fd-01",
        lane="thorough",
        model="gpt-6.2-sol:xhigh",
        ts_utc="2026-12-15T22:00:00Z",
        elapsed_s=42.5,
        avail_mem_mb=12000.0,
    )
    shepherd = ShepherdPR(
        bead_id="fd-02",
        state="ci_wait_1",
        pr_number=7,
        pr_url="https://github.com/rileydev/factory-dashboard/pull/7",
        head_sha="abcdef1234",
        lane="quick",
    )
    attempted = AttemptedBead(bead_id="fd-02", outcome="merged", pr_url=shepherd.pr_url)
    polish = DraftPolishEntry(
        key="rileydev/factory-dashboard#7",
        pr_number=7,
        bead_id="fd-02",
        passes=1,
        last_status="promoted",
    )
    run = RunRecord(
        ts_utc="2026-12-15T22:05:00Z",
        bead_id="fd-02",
        title="Drain reader",
        status="pass",
        outcome="merged",
        lane="quick",
        cost_usd=0.45,
        wall_s=180.0,
    )
    metrics = DrainMetrics(
        total_runs=1,
        merged_count=1,
        merge_rate=1.0,
        total_cost_usd=0.45,
        median_wall_s=180.0,
        by_lane={"quick": 1},
    )
    drain = DrainSnapshot(
        available=True,
        state="running",
        active_beads=("fd-01",),
        active_workers=(worker,),
        active_shepherd_prs=(shepherd,),
        attempted=(attempted,),
        draft_polish=(polish,),
        recent_runs=(run,),
        metrics=metrics,
    )
    pr = FactoryPR(
        number=7,
        bead_id="fd-02",
        title="Drain reader",
        url=shepherd.pr_url,
        branch="hta/gc/fd-02",
        checks=(CheckStatus(name="Python CI", status="completed", conclusion="success"),),
        reviews=(review_summary,),
    )
    prs = PRFeedSnapshot(
        available=True,
        repo_slug="rileydev/factory-dashboard",
        prs=(pr,),
        review_index={"fd-01": (review_summary,)},
    )
    log_tail = LogTail(
        available=True,
        entries=(
            LogEntry(
                ts_utc="2026-12-15T22:05:00Z",
                level="INFO",
                bead_id="fd-02",
                message="merged",
                raw="[2026-12-15T22:05:00Z] [fd-02] merged",
            ),
        ),
        next_offset=42,
    )
    assert log_tail.to_dict()["entries"][0]["level"] == "INFO"

    snapshot = FleetSnapshot(
        generated_utc=utc_now(),
        workspace=WorkspaceIdentity(
            workspace_id="ws-1",
            workspace_name="factory-dashboard",
            owner="harold",
            hostname="factory-dashboard",
            repo_slug="rileydev/factory-dashboard",
            state_dir="/home/dev/.local/state/gc-city",
        ),
        drain=drain,
        prs=prs,
        beads=BeadsBacklog(available=True, source="local", ready=6, factory_ready=6, total=8),
        budget=BudgetSnapshot(
            available=True,
            key_alias="coder-dev",
            spend_usd=1.25,
            max_budget_usd=44.0,
            remaining_usd=42.75,
            utilization_pct=2.84,
        ),
        telemetry=SystemTelemetry(
            available=True,
            cpu_quota_cores=8.0,
            mem_limit_mb=16384.0,
            mem_used_mb=2048.0,
        ),
    )

    payload = snapshot.to_dict()
    encoded = json.dumps(payload)
    decoded = json.loads(encoded)
    assert decoded["schema_version"] == SNAPSHOT_SCHEMA_VERSION
    assert decoded["drain"]["active_workers"][0]["worker_id"] == "builder-1"
    assert decoded["prs"]["prs"][0]["checks"][0]["conclusion"] == "success"
    assert decoded["beads"]["factory_ready"] == 6
    assert decoded["budget"]["key_alias"] == "coder-dev"
    assert decoded["telemetry"]["cpu_quota_cores"] == 8.0


def test_default_fleet_snapshot_has_independent_defaults() -> None:
    snap1 = FleetSnapshot()
    snap2 = FleetSnapshot()
    assert snap1.drain.metrics.by_lane is not snap2.drain.metrics.by_lane
    assert snap1.prs.review_index is not snap2.prs.review_index
    assert snap1.drain.available is False
    assert snap1.drain.state == "missing"
