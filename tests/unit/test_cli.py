from __future__ import annotations

import hashlib
import io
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
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request

import pytest

from factory_dashboard import cli
from factory_dashboard.models import DashboardConfig
from factory_dashboard.security import build_security_policy, validate_host_headers

TOKEN = "tok-SENTINEL-coder-123"
LLM = "sk-SENTINEL-litellm-456"


@pytest.fixture(autouse=True)
def _stub_git(monkeypatch: pytest.MonkeyPatch) -> None:
    run = subprocess.run

    def run_without_git(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[0] == "git":
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="")
        return run(command, **kwargs)

    monkeypatch.setattr(cli.subprocess, "run", run_without_git)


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


@pytest.mark.parametrize(
    ("mode", "coder_url", "expected_url"),
    [
        pytest.param([], f"https://user:{TOKEN}@coder.example", "", id="single-workspace"),
        pytest.param(
            ["--fleet"], "https://coder.example/coder/", "https://coder.example/coder", id="fleet"
        ),
    ],
)
def test_dry_run(
    capsys: pytest.CaptureFixture[str], mode: list[str], coder_url: str, expected_url: str
) -> None:
    assert cli.main([*mode, "--dry-run", "--port", "1111"], env={"CODER_URL": coder_url}) == 0
    output = capsys.readouterr().out
    assert TOKEN not in output
    data = json.loads(output)
    assert data["config"]["port"] == 1111
    assert data["config"]["coder_url"] == expected_url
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
    env = {"CODER_URL": "https://coder.example/?tenant=staging"}
    assert cli.main(["--print-systemd-unit"], env=env) == 0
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
        "HOST_MONTHLY_COST_USD": "730",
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
            "--host-monthly-cost-usd",
            "0",
        ]
        env["FACTORY_DASHBOARD_ALLOWED_HOSTS"] = "other.example"
        env["FACTORY_DASHBOARD_SUPERVISOR_TOML"] = "other.toml"

    assert cli.main([*flags, "--dry-run"], env=env) == 0
    direct = json.loads(capsys.readouterr().out)
    assert direct["config"]["host_monthly_cost_usd"] == (0 if cli_override else 730)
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
        "host_monthly_cost_usd",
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
    monkeypatch.setattr(cli, "create_server", lambda _c, **_k: server)
    monkeypatch.setattr(
        cli.signal, "signal", lambda sig, handler: server.handlers.__setitem__(sig, handler)
    )
    assert cli.main([], env={"CODER_URL": "https://coder.example/?tenant=staging"}) == 0
    assert server.shutdown_called and server.closed
    assert set(server.handlers) == {signal.SIGTERM, signal.SIGINT}


def test_main_real_ephemeral_server(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    created: list[Any] = []
    real = cli.create_server

    def make(config: DashboardConfig, **kw: Any) -> Any:
        srv = real(config, **kw)
        created.append(srv)
        threading.Timer(0.2, srv.shutdown).start()
        return srv

    monkeypatch.setattr(cli, "create_server", make)
    monkeypatch.setattr(cli.signal, "signal", lambda *_a: None)
    assert (
        cli.main(["--port", "0"], env={"CODER_URL": "https://coder.example/?tenant=staging"}) == 0
    )
    assert created


def test_python_m_dry_run() -> None:
    root = Path(__file__).resolve().parents[2]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FACTORY_DASHBOARD_", "GC_"))}
    env["PYTHONPATH"] = str(root / "src")
    proc = subprocess.run(
        [sys.executable, "-m", "factory_dashboard", "--dry-run", "--repo-slug", ""],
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


class _Proc:
    def __init__(self, out: str = "", rc: int = 0) -> None:
        self.stdout = out
        self.returncode = rc


def _git(url: str, rc: int = 0) -> Any:
    return lambda *_a, **_k: _Proc(url + "\n", rc)


@pytest.mark.parametrize("slug", ["own/repo", "own/-repo", "own/.github"])
def test_infer_from_drain_status(tmp_path: Path, slug: str) -> None:
    (tmp_path / "drain-status.json").write_text(json.dumps({"repo_slug": slug}))
    assert cli.infer_repo_slug(tmp_path, tmp_path, runner=pytest.fail) == slug


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("[" * 10_000 + "]" * 10_000, id="deeply-nested"),
        "not json",
        "[]",
        '{"repo_slug": "bad slug"}',
        '{"repo_slug": "a/."}',
        '{"repo_slug": "a/.."}',
        '{"repo_slug": 3}',
    ],
)
def test_infer_malformed_falls_back_to_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    (tmp_path / "drain-status.json").write_text(content)
    monkeypatch.setattr(cli.subprocess, "run", _git("git@github.com:a/b.git"))
    cfg = cli.resolve_config(_args("--state-dir", str(tmp_path), "--repo-dir", str(tmp_path)), {})
    assert cfg.repo_slug == "a/b"


