"""Serve the read-only Fleet Mission Control UI, API, and event streams."""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import mimetypes
import os
import socket
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import suppress
from functools import partial
from http import HTTPStatus
from http.client import HTTPConnection, HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol, cast
from urllib.parse import parse_qs, quote, unquote
from urllib.request import HTTPHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from factory_dashboard import __version__
from factory_dashboard.fleet_aggregator import FleetAggregator
from factory_dashboard.fleet_discovery import FleetDiscoveryService
from factory_dashboard.fleet_proxy import (
    FleetProxy,
    ProxyError,
    ProxyRoute,
    _NoRedirectHandler,
    parse_fleet_proxy_path,
    strip_upstream_headers,
)
from factory_dashboard.fleet_store import CapacitySampler, FleetOutcomeStore, Row
from factory_dashboard.log_stream import SSE_KEEPALIVE, format_sse_event
from factory_dashboard.models import (
    FLEET_SCHEMA_VERSION,
    DashboardConfig,
    FleetAnalyticsSnapshot,
    FleetOverviewSnapshot,
)
from factory_dashboard.outcomes_roi import (
    SecretAudit,
    audit_state,
    enrich_snapshot,
    scrub_audit_text,
)
from factory_dashboard.security import (
    SECURITY_HEADERS,
    build_security_policy,
    resolve_base_path,
    rewrite_location_header,
    validate_host_headers,
)
from factory_dashboard.server import OUTCOMES_CSV_VIEWS, outcomes_csv, scrub_outcomes
from factory_dashboard.telemetry import HostTelemetrySampler, scrub_secret

