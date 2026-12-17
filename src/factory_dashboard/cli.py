"""Command-line entrypoint and systemd user unit installer for factory-dashboard."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from types import FrameType
from typing import Any

from factory_dashboard.fleet_aggregator import add_workspace_outcome_evidence
from factory_dashboard.fleet_discovery import normalize_coder_url
from factory_dashboard.fleet_github import FleetGitHubCollector, GitHubCollectionError
from factory_dashboard.fleet_server import FleetApp, create_fleet_server
from factory_dashboard.models import (
    DEFAULT_HUMAN_HOURLY_RATE_USD,
    DashboardConfig,
    parse_coder_base_path,
)
from factory_dashboard.outcomes_econ import read_litellm_window_spend
from factory_dashboard.outcomes_roi import audit_state
from factory_dashboard.security import build_security_policy, parse_external_access_url
from factory_dashboard.server import DashboardApp, create_server
from factory_dashboard.telemetry import (
    CgroupTelemetrySampler,
    HostTelemetrySampler,
    TelemetryService,
)

DEFAULT_UNIT_NAME = "factory-dashboard.service"
DEFAULT_FLEET_UNIT_NAME = "factory-fleet-dashboard.service"
DEFAULT_FLEET_PORT = 8375
DEFAULT_FLEET_ENV_FILE = "/etc/factory-fleet-dashboard/env"
_DEFAULT_FLEET_HOST_MONTHLY_COST_USD = 0.0
_REPO_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9._-]+")
_GIT_REMOTE_PREFIX_RE = re.compile(r"git@github\.com:|https://github\.com/|ssh://git@github\.com/")
_FLEET_UNIT_NAME_RE = re.compile(r"[A-Za-z0-9:_.\\-]+(?:@[A-Za-z0-9:_.@\\-]*)?\.service")
_RUNTIME_CONFIG_FIELDS = (
    "branch_prefix",
    "pr_cache_ttl_s",
    "beads_cache_ttl_s",
    "budget_cache_ttl_s",
    "sse_poll_interval_s",
    "max_sse_clients",
)
DEFAULT_DISK_WARN_PCT = 85.0
DEFAULT_HISTORY_MAX_SAMPLES = 360
DEFAULT_ANALYTICS_CACHE_TTL_S = 15.0
MAX_HISTORY_MAX_SAMPLES = 100_000


@dataclass(frozen=True)
class TelemetrySettings:
    """Disk/history/analytics/host-telemetry knobs resolved from CLI flags and env."""

    disk_warn_pct: float = DEFAULT_DISK_WARN_PCT
    history_max_samples: int = DEFAULT_HISTORY_MAX_SAMPLES
    analytics_cache_ttl_s: float = DEFAULT_ANALYTICS_CACHE_TTL_S
    host_telemetry: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SystemdReloadError(RuntimeError):
    """The unit was written and daemon-reload failed."""


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the dashboard CLI."""
    p = argparse.ArgumentParser(
        prog="factory_dashboard", description="Read-only Gas City factory dashboard."
    )
    p.add_argument("--host", default=None, help="Bind host (default 127.0.0.1).")
    p.add_argument("--port", type=int, default=None, help="Bind port (default 8374).")
    p.add_argument("--state-dir", default=None)
    p.add_argument("--repo-dir", default=None)
    p.add_argument("--repo-slug", default=None)
    p.add_argument("--beads-dir", default=None)
    p.add_argument("--branch-prefix", default="hta/gc")
    p.add_argument("--supervisor-toml", default=None)
    p.add_argument("--base-path", default=None)
    p.add_argument("--allowed-hosts", default=None, help="Comma-separated host list.")
    p.add_argument("--external-access-url", default=None)
    p.add_argument("--pr-cache-ttl-s", type=float, default=None)
    p.add_argument("--beads-cache-ttl-s", type=float, default=None)
    p.add_argument("--budget-cache-ttl-s", type=float, default=None)
    p.add_argument(
        "--github-token-file",
        help="Private read-only GitHub token file (env FACTORY_DASHBOARD_GITHUB_TOKEN_FILE).",
    )
    p.add_argument(
        "--outcomes-db",
        help="Fleet SQLite warehouse path (env FACTORY_DASHBOARD_OUTCOMES_DB).",
    )
    p.add_argument(
        "--human-hourly-rate",
        help="Hourly labor cost in USD (default 150.0, env FACTORY_DASHBOARD_HUMAN_HOURLY_RATE).",
    )
    p.add_argument(
        "--host-monthly-cost-usd",
        help="Monthly infrastructure cost in USD (fleet default 0.0, "
        "env FACTORY_DASHBOARD_HOST_MONTHLY_COST_USD).",
    )
    p.add_argument("--sse-poll-interval-s", type=float, default=None)
    p.add_argument("--max-sse-clients", type=int, default=None)
    p.add_argument(
        "--disk-warn-pct",
        type=str,
        default=None,
        help="Disk used %% that raises low-disk pressure (default 85.0, "
        "env FACTORY_DASHBOARD_DISK_WARN_PCT).",
    )
    p.add_argument(
        "--history-max-samples",
        type=str,
        default=None,
        help="Telemetry history ring buffer size (default 360, "
        "env FACTORY_DASHBOARD_HISTORY_MAX_SAMPLES).",
    )
    p.add_argument(
        "--analytics-cache-ttl-s",
        type=str,
        default=None,
        help="Analytics cache TTL seconds (default 15.0, "
        "env FACTORY_DASHBOARD_ANALYTICS_CACHE_TTL_S).",
    )
    p.add_argument(
        "--no-host-telemetry",
        action="store_true",
        help="Disable the host VM sampler in --fleet mode.",
    )
    p.add_argument("--dry-run", action="store_true", help="Print resolved config as JSON.")
    p.add_argument("--print-systemd-unit", action="store_true")
    p.add_argument("--install-systemd", action="store_true")
    p.add_argument("--systemd-unit-name", default=DEFAULT_UNIT_NAME)
    p.add_argument("--workspace-id", default=None)
    p.add_argument("--workspace-name", default=None)
    p.add_argument("--workspace-owner", default=None)
    p.add_argument("--fleet", action="store_true", help="Run the multi-workspace fleet dashboard.")
    p.add_argument("--coder-url", default=None)
    p.add_argument("--coder-token-file", default=None)
    p.add_argument("--coder-workspace-query", default=None)
    p.add_argument("--coder-app-slug", default=None)
    p.add_argument("--fleet-targets", default=None)
    p.add_argument("--fleet-cache-ttl-s", type=float, default=8.0)
    p.add_argument("--fleet-request-timeout-s", type=float, default=5.0)
    p.add_argument("--fleet-max-workers", type=int, default=8)
    p.add_argument("--print-fleet-systemd-unit", action="store_true")
    p.add_argument("--install-fleet-systemd", action="store_true")
    p.add_argument("--fleet-unit-name", default=DEFAULT_FLEET_UNIT_NAME)
    return p