def test_infer_symlink_and_nonregular(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    real.write_text('{"repo_slug": "evil/link"}')
    (tmp_path / "drain-status.json").symlink_to(real)
    assert cli.infer_repo_slug(tmp_path, tmp_path, runner=_git("")) == ""
    other = tmp_path / "o"
    (other / "drain-status.json").mkdir(parents=True)
    assert cli.infer_repo_slug(other, other, runner=_git("")) == ""


@pytest.mark.parametrize(
    ("url", "slug"),
    [
        ("git@github.com:a/b.git", "a/b"),
        ("git@github.com:a/b", "a/b"),
        ("https://github.com/a/b.git", "a/b"),
        ("https://github.com/a/b/", "a/b"),
        ("ssh://git@github.com/a/b.git", "a/b"),
        ("https://github.com/a/.github.git", "a/.github"),
        ("https://github.com/a/-repo.git", "a/-repo"),
        ("https://github.com/a/.", ""),
        ("https://github.com/a/..", ""),
    ],
)
def test_infer_git_urls(tmp_path: Path, url: str, slug: str) -> None:
    seen: list[Any] = []

    def runner(cmd: Any, **kw: Any) -> _Proc:
        seen.append((cmd, kw))
        return _Proc(url)

    assert cli.infer_repo_slug(tmp_path, tmp_path, runner=runner) == slug
    assert seen[0][0] == ["git", "-C", str(tmp_path), "remote", "get-url", "origin"]
    assert seen[0][1]["timeout"] == 3


def test_infer_git_failures(tmp_path: Path) -> None:
    assert cli.infer_repo_slug(tmp_path, tmp_path, runner=_git("git@github.com:a/b", 1)) == ""
    assert cli.infer_repo_slug(tmp_path, tmp_path, runner=_git("https://example.com/a/b")) == ""

    def timeout(*_a: Any, **_k: Any) -> Any:
        raise subprocess.TimeoutExpired("git", 3)

    def missing(*_a: Any, **_k: Any) -> Any:
        raise FileNotFoundError("git")

    assert cli.infer_repo_slug(tmp_path, tmp_path, runner=timeout) == ""
    assert cli.infer_repo_slug(tmp_path, tmp_path, runner=missing) == ""


def test_resolve_config_infers_repo_slug(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(cli, "infer_repo_slug", lambda s, r: calls.append((s, r)) or "x/y")
    cfg = cli.resolve_config(_args("--state-dir", "/s", "--repo-dir", "/r"), {})
    assert cfg.repo_slug == "x/y" and calls == [(Path("/s"), Path("/r"))]
    assert cli.resolve_config(_args("--repo-slug", "a/b"), {}).repo_slug == "a/b"
    assert cli.resolve_config(_args(), {"FACTORY_DASHBOARD_REPO_SLUG": "e/f"}).repo_slug == "e/f"
    assert len(calls) == 1
    assert cli.resolve_config(_args("--fleet"), {}).repo_slug == ""
    assert len(calls) == 1


def test_workspace_identity_precedence() -> None:
    bp = "/@pathown/pathws.main/apps/factory-dashboard"
    cfg = cli.resolve_config(_args("--base-path", bp), {})
    assert (cfg.workspace_owner, cfg.workspace_name, cfg.workspace_id) == ("pathown", "pathws", "")
    env = {
        "CODER_WORKSPACE_ID": "eid",
        "CODER_WORKSPACE_NAME": "ews",
        "CODER_WORKSPACE_OWNER": "eown",
    }
    cfg = cli.resolve_config(_args("--base-path", bp), env)
    assert (cfg.workspace_owner, cfg.workspace_name, cfg.workspace_id) == ("eown", "ews", "eid")
    env["CODER_WORKSPACE_OWNER_NAME"] = "eown2"
    assert cli.resolve_config(_args(), env).workspace_owner == "eown2"
    cfg = cli.resolve_config(
        _args(
            "--base-path",
            bp,
            "--workspace-id",
            "cid",
            "--workspace-name",
            "cws",
            "--workspace-owner",
            "cown",
        ),
        env,
    )
    assert (cfg.workspace_owner, cfg.workspace_name, cfg.workspace_id) == ("cown", "cws", "cid")


def test_unit_identity_flags_and_empty_identity() -> None:
    cfg = replace(DashboardConfig(), workspace_id="i", workspace_name="n", workspace_owner="o")
    text = cli.render_systemd_unit(cfg, python_executable="/py")
    assert "--workspace-id i --workspace-name n --workspace-owner o" in text
    assert "Environment=" not in text
    empty = cli.render_systemd_unit(DashboardConfig(), python_executable="/py")
    assert len(empty.splitlines()) == 12
    assert "Environment=" not in empty and "--workspace" not in empty


def test_fleet_flags_and_ports() -> None:
    cfg = cli.resolve_config(_args("--fleet"), {})
    assert cfg.fleet_mode and cfg.port == 8375
    assert cli.resolve_config(_args("--fleet", "--port", "9"), {}).port == 9
    assert cli.resolve_config(_args("--fleet"), {"FACTORY_DASHBOARD_PORT": "7"}).port == 7
    single = cli.resolve_config(_args(), {})
    assert not single.fleet_mode and single.port == 8374
    assert (cfg.fleet_cache_ttl_s, cfg.fleet_request_timeout_s, cfg.fleet_max_workers) == (
        8.0,
        5.0,
        8,
    )
    assert cfg.coder_app_slug == "factory-dashboard" and cfg.coder_workspace_query == ""
    assert (
        _args().fleet_unit_name == cli.DEFAULT_FLEET_UNIT_NAME == "factory-fleet-dashboard.service"
    )
    env = {
        "CODER_URL": "https://coder.example/coder/",
        "CODER_API_TOKEN_FILE": "/tok",
        "FACTORY_DASHBOARD_CODER_QUERY": "owner:me",
        "FACTORY_DASHBOARD_CODER_APP_SLUG": "app",
        "FACTORY_DASHBOARD_FLEET_TARGETS": "/t.json",
    }
    cfg = cli.resolve_config(_args("--fleet"), env)
    assert cfg.coder_url == "https://coder.example/coder" and cfg.coder_token_file == Path("/tok")
    assert cfg.coder_workspace_query == "owner:me" and cfg.coder_app_slug == "app"
    assert cfg.fleet_targets_file == Path("/t.json")


def _fleet_cfg() -> DashboardConfig:
    return cli.resolve_config(
        _args(
            "--fleet",
            "--coder-url",
            "https://coder.example",
            "--coder-token-file",
            "/etc/tok",
            "--fleet-targets",
            "/etc/t.json",
            "--coder-workspace-query",
            "owner:me",
            "--allowed-hosts",
            "h.example",
            "--base-path",
            "/x",
        ),
        {"CODER_API_TOKEN": TOKEN, "LITELLM_API_KEY": LLM},
    )


def test_render_fleet_unit_no_secrets() -> None:
    cfg = replace(_fleet_cfg(), coder_url="https://coder.example/coder/")
    text = cli.render_fleet_systemd_unit(cfg, python_executable="/py")
    assert "EnvironmentFile=-/etc/factory-fleet-dashboard/env" in text
    exec_line = next(ln for ln in text.splitlines() if ln.startswith("ExecStart="))
    for part in (
        "/py -m factory_dashboard --fleet",
        "--port 8375",
        "--coder-url https://coder.example/coder --coder-token-file /etc/tok",
        "--fleet-targets /etc/t.json",
        "--coder-workspace-query owner:me",
        "--coder-app-slug factory-dashboard",
        "--allowed-hosts=h.example",
        "--base-path /x",
    ):
        assert part in exec_line
    assert "Environment=" not in text.replace("EnvironmentFile=", "")
    assert TOKEN not in text and LLM not in text
    assert "CODER_API_TOKEN=" not in text and "LITELLM_API_KEY" not in text
    assert TOKEN not in cli.render_systemd_unit(cfg) and LLM not in cli.render_systemd_unit(cfg)
    minimal = cli.render_fleet_systemd_unit(
        replace(DashboardConfig(), fleet_mode=True), env_file="/e"
    )
    assert "EnvironmentFile=-/e" in minimal and "--coder-url" not in minimal
    assert "--allowed-hosts" not in minimal


def test_tailscale_instructions() -> None:
    text = cli.format_tailscale_serve_instructions(_fleet_cfg())
    assert "tailscale serve --bg --https=8443 http://127.0.0.1:8375" in text
    assert "9443" in cli.format_tailscale_serve_instructions(_fleet_cfg(), https_port=9443)
    assert TOKEN not in text and LLM not in text


def test_install_fleet_unit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(cli.shutil, "which", lambda _n: "/bin/systemctl")
    path = cli.install_fleet_systemd_unit(
        _fleet_cfg(),
        unit_dir=tmp_path / "u",
        python_executable="/py",
        runner=lambda *a, **k: calls.append(a),
    )
    assert path == tmp_path / "u" / "factory-fleet-dashboard.service"
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert "--fleet" in path.read_text() and TOKEN not in path.read_text()
    assert [p.name for p in path.parent.iterdir()] == [path.name]
    assert calls[0][0] == ["systemctl", "--user", "daemon-reload"]


@pytest.mark.parametrize(
    "name",
    [
        "x",
        "../x.service",
        "a/b.service",
        ".service",
        "fleet east.service",
        "@east.service",
        "x" * 248 + ".service",
    ],
)
def test_install_fleet_rejects_bad_names(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError, match="invalid systemd unit name"):
        cli.install_fleet_systemd_unit(_fleet_cfg(), unit_dir=tmp_path, unit_name=name)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "name", [r"fleet\x20east.service", "fleet@east.service", "x" * 247 + ".service"]
)
def test_install_fleet_accepts_valid_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setattr(cli.shutil, "which", lambda _n: None)
    path = cli.install_fleet_systemd_unit(_fleet_cfg(), unit_dir=tmp_path, unit_name=name)
    assert path.name == name and path.is_file()


def test_main_print_fleet_unit(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--print-fleet-systemd-unit"], env={"CODER_API_TOKEN": TOKEN}) == 0
    out = capsys.readouterr().out
    assert "--fleet" in out and "--port 8375" in out and TOKEN not in out


@pytest.mark.parametrize(
    "flags",
    [
        ["--fleet", "--dry-run"],
        ["--fleet"],
        ["--print-fleet-systemd-unit"],
        ["--install-fleet-systemd"],
    ],
)
@pytest.mark.parametrize("from_env", [True, False])
def test_main_rejects_credential_bearing_coder_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    from_env: bool,
) -> None:
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda _c: tmp_path))
    monkeypatch.setattr(cli.shutil, "which", lambda _n: None)
    monkeypatch.setattr(
        cli, "create_fleet_server", lambda _c, **_k: pytest.fail("fleet server started")
    )
    url = f"https://user:{TOKEN}@coder.example"
    argv = flags if from_env else [*flags, "--coder-url", url]
    env = {"CODER_URL": url} if from_env else {}
    with pytest.raises(SystemExit) as exc:
        cli.main(argv, env=env)
    assert exc.value.code == 2
    result = capsys.readouterr()
    assert result.out == ""
    assert "invalid Coder URL" in result.err
    assert TOKEN not in result.err
    assert list(tmp_path.iterdir()) == []


