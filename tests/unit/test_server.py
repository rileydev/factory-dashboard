"""Loopback integration tests for the dashboard's HTTP and SSE interfaces."""

from __future__ import annotations

import itertools
import json
import os
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from http.client import HTTPConnection, HTTPResponse
from pathlib import Path

import pytest

from factory_dashboard import __version__
from factory_dashboard import models as models_module
from factory_dashboard import pr_reviews as pr_reviews_module
from factory_dashboard import server as server_module
from factory_dashboard.fleet_aggregator import MAX_BODY_BYTES, parse_workspace_analytics
from factory_dashboard.log_stream import SSE_KEEPALIVE
from factory_dashboard.models import (
    SNAPSHOT_SCHEMA_VERSION,
    AnalyticsSnapshot,
    BeadsBacklog,
    BudgetSnapshot,
    DashboardConfig,
    DrainSnapshot,
    FleetTarget,
    ReviewSummary,
    SystemTelemetry,
    TaskAttemptSummary,
    TaskCostRollup,
    utc_now,
)
from factory_dashboard.pr_reviews import PRReviewsService
from factory_dashboard.security import SECURITY_HEADERS
from factory_dashboard.server import DashboardApp, FactoryDashboardServer, create_server
from factory_dashboard.telemetry import TelemetryService

_PREFIX = "/@owner/workspace.main/apps/factory-dashboard"
_EXTERNAL = "dashboard.example.test"
_ALLOW = "GET, HEAD, OPTIONS"


class _TelemetrySource(TelemetryService):
    def __init__(self, repo_dir: Path) -> None:
        super().__init__(repo_dir)
        self.cpu_pct = 12.5
        self._sample = itertools.count()

    def get_beads_backlog(self) -> BeadsBacklog:
        return BeadsBacklog(available=True, ready=3, factory_ready=2)

    def get_budget(self) -> BudgetSnapshot:
        return BudgetSnapshot(available=True, spend_usd=2.0, max_budget_usd=10.0)

    def get_system_telemetry(self) -> SystemTelemetry:
        return SystemTelemetry(
            available=True, cpu_pct=self.cpu_pct, checked_utc=f"sample-{next(self._sample)}"
        )


@pytest.fixture
def config(tmp_path: Path) -> DashboardConfig:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "drain-status.json").write_text(
        json.dumps({"state": "running", "updated_utc": utc_now(), "workers_configured": 4}),
        encoding="utf-8",
    )
    return DashboardConfig(
        host="127.0.0.1",
        port=0,
        state_dir=state_dir,
        repo_dir=tmp_path,
        repo_slug="rileydev/factory-dashboard",
        supervisor_toml=tmp_path / "supervisor.toml",
        base_path="/configured",
        allowed_hosts=(_EXTERNAL,),
        workspace_id="workspace-id",
        workspace_name="workspace",
        workspace_owner="owner",
        max_sse_clients=1,
        sse_poll_interval_s=0.02,
    )