def _pick(cli: Any, env: Mapping[str, str], key: str, default: Any) -> Any:
    if cli is not None:
        return cli
    value = env.get(key)
    if value:
        return value
    return default


def _parse_number(raw: Any, name: str, kind: type) -> Any:
    try:
        value = kind(raw)
    except (TypeError, ValueError):
        raise ValueError(f"invalid {name}: {raw!r}") from None
    if kind is float and not math.isfinite(value):
        raise ValueError(f"invalid {name}: {raw!r}")
    return value


def _parse_cost(raw: Any, name: str) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"invalid {name}") from None
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and non-negative")
    return value


def resolve_telemetry_settings(
    args: argparse.Namespace, env: Mapping[str, str] | None = None
) -> TelemetrySettings:
    """Resolve and validate telemetry flags (CLI, then env, then defaults)."""
    env = os.environ if env is None else env
    disk = _parse_number(
        _pick(
            getattr(args, "disk_warn_pct", None),
            env,
            "FACTORY_DASHBOARD_DISK_WARN_PCT",
            DEFAULT_DISK_WARN_PCT,
        ),
        "--disk-warn-pct",
        float,
    )
    if not 0.0 < disk <= 100.0:
        raise ValueError(f"--disk-warn-pct must be in (0, 100]: {disk!r}")
    history = _parse_number(
        _pick(
            getattr(args, "history_max_samples", None),
            env,
            "FACTORY_DASHBOARD_HISTORY_MAX_SAMPLES",
            DEFAULT_HISTORY_MAX_SAMPLES,
        ),
        "--history-max-samples",
        int,
    )
    if not 1 <= history <= MAX_HISTORY_MAX_SAMPLES:
        raise ValueError(f"--history-max-samples must be in [1, {MAX_HISTORY_MAX_SAMPLES}]")
    ttl = _parse_number(
        _pick(
            getattr(args, "analytics_cache_ttl_s", None),
            env,
            "FACTORY_DASHBOARD_ANALYTICS_CACHE_TTL_S",
            DEFAULT_ANALYTICS_CACHE_TTL_S,
        ),
        "--analytics-cache-ttl-s",
        float,
    )
    if ttl < 0:
        raise ValueError(f"--analytics-cache-ttl-s must be >= 0: {ttl!r}")
    return TelemetrySettings(
        disk_warn_pct=disk,
        history_max_samples=history,
        analytics_cache_ttl_s=ttl,
        host_telemetry=not getattr(args, "no_host_telemetry", False),
    )