def test_single_dry_run_rejects_explicit_credential_bearing_url(
    capsys: pytest.CaptureFixture[str],
) -> None:
    url = f"https://user:{TOKEN}@coder.example"
    with pytest.raises(SystemExit) as exc:
        cli.main(["--dry-run", "--coder-url", url], env={})
    assert exc.value.code == 2
    result = capsys.readouterr()
    assert result.out == ""
    assert "invalid Coder URL" in result.err
    assert TOKEN not in result.err


def test_render_fleet_unit_rejects_credential_bearing_coder_url() -> None:
    config = replace(_fleet_cfg(), coder_url=f"https://user:{TOKEN}@coder.example")
    with pytest.raises(ValueError, match="invalid Coder URL") as exc:
        cli.render_fleet_systemd_unit(config)
    assert TOKEN not in str(exc.value)


def test_main_install_fleet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda _c: tmp_path))
    monkeypatch.setattr(cli.shutil, "which", lambda _n: None)
    flags = ["--install-fleet-systemd", "--max-sse-clients", "1", "--sse-poll-interval-s", "0.25"]
    assert cli.main(flags, env={"LITELLM_API_KEY": LLM}) == 0
    out = capsys.readouterr().out
    unit = tmp_path / ".config/systemd/user/factory-fleet-dashboard.service"
    assert str(unit) in out and "tailscale serve" in out and LLM not in out
    command = next(line for line in unit.read_text().splitlines() if line.startswith("ExecStart="))
    argv = shlex.split(command.removeprefix("ExecStart="))
    assert argv[:3] == [sys.executable, "-m", "factory_dashboard"]
    restored = cli.resolve_config(_args(*argv[3:]), {})
    assert restored.fleet_mode
    assert (restored.max_sse_clients, restored.sse_poll_interval_s) == (1, 0.25)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--install-fleet-systemd", "--fleet-unit-name", "../evil"], env={})
    assert exc.value.code == 2