def _pr_runner(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
    payload = [{"number": 7, "title": "Dashboard", "headRefName": "hta/gc/fd-07"}]
    return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")


@pytest.fixture
def app(config: DashboardConfig, tmp_path: Path) -> DashboardApp:
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text(
        '<script>window.__BASE_PATH__ = "{{BASE_PATH}}";</script>', encoding="utf-8"
    )
    (static_dir / "app.js").write_text("window.ready = true;\n", encoding="utf-8")
    return DashboardApp(
        config,
        pr_service=PRReviewsService(config.state_dir, config.repo_slug, runner=_pr_runner),
        telemetry_service=_TelemetrySource(config.repo_dir),
        static_dir=static_dir,
    )


@contextmanager
def _running_server(
    config: DashboardConfig, app: DashboardApp | None = None
) -> Iterator[FactoryDashboardServer]:
    with create_server(config, app=app) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield httpd
        finally:
            httpd.shutdown()
            thread.join(timeout=2)
            assert not thread.is_alive()


@pytest.fixture
def httpd(config: DashboardConfig, app: DashboardApp) -> Iterator[FactoryDashboardServer]:
    with _running_server(config, app) as server:
        yield server


def _connect(httpd: FactoryDashboardServer) -> HTTPConnection:
    return HTTPConnection("127.0.0.1", httpd.server_port, timeout=2)


@contextmanager
def _open_response(
    httpd: FactoryDashboardServer,
    path: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
) -> Iterator[HTTPResponse]:
    connection = _connect(httpd)
    try:
        connection.request(method, path, headers=headers or {})
        with connection.getresponse() as response:
            yield response
    finally:
        connection.close()


def _request(
    httpd: FactoryDashboardServer,
    path: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
) -> tuple[HTTPResponse, bytes]:
    with _open_response(httpd, path, method=method, headers=headers) as response:
        return response, response.read()


def _assert_security_headers(response: HTTPResponse) -> None:
    for header, value in SECURITY_HEADERS.items():
        assert response.getheader(header) == value


def _assert_problem(response: HTTPResponse, body: bytes, status: int, problem_type: str) -> None:
    assert response.status == status
    assert response.getheader("Content-Type") == "application/problem+json"
    problem = json.loads(body)
    assert problem["type"] == problem_type
    assert problem["status"] == status
    assert problem["title"] and problem["detail"]
    _assert_security_headers(response)


def _assert_sse(response: HTTPResponse) -> None:
    assert response.status == 200
    assert response.getheader("Content-Type") == "text/event-stream"
    assert response.getheader("Cache-Control") == "no-cache"
    assert response.getheader("X-Accel-Buffering") == "no"
    assert response.getheader("Content-Length") is None
    _assert_security_headers(response)


def _frame(response: HTTPResponse) -> bytes:
    parts = []
    while True:
        line = response.readline()
        assert line, "Stream closed before the end of the SSE frame"
        parts.append(line)
        if line == b"\n":
            return b"".join(parts)


def _event(
    response: HTTPResponse, kind: str, *, skip_keepalives: bool = False
) -> tuple[str | None, dict[str, object]]:
    deadline = time.monotonic() + 2
    frame = _frame(response)
    while skip_keepalives and frame == SSE_KEEPALIVE and time.monotonic() < deadline:
        frame = _frame(response)
    lines = frame.splitlines()
    event_id = lines.pop(0)[4:].decode() if lines[0].startswith(b"id: ") else None
    assert lines[0] == f"event: {kind}".encode()
    assert lines[1].startswith(b"data: ")
    assert lines[2:] == [b""]
    return event_id, json.loads(lines[1][6:])


def _log(message: str, bead: str = "fd-07") -> bytes:
    return f"[2026-12-15T23:38:00Z] [{bead}] {message}\n".encode()


def test_health_head_and_options(httpd: FactoryDashboardServer) -> None:
    response, body = _request(httpd, "/api/health")
    assert response.status == 200
    assert response.getheader("Content-Type") == "application/json"
    assert int(response.getheader("Content-Length", "")) == len(body)
    assert json.loads(body) == {
        "ok": True,
        "version": __version__,
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
    }
    _assert_security_headers(response)

    response, head_body = _request(httpd, "/api/health", method="HEAD")
    assert response.status == 200
    assert int(response.getheader("Content-Length", "")) == len(body)
    assert head_body == b""
    _assert_security_headers(response)

    response, body = _request(httpd, "/api/health", method="OPTIONS")
    assert response.status == 204
    assert response.getheader("Allow") == _ALLOW
    assert body == b""
    _assert_security_headers(response)


def test_snapshot_assembles_all_sections(
    httpd: FactoryDashboardServer, config: DashboardConfig
) -> None:
    response, body = _request(httpd, "/api/snapshot")
    assert response.status == 200
    snapshot = json.loads(body)
    assert snapshot["schema_version"] == SNAPSHOT_SCHEMA_VERSION
    assert snapshot["generated_utc"].endswith("Z")
    assert snapshot["workspace"] == {
        "workspace_id": "workspace-id",
        "workspace_name": "workspace",
        "owner": "owner",
        "hostname": socket.gethostname(),
        "repo_slug": config.repo_slug,
        "state_dir": str(config.state_dir),
    }
    for section in ("drain", "prs", "beads", "budget", "telemetry"):
        assert snapshot[section]["available"] is True
    assert snapshot["drain"]["state"] == "running"
    assert snapshot["drain"]["workers_configured"] == 4
    assert snapshot["prs"]["prs"][0]["bead_id"] == "fd-07"
    assert snapshot["beads"]["factory_ready"] == 2
    assert snapshot["budget"]["spend_usd"] == 2.0
    assert snapshot["telemetry"]["cpu_pct"] == 12.5


@pytest.mark.parametrize(
    ("broken_section", "method"),
    [
        ("drain", "read_drain_snapshot"),
        ("prs", "get_snapshot"),
        ("beads", "get_beads_backlog"),
        ("budget", "get_budget"),
        ("telemetry", "get_system_telemetry"),
    ],
)
def test_snapshot_isolates_collector_failures(
    httpd: FactoryDashboardServer,
    app: DashboardApp,
    monkeypatch: pytest.MonkeyPatch,
    broken_section: str,
    method: str,
) -> None:
    def fail(*_: object) -> None:
        raise RuntimeError("private collector diagnostics")

    source = {"drain": server_module, "prs": app.pr_service}.get(
        broken_section, app.telemetry_service
    )
    monkeypatch.setattr(source, method, fail)
    response, body = _request(httpd, "/api/snapshot")
    assert response.status == 200
    assert b"private collector diagnostics" not in body
    snapshot = json.loads(body)
    for section in ("drain", "prs", "beads", "budget", "telemetry"):
        if section == broken_section:
            assert snapshot[section]["available"] is False
            assert snapshot[section]["error"]
        else:
            assert snapshot[section]["available"] is True


def test_reviews_index_and_artifacts(
    httpd: FactoryDashboardServer, config: DashboardConfig
) -> None:
    review_dir = config.state_dir / "reviews" / "fd-07"
    review_dir.mkdir(parents=True)
    (review_dir / "round-1-chair1-astra.md").write_text(
        "# Review\n- Verdict: APPROVE\n\nReady for merge.\n", encoding="utf-8"
    )
    response, body = _request(httpd, "/api/reviews")
    assert response.status == 200
    index = json.loads(body)
    assert list(index) == ["fd-07"]
    summary = index["fd-07"][0]
    assert summary["round_num"] == 1
    assert summary["verdict"] == "APPROVE"

    response, body = _request(httpd, "/api/reviews/fd%2D07")
    assert response.status == 200
    assert json.loads(body) == [{"summary": summary, "body_md": "Ready for merge."}]

    response, body = _request(httpd, "/api/reviews/fd-08")
    _assert_problem(response, body, 404, "not_found")


@pytest.mark.parametrize("bead_id", ["", "%2e%2e", "fd-07%2f..", "a%20b"])
def test_invalid_review_id(httpd: FactoryDashboardServer, bead_id: str) -> None:
    response, body = _request(httpd, f"/api/reviews/{bead_id}")
    _assert_problem(response, body, 400, "invalid_bead_id")


def test_log_tail_and_cursor_delta(httpd: FactoryDashboardServer, config: DashboardConfig) -> None:
    path = config.state_dir / "drain.log"
    initial = _log("warning from naïve retry") + _log("other warning", "fd-08") + _log("error")
    path.write_bytes(initial)
    response, body = _request(httpd, "/api/logs?lines=1&bead=fd-07&level=warn&cursor=")
    assert response.status == 200
    tail = json.loads(body)
    assert tail["available"] is True
    assert tail["next_offset"] == len(initial)
    assert [entry["message"] for entry in tail["entries"]] == ["[fd-07] warning from naïve retry"]

    appended = _log("retry again")
    with path.open("ab") as log:
        log.write(appended + b"[incomplete")
    response, body = _request(httpd, f"/api/logs?cursor={tail['next_offset']}&level=WARN")
    assert response.status == 200
    delta = json.loads(body)
    assert [entry["message"] for entry in delta["entries"]] == ["[fd-07] retry again"]
    assert delta["next_offset"] == len(initial + appended)

    response, body = _request(httpd, "/api/logs?lines=bad&cursor=bad")
    assert response.status == 200
    assert len(json.loads(body)["entries"]) == 5


def test_log_stream_tail_incremental_and_resume(
    httpd: FactoryDashboardServer, config: DashboardConfig
) -> None:
    path = config.state_dir / "drain.log"
    initial = _log("warning 1") + _log("warning 2 café") + _log("warning 3") + _log("normal")
    path.write_bytes(initial)
    url = "/api/logs/stream?lines=2&bead=fd-07&level=WARN"
    with _open_response(httpd, url) as stream:
        _assert_sse(stream)
        first_id, first = _event(stream, "log")
        assert first_id is None
        assert first["message"] == "[fd-07] warning 2 café"
        checkpoint, second = _event(stream, "log")
        assert checkpoint == str(len(initial))
        assert second["message"] == "[fd-07] warning 3"
        assert _frame(stream) == SSE_KEEPALIVE

        appended = _log("warning 4", "fd-99") + _log("warning 5")
        with path.open("ab") as log:
            log.write(appended[:-1])
        assert _frame(stream) == SSE_KEEPALIVE
        with path.open("ab") as log:
            log.write(b"\n")
        event_id, update = _event(stream, "log", skip_keepalives=True)
        assert update["message"] == "[fd-07] warning 5"
        assert event_id == str(len(initial + appended))

    assert checkpoint is not None
    latest = _log("warning 6")
    with path.open("ab") as log:
        log.write(latest)
    with _open_available_stream(
        httpd, url.replace("lines=2", "lines=1"), headers={"Last-Event-ID": checkpoint}
    ) as stream:
        _assert_sse(stream)
        first_id, first = _event(stream, "log")
        last_id, last = _event(stream, "log")
        assert first_id is None
        assert first["message"] == "[fd-07] warning 5"
        assert last_id == str(len(initial + appended + latest))
        assert last["message"] == "[fd-07] warning 6"


def test_log_stream_initial_tail_waits_for_complete_record(
    httpd: FactoryDashboardServer, config: DashboardConfig
) -> None:
    path = config.state_dir / "drain.log"
    initial = _log("warning before pending record") + _log("normal")
    pending = _log("warning from café")
    split = pending.index("é".encode()) + 1
    path.write_bytes(initial + pending[:split])

    with _open_response(httpd, "/api/logs/stream?lines=1&bead=fd-07&level=WARN") as stream:
        checkpoint, entry = _event(stream, "log")
        assert entry["message"] == "[fd-07] warning before pending record"
        assert checkpoint == str(len(initial))
        assert _frame(stream) == SSE_KEEPALIVE

        with path.open("ab") as log:
            log.write(pending[split:])
        checkpoint, entry = _event(stream, "log", skip_keepalives=True)
        assert entry["message"] == "[fd-07] warning from café"
        assert checkpoint == str(len(initial + pending))
        assert _frame(stream) == SSE_KEEPALIVE


@pytest.mark.parametrize("start_mid_record", [False, True], ids=["delta", "tail"])
def test_log_stream_recovers_after_oversized_record(
    httpd: FactoryDashboardServer, config: DashboardConfig, start_mid_record: bool
) -> None:
    path = config.state_dir / "drain.log"
    initial = _log("before oversized record")
    oversized = _log("x" * (768 * 1024))
    following = _log("after oversized record")
    path.write_bytes(initial + (oversized[:-1] if start_mid_record else b""))

    with _open_response(httpd, "/api/logs/stream") as stream:
        if not start_mid_record:
            checkpoint, entry = _event(stream, "log")
            assert entry["message"] == "[fd-07] before oversized record"
            assert checkpoint == str(len(initial))
            with path.open("ab") as log:
                log.write(oversized[:-1])
        assert _frame(stream) == SSE_KEEPALIVE

        with path.open("ab") as log:
            log.write(b"\n" + following)
        checkpoint, entry = _event(stream, "log", skip_keepalives=True)
        assert entry["message"] == "[fd-07] after oversized record"
        assert checkpoint == str(len(initial + oversized + following))
        assert _frame(stream) == SSE_KEEPALIVE


@contextmanager
def _open_available_stream(
    httpd: FactoryDashboardServer, path: str, *, headers: dict[str, str] | None = None
) -> Iterator[HTTPResponse]:
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        with _open_response(httpd, path, headers=headers) as response:
            if response.status == 200:
                yield response
                return
            _assert_problem(response, response.read(), 503, "sse_unavailable")
        time.sleep(0.01)
    pytest.fail("Disconnected stream did not release its slot")


def test_log_stream_recovers_when_missing_log_appears(
    httpd: FactoryDashboardServer, config: DashboardConfig
) -> None:
    with _open_response(httpd, "/api/logs/stream", headers={"Last-Event-ID": "0"}) as stream:
        _assert_sse(stream)
        assert _frame(stream) == SSE_KEEPALIVE
        data = _log("new file")
        (config.state_dir / "drain.log").write_bytes(data)
        event_id, update = _event(stream, "log", skip_keepalives=True)
        assert event_id == str(len(data))
        assert update["message"] == "[fd-07] new file"


def test_log_stream_reads_all_records_from_new_log(
    httpd: FactoryDashboardServer, config: DashboardConfig
) -> None:
    messages = ("first record", "second record", "third record")
    data = b"".join(_log(message) for message in messages)

    with _open_response(httpd, "/api/logs/stream?lines=1") as stream:
        _assert_sse(stream)
        assert _frame(stream) == SSE_KEEPALIVE
        pending = config.state_dir / "drain.log.pending"
        pending.write_bytes(data)
        pending.replace(config.state_dir / "drain.log")

        for message, checkpoint in zip(messages, (None, None, str(len(data))), strict=True):
            event_id, entry = _event(stream, "log", skip_keepalives=True)
            assert entry["message"] == f"[fd-07] {message}"
            assert event_id == checkpoint
        assert _frame(stream) == SSE_KEEPALIVE


def test_snapshot_events_deduplicate_and_emit_changes(
    httpd: FactoryDashboardServer, app: DashboardApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = itertools.count()
    monkeypatch.setattr(server_module, "utc_now", lambda: f"snapshot-{next(clock)}")
    telemetry = app.telemetry_service
    assert isinstance(telemetry, _TelemetrySource)
    with _open_response(httpd, "/api/events") as stream:
        _assert_sse(stream)
        _, initial = _event(stream, "snapshot")
        assert initial["generated_utc"] == "snapshot-0"
        assert _frame(stream) == SSE_KEEPALIVE

        telemetry.cpu_pct = 25.0
        _, snapshot = _event(stream, "snapshot", skip_keepalives=True)
        assert snapshot["generated_utc"] != initial["generated_utc"]
        assert isinstance(snapshot["telemetry"], dict)
        assert snapshot["telemetry"]["cpu_pct"] == 25.0


def test_sse_limits_shared_between_endpoints_and_released(httpd: FactoryDashboardServer) -> None:
    with _open_response(httpd, "/api/events") as stream:
        _assert_sse(stream)
        _event(stream, "snapshot")
        for path in ("/api/events", "/api/logs/stream"):
            response, body = _request(httpd, path)
            _assert_problem(response, body, 503, "sse_unavailable")
        response, body = _request(httpd, "/api/logs/stream", method="HEAD")
        _assert_sse(response)
        assert body == b""
    with _open_available_stream(httpd, "/api/logs/stream") as stream:
        _assert_sse(stream)
        assert _frame(stream) == SSE_KEEPALIVE


def test_shutdown_wakes_sleeping_sse_client(config: DashboardConfig, app: DashboardApp) -> None:
    config = replace(config, sse_poll_interval_s=60.0)
    app = DashboardApp(config, app.pr_service, app.telemetry_service, app.static_dir)
    with _running_server(config, app) as httpd, _open_response(httpd, "/api/events") as stream:
        _assert_sse(stream)
        _event(stream, "snapshot")
        httpd.shutdown()
        assert app.shutdown_event.is_set()
        assert stream.read() == b""


def test_shutdown_closes_sse_connection_during_collection(
    httpd: FactoryDashboardServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    collecting = threading.Event()
    release = threading.Event()

    def paused_drain(_: Path) -> DrainSnapshot:
        collecting.set()
        release.wait()
        return DrainSnapshot()

    monkeypatch.setattr(server_module, "read_drain_snapshot", paused_drain)
    try:
        with _open_response(httpd, "/api/events") as stream:
            _assert_sse(stream)
            assert collecting.wait(timeout=2)
            httpd.shutdown()
            assert stream.read() == b""
    finally:
        release.set()


def test_proxy_base_path_for_stripped_and_forwarded_requests(httpd: FactoryDashboardServer) -> None:
    response, body = _request(httpd, "/", headers={"X-Forwarded-Prefix": _PREFIX})
    assert response.status == 200
    assert b'window.__BASE_PATH__ = ""' in body

    headers = {"Host": _EXTERNAL, "X-Forwarded-Prefix": _PREFIX}
    for path in ("/", f"{_PREFIX}/"):
        response, body = _request(httpd, path, headers=headers)
        assert response.status == 200
        assert f'window.__BASE_PATH__ = "{_PREFIX}"'.encode() in body
        assert b"{{BASE_PATH}}" not in body
    for path in ("/api/health", f"{_PREFIX}/api/health"):
        response, body = _request(httpd, path, headers=headers)
        assert response.status == 200
        assert json.loads(body)["ok"] is True

    response, body = _request(httpd, f"{_PREFIX}?view=logs", headers=headers)
    assert response.status == 307
    assert response.getheader("Location") == f"{_PREFIX}/?view=logs"
    assert body == b""
    _assert_security_headers(response)
    response, body = _request(httpd, f"{_PREFIX}-other/api/health", headers=headers)
    _assert_problem(response, body, 404, "not_found")
    response, body = _request(
        httpd, "/", headers={"Host": _EXTERNAL, "X-Forwarded-Prefix": "/../unsafe"}
    )
    assert response.status == 200
    assert b'window.__BASE_PATH__ = "/configured"' in body


def test_missing_index_uses_dark_fallback(httpd: FactoryDashboardServer, app: DashboardApp) -> None:
    (app.static_dir / "index.html").unlink()
    response, body = _request(httpd, "/", headers={"Host": _EXTERNAL})
    assert response.status == 200
    assert response.getheader("Content-Type") == "text/html; charset=utf-8"
    assert b'name="color-scheme" content="dark"' in body
    assert b'href="/configured/api/snapshot"' in body


def test_default_app_serves_bundled_static_files(config: DashboardConfig) -> None:
    with _running_server(config) as httpd:
        response, body = _request(httpd, "/")
        assert response.status == 200
        assert b'<script src="./static/app.js"></script>' in body


def test_static_assets_must_be_flat_regular_files(
    httpd: FactoryDashboardServer, app: DashboardApp, tmp_path: Path
) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"private")
    (app.static_dir / "symlink.txt").symlink_to(secret)
    (app.static_dir / "internal.txt").symlink_to(app.static_dir / "app.js")
    (app.static_dir / "nested").mkdir()
    (app.static_dir / "nested" / "app.js").write_bytes(b"nested")
    os.mkfifo(app.static_dir / "pipe")
    (app.static_dir / "binary.unknown_ext").write_bytes(b"\x00\xff")

    headers = {"Host": _EXTERNAL, "X-Forwarded-Prefix": _PREFIX}
    response, body = _request(httpd, f"{_PREFIX}/static/app.js", headers=headers)
    assert response.status == 200
    assert "javascript" in response.getheader("Content-Type", "")
    assert body == b"window.ready = true;\n"
    _assert_security_headers(response)
    response, body = _request(httpd, "/static/binary.unknown_ext")
    assert response.status == 200
    assert response.getheader("Content-Type") == "application/octet-stream"
    assert body == b"\x00\xff"
    for name in (
        "",
        ".",
        "..",
        "../secret.txt",
        "%2e%2e%2fsecret.txt",
        "%2e%2e%5csecret.txt",
        "nested",
        "nested/app.js",
        "symlink.txt",
        "internal.txt",
        "missing.txt",
        "app.js%00",
        "pipe",
    ):
        response, body = _request(httpd, f"/static/{name}")
        _assert_problem(response, body, 404, "not_found")


@pytest.mark.parametrize(
    ("hosts", "status", "problem_type"),
    [
        (("127.0.0.1", "localhost"), 400, "duplicate_host"),
        (("127.0.0.1", "127.0.0.1"), 400, "duplicate_host"),
        (("disallowed.example.test",), 421, "host_not_allowed"),
        ((), 421, "host_not_allowed"),
    ],
)
def test_host_validation(
    httpd: FactoryDashboardServer, hosts: tuple[str, ...], status: int, problem_type: str
) -> None:
    connection = _connect(httpd)
    try:
        connection.putrequest("GET", "/api/health", skip_host=True)
        for host in hosts:
            connection.putheader("Host", host)
        connection.endheaders()
        with connection.getresponse() as response:
            _assert_problem(response, response.read(), status, problem_type)
    finally:
        connection.close()


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "TRACE", "CONNECT"])
def test_rejects_other_methods(httpd: FactoryDashboardServer, method: str) -> None:
    response, body = _request(
        httpd, "/api/snapshot", method=method, headers={"Expect": "100-continue"}
    )
    assert response.getheader("Allow") == _ALLOW
    _assert_problem(response, body, 405, "method_not_allowed")