class _WorkspaceDashboardApp(DashboardApp):
    def __init__(
        self,
        config: DashboardConfig,
        telemetry_service: TelemetryService,
        analytics_cache_ttl_s: float,
        *,
        litellm_base_url: str,
        litellm_api_key: str,
    ) -> None:
        super().__init__(
            config,
            telemetry_service=telemetry_service,
            analytics_cache_ttl_s=analytics_cache_ttl_s,
        )
        self._load_litellm_spend = partial(
            read_litellm_window_spend, litellm_base_url, litellm_api_key
        )

    def _build_outcomes(self, now: dt.datetime) -> dict[str, Any]:
        data = super()._build_outcomes(now)
        repo = self.config.repo_slug or _read_drain_repo_slug(self.config.state_dir)
        add_workspace_outcome_evidence(
            data, self.config.state_dir, repo, now, load_litellm_spend=self._load_litellm_spend
        )
        data["secret_audit"] = audit_state(self.config.state_dir).to_dict()
        return data


def build_dashboard_app(config: DashboardConfig, settings: TelemetrySettings) -> DashboardApp:
    """Build the single-workspace app with the resolved telemetry settings."""
    litellm_base_url = os.environ.get("LITELLM_BASE_URL", "")
    litellm_api_key = os.environ.get("LITELLM_API_KEY", "")
    telemetry = TelemetryService(
        config.repo_dir,
        beads_dir=config.beads_dir,
        litellm_base_url=litellm_base_url,
        litellm_api_key=litellm_api_key,
        beads_cache_ttl_s=config.beads_cache_ttl_s,
        budget_cache_ttl_s=config.budget_cache_ttl_s,
        sampler=CgroupTelemetrySampler(
            workspace_disk_path=str(config.repo_dir.absolute()),
            disk_warn_pct=settings.disk_warn_pct,
            history_maxlen=settings.history_max_samples,
        ),
    )
    return _WorkspaceDashboardApp(
        config,
        telemetry_service=telemetry,
        analytics_cache_ttl_s=settings.analytics_cache_ttl_s,
        litellm_base_url=litellm_base_url,
        litellm_api_key=litellm_api_key,
    )


class _FleetAppWithGitHub(FleetApp):
    def __init__(
        self,
        config: DashboardConfig,
        collector: FleetGitHubCollector,
        *,
        host_telemetry: bool,
        host_sampler: HostTelemetrySampler | None,
    ) -> None:
        super().__init__(config, host_telemetry=host_telemetry, host_sampler=host_sampler)
        self.github_collector = collector
        self.aggregator.github_collector = collector
        self.aggregator.human_hourly_rate_usd = config.human_hourly_rate_usd
        self.aggregator.github_repositories = (
            (config.repo_slug.lower(),) if config.repo_slug else ()
        )
        self._github_repositories: set[str] = set()
        if config.repo_slug:
            self._github_repositories.add(config.repo_slug)

    def _tracked_repositories(self) -> list[str]:
        # Preserve repo identities learned from live workspace snapshots after
        # those workspaces stop or are removed from Coder.
        self._github_repositories.update(
            workspace.repo_slug
            for workspace in self.aggregator.get_overview().workspaces
            if workspace.repo_slug
        )
        repositories = sorted(self._github_repositories)
        self.aggregator.github_repositories = tuple(repo.lower() for repo in repositories)
        return repositories

    def start_github_collection(self) -> None:
        threading.Thread(
            target=self.github_collector.run,
            args=(self._tracked_repositories, self.shutdown_event),
            name="fleet-github",
            daemon=True,
        ).start()


