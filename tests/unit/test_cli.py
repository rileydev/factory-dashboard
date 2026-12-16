from __future__ import annotations

import json
import os
import shlex
import signal
import stat
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from factory_dashboard import cli
from factory_dashboard.models import DashboardConfig


def _args(*argv: str):
    return cli.build_parser().parse_args(list(argv))


def test_defaults_and_flags() -> None:
    cfg = cli.resolve_config(_args(), {})
    assert cfg.host == "127.0.0.1"
    assert cfg.port == 8374
    assert cfg.branch_prefix == "hta/gc"
    assert cfg.beads_dir is None
    assert cli.build_parser().parse_args([]).systemd_unit_name == "factory-dashboard.service"


def test_env_fallback_and_cli_precedence() -> None:
    env = {
        "FACTORY_DASHBOARD_HOST": "0.0.0.0",
        "FACTORY_DASHBOARD_PORT": "9000",
        "GC_DRAIN_STATE_DIR": "/s",
        "FACTORY_DASHBOARD_REPO_DIR": "/r",
        "FACTORY_DASHBOARD_REPO_SLUG": "o/r",
        "GC_PROD_BEADS_DIR": "/b",
        "FACTORY_DASHBOARD_SUPERVISOR_TOML": "/sup.toml",
        "FACTORY_DASHBOARD_BASE_PATH": "/p",
        "FACTORY_DASHBOARD_ALLOWED_HOSTS": "a.example, b.example,",
        "GC_EXTERNAL_ACCESS_URL": "https://x.example",
        "CODER_WORKSPACE_ID": "id",
        "CODER_WORKSPACE_NAME": "ws",
        "CODER_WORKSPACE_OWNER_NAME": "me",
    }
    cfg = cli.resolve_config(_args(), env)
    assert (cfg.host, cfg.port) == ("0.0.0.0", 9000)
    assert cfg.state_dir == Path("/s") and cfg.repo_dir == Path("/r")
    assert cfg.repo_slug == "o/r" and cfg.beads_dir == Path("/b")
    assert cfg.supervisor_toml == Path("/sup.toml") and cfg.base_path == "/p"
    assert cfg.allowed_hosts == ("a.example", "b.example")
    assert cfg.external_access_url == "https://x.example"
    assert (cfg.workspace_id, cfg.workspace_name, cfg.workspace_owner) == ("id", "ws", "me")

    cfg = cli.resolve_config(
        _args(
            "--host",
            "h",
            "--port",
            "1",
            "--state-dir",
            "/cs",
            "--allowed-hosts",
            "c.example",
            "--pr-cache-ttl-s",
            "1.5",
            "--beads-cache-ttl-s",
            "2",
            "--budget-cache-ttl-s",
            "3",
            "--sse-poll-interval-s",
            "0.5",
            "--max-sse-clients",
            "4",
        ),
        env,
    )
    assert (cfg.host, cfg.port, cfg.state_dir) == ("h", 1, Path("/cs"))
    assert cfg.allowed_hosts == ("c.example",)
    assert (cfg.pr_cache_ttl_s, cfg.beads_cache_ttl_s, cfg.budget_cache_ttl_s) == (1.5, 2, 3)
    assert (cfg.sse_poll_interval_s, cfg.max_sse_clients) == (0.5, 4)


def test_resolve_uses_os_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTORY_DASHBOARD_PORT", "1234")
    assert cli.resolve_config(_args()).port == 1234