_ALLOWED_METHODS = ("GET", "HEAD", "OPTIONS")
_ALLOW = ", ".join(_ALLOWED_METHODS)
_PLACEHOLDER = b"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="color-scheme" content="dark">
<title>Fleet Mission Control</title></head><body><h1>Fleet Mission Control</h1>
<p><a href="{{BASE_PATH}}/api/fleet/overview">Fleet overview (JSON)</a></p></body></html>"""
_CSV_VIEWS: dict[str, tuple[str, tuple[str, ...]]] = {
    "projects": (
        "projects",
        (
            "slug",
            "repo_slug",
            "total_tasks",
            "merged_tasks",
            "total_wall_s",
            "raw_cost_usd",
            "attributed_cost_usd",
            "litellm_spend_usd",
            "cost_per_merged_task_usd",
        ),
    ),
    "tasks": (
        "tasks",
        (
            "project_slug",
            "bead_id",
            "title",
            "live_status",
            "epic_id",
            "lane",
            "attempts",
            "merged",
            "first_try_merged",
            "total_wall_s",
            "raw_cost_usd",
            "attributed_cost_usd",
            "pr_url",
            "merge_sha",
            "first_ts_utc",
            "last_ts_utc",
        ),
    ),
    "epics": (
        "epics",
        (
            "project_slug",
            "epic_id",
            "title",
            "status",
            "total_tasks",
            "merged_tasks",
            "total_attempts",
            "total_wall_s",
            "raw_cost_usd",
            "attributed_cost_usd",
            "cost_per_merged_task_usd",
        ),
    ),
}
for _view in ("hourly", "daily", "monthly"):
    _CSV_VIEWS[_view] = (
        _view,
        ("bucket", "runs", "merged_runs", "wall_s", "raw_cost_usd", "attributed_cost_usd"),
    )
_FORMULA_PREFIXES = ("=", "+", "-", "@", "＝", "＋", "－", "＠")


def _csv_cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, str):
        if value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(_FORMULA_PREFIXES):
            return "'" + value
    return value


def fleet_analytics_csv(analytics: dict[str, Any], view: str) -> str:
    """Render one analytics view as formula-safe CSV."""
    key, columns = _CSV_VIEWS[view]
    out = io.StringIO()
    # Both CR and LF inside fields must be quoted by the CSV writer.
    writer = csv.writer(out)
    writer.writerow(columns)
    for row in analytics.get(key) or []:
        writer.writerow([_csv_cell(row.get(column)) for column in columns])
    return out.getvalue()


def _scrub_overview_strings(value: Any, token: str) -> Any:
    if isinstance(value, dict):
        # All keys are defined by the fleet overview DTOs.
        return {key: _scrub_overview_strings(item, token) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub_overview_strings(item, token) for item in value]
    return scrub_secret(value, token) if isinstance(value, str) else value


class _LogStreamClient:
    def __init__(self, connection: socket.socket) -> None:
        self.connection = connection
        self.disconnected = threading.Event()
        self._lock = threading.Lock()
        self._upstream: socket.socket | None = None
        self._watcher: threading.Thread | None = None

    def watch(self) -> None:
        watcher = threading.Thread(target=self._watch, daemon=True)
        watcher.start()
        self._watcher = watcher

    def connect_upstream(
        self, address: tuple[str, int], timeout: float, source_address: tuple[str, int] | None
    ) -> socket.socket:
        if self.disconnected.is_set():
            raise ConnectionAbortedError
        upstream = socket.create_connection(address, timeout, source_address)
        try:
            with self._lock:
                if self.disconnected.is_set():
                    raise ConnectionAbortedError
                # Keep a descriptor for shutdown even if HTTPS takes ownership of the socket.
                self._upstream = upstream.dup()
        except BaseException:
            upstream.close()
            raise
        return upstream

    def _watch(self) -> None:
        with suppress(OSError):
            while not self.disconnected.is_set():
                try:
                    # The server closes after this response, so discard any trailing input.
                    if not self.connection.recv(4096):
                        break
                except TimeoutError:
                    continue
        with self._lock:
            self.disconnected.set()
            if self._upstream is not None:
                with self._upstream, suppress(OSError):
                    self._upstream.shutdown(socket.SHUT_RDWR)
                self._upstream = None

    def close(self) -> None:
        if self._watcher is not None:
            self.disconnected.set()
            with suppress(OSError):
                self.connection.shutdown(socket.SHUT_RD)
            self._watcher.join()


class _SocketFactory(Protocol):
    _create_connection: Callable[..., socket.socket]


class _UpstreamHandler(HTTPHandler, HTTPSHandler):
    def __init__(self, log_stream: threading.local) -> None:
        super().__init__()
        self._log_stream = log_stream

    def do_open(
        self, http_class: Callable[..., HTTPConnection], req: Request, **http_conn_args: Any
    ) -> HTTPResponse:
        client: _LogStreamClient | None = getattr(self._log_stream, "client", None)
        if client is None:
            return super().do_open(http_class, req, **http_conn_args)

        def make_connection(host: str, **kwargs: Any) -> HTTPConnection:
            connection = http_class(host, **kwargs)
            # http.client uses this factory before TLS negotiation and response preflight.
            cast(_SocketFactory, connection)._create_connection = client.connect_upstream
            return connection

        return super().do_open(make_connection, req, **http_conn_args)


class FleetApp:
    """Own fleet data sources and the connection limit shared by both SSE routes."""

    def __init__(
        self,
        config: DashboardConfig,
        *,
        static_dir: Path | None = None,
        host_telemetry: bool = True,
        host_sampler: HostTelemetrySampler | None = None,
    ) -> None:
        self.config = config
        if host_telemetry and host_sampler is None:
            host_sampler = HostTelemetrySampler()
        self.host_sampler = host_sampler if host_telemetry else None
        self.policy = build_security_policy(config)
        discovery = partial(
            FleetDiscoveryService,
            coder_url=config.coder_url,
            token_file=config.coder_token_file,
            query=config.coder_workspace_query,
            app_slug=config.coder_app_slug,
            static_targets_file=config.fleet_targets_file,
            cache_ttl_s=config.fleet_cache_ttl_s,
            timeout_s=config.fleet_request_timeout_s,
        )
        self.discovery = discovery()
        self.aggregator = FleetAggregator(
            self.discovery.get_targets,
            coder_url=config.coder_url,
            token_provider=self.discovery.get_token,
            cache_ttl_s=config.fleet_cache_ttl_s,
            request_timeout_s=config.fleet_request_timeout_s,
            max_workers=config.fleet_max_workers,
            host_sampler=self.host_sampler.sample if self.host_sampler is not None else None,
            warehouse_discovery=lambda opener: discovery(opener=opener).get_targets(),
        )
        self._log_stream = threading.local()
        opener = build_opener(
            ProxyHandler({}), _NoRedirectHandler(), _UpstreamHandler(self._log_stream)
        )
        self.proxy = FleetProxy(
            lambda slug: self.discovery.get_target_map().get(slug),
            coder_url=config.coder_url,
            token_provider=self.discovery.get_token,
            timeout_s=config.fleet_request_timeout_s,
            opener=opener.open,
        )
        self.static_dir = (
            static_dir if static_dir is not None else Path(__file__).resolve().parent / "static"
        )
        self.shutdown_event = threading.Event()
        self._sse_lock = threading.Lock()
        self._sse_connections: set[socket.socket] = set()
        self.outcome_store = (
            FleetOutcomeStore(config.outcomes_db_path, human_rate=config.human_hourly_rate_usd)
            if config.outcomes_db_path
            else None
        )
        self._outcomes_lock = threading.Lock()
        self._phase3_cache: tuple[float, dict[str, Any], dict[str, Any]] | None = None
        self._state_audit = SecretAudit(0, 0, False)
        self._secret_worker = threading.Thread(
            target=self._audit_state, name="fleet-state-audit", daemon=True
        )
        self.capacity_sampler = (
            CapacitySampler(
                self.outcome_store, self.aggregator.sample_warehouse, self.shutdown_event
            )
            if self.outcome_store is not None
            else None
        )

    def _register_stream(self, connection: socket.socket) -> bool:
        with self._sse_lock:
            if (
                self.shutdown_event.is_set()
                or len(self._sse_connections) >= self.config.max_sse_clients
            ):
                return False
            self._sse_connections.add(connection)
            return True

    def _unregister_stream(self, connection: socket.socket) -> None:
        with self._sse_lock:
            self._sse_connections.remove(connection)

    def _stop_streams(self) -> None:
        with self._sse_lock:
            self.shutdown_event.set()
            for connection in self._sse_connections:
                with suppress(OSError):
                    # Wake the client even if the handler is blocked on upstream I/O.
                    connection.shutdown(socket.SHUT_RDWR)

    def _read_static(self, name: str) -> bytes | None:
        if name in ("", ".", "..") or any(char in name for char in ("/", "\\", "\x00")):
            return None
        try:
            directory_fd = os.open(self.static_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory_fd)
                try:
                    if stat.S_ISREG(os.fstat(fd).st_mode):
                        with open(fd, "rb", closefd=False) as stream:
                            return stream.read()
                finally:
                    os.close(fd)
            finally:
                os.close(directory_fd)
        except OSError:
            return None
        return None

    def _overview_data(self) -> dict[str, Any]:
        snapshot: FleetOverviewSnapshot = self.aggregator.get_overview()
        data = snapshot.to_dict()
        # The environment credential may differ from the token the aggregator uses.
        env_token = os.environ.get("CODER_API_TOKEN", "").strip(" ")
        if env_token:
            return _scrub_overview_strings(data, env_token)
        return data

    def _audit_state(self) -> None:
        while not self.shutdown_event.is_set():
            self._state_audit = audit_state(self.config.state_dir)
            self.shutdown_event.wait(60)

    def _outcomes_data(self) -> dict[str, Any]:
        raw = self.aggregator.get_outcomes()
        with self._outcomes_lock:
            cache = self._phase3_cache
            now = time.monotonic()
            if cache and cache[1] is raw and now - cache[0] < self.config.fleet_cache_ttl_s:
                return cache[2]
            at = dt.datetime.now(dt.UTC)
            evidence = ([], [], [], [])
            unavailable = False
            if self.outcome_store is not None:
                try:
                    evidence = self.outcome_store.phase3_evidence(at)
                except (OSError, ValueError, sqlite3.Error):
                    unavailable = True
            token = self.discovery.get_token()

            def scrub(value: str) -> str:
                return scrub_audit_text(self.aggregator._scrub(value, token))

            def record_interventions(ledger: Sequence[Row]) -> None:
                nonlocal unavailable
                if self.outcome_store is not None and not unavailable:
                    try:
                        self.outcome_store.record_intervention_results(
                            scrub_outcomes(scrub_outcomes(list(ledger), scrub=scrub)), now=at
                        )
                    except (OSError, ValueError, sqlite3.Error):
                        unavailable = True

            data = enrich_snapshot(
                raw,
                *evidence,
                at,
                self._state_audit,
                human_rate=self.config.human_hourly_rate_usd,
                record_interventions=record_interventions,
            )
            if unavailable:
                data["warehouse_error"] = "Historical warehouse evidence unavailable"
            data = scrub_outcomes(data, scrub=scrub)
            data = scrub_outcomes(data)
            self._phase3_cache = (now, raw, data)
            return data

    def _analytics_data(self) -> dict[str, Any]:
        analytics = self._overview_data().get("analytics")
        if not isinstance(analytics, dict):
            analytics = FleetAnalyticsSnapshot().to_dict()
        return analytics

    def _overview_events(self) -> Iterator[bytes]:
        previous_digest = b""
        while not self.shutdown_event.is_set():
            data = self._overview_data()
            stable = {key: value for key, value in data.items() if key != "generated_utc"}
            stable["workspaces"] = [
                {
                    key: value
                    for key, value in workspace.items()
                    if key not in ("checked_utc", "generated_utc")
                }
                for workspace in data["workspaces"]
            ]
            digest = hashlib.sha256(
                json.dumps(stable, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).digest()
            if digest == previous_digest:
                yield SSE_KEEPALIVE
            else:
                previous_digest = digest
                yield format_sse_event("fleet", data)
            if self.shutdown_event.wait(self.config.sse_poll_interval_s):
                return


class FleetDashboardServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, config: DashboardConfig, app: FleetApp) -> None:
        self.app = app
        super().__init__((config.host, config.port), _FleetHandler)

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        sampler = self.app.capacity_sampler
        if not self.app.shutdown_event.is_set():
            self.app._secret_worker.start()
            if sampler is not None:
                sampler.start()
        try:
            super().serve_forever(poll_interval)
        finally:
            self.app._stop_streams()
            self._join_sampler()

    def shutdown(self) -> None:
        self.app._stop_streams()
        super().shutdown()
        self._join_sampler()

    def _join_sampler(self) -> None:
        if self.app._secret_worker.ident is not None:
            self.app._secret_worker.join()
        sampler = self.app.capacity_sampler
        if sampler is not None and sampler.ident is not None:
            sampler.join()
            self.app.aggregator.close_warehouse_polls()


class _FleetHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    default_request_version = "HTTP/1.0"

    @property
    def _app(self) -> FleetApp:
        return cast(FleetDashboardServer, self.server).app

    def log_message(self, format: str, *args: Any) -> None:
        # The standard access log contains the full request line, including query data.
        pass

    def handle_expect_100(self) -> bool:
        # Each request gets a final response without reading a request body.
        return True

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        self.close_connection = True
        if self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
        if self.headers.defects:
            self._problem(400, "invalid_headers", "The request headers are malformed.")
            return False
        policy = self._app.policy
        status, host, detail = validate_host_headers(self.headers.get_all("Host") or [], policy)
        if status is not None:
            if status == 421:
                detail = "Missing, invalid, or disallowed Host header."
            self._problem(status, host, detail)
            return False
        if self.command not in _ALLOWED_METHODS:
            self._problem(405, "method_not_allowed", "Only read-only methods are supported.")
            return False
        self.base_path = resolve_base_path(host, self.headers.get("X-Forwarded-Prefix"), policy)
        return True

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        # Parser diagnostics can include untrusted request text.
        self.request_version = "HTTP/1.0"
        self._problem(code, "invalid_request", HTTPStatus(code).phrase)

    def end_headers(self) -> None:
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        super().end_headers()

    def _start_response(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Connection", "close")

    def _send_body(
        self,
        status: int,
        content_type: str,
        body: bytes,
        *,
        headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self._start_response(status)
        if status == 405:
            self.send_header("Allow", _ALLOW)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD" and status != 204:
            self.wfile.write(body)

    def _json(self, data: object) -> None:
        self._send_body(200, "application/json", json.dumps(data).encode("utf-8"))

    def _problem(self, status: int, problem_type: str, detail: str) -> None:
        data = {
            "type": problem_type,
            "title": HTTPStatus(status).phrase,
            "status": status,
            "detail": detail,
        }
        self._send_body(status, "application/problem+json", json.dumps(data).encode("utf-8"))

    def _not_found(self) -> None:
        self._problem(404, "not_found", "The requested resource was not found.")

    def do_OPTIONS(self) -> None:
        self._start_response(204)
        self.send_header("Allow", _ALLOW)
        self.end_headers()

    def do_GET(self) -> None:
        path, separator, query = self.path.partition("?")
        if self.base_path and path == self.base_path:
            target = "/" + separator + quote(query, safe="!$&'()*+,;=:@/?%")
            self._start_response(307)
            self.send_header("Location", rewrite_location_header(target, self.base_path))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.base_path and path.startswith(self.base_path + "/"):
            path = path[len(self.base_path) :]

        if path == "/":
            index = self._app._read_static("fleet.html")
            html = _PLACEHOLDER if index is None else index
            self._send_body(
                200,
                "text/html; charset=utf-8",
                html.replace(b"{{BASE_PATH}}", self.base_path.encode()),
            )
        elif path.startswith("/static/"):
            name = unquote(path.removeprefix("/static/"))
            asset = self._app._read_static(name)
            if asset is None:
                self._not_found()
                return
            content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
            self._send_body(200, content_type, asset)
        elif path == "/api/health":
            self._json(
                {
                    "ok": True,
                    "mode": "fleet",
                    "version": __version__,
                    "schema_version": FLEET_SCHEMA_VERSION,
                }
            )
        elif path == "/api/fleet/overview":
            self._json(self._app._overview_data())
        elif path == "/api/fleet/analytics":
            self._json(self._app._analytics_data())
        elif path == "/api/fleet/analytics.csv":
            self._analytics_csv(query)
        elif path == "/api/fleet/outcomes":
            self._json(self._app._outcomes_data())
        elif path == "/api/fleet/insights":
            self._phase3_data("insights")
        elif path == "/api/fleet/interventions":
            self._phase3_data("interventions", "verified_savings_usd_mo")
        elif path == "/api/fleet/outcomes.csv":
            self._outcomes_csv(query)
        elif path == "/api/fleet/events":
            self._serve_stream()
        elif path.startswith("/api/fleet/"):
            self._proxy(path, query)
        else:
            self._not_found()

    do_HEAD = do_GET

    def _phase3_data(self, *keys: str) -> None:
        data = self._app._outcomes_data()
        metadata = (
            "schema_version",
            "generated_utc",
            "warehouse_error",
            "roi_human_hourly_rate_usd",
        )
        self._json({key: data[key] for key in (*metadata, *keys) if key in data})

    def _outcomes_csv(self, query: str) -> None:
        views = parse_qs(query, keep_blank_values=True).get("view", ["outcomes"])
        if len(views) != 1 or views[0] not in OUTCOMES_CSV_VIEWS:
            self._problem(
                400, "invalid_view", "view must be one of: " + ", ".join(OUTCOMES_CSV_VIEWS)
            )
            return
        view = views[0]
        data = self._app._outcomes_data()
        self._send_body(
            200,
            "text/csv; charset=utf-8",
            outcomes_csv(data, view),
            headers=(
                ("Content-Disposition", f'attachment; filename="fleet-outcomes-{view}.csv"'),
                ("Cache-Control", "no-store"),
            ),
        )

    def _analytics_csv(self, query: str) -> None:
        views = parse_qs(query, keep_blank_values=True).get("view", ["projects"])
        if len(views) != 1 or views[0] not in _CSV_VIEWS:
            self._problem(
                400,
                "invalid_view",
                "view must be one of: " + ", ".join(_CSV_VIEWS) + ".",
            )
            return
        view = views[0]
        body = fleet_analytics_csv(self._app._analytics_data(), view).encode("utf-8")
        self._send_body(
            200,
            "text/csv; charset=utf-8",
            body,
            headers=(
                ("Content-Disposition", f'attachment; filename="fleet-analytics-{view}.csv"'),
                ("Cache-Control", "no-store"),
            ),
        )

    def _proxy(self, path: str, query: str) -> None:
        try:
            route = parse_fleet_proxy_path(path, query)
            if route.is_sse:
                self._serve_stream(route)
                return
            result = self._app.proxy.fetch(route)
        except ProxyError as error:
            self._problem(error.status, error.problem_type, error.detail)
            return
        headers = tuple(
            (name, value)
            for name, value in strip_upstream_headers(result.headers)
            if name.lower() not in {"content-length", "content-type", "date", "server"}
        )
        self._send_body(result.status, result.content_type, result.body, headers=headers)

    def _serve_stream(self, route: ProxyRoute | None = None) -> None:
        app = self._app
        if not app._register_stream(self.connection):
            self._problem(503, "sse_unavailable", "No event stream slots are available.")
            return
        client: _LogStreamClient | None = None
        try:
            self.connection.settimeout(1.0)
            if route is None:
                status, content_type, frames = 200, "text/event-stream", app._overview_events()
            else:
                # Opening the upstream can fail before a status can be sent to the client.
                client = _LogStreamClient(self.connection)
                app._log_stream.client = client
                client.watch()
                status, content_type, frames = app.proxy.stream_sse(
                    route,
                    last_event_id=self.headers.get("Last-Event-ID", ""),
                    stop_event=client.disconnected,
                )
            try:
                if app.shutdown_event.is_set() or (
                    client is not None and client.disconnected.is_set()
                ):
                    return
                if status == 404:
                    self._problem(
                        404, "upstream_not_found", "The workspace resource was not found."
                    )
                else:
                    self._start_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("X-Accel-Buffering", "no")
                    self.end_headers()
                    if self.command != "HEAD":
                        # The status is committed. A late upstream error ends the stream.
                        with suppress(ProxyError):
                            for frame in frames:
                                if app.shutdown_event.is_set():
                                    break
                                self.wfile.write(frame)
            finally:
                if (close := getattr(frames, "close", None)) is not None:
                    close()
        except ProxyError:
            if client is None or not client.disconnected.is_set():
                raise
        except OSError:
            pass  # The downstream socket closed or stopped accepting writes.
        finally:
            if client is not None:
                del app._log_stream.client
                client.close()
            app._unregister_stream(self.connection)


def create_fleet_server(
    config: DashboardConfig, *, app: FleetApp | None = None
) -> FleetDashboardServer:
    """Bind the fleet dashboard to the configured address."""
    return FleetDashboardServer(config, app if app is not None else FleetApp(config))