def test_tailscale_reinstall_allows_advertised_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda _c: tmp_path))
    monkeypatch.setattr(cli.shutil, "which", lambda _n: None)
    flags = ["--install-fleet-systemd"]
    host = "fleet.example-tailnet.ts.net"
    unit = tmp_path / ".config/systemd/user/factory-fleet-dashboard.service"

    def check_host() -> tuple[int | None, str, str]:
        command = next(
            line for line in unit.read_text().splitlines() if line.startswith("ExecStart=")
        )
        argv = shlex.split(command.removeprefix("ExecStart="))
        config = cli.resolve_config(_args(*argv[3:]), {})
        return validate_host_headers([f"{host}:8443"], build_security_policy(config))

    assert cli.main(flags, env={}) == 0
    instructions = capsys.readouterr().out
    assert check_host()[:2] == (421, "host_not_allowed")
    option = next(line.strip() for line in instructions.splitlines() if "--allowed-hosts " in line)
    assert option == "--allowed-hosts '<tailnet-dns-name>'"
    assert cli.main([*flags, *shlex.split(option.replace("<tailnet-dns-name>", host))], env={}) == 0
    assert check_host() == (None, host, "")


def test_main_install_fleet_reload_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(*_a: Any, **_k: Any) -> None:
        raise cli.SystemdReloadError("reload failed")

    monkeypatch.setattr(cli, "install_fleet_systemd_unit", fail)
    assert cli.main(["--install-fleet-systemd"], env={}) == 1
    assert "reload failed" in capsys.readouterr().err