def build_fleet_app(config: DashboardConfig, settings: TelemetrySettings) -> FleetApp:
    """Build the fleet app with the resolved telemetry settings."""
    sampler = (
        HostTelemetrySampler(
            disk_warn_pct=settings.disk_warn_pct, history_maxlen=settings.history_max_samples
        )
        if settings.host_telemetry
        else None
    )
    if config.github_token_file is not None:
        collector = FleetGitHubCollector(
            config.github_token_file,
            timeout=config.fleet_request_timeout_s,
            enrich_deployment_statuses=True,
            collect_outcome_evidence=True,
        )
        return _FleetAppWithGitHub(
            config, collector, host_telemetry=settings.host_telemetry, host_sampler=sampler
        )
    return FleetApp(config, host_telemetry=settings.host_telemetry, host_sampler=sampler)


def _telemetry_argv(settings: TelemetrySettings) -> list[str]:
    return [
        f"--disk-warn-pct={settings.disk_warn_pct}",
        f"--history-max-samples={settings.history_max_samples}",
        f"--analytics-cache-ttl-s={settings.analytics_cache_ttl_s}",
    ]


def _validated_coder_url(raw: str) -> str:
    if not raw:
        return ""
    url = normalize_coder_url(raw)
    if not url:
        raise ValueError("invalid Coder URL in --coder-url or CODER_URL")
    return url


def _valid_repo_slug(slug: str) -> bool:
    return _REPO_SLUG_RE.fullmatch(slug) is not None and not slug.endswith(("/.", "/.."))


