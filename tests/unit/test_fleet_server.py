"""Offline HTTP integration tests for the fleet dashboard."""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import replace
from http import HTTPStatus
from http.client import HTTPConnection, HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import SimpleQueue
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from factory_dashboard import __version__, fleet_server
from factory_dashboard.fleet_aggregator import _aggregate_outcomes
from factory_dashboard.fleet_github import (
    FleetGitHubCollector,
    GitHubActionRun,
    GitHubPullRequest,
    GitHubRepoSnapshot,
)
from factory_dashboard.fleet_proxy import FleetProxy
from factory_dashboard.fleet_server import FleetApp, FleetDashboardServer, create_fleet_server
from factory_dashboard.fleet_store import OUTCOME_RETENTION, FleetOutcomeStore, FleetSample
from factory_dashboard.log_stream import SSE_KEEPALIVE
from factory_dashboard.models import (
    FLEET_SCHEMA_VERSION,
    DashboardConfig,
    FleetOverviewSnapshot,
    FleetWorkspaceSummary,
    OutcomesSnapshot,
)
from factory_dashboard.security import SECURITY_HEADERS

_CODER_TOKEN = "coder-credential-sentinel"
_FILE_TOKEN = "coder-file-credential-sentinel"
_LITELLM_KEY = "litellm-credential-sentinel"
_EXTERNAL = "coder.example.test"
_PREFIX = "/@operator/fleet/apps/factory-dashboard"
_LOG_STREAM = "/api/fleet/alpha/logs/stream"
_EVENTS = "/api/fleet/events"
_OVERVIEW = "/api/fleet/overview"


class _Upstream(ThreadingHTTPServer):
    def __init__(self) -> None:
        self.calls: SimpleQueue[tuple[str, str | None, str | None]] = SimpleQueue()
        self.analytics: dict[str, object] = {}
        self.outcomes: dict[str, dict[str, object]] = {}
        self.snapshots: dict[str, dict[str, object]] = {}
        self.workspaces: list[dict[str, object]] = []
        self.drip_discovery = False
        self.release = threading.Event()
        self.waiting = threading.Event()
        self.disconnected = threading.Event()
        super().__init__(("127.0.0.1", 0), _WorkspaceHandler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"


class _WorkspaceHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        assert isinstance(self.server, _Upstream)
        upstream = self.server
        parts = urlsplit(self.path)
        if parts.path == "/api/v2/workspaces":
            if not upstream.drip_discovery:
                self._json({"workspaces": upstream.workspaces})
                return
            body = b'{"workspaces":[]}' + b" " * 48
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                for byte in body:
                    self.wfile.write(bytes([byte]))
                    upstream.waiting.set()
                    if upstream.release.wait(0.04):
                        break
            except ConnectionError:
                upstream.disconnected.set()
            return
        session = self.headers.get("Coder-Session-Token")
        credentials = f"{os.environ['CODER_API_TOKEN']} {session or ''} {_LITELLM_KEY}"
        upstream.calls.put((self.path, session, self.headers.get("Last-Event-ID")))
        if parts.path in upstream.outcomes:
            self._json(upstream.outcomes[parts.path])
        elif parts.path in upstream.snapshots:
            self._json(upstream.snapshots[parts.path])
        elif parts.path == "/slow/api/snapshot":
            upstream.waiting.set()
            with suppress(OSError):
                if self.connection.recv(1) == b"":
                    upstream.disconnected.set()
        elif parts.path == "/offline/api/snapshot":
            self._json({"detail": credentials}, status=503)
        elif parts.path == "/alpha/api/snapshot":
            self._json(
                {
                    "drain": {"state": "running"},
                    "workspace": {"repo_slug": credentials},
                    "analytics": upstream.analytics,
                }
            )
        elif parts.path == "/alpha/api/reviews/missing-1":
            self._json({"detail": credentials}, status=404)
        elif parts.path == "/alpha/api/logs/stream":
            mode = parse_qs(parts.query).get("level", [""])[0]
            if mode == "redirect":
                self.send_response(302)
                self.send_header("Location", f"{upstream.url}/unexpected?session={_CODER_TOKEN}")
                self.end_headers()
                self.wfile.write(credentials.encode())
            elif mode == "missing":
                self._json({"detail": credentials}, status=404)
            elif mode == "error":
                self._json({"detail": credentials}, status=500)
            elif mode == "timeout":
                upstream.waiting.set()
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Set-Cookie", _CODER_TOKEN)
                self.end_headers()
                self.wfile.write(f"id: 10\nevent: log\ndata: {credentials}\n\n".encode())
                if mode != "quiet" and upstream.release.wait(timeout=5):
                    with suppress(ConnectionError):
                        if mode == "late-error":
                            self.wfile.write(b"event: log\ndata: \xff\n\n")
                        else:
                            self.wfile.write(b"id: 11\nevent: log\ndata: second\n\n")
            if mode in ("quiet", "timeout"):
                self.connection.settimeout(5)
                with suppress(OSError):
                    if self.connection.recv(1) == b"":
                        upstream.disconnected.set()
        else:
            self._json({"path": self.path, "echo": credentials})

    def _json(self, data: object, *, status: int = 200) -> None:
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", f"session={_CODER_TOKEN}")
        self.send_header("Authorization", f"Bearer {_LITELLM_KEY}")
        self.send_header("Coder-Session-Token", _CODER_TOKEN)
        self.send_header("Connection", "X-Hop-Only")
        self.send_header("X-Hop-Only", "upstream connection metadata")
        self.send_header("X-Upstream", "workspace")
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def _running[Server: ThreadingHTTPServer](server: Server) -> Iterator[Server]:
    with server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=2)
            assert not thread.is_alive()


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Upstream]:
    monkeypatch.setenv("CODER_API_TOKEN", _CODER_TOKEN)
    monkeypatch.setenv("LITELLM_API_KEY", _LITELLM_KEY)
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    with _running(_Upstream()) as server:
        try:
            yield server
        finally:
            server.release.set()


@pytest.fixture
def config(upstream: _Upstream, tmp_path: Path) -> DashboardConfig:
    targets = tmp_path / "targets.json"
    targets.write_text(
        json.dumps(
            [
                {"slug": "alpha", "api_base_url": f"{upstream.url}/alpha"},
                {"slug": "offline", "api_base_url": f"{upstream.url}/offline"},
            ]
        ),
        encoding="utf-8",
    )
    return DashboardConfig(
        port=0,
        fleet_mode=True,
        coder_url=upstream.url,
        fleet_targets_file=targets,
        allowed_hosts=(_EXTERNAL,),
        base_path="/configured",
        supervisor_toml=tmp_path / "unused.toml",
        sse_poll_interval_s=0.02,
        max_sse_clients=1,
    )


@pytest.fixture
def fleet(config: DashboardConfig) -> Iterator[FleetDashboardServer]:
    with _running(create_fleet_server(config)) as server:
        yield server


@contextmanager
def _response(
    server: FleetDashboardServer,
    path: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
) -> Iterator[HTTPResponse]:
    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
    try:
        connection.request(method, path, headers=headers or {})
        with connection.getresponse() as response:
            for name, value in SECURITY_HEADERS.items():
                assert response.getheader(name) == value
            assert response.getheader("Connection") == "close"
            yield response
    finally:
        connection.close()


def _request(
    server: FleetDashboardServer,
    path: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
) -> tuple[HTTPResponse, bytes]:
    with _response(server, path, method=method, headers=headers) as response:
        return response, response.read()


def _raw(server: FleetDashboardServer, request: bytes) -> tuple[bytes, bytes]:
    with socket.create_connection(("127.0.0.1", server.server_port), timeout=2) as connection:
        connection.sendall(request)
        with connection.makefile("rb") as stream:
            headers, separator, body = stream.read().partition(b"\r\n\r\n")
    assert separator
    for name, value in SECURITY_HEADERS.items():
        assert f"\r\n{name}: {value}".encode() in headers
    return headers, body


def _assert_no_credentials(body: bytes) -> None:
    for token in (_CODER_TOKEN, _FILE_TOKEN, _LITELLM_KEY):
        assert token.encode() not in body


def _assert_problem(response: HTTPResponse, body: bytes, status: int, kind: str) -> None:
    assert response.status == status
    assert response.getheader("Content-Type") == "application/problem+json"
    assert response.getheader("Content-Length") == str(len(body))
    problem = json.loads(body)
    assert problem["status"] == status
    assert problem["type"] == kind
    assert problem["title"] == HTTPStatus(status).phrase
    assert problem["detail"]
    _assert_no_credentials(body)


def _assert_sse(response: HTTPResponse) -> None:
    assert response.status == 200
    assert response.getheader("Content-Type") == "text/event-stream"
    assert response.getheader("Cache-Control") == "no-cache"
    assert response.getheader("X-Accel-Buffering") == "no"
    assert response.getheader("Content-Length") is None


def _frame(response: HTTPResponse) -> bytes:
    lines: list[bytes] = []
    for line in response:
        if line == b"\n":
            return b"".join(lines) + line
        lines.append(line)
    pytest.fail("Connection closed before a complete SSE frame")