def _write_drain(config: DashboardConfig, slug: str) -> None:
    (config.state_dir / "drain-status.json").write_text(
        json.dumps({"state": "running", "updated_utc": utc_now(), "repo_slug": slug}),
        encoding="utf-8",
    )


def test_default_app_warm_primes_and_stops_on_shutdown(
    config: DashboardConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[threading.Event | None] = []

    def fake_warm(
        self: TelemetryService, *, delay_s: float = 0.25, stop_event: threading.Event | None = None
    ) -> None:
        calls.append(stop_event)

    monkeypatch.setattr(TelemetryService, "warm_prime", fake_warm)
    default_app = DashboardApp(config)
    assert calls == [default_app.shutdown_event]
    default_app._stop_streams()
    assert calls[0] is not None and calls[0].is_set()
    DashboardApp(config, telemetry_service=_TelemetrySource(config.repo_dir))
    assert len(calls) == 1


def _offline_app(cfg: DashboardConfig) -> DashboardApp:
    return DashboardApp(
        cfg,
        pr_service=PRReviewsService(cfg.state_dir, cfg.repo_slug, runner=_pr_runner),
        telemetry_service=_TelemetrySource(cfg.repo_dir),
    )


def test_workspace_identity_fallbacks(config: DashboardConfig) -> None:
    cfg = replace(
        config,
        workspace_name="",
        workspace_owner="",
        base_path="/@alice/ws.main/apps/factory-dashboard",
    )
    ws = _offline_app(cfg).build_snapshot()
    assert (ws.workspace.owner, ws.workspace.workspace_name) == ("alice", "ws")
    cfg = replace(cfg, base_path="/configured")
    ws = _offline_app(cfg).build_snapshot()
    assert ws.workspace.owner == ""
    assert ws.workspace.workspace_name == socket.gethostname()


def _slug_app(
    config: DashboardConfig, slug: str, calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> DashboardApp:
    cfg = replace(config, repo_slug=slug)

    def runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return _pr_runner(cmd, **kw)

    monkeypatch.setattr(pr_reviews_module.subprocess, "run", runner)
    engine = server_module.AnalyticsEngine(
        cfg.state_dir / "drain-runs.jsonl", beads_loader=lambda: []
    )
    return DashboardApp(
        cfg, telemetry_service=_TelemetrySource(cfg.repo_dir), analytics_engine=engine
    )


def test_pr_service_uses_latest_drain_slug(
    config: DashboardConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_drain(config, "o/from-drain")
    calls: list[list[str]] = []
    app = _slug_app(config, "", calls, monkeypatch)
    assert app.pr_service.get_snapshot().error == "repo_slug not configured"
    snap = app.build_snapshot()
    assert snap.workspace.repo_slug == "o/from-drain"
    assert snap.prs.repo_slug == "o/from-drain" and snap.prs.available
    assert "o/from-drain" in calls[0]
    prs = app.pr_service.get_snapshot()
    assert prs.available and prs.repo_slug == "o/from-drain" and len(calls) == 1

    (config.state_dir / "drain-status.json").unlink()
    assert app.build_snapshot().prs.error == "repo_slug not configured"
    assert app.pr_service.get_snapshot().error == "repo_slug not configured"
    assert len(calls) == 1


def test_config_slug_wins_over_drain(
    config: DashboardConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_drain(config, "o/from-drain")
    calls: list[list[str]] = []
    snap = _slug_app(config, "o/explicit", calls, monkeypatch).build_snapshot()
    assert snap.workspace.repo_slug == "o/explicit"
    assert snap.prs.repo_slug == "o/explicit"
    assert "o/explicit" in calls[0]


def test_error_when_config_and_drain_slug_empty(
    config: DashboardConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_drain(config, "")
    calls: list[list[str]] = []
    snap = _slug_app(config, "", calls, monkeypatch).build_snapshot()
    assert not snap.prs.available and snap.prs.error == "repo_slug not configured" and not calls


def test_overlapping_snapshots_use_their_own_drain_slug(
    config: DashboardConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviews_started = threading.Event()
    resume_reviews = threading.Event()

    def read_reviews(state_dir: Path) -> dict[str, tuple[ReviewSummary, ...]]:
        if threading.current_thread() is not threading.main_thread():
            reviews_started.set()
            assert resume_reviews.wait(5)
        return {}

    monkeypatch.setattr(pr_reviews_module, "list_review_summaries", read_reviews)
    app = _slug_app(config, "", [], monkeypatch)
    _write_drain(config, "o/first")
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(app.build_snapshot)
        try:
            assert reviews_started.wait(5)
            _write_drain(config, "o/second")
            assert app.build_snapshot().prs.repo_slug == "o/second"
        finally:
            resume_reviews.set()
        assert first.result(timeout=5).prs.repo_slug == "o/first"
    assert app.pr_service.get_snapshot().repo_slug == "o/second"


_SYNTH_SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0"


def _write_analytics_run(config: DashboardConfig) -> None:
    run = {
        "bead_id": "fd-07",
        "title": f"=cmd {_SYNTH_SECRET}",
        "outcome": "merged",
        "wall_s": 10,
        "cost_usd": 1.5,
        "ts_utc": "2026-12-16T10:00:00Z",
        "merge_sha": "abc",
        "failure_reason": f"details {_SYNTH_SECRET}",
    }
    (config.state_dir / "drain-runs.jsonl").write_text(json.dumps(run) + "\n", encoding="utf-8")


def test_snapshot_and_analytics_endpoint(
    httpd: FactoryDashboardServer, app: DashboardApp, config: DashboardConfig
) -> None:
    app.analytics_engine = server_module.AnalyticsEngine(
        config.state_dir / "drain-runs.jsonl", beads_loader=lambda: [], cache_ttl_s=0
    )
    _write_analytics_run(config)
    response, body = _request(httpd, "/api/analytics")
    assert response.status == 200
    _assert_security_headers(response)
    data = json.loads(body)
    assert data["available"] is True
    (task,) = data["tasks"]
    assert task["bead_id"] == "fd-07"
    assert task["title"] == "=cmd [REDACTED]"
    assert task["runs"][0]["failure_reason"] == "details [REDACTED]"
    assert _SYNTH_SECRET.encode() not in body
    _, snap = _request(httpd, "/api/snapshot")
    assert json.loads(snap)["analytics"]["tasks"][0]["bead_id"] == "fd-07"


def test_analytics_csv_views_and_errors(
    httpd: FactoryDashboardServer, app: DashboardApp, config: DashboardConfig
) -> None:
    app.analytics_engine = server_module.AnalyticsEngine(
        config.state_dir / "drain-runs.jsonl", beads_loader=lambda: [], cache_ttl_s=0
    )
    _write_analytics_run(config)
    for view in ("tasks", "epics", "hourly", "daily", "monthly"):
        response, body = _request(httpd, f"/api/analytics.csv?view={view}")
        assert response.status == 200
        assert (response.getheader("Content-Type") or "").startswith("text/csv")
        assert (
            response.getheader("Content-Disposition")
            == f'attachment; filename="analytics-{view}.csv"'
        )
        _assert_security_headers(response)
        assert body.splitlines()[0]
    _, tasks = _request(httpd, "/api/analytics.csv")
    assert b"'=cmd [REDACTED]" in tasks
    assert _SYNTH_SECRET.encode() not in tasks
    response, body = _request(httpd, "/api/analytics.csv?view=bogus")
    _assert_problem(response, body, 400, "invalid_view")
    response, body = _request(httpd, "/api/analytics.csv?view=tasks", method="HEAD")
    assert response.status == 200
    assert body == b""
    assert response.getheader("Content-Disposition") == 'attachment; filename="analytics-tasks.csv"'
    _assert_security_headers(response)


@pytest.mark.parametrize("path", ["/api/analytics", "/api/analytics.csv?view=tasks"])
def test_analytics_routes_enforce_host_and_method(httpd: FactoryDashboardServer, path: str) -> None:
    response, body = _request(httpd, path, headers={"Host": "disallowed.example.test"})
    _assert_problem(response, body, 421, "host_not_allowed")
    response, body = _request(httpd, path, method="POST")
    _assert_problem(response, body, 405, "method_not_allowed")
    assert response.getheader("Allow") == _ALLOW


def test_analytics_failure_and_scrub(
    httpd: FactoryDashboardServer, app: DashboardApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom() -> None:
        raise RuntimeError("secret")

    monkeypatch.setattr(app.analytics_engine, "snapshot", boom)
    response, body = _request(httpd, "/api/analytics")
    assert response.status == 200
    assert json.loads(body)["available"] is False
    assert b"secret" not in body
    assert server_module.scrub_json({"a": ["ghp_" + "a" * 36, 1]}) == {"a": ["[REDACTED]", 1]}


def test_snapshot_and_events_scrub_recent_runs_and_sum_redacted_lane_counts(
    httpd: FactoryDashboardServer, config: DashboardConfig
) -> None:
    other_token = "ghp_" + "Z" * 20
    lanes = [_SYNTH_SECRET, other_token, _SYNTH_SECRET, "[REDACTED]", "quick"]
    runs = [
        {"bead_id": "fd-07", "outcome": "failed", "lane": lane, "failure_reason": f"boom {lane}"}
        for lane in lanes
    ]
    (config.state_dir / "drain-runs.jsonl").write_text(
        "".join(json.dumps(run) + "\n" for run in runs), encoding="utf-8"
    )
    _, body = _request(httpd, "/api/snapshot")
    with _open_response(httpd, "/api/events") as stream:
        _assert_sse(stream)
        _, event = _event(stream, "snapshot")
    for payload in (json.loads(body), event):
        serialized = json.dumps(payload)
        assert _SYNTH_SECRET not in serialized and other_token not in serialized
        drain = payload["drain"]
        assert isinstance(drain, dict)
        assert drain["recent_runs"][0]["failure_reason"] == "boom [REDACTED]"
        assert drain["metrics"]["by_lane"] == {"[REDACTED]": 4, "quick": 1}


def test_snapshot_and_events_scrub_review_index_keys_and_merge_collisions(
    httpd: FactoryDashboardServer, config: DashboardConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    configured_secret = "test-coder-credential"
    monkeypatch.setenv("CODER_API_TOKEN", configured_secret)
    for round_num, bead_id in enumerate((_SYNTH_SECRET, configured_secret, "fd-07"), start=1):
        review_dir = config.state_dir / "reviews" / bead_id
        review_dir.mkdir(parents=True)
        (review_dir / f"round-{round_num}-chair.md").write_text(
            "# Review\n- Verdict: APPROVE\n\nReady for merge.\n", encoding="utf-8"
        )

    response, body = _request(httpd, "/api/snapshot")
    assert response.status == 200
    with _open_response(httpd, "/api/events") as stream:
        _assert_sse(stream)
        _, event = _event(stream, "snapshot")
    for payload in (json.loads(body), event):
        serialized = json.dumps(payload)
        assert _SYNTH_SECRET not in serialized and configured_secret not in serialized
        prs = payload["prs"]
        assert isinstance(prs, dict)
        assert {
            bead_id: sorted((review["round_num"], review["bead_id"]) for review in reviews)
            for bead_id, reviews in prs["review_index"].items()
        } == {
            "[REDACTED]": [(1, "[REDACTED]"), (2, "[REDACTED]")],
            "fd-07": [(3, "fd-07")],
        }


@pytest.mark.parametrize(
    ("task_count", "failure_reason"),
    [(100, "x" * 4096), (100, "é" * 2048), (101, "")],
    ids=["ascii-byte-budget", "escaped-byte-budget", "task-cap"],
)
def test_snapshot_detail_budget_preserves_fleet_totals_and_full_local_endpoint(
    httpd: FactoryDashboardServer,
    app: DashboardApp,
    config: DashboardConfig,
    task_count: int,
    failure_reason: str,
) -> None:
    path = config.state_dir / "drain-runs.jsonl"
    app.analytics_engine = server_module.AnalyticsEngine(path, beads_loader=lambda: [])
    with path.open("w", encoding="utf-8") as stream:
        for n in range(task_count):
            for attempt in range(6 if n == task_count - 1 and not failure_reason else 5):
                run = {
                    "bead_id": f"fd-{n:03d}",
                    "outcome": "merged" if attempt == 0 else "failed",
                    "merge_sha": "abc" if attempt == 0 else "",
                    "exact_cost_usd": 1.0 if attempt == 0 else 0.0,
                    "failure_reason": failure_reason,
                    "ts_utc": utc_now(),
                }
                stream.write(json.dumps(run, ensure_ascii=False) + "\n")

    response, body = _request(httpd, "/api/snapshot")
    assert response.status == 200
    assert len(body) <= MAX_BODY_BYTES
    snapshot = json.loads(body)
    analytics = snapshot["analytics"]
    assert analytics["truncated"] is True
    assert 0 < len(analytics["tasks"]) < task_count
    assert analytics["tasks_total"] == analytics["tasks_merged"] == task_count
    assert snapshot["telemetry"]["cpu_pct"] == 12.5
    fleet = parse_workspace_analytics(FleetTarget(slug="test"), snapshot)
    (project,) = fleet.projects
    assert project.total_tasks == project.merged_tasks == task_count
    assert project.attributed_cost_usd == task_count
    assert project.cost_per_merged_task_usd == 1.0

    _, full_body = _request(httpd, "/api/analytics")
    full = json.loads(full_body)
    assert len(full["tasks"]) == task_count
    assert analytics["hourly"] == full["hourly"]
    if failure_reason:
        assert full["tasks"][0]["runs"][0]["failure_reason"] == failure_reason
    else:
        assert len(analytics["tasks"][0]["runs"]) == 5
        assert len(full["tasks"][0]["runs"]) == 6


def test_snapshot_reserves_analytics_summary_before_recent_runs(
    httpd: FactoryDashboardServer, app: DashboardApp, config: DashboardConfig
) -> None:
    path = config.state_dir / "drain-runs.jsonl"
    app.analytics_engine = server_module.AnalyticsEngine(
        path, beads_loader=lambda: [], cache_ttl_s=0
    )
    runs = [
        {
            "bead_id": f"fd-{i:02d}",
            "outcome": "merged",
            "merge_sha": "abc",
            "exact_cost_usd": 1,
            "failure_reason": "",
        }
        for i in range(50)
    ]

    def write_runs() -> None:
        path.write_text("".join(json.dumps(run) + "\n" for run in runs), encoding="utf-8")

    write_runs()
    # Leave less space than the analytics summary needs with all 50 runs present.
    base = replace(app.build_snapshot(), analytics=None)
    padding, extra = divmod(MAX_BODY_BYTES - len(json.dumps(base.to_dict())) - 64, len(runs))
    for i, run in enumerate(runs):
        run["failure_reason"] = "x" * (padding + (i < extra))
    write_runs()

    response, body = _request(httpd, "/api/snapshot")
    assert response.status == 200
    assert len(body) <= MAX_BODY_BYTES
    snapshot = json.loads(body)
    assert [run["bead_id"] for run in snapshot["drain"]["recent_runs"]] == [
        run["bead_id"] for run in runs[1:]
    ]
    assert snapshot["drain"]["metrics"]["total_runs"] == 50
    assert snapshot["drain"]["workers_configured"] == 4
    assert snapshot["telemetry"]["cpu_pct"] == 12.5
    (project,) = parse_workspace_analytics(FleetTarget(slug="test"), snapshot).projects
    assert project.total_tasks == project.merged_tasks == project.attributed_cost_usd == 50


def test_snapshot_limits_oversized_history_outside_analytics(
    httpd: FactoryDashboardServer, app: DashboardApp, config: DashboardConfig
) -> None:
    path = config.state_dir / "drain-runs.jsonl"
    app.analytics_engine = server_module.AnalyticsEngine(path, beads_loader=lambda: [])
    _write_analytics_run(config)
    (config.state_dir / "drain-attempted.json").write_text(
        json.dumps({"fd-07": {"detail": "é" * (MAX_BODY_BYTES // 4)}}), encoding="utf-8"
    )
    (config.state_dir / "drain-status.json").write_text(
        json.dumps({"state": "running", "active_workers": {"builder-1": {"state": "building"}}}),
        encoding="utf-8",
    )

    response, body = _request(httpd, "/api/snapshot")
    assert response.status == 200
    assert len(body) <= MAX_BODY_BYTES
    snapshot = json.loads(body)
    assert snapshot["drain"]["attempted"] == []
    assert snapshot["drain"]["active_workers"][0]["worker_id"] == "builder-1"
    assert snapshot["drain"]["metrics"]["total_runs"] == 1
    assert snapshot["prs"]["prs"][0]["bead_id"] == "fd-07"
    assert snapshot["telemetry"]["cpu_pct"] == 12.5
    assert snapshot["analytics"]["tasks_total"] == snapshot["analytics"]["tasks_merged"] == 1


def test_snapshot_and_events_reuse_only_bounded_analytics_detail(
    httpd: FactoryDashboardServer, app: DashboardApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = tuple(TaskAttemptSummary(str(i), "merged", "closed", "", 1, 1, 1) for i in range(9))
    tasks = tuple(TaskCostRollup(f"fd-{i}", "", "closed", runs=runs) for i in range(4000))
    source = AnalyticsSnapshot(available=True, total_raw_cost_usd=12.5, tasks=tasks)
    monkeypatch.setattr(app.analytics_engine, "snapshot", lambda: source)
    convert = models_module.to_plain
    attempts_converted: list[TaskAttemptSummary] = []

    def track_conversion(obj: object) -> object:
        if isinstance(obj, TaskAttemptSummary):
            attempts_converted.append(obj)
        return convert(obj)

    monkeypatch.setattr(models_module, "to_plain", track_conversion)
    _, body = _request(httpd, "/api/snapshot")
    out = json.loads(body)["analytics"]
    assert out["tasks_total"] == 4000
    assert out["truncated"] is True
    assert out["total_raw_cost_usd"] == 12.5
    assert len(out["tasks"]) == server_module.SNAPSHOT_MAX_TASKS
    kept_runs = list(runs[-server_module.SNAPSHOT_MAX_RUNS_PER_TASK :])
    assert len(out["tasks"][0]["runs"]) == len(kept_runs)
    assert attempts_converted == kept_runs * server_module.SNAPSHOT_MAX_TASKS

    _, next_body = _request(httpd, "/api/snapshot")
    assert json.loads(next_body)["analytics"] == out
    with _open_response(httpd, "/api/events") as stream:
        _, event = _event(stream, "snapshot")
        assert event["analytics"] == out
        assert _frame(stream) == SSE_KEEPALIVE
    assert len(attempts_converted) == server_module.SNAPSHOT_MAX_TASKS * len(kept_runs)

    # A new engine result invalidates the preview even with the same timestamp.
    source = replace(source, tasks=tasks[-1:], total_raw_cost_usd=4)
    _, updated = _request(httpd, "/api/snapshot")
    preview = json.loads(updated)["analytics"]
    assert preview["tasks_total"] == 1
    assert preview["tasks"][0]["bead_id"] == tasks[-1].bead_id
    assert preview["total_raw_cost_usd"] == 4
    assert attempts_converted == kept_runs * (server_module.SNAPSHOT_MAX_TASKS + 1)


def test_snapshot_keeps_newest_history_samples_within_byte_budget(
    app: DashboardApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    history = tuple(
        models_module.TelemetrySample(ts_utc=f"2026-12-16T00:00:{n:05d}Z", cpu_pct=float(n % 100))
        for n in range(20_000)
    )
    app.telemetry_service.get_system_telemetry = lambda: SystemTelemetry(  # type: ignore[method-assign]
        available=True, history=history
    )
    payload = app.snapshot_payload()
    kept = payload["telemetry"]["history"]
    assert len(json.dumps(payload)) <= models_module.MAX_SNAPSHOT_BYTES
    assert 0 < len(kept) < len(history)
    assert kept[-1]["ts_utc"] == history[-1].ts_utc
    assert kept == [s.to_dict() for s in history[-len(kept) :]]


def test_snapshot_keeps_small_history_with_large_drain_metadata(
    httpd: FactoryDashboardServer,
    app: DashboardApp,
    config: DashboardConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = {f"fd-{i:04d}": {"outcome": "failed", "detail": "x" * 500} for i in range(2_000)}
    (config.state_dir / "drain-attempted.json").write_text(json.dumps(attempts), encoding="utf-8")
    sample = models_module.TelemetrySample(ts_utc="2026-12-16T00:00:00Z", cpu_pct=12.5)
    monkeypatch.setattr(
        app.telemetry_service,
        "get_system_telemetry",
        lambda: SystemTelemetry(available=True, history=(sample,)),
    )

    response, body = _request(httpd, "/api/snapshot")
    assert response.status == 200
    assert MAX_BODY_BYTES // 2 < len(body) <= MAX_BODY_BYTES
    snapshot = json.loads(body)
    assert len(snapshot["drain"]["attempted"]) == len(attempts)
    assert snapshot["telemetry"]["history"] == [sample.to_dict()]
