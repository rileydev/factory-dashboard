"""Unit tests for factory_dashboard.models."""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path
from typing import Any

import pytest

from factory_dashboard import __version__
from factory_dashboard.models import (
    FLEET_SCHEMA_VERSION,
    SNAPSHOT_SCHEMA_VERSION,
    WORKSPACE_SLUG_RE,
    AttemptedBead,
    BeadsBacklog,
    BudgetSnapshot,
    CheckStatus,
    DashboardConfig,
    DraftPolishEntry,
    DrainMetrics,
    DrainSnapshot,
    FactoryPR,
    FleetAggregateMetrics,
    FleetBlockerAlert,
    FleetOverviewSnapshot,
    FleetSnapshot,
    FleetTarget,
    FleetWorkspaceSummary,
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
    parse_coder_base_path,
    to_plain,
    utc_now,
    validate_workspace_slug,
)


def test_version_and_schema_constants() -> None:
    assert __version__ == "0.2.0"
    assert SNAPSHOT_SCHEMA_VERSION == "factory-dashboard.snapshot.v1"
    assert FLEET_SCHEMA_VERSION == "factory-dashboard.fleet.v1"
    assert WORKSPACE_SLUG_RE.pattern == r"^[a-z0-9][a-z0-9-]{0,63}$"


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
    assert cfg.fleet_mode is False
    assert cfg.coder_url == ""
    assert cfg.coder_token_file is None
    assert cfg.coder_workspace_query == ""
    assert cfg.coder_app_slug == "factory-dashboard"
    assert cfg.fleet_targets_file is None
    assert cfg.fleet_cache_ttl_s == 8.0
    assert cfg.fleet_request_timeout_s == 5.0
    assert cfg.fleet_max_workers == 8

    d = cfg.to_dict()
    assert isinstance(d["state_dir"], str)
    assert isinstance(d["supervisor_toml"], str)
    assert d["advisory_status_contexts"] == ["vercel"]
    assert d["fleet_mode"] is False
    assert d["coder_workspace_query"] == ""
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


@pytest.mark.parametrize(
    "valid",
    ["a", "0", "factory-dashboard", "a1-b2-c3", "a" * 64],
)
def test_validate_workspace_slug_accepts_valid(valid: str) -> None:
    assert validate_workspace_slug(valid) == valid


@pytest.mark.parametrize(
    "invalid",
    [
        "",
        "-a",
        "a" * 65,
        "Upper",
        "A-1",
        "a_b",
        "a/b",
        "../etc",
        "ws.main",
        "ws ",
        " ws",
        123,
        None,
    ],
)
def test_validate_workspace_slug_rejects_invalid(invalid: Any) -> None:
    with pytest.raises(ValueError):
        validate_workspace_slug(invalid)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/@harold/factory-dashboard.main/apps/factory-dashboard", ("harold", "factory-dashboard")),
        ("/@harold/factory-dashboard/apps/factory-dashboard", ("harold", "factory-dashboard")),
        ("/@harold/ws-1.agent_2/apps/dash/", ("harold", "ws-1")),
        ("/@user.name/my-ws.dev/apps/app-1", ("user.name", "my-ws")),
        ("", ("", "")),
        ("/", ("", "")),
        ("/proxy", ("", "")),
        ("/@harold/ws-1", ("", "")),
        ("/@harold/ws-1/apps/", ("", "")),
        ("/@harold/ws-1/apps/dash?x=1", ("", "")),
        ("/@harold/ws-1/apps/dash#frag", ("", "")),
    ],
)
def test_parse_coder_base_path(raw: str, expected: tuple[str, str]) -> None:
    assert parse_coder_base_path(raw) == expected


def test_parse_coder_base_path_non_str() -> None:
    assert parse_coder_base_path(None) == ("", "")  # type: ignore[arg-type]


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