def test_bundled_ui_health_and_base_path(fleet: FleetDashboardServer) -> None:
    response, body = _request(fleet, "/", headers={"X-Forwarded-Prefix": _PREFIX})
    assert response.status == 200
    assert response.getheader("Content-Type") == "text/html; charset=utf-8"
    assert b'window.__BASE_PATH__ = ""' in body
    assert b"./static/fleet.js" in body

    external = {"Host": _EXTERNAL, "X-Forwarded-Prefix": _PREFIX}
    for path in ("/", f"{_PREFIX}/"):
        response, body = _request(fleet, path, headers=external)
        assert response.status == 200
        assert f'window.__BASE_PATH__ = "{_PREFIX}"'.encode() in body
        assert b"{{BASE_PATH}}" not in body
    response, body = _request(fleet, f"{_PREFIX}/static/fleet.js", headers=external)
    assert response.status == 200
    assert "javascript" in response.getheader("Content-Type", "")
    assert b"EventSource" in body

    response, body = _request(fleet, f"{_PREFIX}?view=logs&ws=alpha", headers=external)
    assert response.status == 307
    assert response.getheader("Location") == f"{_PREFIX}/?view=logs&ws=alpha"
    assert body == b""
    response, body = _request(fleet, f"{_PREFIX}/api/health", headers=external)
    assert response.status == 200
    assert json.loads(body) == {
        "ok": True,
        "mode": "fleet",
        "version": __version__,
        "schema_version": FLEET_SCHEMA_VERSION,
    }


def test_static_fallback_and_only_flat_regular_files(
    config: DashboardConfig, tmp_path: Path
) -> None:
    static = tmp_path / "static"
    static.mkdir()
    asset = static / "asset.unknown_extent"
    asset.write_bytes(b"\x00\xff")
    (static / "fleet.html").symlink_to(asset)
    (static / "link").symlink_to(asset)
    (static / "nested").mkdir()
    os.mkfifo(static / "pipe")
    app = FleetApp(config, static_dir=static)
    with _running(create_fleet_server(config, app=app)) as server:
        response, body = _request(server, "/", headers={"Host": _EXTERNAL})
        assert response.status == 200
        assert b'name="color-scheme" content="dark"' in body
        assert b'href="/configured/api/fleet/overview"' in body
        response, body = _request(server, f"/static/{asset.name}")
        assert response.status == 200
        assert response.getheader("Content-Type") == "application/octet-stream"
        assert body == asset.read_bytes()
        for name in ("", ".", "..", "nested", "link", "pipe", "%2e%2e%2fsecret", "asset%00"):
            _assert_problem(*_request(server, f"/static/{name}"), 404, "not_found")


def test_overview_and_events_have_mixed_targets_and_redact_secrets(
    config: DashboardConfig, tmp_path: Path, upstream: _Upstream
) -> None:
    token_file = tmp_path / "token"
    token_file.write_text(_FILE_TOKEN, encoding="utf-8")
    token_file.chmod(0o600)
    with _running(create_fleet_server(replace(config, coder_token_file=token_file))) as server:
        response, body = _request(server, _OVERVIEW)
        assert response.status == 200
        assert response.getheader("Content-Type") == "application/json"
        _assert_no_credentials(body)
        data = json.loads(body)
        assert data["schema_version"] == FLEET_SCHEMA_VERSION
        assert data["discovery_source"] == "static"
        assert data["aggregates"]["total_factories"] == 2
        workspaces = {workspace["slug"]: workspace for workspace in data["workspaces"]}
        assert workspaces["alpha"]["reachable"] is True
        assert workspaces["offline"]["reachable"] is False
        assert workspaces["offline"]["status"] == "unavailable"
        assert {upstream.calls.get(timeout=1)[1] for _ in range(2)} == {_FILE_TOKEN}

        with _response(server, _EVENTS) as stream:
            _assert_sse(stream)
            frame = _frame(stream)
            _assert_no_credentials(frame)
            event, payload, _ = frame.splitlines()
            assert event == b"event: fleet"
            assert json.loads(payload.removeprefix(b"data: ")) == data
            assert _frame(stream) == SSE_KEEPALIVE
            for path in (_EVENTS, _LOG_STREAM):
                _assert_problem(*_request(server, path), 503, "sse_unavailable")
            assert upstream.calls.empty()