def test_main_dispatches_to_fleet_server(monkeypatch: pytest.MonkeyPatch) -> None:
    server = FakeServer()
    seen: list[DashboardConfig] = []
    apps: list[Any] = []

    def make(config: DashboardConfig, **kw: Any) -> FakeServer:
        seen.append(config)
        apps.append(kw["app"])
        return server

    monkeypatch.setattr(cli, "create_fleet_server", make)
    monkeypatch.setattr(cli, "create_server", lambda _c, **_k: pytest.fail("single server used"))
    monkeypatch.setattr(
        cli.signal, "signal", lambda sig, handler: server.handlers.__setitem__(sig, handler)
    )
    flags = ["--fleet", "--coder-url", "https://coder.example/coder/"]
    assert cli.main(flags, env={"CODER_URL": "https://ignored.example"}) == 0
    assert seen[0].fleet_mode and seen[0].port == 8375
    assert seen[0].coder_url == "https://coder.example/coder"
    assert server.shutdown_called and server.closed


def test_infer_symlinked_state_dir_rejected(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "drain-status.json").write_text('{"repo_slug": "evil/dir"}')
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    assert cli.infer_repo_slug(link, tmp_path, runner=_git("")) == ""


def test_explicit_empty_repo_slug_disables_inference(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "infer_repo_slug", lambda *_a: pytest.fail("unexpected inference"))
    assert (
        cli.resolve_config(
            _args("--repo-slug", ""), {"FACTORY_DASHBOARD_REPO_SLUG": "a/b"}
        ).repo_slug
        == ""
    )
    assert cli.resolve_config(_args(), {"FACTORY_DASHBOARD_REPO_SLUG": ""}).repo_slug == ""


def test_fleet_unit_persists_supervisor_toml() -> None:
    args = _args("--fleet", "--supervisor-toml", "/srv/fleet/supervisor.toml")
    cfg = cli.resolve_config(args, {})
    unit = cli.render_fleet_systemd_unit(cfg, python_executable="python3")
    assert "--supervisor-toml /srv/fleet/supervisor.toml" in unit


def _ns(argv: list[str]) -> Any:
    return cli.build_parser().parse_args(argv)


def test_telemetry_defaults_and_env_precedence() -> None:
    assert cli.resolve_telemetry_settings(_ns([]), {}) == cli.TelemetrySettings()
    env = {
        "FACTORY_DASHBOARD_DISK_WARN_PCT": "70",
        "FACTORY_DASHBOARD_HISTORY_MAX_SAMPLES": "50",
        "FACTORY_DASHBOARD_ANALYTICS_CACHE_TTL_S": "3.5",
    }
    got = cli.resolve_telemetry_settings(_ns([]), env)
    assert (got.disk_warn_pct, got.history_max_samples, got.analytics_cache_ttl_s) == (
        70.0,
        50,
        3.5,
    )
    got = cli.resolve_telemetry_settings(
        _ns(
            [
                "--disk-warn-pct",
                "90",
                "--history-max-samples",
                "10",
                "--analytics-cache-ttl-s",
                "0",
                "--no-host-telemetry",
            ]
        ),
        env,
    )
    assert (got.disk_warn_pct, got.history_max_samples, got.analytics_cache_ttl_s) == (
        90.0,
        10,
        0.0,
    )
    assert got.host_telemetry is False