def test_fleet_overview_dtos_round_trip_and_immutability() -> None:
    target = FleetTarget(
        slug="factory-dashboard",
        owner="harold",
        workspace_name="factory-dashboard",
        workspace_id="ws-1",
        app_url="https://personal-coder.tail45687c.ts.net/@harold/factory-dashboard.main/apps/factory-dashboard",
        api_base_url="https://personal-coder.tail45687c.ts.net/@harold/factory-dashboard.main/apps/factory-dashboard",
        repo_slug="rileydev/factory-dashboard",
    )
    alert = FleetBlockerAlert(
        workspace_slug="factory-dashboard",
        repo_slug="rileydev/factory-dashboard",
        pr_number=12,
        bead_id="fd-k3t",
        title="Proxy PR",
        pr_url="https://github.com/rileydev/factory-dashboard/pull/12",
        app_url=target.app_url,
        has_external_blocker=True,
        has_needs_owner=False,
        mergify_state="dequeued",
        ci_state="failed",
        updated_at="2026-12-16T04:00:00Z",
    )
    summary = FleetWorkspaceSummary(
        slug="factory-dashboard",
        owner="harold",
        workspace_name="factory-dashboard",
        workspace_id="ws-1",
        repo_slug="rileydev/factory-dashboard",
        app_url=target.app_url,
        reachable=True,
        status="running",
        drain_state="running",
        active_builders=3,
        workers_configured=3,
        open_prs=2,
        blocker_prs=1,
        beads_factory_ready=5,
        spend_usd=36.65,
        max_budget_usd=100.0,
        remaining_usd=63.35,
        utilization_pct=36.65,
        key_alias="personal-factory-dashboard",
        cpu_pct=42.5,
        mem_used_mb=6144.0,
        mem_limit_mb=8192.0,
        mem_avail_mb=2048.0,
        mem_pct=75.0,
        swap_used_mb=256.0,
        swap_limit_mb=2048.0,
        swap_pct=12.5,
        memory_pressure=False,
        generated_utc="2026-12-16T04:00:00Z",
        checked_utc="2026-12-16T04:00:01Z",
    )
    aggregates = FleetAggregateMetrics(
        total_factories=1,
        running_factories=1,
        total_active_builders=3,
        total_open_prs=2,
        total_blocker_alerts=1,
        total_beads_factory_ready=5,
        combined_spend_usd=36.65,
        combined_max_budget_usd=100.0,
        combined_remaining_usd=63.35,
        combined_utilization_pct=36.65,
        hotspots=("countyzoning",),
    )
    overview = FleetOverviewSnapshot(
        generated_utc="2026-12-16T04:00:01Z",
        coder_url="https://personal-coder.tail45687c.ts.net",
        discovery_source="coder",
        aggregates=aggregates,
        alerts=(alert,),
        workspaces=(summary,),
    )

    assert target.to_dict()["source"] == "coder"
    decoded = json.loads(json.dumps(overview.to_dict()))
    assert decoded["schema_version"] == FLEET_SCHEMA_VERSION
    assert decoded["aggregates"]["hotspots"] == ["countyzoning"]
    assert decoded["alerts"][0]["has_external_blocker"] is True
    assert decoded["workspaces"][0]["spend_usd"] == 36.65

    default_a = FleetOverviewSnapshot()
    default_b = FleetOverviewSnapshot()
    assert default_a.schema_version == FLEET_SCHEMA_VERSION
    assert default_a.aggregates == default_b.aggregates
    assert default_a.aggregates is not default_b.aggregates

    for instance, attr in (
        (target, "slug"),
        (alert, "title"),
        (summary, "status"),
        (aggregates, "total_factories"),
        (overview, "coder_url"),
    ):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(instance, attr, "mutated")


def test_v03_dtos_defaults_and_backcompat() -> None:
    from factory_dashboard import models as m

    assert m.DashboardSnapshot is m.FleetSnapshot
    snap = m.DashboardSnapshot()
    assert snap.analytics is None
    assert snap.schema_version == SNAPSHOT_SCHEMA_VERSION
    assert snap.telemetry.disks == ()
    assert snap.telemetry.disk_pressure is False
    assert snap.telemetry.history == ()

    fleet = FleetOverviewSnapshot()
    assert fleet.schema_version == FLEET_SCHEMA_VERSION
    assert fleet.host is None and fleet.analytics is None

    ws = FleetWorkspaceSummary(slug="a")
    assert ws.disk_used_pct is None and ws.disk_pressure is False
    assert ws.active_worker_details == () and ws.open_pr_details == ()
    assert ws.total_wall_s == 0.0 and ws.tasks_merged == 0

    assert m.AnalyticsSnapshot().attribution_mode == "empty"
    assert m.FleetAnalyticsSnapshot().schema_version == "factory-dashboard.fleet-analytics.v1"
    assert m.HostTelemetrySnapshot().available is False


def test_v03_dtos_serialize_and_freeze() -> None:
    from factory_dashboard import models as m

    disk = m.DiskMountMetrics(mount="/", used_gb=1.0, low_disk=True)
    sample = m.TelemetrySample(ts_utc="2026-12-16T00:00:00Z", cpu_pct=1.5)
    attempt = m.TaskAttemptSummary("t", "merged", "merged", "gc", 1.0, 0.5, 0.4)
    task = m.TaskCostRollup("b1", "T", "closed", runs=(attempt,))
    epic = m.EpicCostRollup("e1", "E")
    bucket = m.TimeBucketMetrics(bucket="2026-12-16")
    analytics = m.AnalyticsSnapshot(available=True, tasks=(task,), epics=(epic,), daily=(bucket,))
    host = m.HostTelemetrySnapshot(disks=(disk,), history=(sample,))
    proj = m.ProjectCostRollup(slug="p")
    fa = m.FleetAnalyticsSnapshot(projects=(proj,), tasks=(task,))
    worker = m.FleetWorkerPreview(slot="w1", bead_id="b1")
    pr = m.FleetPRPreview(number=1, title="x")
    ws = FleetWorkspaceSummary(slug="a", active_worker_details=(worker,), open_pr_details=(pr,))
    overview = FleetOverviewSnapshot(workspaces=(ws,), host=host, analytics=fa)
    snap = m.DashboardSnapshot(
        analytics=analytics,
        telemetry=m.SystemTelemetry(disks=(disk,), history=(sample,)),
    )

    decoded = json.loads(json.dumps(snap.to_dict()))
    assert decoded["analytics"]["tasks"][0]["runs"][0]["outcome"] == "merged"
    assert decoded["telemetry"]["disks"][0]["low_disk"] is True
    decoded = json.loads(json.dumps(overview.to_dict()))
    assert decoded["host"]["history"][0]["cpu_pct"] == 1.5
    assert decoded["analytics"]["projects"][0]["slug"] == "p"
    assert decoded["workspaces"][0]["open_pr_details"][0]["number"] == 1
    assert decoded["workspaces"][0]["active_worker_details"][0]["slot"] == "w1"

    attr_name = "error"
    for inst in (disk, sample, attempt, task, epic, bucket, analytics, host, proj, fa, worker, pr):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(inst, attr_name, "x")


def test_v03_old_payload_constructs() -> None:
    # v0.2 payload keys only: new fields must not be required.
    old = FleetWorkspaceSummary(slug="s", spend_usd=1.0, memory_pressure=True)
    assert old.to_dict()["cost_per_merged_task_usd"] is None