def test_invalid_env_port_exits(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main([], env={"FACTORY_DASHBOARD_PORT": "abc"})
    assert exc.value.code == 2


def test_dry_run(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--dry-run", "--port", "1111"], env={}) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["config"]["port"] == 1111
    assert "allowed_hosts" in data["security_policy"]


def _cfg() -> DashboardConfig:
    return DashboardConfig(
        port=8000,
        state_dir=Path("/state dir"),
        repo_dir=Path("/repo"),
        repo_slug="o/r",
        beads_dir=Path("/beads"),
        base_path="/proxy",
    )


def test_render_unit_contents() -> None:
    text = cli.render_systemd_unit(_cfg(), python_executable="/usr/bin/python3")
    for line in (
        "[Unit]",
        "[Service]",
        "[Install]",
        "Type=simple",
        "Restart=on-failure",
        "RestartSec=5",
        "WantedBy=default.target",
    ):
        assert line in text
    assert (
        "ExecStart=/usr/bin/python3 -m factory_dashboard --host 127.0.0.1 --port 8000 "
        '--state-dir "/state dir" --repo-dir /repo --repo-slug o/r --beads-dir /beads '
        "--base-path /proxy"
    ) in text


def test_render_unit_minimal_and_no_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", "sk-secret")
    monkeypatch.setenv("GH_TOKEN", "ghp_secret")
    text = cli.render_systemd_unit(DashboardConfig(repo_dir=Path("/r")))
    assert "--repo-slug" not in text and "--beads-dir" not in text and "--base-path" not in text
    assert "Environment" not in text
    assert "secret" not in text and "LITELLM" not in text and "TOKEN" not in text
    assert sys.executable in text


def test_quote_escapes() -> None:
    assert cli._quote("a%b$c") == "a%%b$$c"
    assert cli._quote("") == '""'
    assert cli._quote('a"b') == '"a\\"b"'


def test_install_unit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(cli.shutil, "which", lambda _n: "/bin/systemctl")
    path = cli.install_systemd_unit(
        _cfg(),
        unit_dir=tmp_path / "u",
        python_executable="/py",
        runner=lambda *a, **k: calls.append((a, k)),
    )
    assert path == tmp_path / "u" / "factory-dashboard.service"
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert "ExecStart=/py -m factory_dashboard" in path.read_text()
    assert [p.name for p in path.parent.iterdir()] == ["factory-dashboard.service"]
    assert calls[0][0][0] == ["systemctl", "--user", "daemon-reload"]


def test_install_without_systemctl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.shutil, "which", lambda _n: None)
    called: list[Any] = []
    cli.install_systemd_unit(_cfg(), unit_dir=tmp_path, runner=lambda *a, **k: called.append(a))
    assert called == []


def test_install_default_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[Any] = []
    monkeypatch.setattr(cli.shutil, "which", lambda _n: "/bin/systemctl")
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: called.append(a))
    cli.install_systemd_unit(_cfg(), unit_dir=tmp_path)
    assert called


@pytest.mark.parametrize(
    "name", ["x", "x.timer", "../x.service", "a/b.service", ".service", "a\\b.service"]
)
def test_install_rejects_bad_names(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError):
        cli.install_systemd_unit(_cfg(), unit_dir=tmp_path, unit_name=name)
    assert list(tmp_path.iterdir()) == []


def test_install_cleans_tmp_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any) -> None:
        raise OSError("nope")

    monkeypatch.setattr(cli.os, "replace", boom)
    with pytest.raises(OSError):
        cli.install_systemd_unit(_cfg(), unit_dir=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_main_print_unit(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--print-systemd-unit"], env={}) == 0
    assert "[Service]" in capsys.readouterr().out


def test_main_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda _c: tmp_path))
    monkeypatch.setattr(cli.shutil, "which", lambda _n: None)
    assert cli.main(["--install-systemd"], env={}) == 0
    expected = tmp_path / ".config/systemd/user/factory-dashboard.service"
    assert capsys.readouterr().out.strip() == str(expected)
    assert expected.exists()


def test_main_install_reports_failed_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda _c: tmp_path))
    systemctl = tmp_path / "systemctl"
    systemctl.write_text("#!/bin/sh\nexit 1\n")
    systemctl.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    target = tmp_path / ".config/systemd/user/factory-dashboard.service"
    target.parent.mkdir(parents=True)
    target.write_text("previous unit\n")

    assert cli.main(["--install-systemd"], env={}) == 1
    result = capsys.readouterr()
    assert result.out == ""
    assert f"Unit written to {target}" in result.err
    assert "systemctl --user daemon-reload failed" in result.err
    assert "exit status 1" in result.err
    assert "ExecStart=" in target.read_text()