def test_overview_and_events_redact_rejected_environment_token(
    fleet: FleetDashboardServer, upstream: _Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel = "rejected-coder-credential-sentinel"
    monkeypatch.setenv("CODER_API_TOKEN", f"{sentinel}\n")
    assert fleet.app.discovery.get_token() == ""

    response, body = _request(fleet, _OVERVIEW)
    assert response.status == 200
    assert sentinel.encode() not in body
    data = json.loads(body)
    assert data["discovery_source"] == "static"
    assert any(workspace["reachable"] for workspace in data["workspaces"])
    assert [upstream.calls.get(timeout=1)[1] for _ in range(2)] == [None, None]

    with _response(fleet, _EVENTS) as stream:
        _assert_sse(stream)
        frame = _frame(stream)
        assert sentinel.encode() not in frame
        assert json.loads(frame.splitlines()[1].removeprefix(b"data: ")) == data


def test_dedup_ignores_poll_timestamps_and_emits_changes(
    fleet: FleetDashboardServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    space = FleetWorkspaceSummary(slug="alpha", generated_utc="first", checked_utc="first")
    first = FleetOverviewSnapshot(generated_utc="first", workspaces=(space,))
    later = replace(first, generated_utc="later", workspaces=(replace(space, checked_utc="later"),))
    regenerated = replace(later, workspaces=(replace(later.workspaces[0], generated_utc="later"),))
    changed = replace(
        regenerated, workspaces=(replace(regenerated.workspaces[0], active_builders=2),)
    )
    snapshots = iter((first, later, regenerated, changed))
    monkeypatch.setattr(fleet.app.aggregator, "get_overview", lambda: next(snapshots, changed))
    with _response(fleet, _EVENTS) as stream:
        assert b'"active_builders":0' in _frame(stream)
        assert _frame(stream) == SSE_KEEPALIVE
        assert _frame(stream) == SSE_KEEPALIVE
        assert b'"active_builders":2' in _frame(stream)


@pytest.mark.parametrize(
    ("path", "upstream_path"),
    [
        ("snapshot?ignored=1", "/alpha/api/snapshot"),
        ("reviews", "/alpha/api/reviews"),
        ("reviews/fd-4k9", "/alpha/api/reviews/fd-4k9"),
        ("logs?lines=2&discard=1&level=INFO", "/alpha/api/logs?lines=2&level=INFO"),
    ],
)
def test_buffered_proxy(
    fleet: FleetDashboardServer, upstream: _Upstream, path: str, upstream_path: str
) -> None:
    response, body = _request(
        fleet, f"/api/fleet/alpha/{path}", headers={"Coder-Session-Token": "client-side-value"}
    )
    assert response.status == 200
    assert response.getheader("Content-Type") == "application/json"
    assert response.getheader("Content-Length") == str(len(body))
    assert response.getheader("X-Upstream") == "workspace"
    for name in ("Set-Cookie", "Authorization", "Coder-Session-Token", "X-Hop-Only"):
        assert response.getheader(name) is None
    _assert_no_credentials(str(response.getheaders()).encode() + body)
    assert upstream.calls.get(timeout=1) == (upstream_path, _CODER_TOKEN, None)


def test_head_and_options(fleet: FleetDashboardServer, upstream: _Upstream) -> None:
    path = "/api/fleet/alpha/reviews"
    _, get_body = _request(fleet, path)
    headers, body = _raw(fleet, f"HEAD {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
    assert headers.startswith(b"HTTP/1.1 200 OK\r\n")
    assert f"\r\nContent-Length: {len(get_body)}".encode() in headers
    assert body == b""

    headers, body = _raw(fleet, f"HEAD {_LOG_STREAM} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
    assert headers.startswith(b"HTTP/1.1 200 OK\r\n")
    assert b"\r\nContent-Type: text/event-stream" in headers
    assert body == b""
    assert [upstream.calls.get(timeout=1)[0] for _ in range(3)] == [
        "/alpha/api/reviews",
        "/alpha/api/reviews",
        "/alpha/api/logs/stream",
    ]
    response, body = _request(fleet, path, method="OPTIONS")
    assert response.status == 204
    assert response.getheader("Allow") == "GET, HEAD, OPTIONS"
    assert body == b""
    assert upstream.calls.empty()


def test_proxy_stream_is_unbuffered_and_shares_slots(
    fleet: FleetDashboardServer, upstream: _Upstream
) -> None:
    with _response(
        fleet, f"{_LOG_STREAM}?lines=1&cursor=9", headers={"Last-Event-ID": "9"}
    ) as stream:
        _assert_sse(stream)
        assert stream.getheader("Set-Cookie") is None
        first = _frame(stream)
        assert first.startswith(b"id: 10\nevent: log\n")
        _assert_no_credentials(first)
        assert upstream.calls.get(timeout=1) == (
            "/alpha/api/logs/stream?lines=1",
            _CODER_TOKEN,
            "9",
        )
        _assert_problem(*_request(fleet, _EVENTS), 503, "sse_unavailable")
        upstream.release.set()
        assert _frame(stream) == b"id: 11\nevent: log\ndata: second\n\n"
        assert stream.read() == b""
    with _response(fleet, _EVENTS) as stream:
        _assert_sse(stream)


@pytest.mark.parametrize(
    ("mode", "status", "kind"),
    [
        ("redirect", 502, "upstream_redirect_refused"),
        ("missing", 404, "upstream_not_found"),
        ("error", 502, "upstream_error"),
    ],
)
def test_stream_upstream_error_has_problem_status_before_body(
    fleet: FleetDashboardServer, upstream: _Upstream, mode: str, status: int, kind: str
) -> None:
    path = f"{_LOG_STREAM}?level={mode}"
    headers, body = _raw(fleet, f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
    assert headers.startswith(f"HTTP/1.1 {status} {HTTPStatus(status).phrase}\r\n".encode())
    assert b"\r\nContent-Type: application/problem+json" in headers
    assert b"\r\nLocation:" not in headers
    assert json.loads(body)["type"] == kind
    _assert_no_credentials(headers + body)
    assert upstream.calls.get(timeout=1)[0] == f"/alpha/api/logs/stream?level={mode}"
    assert upstream.calls.empty()
    with _response(fleet, _EVENTS) as stream:
        _assert_sse(stream)


def test_stream_preflight_timeout_returns_504(config: DashboardConfig, upstream: _Upstream) -> None:
    app = FleetApp(config)
    app.proxy = FleetProxy(lambda slug: app.discovery.get_target_map().get(slug), sse_timeout_s=0.1)
    with _running(create_fleet_server(config, app=app)) as server:
        _assert_problem(*_request(server, f"{_LOG_STREAM}?level=timeout"), 504, "upstream_timeout")
        assert upstream.waiting.is_set()


def test_proxy_error_after_first_frame_ends_response(
    fleet: FleetDashboardServer, upstream: _Upstream
) -> None:
    with _response(fleet, f"{_LOG_STREAM}?level=late-error") as stream:
        assert _frame(stream).startswith(b"id: 10\n")
        upstream.release.set()
        assert stream.read() == b""
    with _response(fleet, _EVENTS) as stream:
        _assert_sse(stream)


@pytest.mark.parametrize(
    ("path", "first_frame"),
    [(_EVENTS, b"event: fleet\n"), (f"{_LOG_STREAM}?level=quiet", b"id: 10\n")],
)
def test_disconnect_releases_sse_slot(
    fleet: FleetDashboardServer,
    upstream: _Upstream,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    first_frame: bytes,
) -> None:
    released = threading.Event()
    unregister = fleet.app._unregister_stream

    def record_release(connection: socket.socket) -> None:
        unregister(connection)
        released.set()

    monkeypatch.setattr(fleet.app, "_unregister_stream", record_release)
    with _response(fleet, path) as stream:
        assert _frame(stream).startswith(first_frame)
    assert released.wait(timeout=2)
    with _response(fleet, _EVENTS) as stream:
        _assert_sse(stream)
        assert not upstream.release.is_set()
    if path != _EVENTS:
        assert upstream.disconnected.wait(timeout=2)


def test_shutdown_closes_downstream_during_upstream_read(
    fleet: FleetDashboardServer, upstream: _Upstream
) -> None:
    with _response(fleet, _LOG_STREAM) as stream:
        assert _frame(stream).startswith(b"id: 10\n")
        fleet.shutdown()
        assert fleet.app.shutdown_event.is_set()
        assert stream.read() == b""
        assert not upstream.release.is_set()


@pytest.mark.parametrize("shutdown", [False, True], ids=["disconnect", "shutdown"])
def test_preflight_cancellation_closes_upstream_and_releases_slot(
    fleet: FleetDashboardServer,
    upstream: _Upstream,
    monkeypatch: pytest.MonkeyPatch,
    *,
    shutdown: bool,
) -> None:
    released = threading.Event()
    unregister = fleet.app._unregister_stream

    def record_release(connection: socket.socket) -> None:
        unregister(connection)
        released.set()

    monkeypatch.setattr(fleet.app, "_unregister_stream", record_release)
    with socket.create_connection(("127.0.0.1", fleet.server_port), timeout=2) as connection:
        connection.sendall(
            f"GET {_LOG_STREAM}?level=timeout HTTP/1.1\r\nHost: localhost\r\n\r\n".encode()
        )
        assert upstream.waiting.wait(timeout=2)
        if shutdown:
            fleet.shutdown()
            assert connection.recv(1) == b""

    assert released.wait(timeout=2)
    assert upstream.disconnected.wait(timeout=2)
    if not shutdown:
        with _response(fleet, _EVENTS) as stream:
            _assert_sse(stream)


def test_fixed_routes_win_over_valid_workspace_slugs(
    fleet: FleetDashboardServer, upstream: _Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = fleet.app.discovery.get_target_map()["alpha"]
    monkeypatch.setattr(
        fleet.app.discovery,
        "get_target_map",
        lambda: {slug: replace(target, slug=slug) for slug in ("overview", "events")},
    )
    for slug in ("overview", "events"):
        response, body = _request(fleet, f"/api/fleet/{slug}/reviews")
        assert response.status == 200
        assert json.loads(body)["path"] == "/alpha/api/reviews"
    response, body = _request(fleet, _OVERVIEW)
    assert response.status == 200
    assert json.loads(body)["schema_version"] == FLEET_SCHEMA_VERSION
    with _response(fleet, _EVENTS) as stream:
        _assert_sse(stream)
        assert _frame(stream).startswith(b"event: fleet\n")
    assert upstream.calls.qsize() == 4


@pytest.mark.parametrize(
    ("path", "status", "kind"),
    [
        ("/api/fleet/Invalid/snapshot", 400, "invalid_workspace_slug"),
        ("/api/fleet/alpha%2fother/snapshot", 400, "invalid_workspace_slug"),
        ("/api/fleet/alpha/reviews/!", 400, "invalid_bead_id"),
        ("/api/fleet/unknown/snapshot", 404, "workspace_not_found"),
        ("/api/fleet/alpha", 404, "not_found"),
        ("/api/fleet/alpha/telemetry", 404, "not_found"),
        ("/api/snapshot", 404, "not_found"),
    ],
)
def test_route_problems(fleet: FleetDashboardServer, path: str, status: int, kind: str) -> None:
    _assert_problem(*_request(fleet, path), status, kind)


def test_proxy_upstream_404_passes_through_scrubbed_json(fleet: FleetDashboardServer) -> None:
    response, body = _request(fleet, "/api/fleet/alpha/reviews/missing-1")
    assert response.status == 404
    assert response.getheader("Content-Type") == "application/json"
    assert "detail" in json.loads(body)
    _assert_no_credentials(body)


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "TRACE", "CONNECT", "OTHER"])
def test_methods_rejected_without_100_continue(fleet: FleetDashboardServer, method: str) -> None:
    request = f"{method} /api/health HTTP/1.1\r\nHost: localhost\r\nExpect: 100-continue\r\n\r\n"
    headers, body = _raw(fleet, request.encode())
    assert headers.startswith(b"HTTP/1.1 405 Method Not Allowed\r\n")
    assert b"\r\nAllow: GET, HEAD, OPTIONS" in headers
    assert b"\r\nContent-Type: application/problem+json" in headers
    assert json.loads(body)["type"] == "method_not_allowed"


def test_reject_disallowed_duplicate_and_malformed_host(fleet: FleetDashboardServer) -> None:
    _assert_problem(
        *_request(fleet, "/api/health", headers={"Host": _CODER_TOKEN}), 421, "host_not_allowed"
    )
    _assert_problem(*_request(fleet, "/api/health", headers={"Host": ""}), 421, "host_not_allowed")
    for extra, kind in (
        (b"Host: localhost\r\n", "duplicate_host"),
        (b"bad-line\r\n", "invalid_headers"),
    ):
        headers, body = _raw(
            fleet, b"GET /api/health HTTP/1.1\r\nHost: localhost\r\n" + extra + b"\r\n"
        )
        assert headers.startswith(b"HTTP/1.1 400 Bad Request\r\n")
        assert json.loads(body)["type"] == kind


def test_parser_error_has_security_headers_and_does_not_echo_request(
    fleet: FleetDashboardServer,
) -> None:
    headers, body = _raw(fleet, f"GET /api/health {_CODER_TOKEN}\r\n\r\n".encode())
    assert headers.startswith(b"HTTP/1.1 400 Bad Request\r\n")
    assert json.loads(body)["type"] == "invalid_request"
    _assert_no_credentials(headers + body)


def test_analytics_json_csv_and_errors(config: DashboardConfig, upstream: _Upstream) -> None:
    task_title = "  =SUM(1,2)\r\nTask title"
    epic_title = "＠release"
    upstream.analytics = {
        "available": True,
        "tasks_total": 3,
        "tasks_merged": 2,
        "total_wall_s": 7200,
        "total_raw_cost_usd": 8,
        "total_attributed_cost_usd": 6,
        "tasks": [
            {
                "bead_id": "fd-task",
                "title": task_title,
                "live_status": "closed",
                "epic_id": "fd-epic",
                "lane": "thorough",
                "attempts": 2,
                "merged": True,
                "first_try_merged": False,
                "total_wall_s": 900,
                "raw_cost_usd": 2,
                "attributed_cost_usd": 1.5,
            }
        ],
        "epics": [
            {
                "epic_id": "fd-epic",
                "title": epic_title,
                "status": "open",
                "total_tasks": 2,
                "merged_tasks": 1,
                "total_attempts": 3,
                "total_wall_s": 3600,
                "raw_cost_usd": 4,
                "attributed_cost_usd": 3,
                "cost_per_merged_task_usd": 3,
            }
        ],
        "hourly": [
            {
                "bucket": "2026-12-16T19:00Z",
                "runs": 1,
                "merged_runs": 1,
                "wall_s": 900,
                "raw_cost_usd": 2,
                "attributed_cost_usd": 1.5,
            }
        ],
        "daily": [
            {
                "bucket": "2026-12-16",
                "runs": 2,
                "merged_runs": 1,
                "wall_s": 3600,
                "raw_cost_usd": 4,
                "attributed_cost_usd": 3,
            }
        ],
        "monthly": [
            {
                "bucket": "2026-12",
                "runs": 4,
                "merged_runs": 2,
                "wall_s": 7200,
                "raw_cost_usd": 8,
                "attributed_cost_usd": 6,
            }
        ],
    }
    bucket_columns = "bucket runs merged_runs wall_s raw_cost_usd attributed_cost_usd".split()
    expected_csv = {
        "projects": [
            (
                "slug repo_slug total_tasks merged_tasks total_wall_s raw_cost_usd "
                "attributed_cost_usd litellm_spend_usd cost_per_merged_task_usd"
            ).split(),
            [
                "alpha",
                "[REDACTED] [REDACTED] [REDACTED]",
                "3",
                "2",
                "7200.0",
                "8.0",
                "6.0",
                "",
                "3.0",
            ],
        ],
        "tasks": [
            (
                "project_slug bead_id title live_status epic_id lane attempts merged "
                "first_try_merged total_wall_s raw_cost_usd attributed_cost_usd pr_url merge_sha "
                "first_ts_utc last_ts_utc"
            ).split(),
            [
                "alpha",
                "fd-task",
                "'" + task_title,
                "closed",
                "fd-epic",
                "thorough",
                "2",
                "True",
                "False",
                "900.0",
                "2.0",
                "1.5",
                "",
                "",
                "",
                "",
            ],
        ],
        "epics": [
            (
                "project_slug epic_id title status total_tasks merged_tasks total_attempts "
                "total_wall_s raw_cost_usd attributed_cost_usd cost_per_merged_task_usd"
            ).split(),
            [
                "alpha",
                "fd-epic",
                "'" + epic_title,
                "open",
                "2",
                "1",
                "3",
                "3600.0",
                "4.0",
                "3.0",
                "3.0",
            ],
        ],
        "hourly": [bucket_columns, ["2026-12-16T19:00Z", "1", "1", "900.0", "2.0", "1.5"]],
        "daily": [bucket_columns, ["2026-12-16", "2", "1", "3600.0", "4.0", "3.0"]],
        "monthly": [bucket_columns, ["2026-12", "4", "2", "7200.0", "8.0", "6.0"]],
    }

    app = FleetApp(config)
    assert app.host_sampler is not None
    assert FleetApp(config, host_telemetry=False).host_sampler is None

    with _running(create_fleet_server(config, app=app)) as server:
        external = {"Host": _EXTERNAL, "X-Forwarded-Prefix": _PREFIX}
        response, body = _request(server, f"{_PREFIX}/api/fleet/analytics", headers=external)
        assert response.status == 200
        analytics = json.loads(body)
        assert analytics["schema_version"] == "factory-dashboard.fleet-analytics.v1"
        assert analytics["tasks"][0]["title"] == task_title
        assert analytics["epics"][0]["title"] == epic_title
        _assert_no_credentials(body)
        for view, expected in expected_csv.items():
            response, body = _request(
                server, f"{_PREFIX}/api/fleet/analytics.csv?view={view}", headers=external
            )
            assert response.status == 200
            assert response.getheader("Content-Type") == "text/csv; charset=utf-8"
            assert response.getheader("Content-Disposition") == (
                f'attachment; filename="fleet-analytics-{view}.csv"'
            )
            _assert_no_credentials(body)
            assert list(csv.reader(io.StringIO(body.decode("utf-8"), newline=""))) == expected, view
        for query in ("?view=bogus", "?view=", "?view=tasks&view=epics"):
            _assert_problem(
                *_request(server, f"/api/fleet/analytics.csv{query}"), 400, "invalid_view"
            )
        response, body = _request(server, "/api/fleet/analytics", method="POST")
        assert response.status == 405
        response, body = _request(server, "/api/fleet/overview")
        assert json.loads(body)["host"] is not None
        response, _ = _request(server, "/api/fleet/analytics", headers={"Host": "evil.test"})
        assert response.status == 421


def test_fleet_analytics_csv_preserves_line_breaks_and_formula_like_text() -> None:
    from factory_dashboard.fleet_server import fleet_analytics_csv

    titles = ["First line\rSecond line", "First line\nSecond line", "  =draft", "\nDraft"]
    data = {"tasks": [{"title": title, "total_wall_s": 10} for title in titles]}
    body = fleet_analytics_csv(data, "tasks")
    reader = csv.DictReader(io.StringIO(body, newline=""))
    rows = list(reader)

    assert [row["title"] for row in rows] == [*titles[:2], "'  =draft", "'\nDraft"]
    assert [row["total_wall_s"] for row in rows] == ["10"] * len(titles)
    empty = fleet_analytics_csv({}, "tasks")
    assert list(csv.reader(io.StringIO(empty, newline=""))) == [reader.fieldnames]


@pytest.mark.parametrize(
    ("calls", "config", "policy"), [(2, 100, 0), (0, 100, 100), (None, 100, None), (None, 0, 0)]
)
def test_fleet_outcomes_aggregates_cost_flow_and_a4_evidence(
    calls: int | None, config: int, policy: int | None
) -> None:
    parts = []
    for name, cash, shipped, processing, delivery, retired in (
        ("alpha", 10, 1, 10, 100, 0),
        ("beta", 90, 0, 45, 300, calls),
    ):
        snapshot = OutcomesSnapshot().to_dict()
        snapshot["economics"] = {
            "c_direct_usd": cash,
            "shipped_outcomes": shipped,
            "shipped_convoys": shipped,
            "c_total_estimate": {"base_usd": cash},
        }
        snapshot["flow_efficiency"] = {"processing_s": processing, "delivery_s": delivery}
        snapshot["scorecard"]["speed"]["flow_efficiency_pct"] = 100 * processing / delivery
        # Older workspaces can report a configuration pass without runtime evidence.
        snapshot["scorecard"]["governance"].update(
            a4_config_pct=config if name == "beta" else 100, retired_model_calls=retired
        )
        parts.append((name, "available", snapshot))
    fleet = _aggregate_outcomes(parts)
    assert fleet["economics"]["c_direct_usd"] == 100
    assert fleet["economics"]["shipped_outcomes"] == 1
    scorecard = fleet["scorecard"]
    assert scorecard["economics"]["c_direct_per_outcome_usd"] == 100
    assert scorecard["economics"]["c_direct_per_convoy_usd"] == 100
    assert scorecard["economics"]["c_total_est_per_outcome_usd"] == 100
    assert scorecard["speed"]["flow_efficiency_pct"] == pytest.approx(100 * 55 / 400)
    assert fleet["flow_efficiency"] == {"processing_s": 55, "delivery_s": 400}
    assert scorecard["governance"]["a4_config_pct"] == policy
    assert scorecard["governance"]["retired_model_calls"] == calls


@pytest.mark.parametrize(
    ("second_spend", "second_shipments", "unit_cost"),
    [(None, 1, None), (None, 0, None), (0, 1, 5.5)],
)
def test_fleet_outcomes_unit_cost_requires_spend_coverage(
    second_spend: float | None, second_shipments: int, unit_cost: float | None
) -> None:
    parts = []
    for name, cash, shipped in (("alpha", 11, 1), ("beta", second_spend, second_shipments)):
        snapshot = OutcomesSnapshot().to_dict()
        snapshot["economics"] = {
            "c_direct_usd": cash,
            "shipped_outcomes": shipped,
            "shipped_convoys": shipped,
            "c_total_estimate": {"base_usd": cash or 0},
        }
        parts.append((name, "available", snapshot))

    fleet = _aggregate_outcomes(parts)
    assert fleet["economics"]["c_direct_usd"] == 11
    assert fleet["economics"]["shipped_outcomes"] == 1 + second_shipments
    economics = fleet["scorecard"]["economics"]
    assert economics["c_direct_per_outcome_usd"] == unit_cost
    assert economics["c_direct_per_convoy_usd"] == unit_cost
    assert economics["c_total_est_per_outcome_usd"] == unit_cost


def _outcomes_fixture(lead: int, shipped: int, title: str) -> dict[str, object]:
    score = OutcomesSnapshot().to_dict()
    score["scorecard"]["speed"].update(n=1, bead_lead_p50_s=lead)
    score["scorecard"]["capacity"]["binding_constraint"] = (
        "HUMAN_BANDWIDTH_BOUND" if lead > 20 else "HEALTHY"
    )
    score["scorecard"]["autonomy"].update(ladder={"L0": 1}, tar_pct=100)
    score["scorecard"]["governance"]["chair_disagreement_pct"] = 100 if lead > 20 else 0
    score["scorecard"]["economics"]["hours_saved_band"] = {"p20": 1, "p50": 2, "p80": 3}
    score["metric_weights"] = {"autonomy.tar_pct": 1, "governance.chair_disagreement_pct": lead}
    timing = {"stage_name": "bead_lead_time", "duration_s": lead, "source": "coarse"}
    score["stage_funnel"] = [{**timing, "n": 1, "p50_s": lead, "p90_s": lead, "p95_s": lead}]
    score["outcomes"] = [{"title": title, "outcome_id": "same-id", "stage_timings": [timing]}]
    score["convoys"] = [
        {
            "convoy_id": "same-convoy",
            "title": title,
            "planned_original": lead,
            "shipped_original": shipped,
            "added_creep": 1,
            "lead_time_s": lead,
        }
    ]
    score["queue_aging"] = [
        {
            "queue": "ready_backlog",
            "depth": shipped,
            "oldest_age_s": lead,
            "p90_age_s": lead,
            "pr_urls": ["https://example.test/p/1"],
        }
    ]
    score["chairs"] = {"directional_rejections": {"chair1": shipped}}
    score["wave_babysitting"] = {"pauses": 2}
    score["config_compliance"]["a4_gc_optimal"] = True
    only_feature = {"feature": 100, "bug": 0, "debt": 0, "ktlo": 0, "unclassified": 0}
    only_debt = {"feature": 0, "bug": 0, "debt": 100, "ktlo": 0, "unclassified": 0}
    score["economics"] = {
        "c_direct_usd": lead,
        "shipped_outcomes": shipped,
        "spend_yield": {"y_first_pass_usd": shipped, "y_rework_usd": 2},
        "agent_mix_n": shipped,
        "combined_mix_n": shipped,
        "investment": {
            "combined_pct": only_feature if lead < 20 else only_debt,
            "agent_pct": only_feature if lead < 20 else only_debt,
        },
    }
    score["utilization_history"] = [
        {
            "ts_utc": "2026-12-16T18:00:01Z",
            "slots": shipped,
            "busy_util_pct": lead,
            "starvation_pct": 0,
            "ready_backlog": shipped,
        }
    ]
    score["utilization_slot_seconds"] = {
        "busy": shipped * lead / 10,
        "busy_observed": shipped * 10,
        "starved": shipped * 2,
        "starvation_observed": shipped * 4 if lead < 20 else shipped * 2,
    }
    return score


def test_fleet_utilization_with_legacy_workspace_percentages() -> None:
    legacy = OutcomesSnapshot().to_dict()
    legacy["scorecard"]["capacity"].update(busy_util_pct=10, starvation_pct=90)
    part = ("legacy", "available", legacy)
    capacity = _aggregate_outcomes([part])["scorecard"]["capacity"]
    assert (capacity["busy_util_pct"], capacity["starvation_pct"]) == (10, 90)
    current = _outcomes_fixture(30, 10, "Current")
    capacity = _aggregate_outcomes([part, ("current", "available", current)])["scorecard"][
        "capacity"
    ]
    assert (capacity["busy_util_pct"], capacity["starvation_pct"]) == (None, None)


def test_fleet_outcomes_rolls_up_new_workspaces_and_skips_older_ones(
    config: DashboardConfig, upstream: _Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert config.fleet_targets_file is not None
    slugs = ("alpha", "beta", "beads-failed", "offline", "malformed", "wrong-schema")
    config.fleet_targets_file.write_text(
        json.dumps([{"slug": slug, "api_base_url": f"{upstream.url}/{slug}"} for slug in slugs])
    )
    title = "\t-Formula " + _FILE_TOKEN + " " + _CODER_TOKEN + " " + _LITELLM_KEY
    upstream.outcomes.update(
        {
            "/alpha/api/outcomes": _outcomes_fixture(10, 5, title),
            "/beta/api/outcomes": _outcomes_fixture(30, 10, "\r@Formula"),
            "/beads-failed/api/outcomes": {
                **OutcomesSnapshot().to_dict(),
                "error": "Beads collection failed",
            },
            "/malformed/api/outcomes": {"schema_version": "factory-outcomes.v1", "error": title},
            "/wrong-schema/api/outcomes": {"schema_version": "old", "scorecard": {title: title}},
        }
    )
    upstream.outcomes["/alpha/api/outcomes"]["insights"] = [{_FILE_TOKEN: title}]
    monkeypatch.setattr(
        "factory_dashboard.fleet_discovery.FleetDiscoveryService.get_token",
        lambda self: _FILE_TOKEN,
    )
    headers = {"Host": _EXTERNAL, "X-Forwarded-Prefix": "/fleet"}
    url = "/fleet/api/fleet/outcomes"
    with _running(create_fleet_server(config)) as server:
        response, body = _request(server, url, headers=headers)
        assert response.status == 200
        assert all(
            secret.encode() not in body for secret in (_FILE_TOKEN, _CODER_TOKEN, _LITELLM_KEY)
        )
        data = json.loads(body)
        assert data["schema_version"] == "factory-outcomes.v1"
        assert {w["slug"]: w["status"] for w in data["workspaces"]} == {
            "alpha": "available",
            "beta": "available",
            "beads-failed": "unavailable",
            "offline": "unsupported",
            "malformed": "unavailable",
            "wrong-schema": "unsupported",
        }
        assert b"[REDACTED]" in body
        assert [(row["workspace_slug"], row["outcome_id"]) for row in data["outcomes"]] == [
            ("alpha", "same-id"),
            ("beta", "same-id"),
        ]
        assert data["scorecard"]["speed"]["bead_lead_p90_s"] == 28
        assert data["scorecard"]["speed"]["n"] == 2
        assert data["scorecard"]["autonomy"]["tar_pct"] == 100
        assert data["scorecard"]["autonomy"]["ladder"]["L0"] == 2
        assert data["scorecard"]["capacity"]["convoy_say_do_pct"] == 37.5
        assert data["scorecard"]["capacity"]["scope_creep_pct"] == 5
        assert data["scorecard"]["capacity"]["binding_constraint"] == "HUMAN_BANDWIDTH_BOUND"
        assert data["scorecard"]["capacity"]["busy_util_pct"] == pytest.approx(70 / 3)
        assert data["scorecard"]["capacity"]["starvation_pct"] == 75
        assert data["utilization_history"][0]["starvation_pct"] == 0
        assert data["scorecard"]["governance"]["chair_disagreement_pct"] == 75
        assert data["scorecard"]["governance"]["chair_skew"] == 1
        assert data["scorecard"]["investment"]["features_pct"] == pytest.approx(100 / 3)
        assert data["scorecard"]["economics"]["rework_multiplier"] == pytest.approx(19 / 15)
        assert data["scorecard"]["economics"]["hours_saved_band"]["p50"] == 4
        assert data["economics"]["c_direct_usd"] == 40
        assert data["economics"]["shipped_outcomes"] == 15
        assert data["queue_aging"][0]["depth"] == 15
        assert data["queue_aging"][0]["oldest_age_s"] == 30
        assert data["queue_aging"][0]["p90_age_s"] is None
        assert data["wave_babysitting"]["pauses"] == 4
        assert data["config_compliance"]["a4_gc_optimal"] is True
        head, empty = _request(server, url, headers=headers, method="HEAD")
        assert head.status == 200 and not empty
        assert int(head.getheader("Content-Length", "0")) == len(body)
        for view in ("outcomes", "convoys", "scorecard"):
            csv_url = url + ".csv?view=" + view
            resp, payload = _request(server, csv_url, headers=headers)
            assert resp.status == 200
            assert (
                resp.getheader("Content-Disposition")
                == f'attachment; filename="fleet-outcomes-{view}.csv"'
            )
            assert all(
                key.encode() not in payload for key in (_FILE_TOKEN, _CODER_TOKEN, _LITELLM_KEY)
            )
            rows = list(csv.DictReader(io.StringIO(payload.decode())))
            if view == "scorecard":
                assert {"pillar": "speed", "metric": "bead_lead_p90_s", "value": "28"} in rows
            else:
                assert [(row["workspace_slug"], row["title"][:3]) for row in rows] == [
                    ("alpha", "'\t-"),
                    ("beta", "'\r@"),
                ]
            head, empty = _request(server, csv_url, headers=headers, method="HEAD")
            assert head.status == 200 and not empty
            assert int(head.getheader("Content-Length", "0")) == len(payload)
        calls = [upstream.calls.get_nowait() for _ in upstream.outcomes]
        calls.append(upstream.calls.get_nowait())
        assert {path for path, _, _ in calls} == {*upstream.outcomes, "/offline/api/outcomes"}
        assert all(token == _FILE_TOKEN for _, token, _ in calls)
        assert upstream.calls.empty()


@pytest.mark.parametrize("path", ["/api/fleet/outcomes", "/api/fleet/outcomes.csv"])
def test_fleet_outcomes_read_only_and_host_guard(fleet: FleetDashboardServer, path: str) -> None:
    response, body = _request(fleet, path, method="OPTIONS")
    assert (response.status, response.getheader("Allow"), body) == (204, "GET, HEAD, OPTIONS", b"")
    response, _ = _request(fleet, path, method="DELETE")
    assert (response.status, response.getheader("Allow")) == (405, "GET, HEAD, OPTIONS")
    response, _ = _request(fleet, path, headers={"Host": "outside.example.test"})
    assert response.status == 421


@pytest.mark.parametrize("query", ["view=unknown", "view=", "view=outcomes&view=convoys"])
def test_fleet_outcomes_csv_rejects_invalid_view(fleet: FleetDashboardServer, query: str) -> None:
    response, body = _request(fleet, f"/api/fleet/outcomes.csv?{query}")
    assert response.status == 400 and json.loads(body)["type"] == "invalid_view"


def test_fleet_warehouse_collects_real_feeds_and_survives_workspace_stop(
    config: DashboardConfig, upstream: _Upstream, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configured = replace(config, outcomes_db_path=tmp_path / "outcomes.sqlite3")
    now = dt.datetime.now(dt.UTC)
    repo = "owner/project"
    upstream.snapshots["/alpha/api/snapshot"] = {
        "drain": {
            "state": "running",
            "available": True,
            "workers_configured": 5,
            "active_workers": [{"state": "building"}, {"state": "throttled"}, {"state": "idle"}],
            "active_shepherd_prs": [{"pr_number": 7}],
            "repo_slug": repo,
        },
        "beads": {"ready": 9},
        "telemetry": {
            "mem_pct": 63.5,
            "workspace_disk_path": "/workspace",
            "disks": [{"mount": "/workspace", "used_pct": 42}],
        },
    }
    outcomes = OutcomesSnapshot().to_dict()
    outcomes["queue_aging"] = [
        {"queue": "ready_backlog", "depth": 8},
        {"queue": "human_review", "depth": 4},
        {"queue": "auto_polishing", "depth": 2},
        {"queue": "exhausted_or_blocked", "depth": 1},
    ]
    outcomes["outcomes"] = [
        {
            "bead_id": _CODER_TOKEN,
            "convoy_id": "wave",
            "merged_ts": (now - dt.timedelta(days=31)).isoformat(),
        }
    ]
    outcomes["convoys"] = [
        {
            "convoy_id": "wave",
            "planned_original": 4,
            "shipped": 1,
            "eta_utc": (now + dt.timedelta(days=3)).isoformat(),
        }
    ]
    upstream.outcomes["/alpha/api/outcomes"] = outcomes

    first = create_fleet_server(configured)
    store = first.app.outcome_store
    assert store is not None and first.app.capacity_sampler is not None
    recorded = threading.Event()
    original = store.record_sample

    def record(*args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        original(*args, **kwargs)
        recorded.set()

    monkeypatch.setattr(store, "record_sample", record)
    with _running(first):
        assert recorded.wait(timeout=2)
        rows = store.capacity_samples(workspace_slug="alpha")
        assert len(rows) == 1
        expected = {
            "workers_configured": 5,
            "workers_busy": 1,
            "workers_throttled": 1,
            "workers_idle": 3,
            "shepherd_active": 1,
            "ready_backlog": 8,
            "human_queue_depth": 4,
            "draft_hold_auto": 2,
            "draft_hold_exhausted": 1,
            "mem_pct": 63.5,
            "disk_pct": 42,
        }
        assert {key: rows[0][key] for key in expected} == expected
        assert store.capacity_samples(workspace_slug="offline")[0]["workers_busy"] is None
        cohort = store.matured_cohort(30, repo_slug=repo)
        assert len(cohort) == 1
        assert _CODER_TOKEN not in json.dumps(cohort)
        (forecast,) = store.forecast_snapshots(repo, "wave")
        assert forecast["predicted_completion_utc"]
        assert forecast["forecast_at_25pct_utc"] == forecast["predicted_completion_utc"]
        response, _ = _request(first, "/api/fleet/outcomes")
        assert response.status == 200
        _assert_problem(
            *_request(first, "/api/fleet/outcomes", method="POST"), 405, "method_not_allowed"
        )
        assert store.capacity_samples(workspace_slug="alpha") == rows
    assert not first.app.capacity_sampler.is_alive()

    assert configured.fleet_targets_file is not None
    configured.fleet_targets_file.write_text(
        json.dumps([{"slug": "alpha", "status": "stopped", "api_base_url": upstream.url}]),
        encoding="utf-8",
    )
    second = create_fleet_server(configured)
    reopened = second.app.outcome_store
    assert reopened is not None
    recorded.clear()
    original = reopened.record_sample
    monkeypatch.setattr(reopened, "record_sample", record)
    with _running(second):
        assert recorded.wait(timeout=2)
        rows = reopened.capacity_samples(workspace_slug="alpha")
        assert [row["workers_busy"] for row in rows] == [1, 0]
        assert rows[-1]["mem_pct"] is None
        assert len(reopened.matured_cohort(30, repo_slug=repo)) == 1
        assert len(reopened.forecast_snapshots(repo, "wave")) == 1


def test_fleet_sampler_does_not_block_http_and_shutdown_cancels_inflight_poll(
    config: DashboardConfig, upstream: _Upstream, tmp_path: Path
) -> None:
    targets = tmp_path / "slow.json"
    targets.write_text(
        json.dumps([{"slug": "slow", "api_base_url": f"{upstream.url}/slow"}]), encoding="utf-8"
    )
    settings = replace(
        config,
        fleet_targets_file=targets,
        fleet_max_workers=1,
        fleet_request_timeout_s=20,
        outcomes_db_path=tmp_path / "outcomes.sqlite3",
    )
    server = create_fleet_server(settings)
    sampler = server.app.capacity_sampler
    assert sampler is not None
    with _running(server):
        assert upstream.waiting.wait(timeout=2)
        assert sampler.is_alive()
        upstream.snapshots["/slow/api/snapshot"] = {
            "drain": {"state": "running", "available": True}
        }
        response, body = _request(server, _OVERVIEW)
        assert response.status == 200
        assert [(row["slug"], row["status"]) for row in json.loads(body)["workspaces"]] == [
            ("slow", "running")
        ]
        assert not upstream.disconnected.is_set()
    assert upstream.disconnected.wait(timeout=2)
    assert not sampler.is_alive()
    assert settings.outcomes_db_path is not None
    assert FleetOutcomeStore(settings.outcomes_db_path).capacity_samples() == []


def test_fleet_shutdown_cancels_dripping_coder_discovery(
    config: DashboardConfig, upstream: _Upstream, tmp_path: Path
) -> None:
    upstream.drip_discovery = True
    settings = replace(
        config, outcomes_db_path=tmp_path / "outcomes.sqlite3", fleet_request_timeout_s=20
    )
    server = create_fleet_server(settings)
    sampler = server.app.capacity_sampler
    assert sampler is not None
    with _running(server):
        assert upstream.waiting.wait(timeout=2)
        started = time.monotonic()
    assert time.monotonic() - started < 1.2
    assert not sampler.is_alive()
    assert upstream.disconnected.wait(timeout=2)
    assert server.app.outcome_store is not None
    assert server.app.outcome_store.capacity_samples() == []


def test_warehouse_discovery_deadline_keeps_static_targets(
    config: DashboardConfig, upstream: _Upstream, tmp_path: Path
) -> None:
    upstream.drip_discovery = True
    settings = replace(
        config, outcomes_db_path=tmp_path / "outcomes.sqlite3", fleet_request_timeout_s=0.25
    )
    with create_fleet_server(settings) as server:
        started = time.monotonic()
        sample = server.app.aggregator.sample_warehouse(server.app.shutdown_event)
        assert time.monotonic() - started < 1.2
        server.app.aggregator.close_warehouse_polls()
        assert {row["workspace_slug"] for row in sample.capacity} == {"alpha", "offline"}
        assert upstream.disconnected.wait(timeout=2)


def test_warehouse_keeps_unknown_discovery_activity_null(
    config: DashboardConfig, upstream: _Upstream, tmp_path: Path
) -> None:
    upstream.workspaces = [
        {"name": "unknown-build", "owner_name": "operator"},
        {"name": "stopped-build", "owner_name": "operator", "latest_build": {"status": "stopped"}},
    ]
    settings = replace(
        config, outcomes_db_path=tmp_path / "outcomes.sqlite3", fleet_targets_file=None
    )
    with create_fleet_server(settings) as server:
        store = server.app.outcome_store
        assert store is not None
        sample = server.app.aggregator.sample_warehouse(server.app.shutdown_event)
        server.app.aggregator.close_warehouse_polls()
        store.record_sample(sample)
        stopped, unknown = store.capacity_samples()
        assert stopped["workspace_slug"] == "stopped-build"
        assert unknown["workspace_slug"] == "unknown-build"
        for key in ("workers_busy", "workers_throttled", "workers_idle", "shepherd_active"):
            assert stopped[key] == 0
            assert unknown[key] is None


def test_warehouse_distinguishes_unavailable_collectors_from_observed_zeroes(
    config: DashboardConfig, upstream: _Upstream, tmp_path: Path
) -> None:
    for slug, available in (("alpha", False), ("offline", True)):
        upstream.snapshots[f"/{slug}/api/snapshot"] = {
            "drain": {"available": available, "state": "idle", "workers_configured": 0},
            "beads": {"available": available, "ready": 0},
            "telemetry": {"history": [{"ready_backlog": 0, "workers_busy": 0}]},
        }
        outcomes = OutcomesSnapshot().to_dict()
        outcomes["queue_aging"] = [{"queue": "ready_backlog", "depth": 0}]
        upstream.outcomes[f"/{slug}/api/outcomes"] = outcomes
    settings = replace(config, outcomes_db_path=tmp_path / "outcomes.sqlite3")
    with create_fleet_server(settings) as server:
        store = server.app.outcome_store
        assert store is not None
        store.record_sample(server.app.aggregator.sample_warehouse(server.app.shutdown_event))
        server.app.aggregator.close_warehouse_polls()
        unavailable, observed = store.capacity_samples()
        assert unavailable["workspace_slug"] == "alpha"
        assert observed["workspace_slug"] == "offline"
        for metric in ("workers_configured", "workers_busy", "ready_backlog"):
            assert unavailable[metric] is None
            assert observed[metric] == 0


@pytest.mark.parametrize("explicit", [False, True])
def test_warehouse_reconciles_convoy_progress_and_completion_from_both_workspaces(
    config: DashboardConfig, upstream: _Upstream, tmp_path: Path, explicit: bool
) -> None:
    day = dt.timedelta(days=1)
    now = dt.datetime.now(dt.UTC)
    repo = "owner/project"
    convoy = {"repo_slug": repo, "convoy_id": "wave", "planned_original": 4}
    for slug in ("alpha", "offline"):
        outcomes = OutcomesSnapshot().to_dict()
        report = {**convoy, "shipped": 1}
        if slug == "offline":
            report["eta_utc"] = (now + day).isoformat()
        outcomes["convoys"] = [report]
        upstream.outcomes[f"/{slug}/api/outcomes"] = outcomes
    settings = replace(config, outcomes_db_path=tmp_path / "outcomes.sqlite3")
    with create_fleet_server(settings) as server:
        store = server.app.outcome_store
        assert store is not None
        store.upsert_convoy_forecasts([{**convoy, "shipped": 0}], now=now - 3 * day)
        store.record_sample(
            server.app.aggregator.sample_warehouse(server.app.shutdown_event), now=now - 2 * day
        )
        upstream.outcomes["/offline/api/outcomes"]["convoys"] = [{**convoy, "shipped": 4}]
        if explicit:
            upstream.outcomes["/alpha/api/outcomes"]["convoys"] = [
                {**convoy, "shipped": 1, "closed_ts": (now - day).isoformat()}
            ]
        sample = server.app.aggregator.sample_warehouse(server.app.shutdown_event)
        server.app.aggregator.close_warehouse_polls()
        store.record_sample(sample, now=now)
        history = store.forecast_snapshots(repo, "wave")
        assert [row["shipped"] for row in history] == [0, 1, 4]
        assert dt.datetime.fromisoformat(history[-1]["actual_completion_utc"]) == (
            now - day if explicit else now
        )
        assert store.forecast_mape(repo, "wave") == pytest.approx(2.0 if explicit else 0.5)


def test_warehouse_persists_phase2_outcomes_used_by_http(
    config: DashboardConfig, upstream: _Upstream, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = dt.datetime.now(dt.UTC)
    day = dt.timedelta(days=1)
    repo = "owner/project"
    merged = (now - 10 * day).isoformat()
    released = (now - 8 * day).isoformat()
    ci_label = "runs-on=123/runner=2cpu-linux-x64/image=ubuntu24-full-x64"
    outcomes = OutcomesSnapshot().to_dict()
    outcomes["repo_slug"] = repo
    outcomes["outcomes"] = [
        {"bead_id": "work", "pr_number": 7, "merged_ts": (now - 5 * day).isoformat()}
    ]
    upstream.outcomes["/alpha/api/outcomes"] = outcomes
    pr = GitHubPullRequest(
        number=7,
        created_at=(now - 12 * day).isoformat(),
        updated_at=merged,
        closed_at=merged,
        merged_at=merged,
        head_ref_name="hta/gc/work",
        head_sha="head",
        merge_commit_sha="merge",
        merged_by=None,
        additions=1,
        deletions=0,
        changed_files=0,
        data={},
        timeline=(),
        comments=(),
        commits=(),
        files=(),
    )
    job = {
        "id": 1,
        "status": "completed",
        "conclusion": "success",
        "runner_name": "runs-on--runner",
        "labels": [ci_label],
        "started_at": (now - 10 * day - dt.timedelta(minutes=1)).isoformat(),
        "completed_at": merged,
    }
    snapshot = GitHubRepoSnapshot(
        repo_slug=repo,
        pull_requests=(pr,),
        action_runs=(GitHubActionRun({"pull_requests": [{"number": 7}]}, (job,)),),
        check_runs={},
        releases=({"id": 1, "published_at": released, "commit_shas": ["merge"]},),
        deployments=(),
    )
    token_file = tmp_path / "github-token"
    token_file.touch(mode=0o600)
    token_file.write_text("offline-test-token\n", encoding="utf-8")
    collector = FleetGitHubCollector(token_file)
    monkeypatch.setattr(collector, "get_snapshot", {repo: snapshot}.get)
    settings = replace(config, outcomes_db_path=tmp_path / "outcomes.sqlite3")
    server = create_fleet_server(settings)
    server.app.aggregator.github_collector = collector
    store = server.app.outcome_store
    assert store is not None
    recorded = threading.Event()
    record_sample = store.record_sample

    def record(*args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        record_sample(*args, **kwargs)
        recorded.set()

    monkeypatch.setattr(store, "record_sample", record)
    with _running(server):
        assert recorded.wait(timeout=2)
        response, body = _request(server, "/api/fleet/outcomes")
        assert response.status == 200
        (http_row,) = json.loads(body)["outcomes"]
        (stored,) = store.matured_cohort(7, now=now)
        assert dt.datetime.fromisoformat(stored["merged_ts"]) == dt.datetime.fromisoformat(merged)
        assert dt.datetime.fromisoformat(stored["released_ts"]) == dt.datetime.fromisoformat(
            released
        )
        assert {key: stored[key] for key in ("merged_ts", "released_ts", "c_ci_usd")} == {
            key: http_row[key] for key in ("merged_ts", "released_ts", "c_ci_usd")
        }
        assert http_row["c_ci_usd"] > 0
        assert store.rolling_aggregates(now=now)[14][0]["c_ci_usd"] == http_row["c_ci_usd"]
        assert stored["merged_ts_source"] == "github"
        assert "merged_ts_source" not in http_row

    outcomes["outcomes"][0].update(merged_ts_source="github", work_line="cold-cache")
    with create_fleet_server(settings) as reopened:
        reopened_store = reopened.app.outcome_store
        assert reopened_store is not None
        reopened_store.record_sample(
            reopened.app.aggregator.sample_warehouse(reopened.app.shutdown_event), now=now
        )
        reopened.app.aggregator.close_warehouse_polls()
        (stored_after_reopen,) = reopened_store.matured_cohort(7, now=now)
        assert stored_after_reopen["merged_ts"] == stored["merged_ts"]
        assert stored_after_reopen["merged_ts_source"] == "github"
        assert stored_after_reopen["work_line"] == "cold-cache"


def test_fleet_warehouse_is_disabled_by_default(fleet: FleetDashboardServer) -> None:
    assert fleet.app.outcome_store is None
    assert fleet.app.capacity_sampler is None


def test_phase3_endpoints_use_warehouse_with_workspaces_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory_dashboard.fleet_store import FleetSample, _utc

    day = dt.timedelta(days=1)
    now = dt.datetime.now(dt.UTC)
    repo = "owner/project"
    state = tmp_path / "state"
    state.mkdir()
    secret = "eyJabcdefgh.aBcDeFGhi.abcdefg"
    (state / "drain.log").write_text(secret)
    config = DashboardConfig(
        port=0,
        state_dir=state,
        outcomes_db_path=tmp_path / "outcomes.sqlite3",
        fleet_cache_ttl_s=0,
        fleet_mode=True,
    )
    server = create_fleet_server(config)
    app = server.app
    data = OutcomesSnapshot().to_dict()
    data.update(
        outcomes=[{"repo_slug": repo, "outcome_id": "fd-1", "title": secret}],
        workspaces=[
            {
                "repo_slug": repo,
                "slug": "offline",
                "status": "stopped",
                "secret_audit": {"scanned_files": 2, "violations": 1, "complete": True},
                "config_compliance": {"hindsight_disabled": True, "a4_gc_optimal": True},
                "scorecard": {"governance": {"a4_config_pct": 100}},
                "visual": {"rounds": 2, "deterministic_pass_pct": 100, "axe_blocking_count": 0},
            }
        ],
        repo_governance={
            repo: {
                "runson": True,
                "github_hosted_minutes": 0,
                "socket": False,
                "protected_paths": True,
            }
        },
    )
    monkeypatch.setattr(app.aggregator, "get_outcomes", lambda: data)
    monkeypatch.setattr(app.aggregator, "sample_warehouse", lambda _: FleetSample())
    store = app.outcome_store
    assert store is not None
    store.record_sample(
        FleetSample(
            outcomes=(
                {
                    "repo_slug": repo,
                    "outcome_id": f"{repo}:fd-1",
                    "bead_id": "fd-1",
                    "merged_ts": now - 100 * day,
                    "convoy_id": "wave-1",
                    "cohort": "agent_gc",
                    "autonomy_level": "L0",
                    "survived_30d": True,
                    "survived_90d": True,
                    "unplanned_line_survival_30d": 0.99,
                    "unplanned_line_survival_90d": 0.96,
                    "test_del_warning": True,
                    "skip_marker_delta": 4,
                    "steering_actions": 0,
                    "outcome_points": 5,
                },
                {
                    "repo_slug": repo,
                    "outcome_id": f"{repo}:fd-2",
                    "merged_ts": now - day,
                    "invest_bucket": "bug",
                    "h_proxy_min": 6,
                    "c_direct_usd": 100,
                    "cohort": "human",
                    "skip_marker_delta": 4,
                    "test_del_warning": True,
                },
            ),
            waste_events=tuple(
                {
                    "event_id": f"harness-{i}",
                    "repo_slug": repo,
                    "category": "harness_exception",
                    "ts_utc": now - i * day,
                    "cash_usd": 10,
                    "pr_number": i,
                    "b2_uri": "b2://bucket/EXP-01/sample",
                    "linked_bead_id": "ct-33h",
                }
                for i in (1, 2)
            ),
            interventions=(
                {
                    "intervention_id": "pilot",
                    "repo_scope": repo,
                    "deployed_ts": now - 2 * day,
                    "pack_sha": "pack",
                    "hypothesis": secret,
                    "linked_bead_id": "ct-33h",
                },
            ),
        ),
        now=now,
    )
    summary = {
        "repo_slug": repo,
        "generated_utc": _utc(now),
        "gate_relaxed": {"alert": True},
        "pr_survival": {"30": {"all": {"hits": 1, "n": 1}}, "90": {"all": {"hits": 1, "n": 1}}},
        "line_survival": {"90": {"all": {"eligible_lines": 100, "surviving_lines": 96, "n": 1}}},
        "qar": {"14": {"hits": 1, "n": 1}, "30": {"hits": 1, "n": 1}},
        "qar_pending": {"14": 1, "30": 1},
    }
    with store._connect() as db:
        db.execute(
            "INSERT INTO quality_reports VALUES (?, ?, ?)", (repo, _utc(now), json.dumps(summary))
        )

    with _running(server):
        response, body = _request(server, "/api/fleet/outcomes")
        assert response.status == 200 and secret.encode() not in body
        outcomes = json.loads(body)
        assert outcomes["qar"]["30"] == {"pct": 100, "n": 1, "pending": 1}
        assert outcomes["gate_relaxed"] is True
        assert outcomes["scorecard"]["quality"]["pr_survival_90d_pct"] == 100
        assert outcomes["scorecard"]["quality"]["line_survival_90d_unplanned_pct"] == 96
        assert outcomes["outcomes"][0]["survived_90d"] == 1
        assert outcomes["autonomy_trajectory"][0]["wave"] == "wave-1"
        assert outcomes["erosion"]["treadmill_alert"] is True
        assert outcomes["governance_matrix"][0]["socket"] is False
        assert outcomes["governance_matrix"][0]["visual_axe"] is True
        assert outcomes["governance_matrix"][0]["test_flags"][0]["skip_marker_delta"] == 4
        assert outcomes["scorecard"]["governance"]["secret_leaks"] >= 1

        for endpoint in ("insights", "interventions"):
            url = "/api/fleet/" + endpoint
            response, body = _request(server, url)
            assert response.status == 200 and secret.encode() not in body
            result = json.loads(body)
            assert result[endpoint] == outcomes[endpoint]
            assert _request(server, url, method="HEAD")[1] == b""
            assert _request(server, url, method="POST")[0].status == 405
        assert outcomes["insights"][0]["monthly_recoverable_usd"] == 20
        assert outcomes["interventions"][0]["verdict"] == "PENDING"

        def offline(_: dt.datetime) -> tuple:
            raise OSError(secret)

        monkeypatch.setattr(store, "phase3_evidence", offline)
        _, body = _request(server, "/api/fleet/insights")
        assert json.loads(body)["warehouse_error"] == "Historical warehouse evidence unavailable"
        assert secret.encode() not in body


@pytest.mark.parametrize(
    ("read_before_prune", "late_test_failure"),
    [(False, False), (True, False), (True, True)],
    ids=["prune-only", "read-first", "late-test-failure"],
)
def test_intervention_verdict_survives_retention_and_late_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    read_before_prune: bool,
    late_test_failure: bool,
) -> None:
    day = dt.timedelta(days=1)
    now = dt.datetime.now(dt.UTC)
    deployed = now - 60 * day
    repo = "owner/project"
    other = "owner/other"
    config = DashboardConfig(
        port=0,
        state_dir=tmp_path,
        outcomes_db_path=tmp_path / "outcomes.sqlite3",
        fleet_cache_ttl_s=0,
        fleet_mode=True,
        human_hourly_rate_usd=120,
    )
    server = create_fleet_server(config)
    app = server.app
    store = app.outcome_store
    assert store is not None
    monkeypatch.setattr(app, "capacity_sampler", None)
    raw = OutcomesSnapshot().to_dict()
    monkeypatch.setattr(app.aggregator, "get_outcomes", lambda: raw)

    class Clock:
        @staticmethod
        def now(_: dt.tzinfo) -> dt.datetime:
            return now

    monkeypatch.setattr(fleet_server, "dt", SimpleNamespace(datetime=Clock, UTC=dt.UTC))
    deployment = {
        "intervention_id": "rollout",
        "repo_scope": "*",
        "deployed_ts": deployed,
        "pack_sha": "new",
    }
    rows = tuple(
        {
            "repo_slug": slug,
            "outcome_id": f"{slug}:{pack}-{i}",
            "merged_ts": deployed + offset * day,
            "pack_sha": pack,
            "lane": "quick",
            "complexity_tier": "S",
            "cohort": "agent_gc",
            "c_direct_usd": cash,
            "h_proxy_min": human,
            "autonomy_level": "L0",
            "survived_30d": True,
            "cfr_flag_30d": False,
            "unplanned_line_survival_30d": 1,
            "test_del_warning": False,
            "gate_flags": [
                "rlean2",
                "vis1",
                "cov80",
                "runson1",
                "protected1",
                "secrets1",
                "socket1",
            ],
        }
        for slug in (repo, other)
        for pack, offset, cash, human in (("old", -2, 70, 10), ("new", 2, 40, 5))
        for i in range(10)
    )
    store.record_sample(FleetSample(outcomes=rows, interventions=(deployment,)), now=now)
    url = "/api/fleet/interventions"
    contribution = (70 - 40 + (10 - 5) * 120 / 60) * 10 * 30 / 14

    with _running(server):
        published = None
        if read_before_prune:
            _, body = _request(server, url)
            published = json.loads(body)["interventions"][0]
            assert published["verdict"] == "ACCEPTED"
            assert store.phase3_evidence(now)[2][0]["verdict"] == "ACCEPTED"
        if late_test_failure:
            store.upsert_outcomes([dict(rows[-1], test_del_warning=True)], now=now + day)

        expected_verdict = "FALSE_ECONOMY_REJECT" if late_test_failure else "ACCEPTED"
        now = deployed + OUTCOME_RETENTION - day
        store.maintain(now=now)
        remaining, _, (checkpoint,), _ = store.phase3_evidence(now)
        assert len(remaining) == len(rows) // 2
        assert checkpoint["verdict"] == expected_verdict

        now += 20 * day
        store.maintain(now=now)
        reopened = FleetOutcomeStore(store.path, human_rate=config.human_hourly_rate_usd)
        monkeypatch.setattr(app, "outcome_store", reopened)
        retained, _, (stored,), _ = reopened.phase3_evidence(now)
        assert retained == []
        assert stored["roi_result"] == checkpoint["roi_result"]
        verified = None if late_test_failure else pytest.approx(2 * contribution)
        assert stored["verified_savings_usd_mo"] == verified
        _, body = _request(server, url)
        ledger = json.loads(body)
        preserved = ledger["interventions"][0]
        assert preserved["verdict"] == expected_verdict
        if late_test_failure:
            assert ledger["verified_savings_usd_mo"] == 0
        elif published is not None:
            assert preserved == published
        assert preserved["estimated_savings_usd_mo"] == pytest.approx(2 * contribution)
        assert preserved["confidence_intervals"]["verified_savings_usd_mo"] == pytest.approx(
            [2 * contribution, 2 * contribution]
        )
        assert preserved["repo_savings_usd_mo"] == pytest.approx(
            {repo: contribution, other: contribution}
        )
        assert not any(key.startswith("_") for key in preserved)

        for index, slug in enumerate((repo, other), start=1):
            # The baseline was attested on expired shipments and never registered as a deploy.
            rollback = dict(
                deployment,
                intervention_id=f"rollback-{index}",
                repo_scope=slug,
                deployed_ts=now,
                pack_sha="old",
            )
            reopened.record_sample(FleetSample(interventions=(deployment, rollback)), now=now)
            _, body = _request(server, url)
            ledger = json.loads(body)
            retained_rollout = next(
                r for r in ledger["interventions"] if r["intervention_id"] == "rollout"
            )
            assert retained_rollout["verdict"] == expected_verdict
            assert (
                retained_rollout["verified_savings_usd_mo"] == preserved["verified_savings_usd_mo"]
            )
            assert (
                retained_rollout["repo_rollbacks"][slug]["intervention_id"] == f"rollback-{index}"
            )
            expected_savings = 0 if late_test_failure else (2 - index) * contribution
            assert ledger["verified_savings_usd_mo"] == pytest.approx(expected_savings)