def _read_drain_repo_slug(state_dir: Path) -> str:
    try:
        dir_fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return ""
    try:
        fd = os.open(
            "drain-status.json",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=dir_fd,
        )
    except OSError:
        return ""
    finally:
        os.close(dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ""
        with os.fdopen(fd, "rb", closefd=False) as fh:
            data = json.loads(fh.read(1_048_576).decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return ""
    finally:
        os.close(fd)
    slug = data.get("repo_slug") if isinstance(data, dict) else None
    if isinstance(slug, str) and _valid_repo_slug(slug):
        return slug
    return ""


def infer_repo_slug(
    state_dir: Path, repo_dir: Path, *, runner: Callable[..., Any] | None = None
) -> str:
    """Infer ``owner/repo`` from drain-status.json, then the git origin remote."""
    if slug := _read_drain_repo_slug(state_dir):
        return slug
    try:
        proc = (runner or subprocess.run)(
            ["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode != 0:
            return ""
        url = str(proc.stdout).strip()
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    match = _GIT_REMOTE_PREFIX_RE.match(url)
    if match is None:
        return ""
    slug = url[match.end() :].removesuffix("/").removesuffix(".git")
    return slug if _valid_repo_slug(slug) else ""


def _configured_costs(
    args: argparse.Namespace, env: Mapping[str, str]
) -> tuple[str | None, str | None]:
    return (
        _pick(args.human_hourly_rate, env, "FACTORY_DASHBOARD_HUMAN_HOURLY_RATE", None),
        _pick(
            args.host_monthly_cost_usd,
            env,
            "FACTORY_DASHBOARD_HOST_MONTHLY_COST_USD",
            env.get("HOST_MONTHLY_COST_USD") or None,
        ),
    )


def resolve_config(
    args: argparse.Namespace, env: Mapping[str, str] | None = None
) -> DashboardConfig:
    """Resolve config from CLI flags, falling back to environment, then defaults."""
    env = os.environ if env is None else env
    base = DashboardConfig()
    fleet = bool(args.fleet or args.print_fleet_systemd_unit or args.install_fleet_systemd)
    raw_human_rate, raw_host_cost = _configured_costs(args, env)
    host_cost = _DEFAULT_FLEET_HOST_MONTHLY_COST_USD if fleet else None
    if raw_host_cost is not None:
        host_cost = _parse_cost(raw_host_cost, "host monthly cost")
    human_rate = _parse_cost(
        base.human_hourly_rate_usd if raw_human_rate is None else raw_human_rate,
        "human hourly rate",
    )
    port = _pick(
        args.port, env, "FACTORY_DASHBOARD_PORT", DEFAULT_FLEET_PORT if fleet else base.port
    )
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise ValueError(f"invalid port: {port!r}") from None
    coder_url = _pick(args.coder_url, env if fleet else {}, "CODER_URL", base.coder_url)
    coder_url = _validated_coder_url(coder_url)
    beads = _pick(args.beads_dir, env, "GC_PROD_BEADS_DIR", None)
    hosts_raw = _pick(args.allowed_hosts, env, "FACTORY_DASHBOARD_ALLOWED_HOSTS", "")
    hosts = tuple(h.strip() for h in str(hosts_raw).split(",") if h.strip())
    state_dir = Path(_pick(args.state_dir, env, "GC_DRAIN_STATE_DIR", base.state_dir))
    repo_dir = Path(_pick(args.repo_dir, env, "FACTORY_DASHBOARD_REPO_DIR", base.repo_dir))
    repo_slug = args.repo_slug
    if repo_slug is None:
        repo_slug = env.get("FACTORY_DASHBOARD_REPO_SLUG")
    if repo_slug is None:
        repo_slug = base.repo_slug if fleet else infer_repo_slug(state_dir, repo_dir)
    base_path = _pick(args.base_path, env, "FACTORY_DASHBOARD_BASE_PATH", base.base_path)
    path_owner, path_name = parse_coder_base_path(base_path)
    workspace_id = _pick(args.workspace_id, env, "CODER_WORKSPACE_ID", "")
    workspace_name = _pick(args.workspace_name, env, "CODER_WORKSPACE_NAME", "") or path_name
    workspace_owner = (
        _pick(
            args.workspace_owner,
            env,
            "CODER_WORKSPACE_OWNER_NAME",
            env.get("CODER_WORKSPACE_OWNER", ""),
        )
        or path_owner
    )
    coder_token_file = _pick(args.coder_token_file, env, "CODER_API_TOKEN_FILE", None)
    github_token_file = _pick(
        args.github_token_file, env, "FACTORY_DASHBOARD_GITHUB_TOKEN_FILE", None
    )
    outcomes_db = _pick(args.outcomes_db, env, "FACTORY_DASHBOARD_OUTCOMES_DB", None)
    fleet_targets = _pick(args.fleet_targets, env, "FACTORY_DASHBOARD_FLEET_TARGETS", None)
    config = replace(
        base,
        host=_pick(args.host, env, "FACTORY_DASHBOARD_HOST", base.host),
        port=port,
        state_dir=state_dir,
        repo_dir=repo_dir,
        repo_slug=repo_slug,
        beads_dir=Path(beads) if beads else None,
        supervisor_toml=Path(
            _pick(
                args.supervisor_toml,
                env,
                "FACTORY_DASHBOARD_SUPERVISOR_TOML",
                base.supervisor_toml,
            )
        ),
        base_path=base_path,
        allowed_hosts=hosts,
        external_access_url=_pick(
            args.external_access_url, env, "GC_EXTERNAL_ACCESS_URL", base.external_access_url
        ),
        workspace_id=workspace_id,
        workspace_name=workspace_name,
        workspace_owner=workspace_owner,
        human_hourly_rate_usd=human_rate,
        host_monthly_cost_usd=host_cost,
        github_token_file=Path(github_token_file) if github_token_file else None,
        outcomes_db_path=Path(outcomes_db) if fleet and outcomes_db else None,
        fleet_mode=fleet,
        coder_url=coder_url,
        coder_token_file=Path(coder_token_file) if coder_token_file else None,
        coder_workspace_query=_pick(
            args.coder_workspace_query, env, "FACTORY_DASHBOARD_CODER_QUERY", ""
        ),
        coder_app_slug=_pick(
            args.coder_app_slug, env, "FACTORY_DASHBOARD_CODER_APP_SLUG", base.coder_app_slug
        ),
        fleet_targets_file=Path(fleet_targets) if fleet_targets else None,
        fleet_cache_ttl_s=args.fleet_cache_ttl_s,
        fleet_request_timeout_s=args.fleet_request_timeout_s,
        fleet_max_workers=args.fleet_max_workers,
    )
    overrides = {
        name: value for name in _RUNTIME_CONFIG_FIELDS if (value := getattr(args, name)) is not None
    }
    return replace(config, **overrides)


def _quote(arg: str) -> str:
    """Quote one ExecStart word per systemd rules."""
    arg = arg.replace("%", "%%").replace("$", "$$")
    if arg and not any(c in arg for c in " \t\n\r\"'\\;"):
        return arg
    escaped = (
        arg.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def render_systemd_unit(
    config: DashboardConfig,
    *,
    python_executable: str | None = None,
    settings: TelemetrySettings | None = None,
) -> str:
    """Render a systemd user unit. Never embeds secret environment variables."""
    python = python_executable or sys.executable or "python3"
    argv = [
        python,
        "-m",
        "factory_dashboard",
        "--host",
        config.host,
        "--port",
        str(config.port),
        "--state-dir",
        str(Path(config.state_dir).absolute()),
        "--repo-dir",
        str(Path(config.repo_dir).absolute()),
    ]
    if config.repo_slug:
        argv += ["--repo-slug", config.repo_slug]
    if config.beads_dir is not None:
        argv += ["--beads-dir", str(Path(config.beads_dir).absolute())]
    if config.base_path:
        argv += ["--base-path", config.base_path]
    if config.workspace_id:
        argv += ["--workspace-id", config.workspace_id]
    if config.workspace_name:
        argv += ["--workspace-name", config.workspace_name]
    if config.workspace_owner:
        argv += ["--workspace-owner", config.workspace_owner]

    # Preserve the URL's host without persisting its path or query string.
    allowed_hosts = config.allowed_hosts
    if external_host := parse_external_access_url(config.external_access_url):
        allowed_hosts = (*allowed_hosts, external_host)
    argv += [
        "--supervisor-toml",
        str(config.supervisor_toml.absolute()),
        f"--allowed-hosts={','.join(allowed_hosts)}",
    ]
    argv.extend(
        f"--{name.replace('_', '-')}={getattr(config, name)}" for name in _RUNTIME_CONFIG_FIELDS
    )
    if config.host_monthly_cost_usd is not None:
        argv += ["--host-monthly-cost-usd", str(config.host_monthly_cost_usd)]
    if config.human_hourly_rate_usd != DEFAULT_HUMAN_HOURLY_RATE_USD:
        argv += ["--human-hourly-rate", str(config.human_hourly_rate_usd)]
    argv += _telemetry_argv(settings or TelemetrySettings())
    exec_start = " ".join(_quote(a) for a in argv)
    return (
        "[Unit]\n"
        "Description=Gas City factory dashboard\n"
        "After=network.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _validate_unit_name(unit_name: str) -> None:
    if (
        not unit_name.endswith(".service")
        or unit_name == ".service"
        or "/" in unit_name
        or "\\" in unit_name
        or unit_name in (".", "..")
        or "\0" in unit_name
    ):
        raise ValueError(f"invalid systemd unit name: {unit_name!r}")


def _write_unit(
    content: str,
    target_dir: Path,
    unit_name: str,
    runner: Callable[..., Any] | None,
) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / unit_name
    fd, tmp_name = tempfile.mkstemp(dir=target_dir, prefix=".factory-dashboard-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, target)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    if shutil.which("systemctl"):
        try:
            (runner or subprocess.run)(["systemctl", "--user", "daemon-reload"], check=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise SystemdReloadError(
                f"Unit written to {target}. systemctl --user daemon-reload failed ({exc})."
            ) from exc
    return target


def install_systemd_unit(
    config: DashboardConfig,
    *,
    unit_dir: Path | None = None,
    unit_name: str = DEFAULT_UNIT_NAME,
    python_executable: str | None = None,
    runner: Callable[..., Any] | None = None,
    settings: TelemetrySettings | None = None,
) -> Path:
    """Atomically write the user unit and reload systemd if available."""
    _validate_unit_name(unit_name)
    target_dir = unit_dir if unit_dir is not None else Path.home() / ".config/systemd/user"
    content = render_systemd_unit(config, python_executable=python_executable, settings=settings)
    return _write_unit(content, target_dir, unit_name, runner)


def render_fleet_systemd_unit(
    config: DashboardConfig,
    *,
    python_executable: str | None = None,
    env_file: str = DEFAULT_FLEET_ENV_FILE,
    settings: TelemetrySettings | None = None,
    cost_overrides: tuple[float | None, float | None] | None = None,
) -> str:
    """Render the always-on fleet user unit with credential file paths."""
    python = python_executable or sys.executable or "python3"
    argv = [
        python,
        "-m",
        "factory_dashboard",
        "--fleet",
        "--host",
        config.host,
        "--port",
        str(config.port),
    ]
    if coder_url := _validated_coder_url(config.coder_url):
        argv += ["--coder-url", coder_url]
    if config.coder_token_file is not None:
        argv += ["--coder-token-file", str(Path(config.coder_token_file).absolute())]
    if config.github_token_file is not None:
        argv += ["--github-token-file", str(config.github_token_file.absolute())]
    if config.outcomes_db_path is not None:
        argv += ["--outcomes-db", str(config.outcomes_db_path.absolute())]
    if config.repo_slug:
        argv += ["--repo-slug", config.repo_slug]
    if cost_overrides is None:
        # Programmatic callers can pin runtime defaults through cost_overrides.
        human_rate = config.human_hourly_rate_usd
        host_cost = config.host_monthly_cost_usd
        cost_overrides = (
            None if human_rate == DEFAULT_HUMAN_HOURLY_RATE_USD else human_rate,
            None if host_cost == _DEFAULT_FLEET_HOST_MONTHLY_COST_USD else host_cost,
        )
    human_rate, host_cost = cost_overrides
    if human_rate is not None:
        argv += ["--human-hourly-rate", str(human_rate)]
    if host_cost is not None:
        argv += ["--host-monthly-cost-usd", str(host_cost)]
    if config.coder_workspace_query:
        argv += ["--coder-workspace-query", config.coder_workspace_query]
    argv += ["--coder-app-slug", config.coder_app_slug]
    if config.fleet_targets_file is not None:
        argv += ["--fleet-targets", str(Path(config.fleet_targets_file).absolute())]
    argv += [
        f"--fleet-cache-ttl-s={config.fleet_cache_ttl_s}",
        f"--fleet-request-timeout-s={config.fleet_request_timeout_s}",
        f"--fleet-max-workers={config.fleet_max_workers}",
        f"--sse-poll-interval-s={config.sse_poll_interval_s}",
        f"--max-sse-clients={config.max_sse_clients}",
    ]
    if config.base_path:
        argv += ["--base-path", config.base_path]
    argv += ["--supervisor-toml", str(config.supervisor_toml.absolute())]
    allowed_hosts = config.allowed_hosts
    if external_host := parse_external_access_url(config.external_access_url):
        allowed_hosts = (*allowed_hosts, external_host)
    if allowed_hosts:
        argv.append(f"--allowed-hosts={','.join(allowed_hosts)}")
    settings = settings or TelemetrySettings()
    argv += _telemetry_argv(settings)
    if not settings.host_telemetry:
        argv.append("--no-host-telemetry")
    exec_start = " ".join(_quote(a) for a in argv)
    return (
        "[Unit]\n"
        "Description=Gas City factory fleet dashboard\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"EnvironmentFile=-{env_file}\n"
        f"ExecStart={exec_start}\n"
        "Restart=always\n"
        "RestartSec=5\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def install_fleet_systemd_unit(
    config: DashboardConfig,
    *,
    unit_dir: Path | None = None,
    unit_name: str = DEFAULT_FLEET_UNIT_NAME,
    python_executable: str | None = None,
    env_file: str = DEFAULT_FLEET_ENV_FILE,
    runner: Callable[..., Any] | None = None,
    settings: TelemetrySettings | None = None,
    cost_overrides: tuple[float | None, float | None] | None = None,
) -> Path:
    """Atomically write the fleet user unit and reload systemd if available."""
    if len(unit_name) > 255 or _FLEET_UNIT_NAME_RE.fullmatch(unit_name) is None:
        raise ValueError(f"invalid systemd unit name: {unit_name!r}")
    target_dir = unit_dir if unit_dir is not None else Path.home() / ".config/systemd/user"
    content = render_fleet_systemd_unit(
        config,
        python_executable=python_executable,
        env_file=env_file,
        settings=settings,
        cost_overrides=cost_overrides,
    )
    return _write_unit(content, target_dir, unit_name, runner)


def format_tailscale_serve_instructions(config: DashboardConfig, *, https_port: int = 8443) -> str:
    """Return a concise operator snippet exposing the loopback fleet dashboard."""
    return (
        "Run these commands on the fleet host to configure Tailscale Serve.\n"
        f"  tailscale serve --bg --https={https_port} http://127.0.0.1:{config.port}\n"
        "  tailscale serve status\n"
        "Re-run your --install-fleet-systemd command with this option, using the DNS name\n"
        "shown by tailscale serve status.\n"
        "  --allowed-hosts '<tailnet-dns-name>'\n"
        "Keep any existing hosts in the comma-separated list, then restart the fleet service.\n"
    )


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None) -> int:
    """Run the dashboard CLI."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = resolve_config(args, env)
        settings = resolve_telemetry_settings(args, env)
    except ValueError as exc:
        parser.error(str(exc))
    if args.dry_run:
        payload = {
            "config": config.to_dict(),
            "telemetry": settings.to_dict(),
            "security_policy": build_security_policy(config).to_dict(),
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    if args.print_systemd_unit:
        print(render_systemd_unit(config, settings=settings), end="")
        return 0
    if args.install_systemd:
        try:
            path = install_systemd_unit(config, unit_name=args.systemd_unit_name, settings=settings)
        except ValueError as exc:
            parser.error(str(exc))
        except SystemdReloadError as exc:
            print(exc, file=sys.stderr)
            return 1
        print(path)
        return 0

    if args.print_fleet_systemd_unit or args.install_fleet_systemd:
        raw_human_rate, raw_host_cost = _configured_costs(args, os.environ if env is None else env)
        cost_overrides = (
            config.human_hourly_rate_usd if raw_human_rate is not None else None,
            config.host_monthly_cost_usd if raw_host_cost is not None else None,
        )
        try:
            if args.print_fleet_systemd_unit:
                print(
                    render_fleet_systemd_unit(
                        config, settings=settings, cost_overrides=cost_overrides
                    ),
                    end="",
                )
                return 0
            path = install_fleet_systemd_unit(
                config,
                unit_name=args.fleet_unit_name,
                settings=settings,
                cost_overrides=cost_overrides,
            )
        except ValueError as exc:
            parser.error(str(exc))
        except SystemdReloadError as exc:
            print(exc, file=sys.stderr)
            return 1
        print(path)
        print(format_tailscale_serve_instructions(config), end="")
        return 0

    fleet_app = None
    if config.fleet_mode:
        try:
            fleet_app = build_fleet_app(config, settings)
        except (GitHubCollectionError, OSError, sqlite3.Error, ValueError) as exc:
            parser.error(str(exc))
        server = create_fleet_server(config, app=fleet_app)
    else:
        server = create_server(config, app=build_dashboard_app(config, settings))

    def _stop(_signum: int, _frame: FrameType | None) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        if isinstance(fleet_app, _FleetAppWithGitHub):
            fleet_app.start_github_collection()
        server.serve_forever()
    finally:
        if isinstance(fleet_app, _FleetAppWithGitHub):
            fleet_app.shutdown_event.set()
        server.server_close()
    return 0