@pytest.mark.parametrize(
    "argv",
    [
        ["--disk-warn-pct", "0"],
        ["--disk-warn-pct", "101"],
        ["--disk-warn-pct", "nan"],
        ["--disk-warn-pct", "abc"],
        ["--history-max-samples", "0"],
        ["--history-max-samples", "1.5"],
        ["--history-max-samples", "999999999"],
        ["--analytics-cache-ttl-s", "-1"],
        ["--analytics-cache-ttl-s", "inf"],
    ],
)
def test_telemetry_validation_exits(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main([*argv, "--dry-run"], env={})
    assert "--" in capsys.readouterr().err


def test_dry_run_includes_telemetry(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--dry-run", "--disk-warn-pct", "80"], env={}) == 0
    assert json.loads(capsys.readouterr().out)["telemetry"]["disk_warn_pct"] == 80.0


def test_units_render_telemetry_flags() -> None:
    settings = cli.TelemetrySettings(70.0, 20, 2.0, host_telemetry=False)
    config = DashboardConfig(coder_url="https://coder.example/")
    single = cli.render_systemd_unit(config, settings=settings)
    fleet = cli.render_fleet_systemd_unit(config, settings=settings)
    for text in (single, fleet):
        assert "--disk-warn-pct=70.0" in text
        assert "--history-max-samples=20" in text
        assert "--analytics-cache-ttl-s=2.0" in text
    assert "--no-host-telemetry" in fleet
    assert "--no-host-telemetry" not in single
    assert "--no-host-telemetry" not in cli.render_fleet_systemd_unit(config)
    assert "--disk-warn-pct=85.0" in cli.render_systemd_unit(config)


def test_install_units_pass_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.shutil, "which", lambda _n: None)
    settings = cli.TelemetrySettings(60.0, 5, 1.0)
    config = DashboardConfig(coder_url="https://coder.example/")
    path = cli.install_systemd_unit(config, unit_dir=tmp_path, settings=settings)
    assert "--disk-warn-pct=60.0" in path.read_text()
    path = cli.install_fleet_systemd_unit(config, unit_dir=tmp_path, settings=settings)
    assert "--history-max-samples=5" in path.read_text()


def test_build_apps_wire_settings(tmp_path: Path) -> None:
    settings = cli.TelemetrySettings(60.0, 5, 1.0)
    config = DashboardConfig(state_dir=tmp_path, repo_dir=tmp_path)
    app = cli.build_dashboard_app(config, settings)
    try:
        assert app.analytics_engine._ttl == 1.0
        assert app.telemetry_service._sampler._warn_pct == 60.0
    finally:
        app.shutdown_event.set()
    fleet = cli.build_fleet_app(config, settings)
    assert fleet.host_sampler is not None and fleet.host_sampler._warn_pct == 60.0
    off = cli.build_fleet_app(config, cli.TelemetrySettings(host_telemetry=False))
    assert off.host_sampler is None


def test_fleet_github_and_cost_options_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    token = "github_pat_secret_fixture"
    token_file = Path("private github token")
    token_file.write_text(token)
    token_file.chmod(0o600)
    env = {
        "FACTORY_DASHBOARD_GITHUB_TOKEN_FILE": str(token_file),
        "FACTORY_DASHBOARD_HUMAN_HOURLY_RATE": "175.50",
        "FACTORY_DASHBOARD_HOST_MONTHLY_COST_USD": "725.25",
        "HOST_MONTHLY_COST_USD": "999.0",
        "GITHUB_TOKEN": token,
    }
    defaults = cli.resolve_config(_args("--fleet"), {})
    assert defaults.github_token_file is None
    assert defaults.human_hourly_rate_usd == 150.0
    assert defaults.host_monthly_cost_usd == 0.0

    config = cli.resolve_config(_args("--fleet", "--repo-slug", "owner/repo"), env)
    assert config.github_token_file == token_file
    assert config.human_hourly_rate_usd == 175.5
    assert config.host_monthly_cost_usd == 725.25
    flags = [
        "--fleet",
        "--github-token-file",
        "/other/token",
        "--human-hourly-rate",
        "140",
        "--host-monthly-cost-usd",
        "0",
    ]
    override = cli.resolve_config(_args(*flags), env)
    assert override.github_token_file == Path("/other/token")
    assert override.human_hourly_rate_usd == 140.0 and override.host_monthly_cost_usd == 0.0

    text = cli.render_fleet_systemd_unit(config, python_executable="/python")
    assert token not in text
    command = next(
        line.removeprefix("ExecStart=")
        for line in text.splitlines()
        if line.startswith("ExecStart=")
    )
    service = cli.resolve_config(_args(*shlex.split(command)[3:]), {})
    assert service.github_token_file == token_file.absolute()
    assert service.human_hourly_rate_usd == config.human_hourly_rate_usd
    assert service.host_monthly_cost_usd == config.host_monthly_cost_usd
    assert service.repo_slug == config.repo_slug

    assert cli.main(["--fleet", "--dry-run"], env=env) == 0
    dry_run = capsys.readouterr().out
    assert token not in dry_run
    assert json.loads(dry_run)["config"]["github_token_file"] == str(token_file)


@pytest.mark.parametrize("explicit", [False, True])
def test_print_fleet_unit_costs_allow_service_environment_unless_explicit(
    capsys: pytest.CaptureFixture[str], explicit: bool
) -> None:
    args = ["--print-fleet-systemd-unit"]
    if explicit:
        args += ["--human-hourly-rate", "150", "--host-monthly-cost-usd", "0"]
    assert cli.main(args, env={}) == 0
    unit = capsys.readouterr().out
    assert f"EnvironmentFile=-{cli.DEFAULT_FLEET_ENV_FILE}" in unit
    command = next(line for line in unit.splitlines() if line.startswith("ExecStart="))
    assert ("--human-hourly-rate" in command) is explicit
    assert ("--host-monthly-cost-usd" in command) is explicit
    service_config = cli.resolve_config(
        _args(*shlex.split(command)[3:]),
        {
            "FACTORY_DASHBOARD_HUMAN_HOURLY_RATE": "175.5",
            "FACTORY_DASHBOARD_HOST_MONTHLY_COST_USD": "725.25",
        },
    )
    costs = (service_config.human_hourly_rate_usd, service_config.host_monthly_cost_usd)
    assert costs == ((150.0, 0.0) if explicit else (175.5, 725.25))


@pytest.mark.parametrize("option", ["--human-hourly-rate", "--host-monthly-cost-usd"])
@pytest.mark.parametrize("value", ["nan", "inf", "-1", "bad"])
def test_cost_options_require_finite_nonnegative_values(option: str, value: str) -> None:
    with pytest.raises(ValueError, match=r"human hourly rate|host monthly cost"):
        cli.resolve_config(_args("--fleet", option, value), {})


def test_single_workspace_unit_preserves_explicit_human_rate() -> None:
    config = cli.resolve_config(_args("--human-hourly-rate", "90"), {})
    unit = cli.render_systemd_unit(config, python_executable="/python")
    assert "--human-hourly-rate 90.0" in unit


def test_single_workspace_unit_keeps_unset_host_cost_unobserved() -> None:
    config = cli.resolve_config(_args(), {})
    assert config.host_monthly_cost_usd is None
    assert "--host-monthly-cost-usd" not in cli.render_systemd_unit(
        config, python_executable="/python"
    )


def test_fleet_startup_rejects_an_insecure_github_token_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    token = "github_pat_secret_fixture"
    token_file = tmp_path / token
    token_file.write_text(token)
    token_file.chmod(0o644)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--fleet", "--github-token-file", str(token_file)], env={})
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "private regular file" in error
    assert token not in error


def test_fleet_starts_one_collector_and_tracks_repositories_after_sleep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from threading import Event
    from types import SimpleNamespace

    token_file = tmp_path / "github-token"
    token_file.write_text("github_pat_shared")
    token_file.chmod(0o600)
    started = Event()
    apps: list[Any] = []
    tracked: list[list[str]] = []
    stop_events: list[Event] = []
    repos = [
        SimpleNamespace(repo_slug="owner/observed-repo"),
        SimpleNamespace(repo_slug="owner/observed-repo"),
        SimpleNamespace(repo_slug=""),
    ]

    class Server(FakeServer):
        def serve_forever(self) -> None:
            assert started.wait(2)
            super().serve_forever()

    server = Server()

    def run(_collector: Any, repositories: Any, stop: Event) -> None:
        stop_events.append(stop)
        tracked.append(repositories())
        repos.clear()
        tracked.append(repositories())
        started.set()

    def make(_config: DashboardConfig, **kwargs: Any) -> Server:
        app = kwargs["app"]
        apps.append(app)
        monkeypatch.setattr(
            app.aggregator, "get_overview", lambda: SimpleNamespace(workspaces=repos)
        )
        return server

    monkeypatch.setattr(cli.FleetGitHubCollector, "run", run)
    monkeypatch.setattr(cli, "create_fleet_server", make)
    monkeypatch.setattr(
        cli.signal, "signal", lambda sig, handler: server.handlers.__setitem__(sig, handler)
    )
    assert (
        cli.main(
            ["--fleet", "--repo-slug", "owner/configured", "--github-token-file", str(token_file)],
            env={},
        )
        == 0
    )
    assert apps[0].aggregator.github_collector is apps[0].github_collector
    assert len(stop_events) == 1 and stop_events[0] is apps[0].shutdown_event
    assert stop_events[0].is_set()
    assert tracked == [["owner/configured", "owner/observed-repo"]] * 2
    assert server.closed


@pytest.mark.parametrize(
    "coverage",
    ["complete", "paged", "missing_page", "late_start", "wrong_key", "capped", "lifetime"],
)
def test_workspace_cli_app_exposes_drain_phase2_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, coverage: str
) -> None:
    import datetime as dt

    from factory_dashboard import fleet_aggregator as fleet
    from factory_dashboard.models import OutcomesSnapshot
    from factory_dashboard.outcomes_econ import DEFAULT_RUNSON_RATES

    now = dt.datetime.now(dt.UTC)
    day = dt.timedelta(days=1)
    key_hash = hashlib.sha256(LLM.encode()).hexdigest()
    calls = []

    def open_logs(request: Request, *, timeout: float) -> io.BytesIO:
        calls.append(request)
        url = urlsplit(request.full_url)
        query = parse_qs(url.query)
        assert url.path == "/spend/logs/v2"
        assert query["api_key"] == [key_hash]
        assert LLM not in request.full_url
        assert request.get_header("Authorization") == f"Bearer {LLM}"
        assert timeout > 0
        page = int(query["page"][0])
        page_size = int(query["page_size"][0])
        rows = [
            {
                "request_id": "old",
                "startTime": (now - 30 * day - dt.timedelta(hours=1)).isoformat(),
                "api_key": key_hash,
                "spend": 4,
            },
            {
                "request_id": "inside",
                "startTime": (now - day).isoformat(),
                "api_key": "other" if coverage == "wrong_key" else key_hash,
                "spend": 0.5,
            },
        ]
        if coverage == "late_start":
            rows.pop(0)
        if coverage in ("paged", "missing_page"):
            rows[1:1] = [
                {**rows[0], "request_id": f"old-{index}", "spend": 1}
                for index in range(page_size - 1)
            ]
        total = len(rows)
        rows = rows[(page - 1) * page_size : page * page_size]
        if coverage == "missing_page" and page == 2:
            rows = []
        payload = {
            "data": rows,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_is_capped": coverage == "capped",
        }
        if coverage == "lifetime":
            payload = {"info": {"spend": 0.5}}
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setenv("LITELLM_BASE_URL", "https://litellm.example")
    monkeypatch.setenv("LITELLM_API_KEY", LLM)
    monkeypatch.setattr("urllib.request.urlopen", open_logs)
    run = {
        "bead_id": "test-1",
        "ts_utc": now.isoformat(),
        "outcome": "merged",
        "wall_s": 10,
        "exact_cost_usd": 0.5,
        "phase_timings_s": {"build": 7},
        "promotion_source": "builder",
    }
    (tmp_path / "drain-runs.jsonl").write_text(json.dumps(run) + "\n")
    data = OutcomesSnapshot(generated_utc=now.isoformat()).to_dict()
    data["economics"] = {}
    monkeypatch.setattr(cli.DashboardApp, "_build_outcomes", lambda self, stamp: data)
    config = DashboardConfig(state_dir=tmp_path, repo_slug="owner/repo")
    app = cli.build_dashboard_app(config, cli.TelemetrySettings())
    result = app.get_outcomes()
    assert result["repo_slug"] == "owner/repo"
    evidence = result["economics"]["phase2_evidence"]
    assert evidence["attempts"][0]["phase_timings_s"] == {"build": 7}
    assert len(calls) == (2 if coverage in ("paged", "missing_page") else 1)
    aggregate = fleet._aggregate_outcomes([("ws", "available", result)])
    fleet._apply_phase2(
        aggregate, {"ws": result}, [], {"ws": "owner/repo"}, dict(DEFAULT_RUNSON_RATES), now, 150
    )
    if coverage in ("complete", "paged"):
        assert evidence["litellm_spend"] == {
            "complete": True,
            "start_utc": evidence["start_utc"],
            "end_utc": evidence["end_utc"],
            "spend_usd": 0.5,
        }
        assert aggregate["economics"]["litellm_reconciliation_ok"] is True
        assert LLM not in json.dumps(evidence) and key_hash not in json.dumps(evidence)
    else:
        assert "litellm_spend" not in evidence
        assert aggregate["economics"]["litellm_reconciliation_ok"] is None


