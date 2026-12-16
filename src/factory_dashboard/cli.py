"""Command-line entrypoint and systemd user unit installer for factory-dashboard."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from types import FrameType
from typing import Any

from factory_dashboard.models import DashboardConfig
from factory_dashboard.security import build_security_policy, parse_external_access_url
from factory_dashboard.server import create_server

DEFAULT_UNIT_NAME = "factory-dashboard.service"
_RUNTIME_CONFIG_FIELDS = (
    "branch_prefix",
    "pr_cache_ttl_s",
    "beads_cache_ttl_s",
    "budget_cache_ttl_s",
    "sse_poll_interval_s",
    "max_sse_clients",
)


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
    p.add_argument("--sse-poll-interval-s", type=float, default=None)
    p.add_argument("--max-sse-clients", type=int, default=None)
    p.add_argument("--dry-run", action="store_true", help="Print resolved config as JSON.")
    p.add_argument("--print-systemd-unit", action="store_true")
    p.add_argument("--install-systemd", action="store_true")
    p.add_argument("--systemd-unit-name", default=DEFAULT_UNIT_NAME)
    return p


def _pick(cli: Any, env: Mapping[str, str], key: str, default: Any) -> Any:
    if cli is not None:
        return cli
    value = env.get(key)
    if value:
        return value
    return default


def resolve_config(
    args: argparse.Namespace, env: Mapping[str, str] | None = None
) -> DashboardConfig:
    """Resolve config from CLI flags, falling back to environment, then defaults."""
    env = os.environ if env is None else env
    base = DashboardConfig()
    port = _pick(args.port, env, "FACTORY_DASHBOARD_PORT", base.port)
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise ValueError(f"invalid port: {port!r}") from None
    beads = _pick(args.beads_dir, env, "GC_PROD_BEADS_DIR", None)
    hosts_raw = _pick(args.allowed_hosts, env, "FACTORY_DASHBOARD_ALLOWED_HOSTS", "")
    hosts = tuple(h.strip() for h in str(hosts_raw).split(",") if h.strip())
    config = replace(
        base,
        host=_pick(args.host, env, "FACTORY_DASHBOARD_HOST", base.host),
        port=port,
        state_dir=Path(_pick(args.state_dir, env, "GC_DRAIN_STATE_DIR", base.state_dir)),
        repo_dir=Path(_pick(args.repo_dir, env, "FACTORY_DASHBOARD_REPO_DIR", base.repo_dir)),
        repo_slug=_pick(args.repo_slug, env, "FACTORY_DASHBOARD_REPO_SLUG", base.repo_slug),
        beads_dir=Path(beads) if beads else None,
        supervisor_toml=Path(
            _pick(
                args.supervisor_toml,
                env,
                "FACTORY_DASHBOARD_SUPERVISOR_TOML",
                base.supervisor_toml,
            )
        ),
        base_path=_pick(args.base_path, env, "FACTORY_DASHBOARD_BASE_PATH", base.base_path),
        allowed_hosts=hosts,
        external_access_url=_pick(
            args.external_access_url, env, "GC_EXTERNAL_ACCESS_URL", base.external_access_url
        ),
        workspace_id=env.get("CODER_WORKSPACE_ID", ""),
        workspace_name=env.get("CODER_WORKSPACE_NAME", ""),
        workspace_owner=env.get("CODER_WORKSPACE_OWNER_NAME", ""),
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


def render_systemd_unit(config: DashboardConfig, *, python_executable: str | None = None) -> str:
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


def install_systemd_unit(
    config: DashboardConfig,
    *,
    unit_dir: Path | None = None,
    unit_name: str = DEFAULT_UNIT_NAME,
    python_executable: str | None = None,
    runner: Callable[..., Any] | None = None,
) -> Path:
    """Atomically write the user unit and reload systemd if available."""
    if (
        not unit_name.endswith(".service")
        or unit_name == ".service"
        or "/" in unit_name
        or "\\" in unit_name
        or unit_name in (".", "..")
        or "\0" in unit_name
    ):
        raise ValueError(f"invalid systemd unit name: {unit_name!r}")
    target_dir = unit_dir if unit_dir is not None else Path.home() / ".config/systemd/user"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / unit_name
    content = render_systemd_unit(config, python_executable=python_executable)
    fd, tmp_name = tempfile.mkstemp(dir=target_dir, prefix=f".{unit_name}.", suffix=".tmp")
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


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None) -> int:
    """Run the dashboard CLI."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = resolve_config(args, env)
    except ValueError as exc:
        parser.error(str(exc))
    if args.dry_run:
        payload = {
            "config": config.to_dict(),
            "security_policy": build_security_policy(config).to_dict(),
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    if args.print_systemd_unit:
        print(render_systemd_unit(config), end="")
        return 0
    if args.install_systemd:
        try:
            path = install_systemd_unit(config, unit_name=args.systemd_unit_name)
        except ValueError as exc:
            parser.error(str(exc))
        except SystemdReloadError as exc:
            print(exc, file=sys.stderr)
            return 1
        print(path)
        return 0

    server = create_server(config)

    def _stop(_signum: int, _frame: FrameType | None) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0