@pytest.mark.parametrize("cli_override", [False, True])
def test_installed_unit_preserves_security_policy_and_runtime_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cli_override: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda _c: tmp_path))
    monkeypatch.setattr(cli.shutil, "which", lambda _n: None)
    supervisor = Path("custom supervisor.toml")
    supervisor.write_text('[supervisor]\nallowed_hosts = ["supervisor.example"]\n')
    env = {
        "FACTORY_DASHBOARD_ALLOWED_HOSTS": "dash.example, second.example",
        "FACTORY_DASHBOARD_SUPERVISOR_TOML": str(supervisor),
        "GC_EXTERNAL_ACCESS_URL": "https://coder.example/proxy?token=private",
    }
    flags = [
        "--base-path",
        "/proxy",
        "--state-dir",
        "state",
        "--repo-dir",
        "repo",
        "--beads-dir",
        "beads",
        "--branch-prefix",
        "team/releases",
        "--pr-cache-ttl-s",
        "1.5",
        "--beads-cache-ttl-s",
        "2.5",
        "--budget-cache-ttl-s",
        "3.5",
        "--sse-poll-interval-s",
        "0.25",
        "--max-sse-clients",
        "2",
    ]
    if cli_override:
        flags += [
            "--allowed-hosts",
            "dash.example, second.example",
            "--supervisor-toml",
            str(supervisor),
        ]
        env["FACTORY_DASHBOARD_ALLOWED_HOSTS"] = "other.example"
        env["FACTORY_DASHBOARD_SUPERVISOR_TOML"] = "other.toml"

    assert cli.main([*flags, "--dry-run"], env=env) == 0
    direct = json.loads(capsys.readouterr().out)
    assert direct["security_policy"] == {
        "allowed_hosts": ["coder.example", "dash.example", "second.example", "supervisor.example"],
        "configured_base_path": "/proxy",
    }

    assert cli.main([*flags, "--install-systemd"], env=env) == 0
    installed_unit = Path(capsys.readouterr().out.strip()).read_text()
    assert "token=private" not in installed_unit
    command = next(line for line in installed_unit.splitlines() if line.startswith("ExecStart="))
    argv = shlex.split(command.removeprefix("ExecStart="))
    assert argv[:3] == [sys.executable, "-m", "factory_dashboard"]

    service_cwd = tmp_path / "service-cwd"
    service_cwd.mkdir()
    monkeypatch.chdir(service_cwd)
    assert cli.main([*argv[3:], "--dry-run"], env={}) == 0
    installed = json.loads(capsys.readouterr().out)
    assert installed["security_policy"] == direct["security_policy"]
    for name in ("state_dir", "repo_dir", "beads_dir", "supervisor_toml"):
        assert installed["config"][name] == str(tmp_path / direct["config"][name])
    for name in (
        "branch_prefix",
        "pr_cache_ttl_s",
        "beads_cache_ttl_s",
        "budget_cache_ttl_s",
        "sse_poll_interval_s",
        "max_sse_clients",
    ):
        assert installed["config"][name] == direct["config"][name]


def test_main_install_bad_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda _c: tmp_path))
    with pytest.raises(SystemExit) as exc:
        cli.main(["--install-systemd", "--systemd-unit-name", "../evil"], env={})
    assert exc.value.code == 2


class FakeServer:
    def __init__(self) -> None:
        self.closed = False
        self.shutdown_called = False
        self.handlers: dict[int, Any] = {}

    def serve_forever(self) -> None:
        self.handlers[signal.SIGTERM](signal.SIGTERM, None)
        # wait for shutdown thread
        import time

        for _ in range(100):
            if self.shutdown_called:
                return
            time.sleep(0.01)

    def shutdown(self) -> None:
        self.shutdown_called = True

    def server_close(self) -> None:
        self.closed = True


def test_main_serves_and_shuts_down(monkeypatch: pytest.MonkeyPatch) -> None:
    server = FakeServer()
    monkeypatch.setattr(cli, "create_server", lambda _c: server)
    monkeypatch.setattr(
        cli.signal, "signal", lambda sig, handler: server.handlers.__setitem__(sig, handler)
    )
    assert cli.main([], env={}) == 0
    assert server.shutdown_called and server.closed
    assert set(server.handlers) == {signal.SIGTERM, signal.SIGINT}


def test_main_real_ephemeral_server(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    created: list[Any] = []
    real = cli.create_server

    def make(config: DashboardConfig) -> Any:
        srv = real(config)
        created.append(srv)
        threading.Timer(0.2, srv.shutdown).start()
        return srv

    monkeypatch.setattr(cli, "create_server", make)
    monkeypatch.setattr(cli.signal, "signal", lambda *_a: None)
    assert cli.main(["--port", "0"], env={}) == 0
    assert created


def test_python_m_dry_run() -> None:
    root = Path(__file__).resolve().parents[2]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FACTORY_DASHBOARD_", "GC_"))}
    env["PYTHONPATH"] = str(root / "src")
    proc = subprocess.run(
        [sys.executable, "-m", "factory_dashboard", "--dry-run"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert json.loads(proc.stdout)["config"]["port"] == 8374


def test_render_unit_absolute_relative_paths_and_newline(tmp_path: Path) -> None:
    config = replace(
        DashboardConfig(), state_dir=Path("state"), beads_dir=Path("beads"), repo_dir=Path("r\nx")
    )
    text = cli.render_systemd_unit(config, python_executable="/usr/bin/python3")
    exec_line = next(line for line in text.splitlines() if line.startswith("ExecStart="))
    assert str(Path("state").absolute()) in exec_line
    assert str(Path("beads").absolute()) in exec_line
    assert "\\n" in exec_line
    assert len(text.splitlines()) == 12