def test_fleet_outcomes_db_config_flag_env_and_unit_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    db = Path("fleet outcomes.sqlite3")
    env = {"FACTORY_DASHBOARD_OUTCOMES_DB": str(db)}
    assert cli.resolve_config(_args("--fleet"), {}).outcomes_db_path is None
    assert cli.resolve_config(_args("--repo-slug", "owner/repo"), env).outcomes_db_path is None
    config = cli.resolve_config(_args("--fleet"), env)
    assert config.outcomes_db_path == db
    assert cli.resolve_config(
        _args("--fleet", "--outcomes-db", "/override/db"), env
    ).outcomes_db_path == Path("/override/db")
    assert cli.main(["--fleet", "--dry-run"], env=env) == 0
    assert json.loads(capsys.readouterr().out)["config"]["outcomes_db_path"] == str(db)
    assert not db.exists()

    unit = cli.render_fleet_systemd_unit(config, python_executable="/python")
    command = next(
        line.removeprefix("ExecStart=")
        for line in unit.splitlines()
        if line.startswith("ExecStart=")
    )
    restored = cli.resolve_config(_args(*shlex.split(command)[3:]), {})
    assert restored.outcomes_db_path == db.absolute()


def test_fleet_outcomes_db_is_passed_to_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "fleet.db"
    server = FakeServer()

    def make(config: DashboardConfig, *, app: cli.FleetApp) -> FakeServer:
        assert config.outcomes_db_path == db
        assert app.outcome_store is not None and app.outcome_store.path == db
        assert app.capacity_sampler is not None
        return server

    monkeypatch.setattr(cli, "create_fleet_server", make)
    monkeypatch.setattr(
        cli.signal, "signal", lambda sig, handler: server.handlers.__setitem__(sig, handler)
    )
    assert cli.main(["--fleet", "--outcomes-db", str(db)], env={}) == 0
    assert db.exists() and server.closed


def test_fleet_outcomes_db_startup_reports_unsafe_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "warehouse.sqlite3"
    db.symlink_to(tmp_path / "target")
    with pytest.raises(SystemExit) as exc:
        cli.main(["--fleet", "--outcomes-db", str(db)], env={})
    assert exc.value.code == 2
    assert "unsafe Fleet outcomes database" in capsys.readouterr().err
