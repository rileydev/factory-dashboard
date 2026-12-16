"""Read-only HTTP API and Server-Sent Events for the factory dashboard."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import socket
import stat
import threading
from collections import Counter
from collections.abc import Iterable, Iterator
from contextvars import ContextVar
from dataclasses import replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, quote, unquote

from factory_dashboard import __version__
from factory_dashboard.analytics import CSV_VIEWS, AnalyticsEngine, analytics_to_csv, scrub_text
from factory_dashboard.drain_reader import read_drain_snapshot
from factory_dashboard.log_stream import (
    _NOT_FOUND,
    SSE_KEEPALIVE,
    _open_log,
    _parse_filtered,
    format_sse_event,
    read_log_delta,
    read_log_tail,
)
from factory_dashboard.models import (
    MAX_SNAPSHOT_BYTES,
    SNAPSHOT_SCHEMA_VERSION,
    AnalyticsSnapshot,
    BeadsBacklog,
    BudgetSnapshot,
    DashboardConfig,
    DrainSnapshot,
    FleetSnapshot,
    LogEntry,
    PRFeedSnapshot,
    SystemTelemetry,
    TaskCostRollup,
    WorkspaceIdentity,
    parse_coder_base_path,
    utc_now,
)
from factory_dashboard.pr_reviews import PRReviewsService, validate_bead_id
from factory_dashboard.security import (
    SECURITY_HEADERS,
    build_security_policy,
    resolve_base_path,
    rewrite_location_header,
    validate_host_headers,
)
from factory_dashboard.telemetry import TelemetryService

_ALLOWED_METHODS = ("GET", "HEAD", "OPTIONS")
_ALLOW = ", ".join(_ALLOWED_METHODS)
_LOG_TAIL_BYTES = 512 * 1024
_LOG_DELTA_BYTES = 256 * 1024
_PLACEHOLDER = b"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="color-scheme" content="dark">
<title>factory-dashboard</title></head><body><h1>factory-dashboard</h1>
<p><a href="{{BASE_PATH}}/api/snapshot">Fleet snapshot (JSON)</a></p></body></html>"""


class _LogStreamReader:
    """Read complete SSE records and discard oversized records across bounded reads."""

    def __init__(self, state_dir: Path, offset: int | None) -> None:
        self.offset = offset
        self._state_dir = state_dir
        self._discarding = False
        self._file_id: tuple[int, int] | None = None

    def read(self, lines: int, bead: str, level: str) -> list[LogEntry]:
        offset = self.offset
        initial = offset is None
        discarding = self._discarding
        try:
            log, error = _open_log(self._state_dir)
            if log is None:
                if initial and error is _NOT_FOUND:
                    # Records in a log that appears later are live updates.
                    self.offset = 0
                return []
            with log:
                info = os.fstat(log.fileno())
                file_id = (info.st_dev, info.st_ino)
                if offset is None:
                    offset = max(0, info.st_size - _LOG_TAIL_BYTES)
                    max_bytes = info.st_size - offset
                    discarding = offset > 0
                else:
                    if not 0 <= offset <= info.st_size or self._file_id not in (None, file_id):
                        offset = 0
                        discarding = False
                    max_bytes = _LOG_DELTA_BYTES
                log.seek(offset)
                data = log.read(max_bytes)
        except OSError:
            return []

        self._file_id = file_id
        if discarding:
            boundary = data.find(b"\n") + 1
            if not boundary:
                self.offset = offset + len(data)
                self._discarding = True
                return []
            offset += boundary
            data = data[boundary:]

        complete_end = data.rfind(b"\n") + 1
        # A full delta window with no newline is already too long to emit.
        self._discarding = not initial and not complete_end and len(data) == _LOG_DELTA_BYTES
        self.offset = offset + (len(data) if self._discarding else complete_end)
        if not complete_end:
            return []
        entries = _parse_filtered(data[:complete_end], bead, level)
        return entries[-max(1, min(lines, 2000)) :] if initial else entries


class DashboardApp:
    """Own the read-only data sources and shared SSE connection limit."""

    def __init__(
        self,
        config: DashboardConfig,
        pr_service: PRReviewsService | None = None,
        telemetry_service: TelemetryService | None = None,
        static_dir: Path | None = None,
        analytics_engine: AnalyticsEngine | None = None,
        analytics_cache_ttl_s: float | None = None,
    ) -> None:
        self.config = config
        self.policy = build_security_policy(config)
        self.static_dir = (
            static_dir if static_dir is not None else Path(__file__).resolve().parent / "static"
        )
        self._latest_drain_slug = ""
        self._snapshot_drain_slug: ContextVar[str] = ContextVar("snapshot_drain_slug")
        self.pr_service = (
            pr_service
            if pr_service is not None
            else PRReviewsService(
                config.state_dir,
                config.repo_slug,
                branch_prefix=config.branch_prefix,
                advisory_status_contexts=config.advisory_status_contexts,
                cache_ttl_s=config.pr_cache_ttl_s,
                slug_provider=self._drain_repo_slug,
            )
        )
        self.telemetry_service = (
            telemetry_service
            if telemetry_service is not None
            else TelemetryService(
                config.repo_dir,
                beads_dir=config.beads_dir,
                litellm_base_url=os.environ.get("LITELLM_BASE_URL", ""),
                litellm_api_key=os.environ.get("LITELLM_API_KEY", ""),
                beads_cache_ttl_s=config.beads_cache_ttl_s,
                budget_cache_ttl_s=config.budget_cache_ttl_s,
            )
        )
        self.analytics_engine = (
            analytics_engine
            if analytics_engine is not None
            else (
                AnalyticsEngine(
                    config.state_dir / "drain-runs.jsonl",
                    repo_dir=config.repo_dir,
                    beads_dir=config.beads_dir,
                    litellm_spend_loader=self._spend_usd,
                    project_slug=config.repo_slug,
                )
                if analytics_cache_ttl_s is None
                else AnalyticsEngine(
                    config.state_dir / "drain-runs.jsonl",
                    repo_dir=config.repo_dir,
                    beads_dir=config.beads_dir,
                    litellm_spend_loader=self._spend_usd,
                    project_slug=config.repo_slug,
                    cache_ttl_s=analytics_cache_ttl_s,
                )
            )
        )
        self._analytics_preview_lock = threading.Lock()
        self._analytics_preview: _SnapshotAnalytics | None = None
        self.shutdown_event = threading.Event()
        if telemetry_service is None or type(telemetry_service) is TelemetryService:
            self.telemetry_service.warm_prime(stop_event=self.shutdown_event)
        self._sse_lock = threading.Lock()
        self._sse_connections: set[socket.socket] = set()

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
                try:
                    # Close the stream even if its thread is inside a collector.
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def _spend_usd(self) -> float | None:
        budget = self.telemetry_service.get_budget()
        return budget.spend_usd if budget.available else None

    def get_analytics(self) -> AnalyticsSnapshot:
        """Return analytics without ever raising; errors are scrubbed."""
        try:
            return self.analytics_engine.snapshot()
        except Exception:
            return AnalyticsSnapshot(error="Analytics collection failed", generated_utc=utc_now())

    def _drain_repo_slug(self) -> str:
        return self._snapshot_drain_slug.get(self._latest_drain_slug)

    def build_snapshot(self) -> FleetSnapshot:
        """Collect each section independently and preserve unavailable sections."""
        config = self.config
        # Exception messages from collectors can contain local paths or credentials.
        try:
            drain = read_drain_snapshot(config.state_dir)
        except Exception:
            drain = DrainSnapshot(state="error", error="Drain state collection failed")
        self._latest_drain_slug = drain.repo_slug
        inferred_owner, inferred_name = parse_coder_base_path(config.base_path)
        workspace = WorkspaceIdentity(
            workspace_id=config.workspace_id,
            workspace_name=config.workspace_name or inferred_name or socket.gethostname(),
            owner=config.workspace_owner or inferred_owner,
            hostname=socket.gethostname(),
            repo_slug=config.repo_slug or drain.repo_slug,
            state_dir=str(config.state_dir),
        )
        # Concurrent HTTP and SSE requests each join PRs to their own drain snapshot.
        drain_slug_token = self._snapshot_drain_slug.set(drain.repo_slug)
        try:
            prs = self.pr_service.get_snapshot(drain)
        except Exception:
            prs = PRFeedSnapshot(repo_slug=config.repo_slug, error="PR feed collection failed")
        finally:
            self._snapshot_drain_slug.reset(drain_slug_token)
        try:
            beads = self.telemetry_service.get_beads_backlog()
        except Exception:
            beads = BeadsBacklog(error="Beads backlog collection failed")
        try:
            budget = self.telemetry_service.get_budget()
        except Exception:
            budget = BudgetSnapshot(error="Budget collection failed")
        try:
            telemetry = self.telemetry_service.get_system_telemetry()
        except Exception:
            telemetry = SystemTelemetry(error="System telemetry collection failed")
        return FleetSnapshot(
            generated_utc=utc_now(),
            workspace=workspace,
            drain=drain,
            prs=prs,
            beads=beads,
            budget=budget,
            telemetry=telemetry,
            analytics=self.get_analytics(),
        )

    def snapshot_payload(self) -> dict[str, Any]:
        """Return the scrubbed, size-bounded snapshot used by /api/snapshot and SSE."""
        snapshot = self.build_snapshot()
        base = replace(snapshot, analytics=None, drain=replace(snapshot.drain, recent_runs=()))
        payload = cast("dict[str, Any]", scrub_json(base.to_dict()))
        metrics = payload["drain"]["metrics"]
        # Lane labels come from run data and can redact to the same key.
        by_lane: Counter[str] = Counter()
        for lane, count in metrics["by_lane"].items():
            by_lane[scrub_text(lane)] += count
        metrics["by_lane"] = dict(by_lane)

        prs = payload["prs"]
        review_index: dict[str, list[dict[str, Any]]] = {}
        for bead_id, reviews in prs["review_index"].items():
            review_index.setdefault(scrub_text(bead_id), []).extend(reviews)
        prs["review_index"] = review_index

        analytics = self._get_analytics_preview(snapshot.analytics)
        if analytics is not None:
            payload["analytics"] = analytics.summary

        # Reserve room for the analytics totals before adding the newest runs.
        remaining = _snapshot_budget(payload)
        recent_runs, remaining = _fit_rows(
            (_sized_row(run.to_dict()) for run in reversed(snapshot.drain.recent_runs)), remaining
        )
        payload["drain"]["recent_runs"] = recent_runs[::-1]
        if analytics is not None:
            payload["analytics"] = analytics.with_detail(remaining)
        return payload

    def _get_analytics_preview(
        self, snapshot: AnalyticsSnapshot | None
    ) -> _SnapshotAnalytics | None:
        if snapshot is None:
            return None
        with self._analytics_preview_lock:
            preview = self._analytics_preview
            if preview is None or preview.source is not snapshot:
                preview = self._analytics_preview = _SnapshotAnalytics(snapshot)
            return preview

    def _read_static(self, name: str) -> bytes | None:
        if name in ("", ".", "..") or any(char in name for char in ("/", "\\", "\x00")):
            return None
        try:
            # Open relative to a pinned directory and refuse symlinks at open time.
            directory_fd = os.open(self.static_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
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

    def _snapshot_events(self) -> Iterator[bytes]:
        previous_digest = b""
        while not self.shutdown_event.is_set():
            snapshot = self.snapshot_payload()
            stable = {name: value for name, value in snapshot.items() if name != "generated_utc"}
            for name in ("prs", "beads", "budget", "telemetry"):
                stable[name] = {
                    key: value for key, value in snapshot[name].items() if key != "checked_utc"
                }
            if isinstance(snapshot.get("analytics"), dict):
                stable["analytics"] = {
                    key: value
                    for key, value in snapshot["analytics"].items()
                    if key != "generated_utc"
                }
            digest = hashlib.sha256(
                json.dumps(stable, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).digest()
            if digest != previous_digest:
                previous_digest = digest
                yield format_sse_event("snapshot", snapshot)
            else:
                yield SSE_KEEPALIVE
            if self.shutdown_event.wait(self.config.sse_poll_interval_s):
                return

    def _log_events(self, lines: int, bead: str, level: str, offset: int | None) -> Iterator[bytes]:
        reader = _LogStreamReader(self.config.state_dir, offset)
        while not self.shutdown_event.is_set():
            entries = reader.read(lines, bead, level)
            if entries:
                for index, entry in enumerate(entries, start=1):
                    # Publish the complete-record offset after the last event so
                    # reconnecting mid-batch can replay the whole batch.
                    checkpoint = reader.offset if index == len(entries) else None
                    yield format_sse_event("log", entry.to_dict(), event_id=checkpoint)
            else:
                yield SSE_KEEPALIVE
            if self.shutdown_event.wait(self.config.sse_poll_interval_s):
                return


class FactoryDashboardServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, config: DashboardConfig, app: DashboardApp) -> None:
        self.app = app
        super().__init__((config.host, config.port), _DashboardHandler)

    def shutdown(self) -> None:
        self.app._stop_streams()
        super().shutdown()


def scrub_json(value: object) -> object:
    """Recursively scrub string values while retaining JSON schema keys."""
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, dict):
        return {key: scrub_json(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [scrub_json(item) for item in value]
    return value


SNAPSHOT_MAX_TASKS = 100
SNAPSHOT_MAX_RUNS_PER_TASK = 5
SNAPSHOT_MAX_EPICS = 100
SNAPSHOT_MAX_BUCKETS = 48


def _json_size(value: object) -> int:
    # The HTTP JSON encoder escapes non-ASCII characters, so each character is one byte.
    return len(json.dumps(value))


def _snapshot_budget(payload: dict[str, Any]) -> int:
    remaining = MAX_SNAPSHOT_BYTES - _json_size(payload)
    if remaining >= 0:
        return remaining

    # Drop the oldest samples until the snapshot fits. Only the final sample lacks a separator.
    telemetry = payload["telemetry"]
    history = telemetry["history"]
    dropped = 0
    while dropped < len(history) and remaining < 0:
        remaining += _json_size(history[dropped])
        dropped += 1
        if dropped < len(history):
            remaining += len(", ")
    telemetry["history"] = history[dropped:]
    if remaining >= 0:
        return remaining

    # Historical metadata can exhaust the budget even before any runs are added.
    # Keep the scalar totals and prioritize the current worker and PR previews.
    sections = [
        payload[name] for name in ("workspace", "drain", "prs", "beads", "budget", "telemetry")
    ]
    sections.append(payload["drain"]["metrics"])
    fields = [
        (
            key in {"active_workers", "active_shepherd_prs", "prs", "disks"},
            _json_size(value) - 2,
            section,
            key,
        )
        for section in sections
        for key, value in section.items()
        if key != "metrics" and isinstance(value, (list, dict, str)) and value
    ]
    for _, saved, section, key in sorted(fields, key=lambda field: (field[0], -field[1])):
        section[key] = type(section[key])()
        remaining += saved
        if remaining >= 0:
            break
    return remaining


def _sized_row(data: dict[str, Any]) -> tuple[dict[str, Any], int]:
    row = cast("dict[str, Any]", scrub_json(data))
    return row, _json_size(row)


def _fit_rows(
    rows: Iterable[tuple[dict[str, Any], int]], remaining: int
) -> tuple[list[dict[str, Any]], int]:
    """Fill a previously budgeted empty array with a prefix of its rows."""
    kept = []
    for row, size in rows:
        size += len(", ") if kept else 0
        if size > remaining:
            break
        kept.append(row)
        remaining -= size
    return kept, remaining


class _SnapshotAnalytics:
    """Cache scrubbed detail and byte costs for one analytics engine result."""

    def __init__(self, source: AnalyticsSnapshot) -> None:
        self.source = source
        self.summary = cast(
            "dict[str, Any]",
            scrub_json(
                replace(source, tasks=(), epics=(), hourly=(), daily=(), monthly=()).to_dict()
            ),
        )
        self.summary.update(
            tasks_total=len(source.tasks),
            tasks_merged=sum(task.merged for task in source.tasks),
            epics_total=len(source.epics),
            truncated=False,
        )
        # Fit aggregates before individual tasks. Select rows and attempts on the
        # typed snapshot so conversion never walks the full attempt history.
        detail = {
            "hourly": source.hourly[-SNAPSHOT_MAX_BUCKETS:],
            "daily": source.daily[-SNAPSHOT_MAX_BUCKETS:],
            "monthly": source.monthly[-SNAPSHOT_MAX_BUCKETS:],
            "epics": source.epics[:SNAPSHOT_MAX_EPICS],
            "tasks": source.tasks[:SNAPSHOT_MAX_TASKS],
        }
        self.rows: dict[str, list[tuple[dict[str, Any], int]]] = {}
        for key, rows in detail.items():
            remaining = MAX_SNAPSHOT_BYTES
            kept = self.rows[key] = []
            for row in rows:
                if isinstance(row, TaskCostRollup) and len(row.runs) > SNAPSHOT_MAX_RUNS_PER_TASK:
                    data = replace(row, runs=row.runs[-SNAPSHOT_MAX_RUNS_PER_TASK:]).to_dict()
                    data["runs_truncated"] = True
                    self.summary["truncated"] = True
                else:
                    data = row.to_dict()
                data, size = _sized_row(data)
                remaining -= size + (len(", ") if kept else 0)
                if remaining < 0:
                    break
                kept.append((data, size))
            if len(kept) < len(getattr(source, key)):
                self.summary["truncated"] = True

    def with_detail(self, remaining: int) -> dict[str, Any]:
        payload = self.summary.copy()
        for key, rows in self.rows.items():
            kept, remaining = _fit_rows(rows, remaining)
            payload[key] = kept
            if len(kept) < len(rows):
                # Changing false to true reduces the serialized size by one byte.
                payload["truncated"] = True
        return payload


def _parse_int(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None


class _DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    default_request_version = "HTTP/1.0"

    @property
    def _app(self) -> DashboardApp:
        return cast(FactoryDashboardServer, self.server).app

    def handle_expect_100(self) -> bool:
        # All routes can respond immediately without reading a request body.
        return True

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        # Always close the connection since no handler consumes a request body.
        self.close_connection = True
        if self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
        policy = self._app.policy
        status, host, detail = validate_host_headers(self.headers.get_all("Host") or [], policy)
        if status is not None:
            self._problem(status, host, detail)
            return False
        if self.command not in _ALLOWED_METHODS:
            self._problem(405, "method_not_allowed", "Only read-only methods are supported.")
            return False
        self.base_path = resolve_base_path(host, self.headers.get("X-Forwarded-Prefix"), policy)
        return True

    def end_headers(self) -> None:
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        super().end_headers()

    def _start_response(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Connection", "close")

    def _send_body(self, status: int, content_type: str, body: bytes) -> None:
        self._start_response(status)
        if status == 405:
            self.send_header("Allow", _ALLOW)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data: object) -> None:
        self._send_body(200, "application/json", json.dumps(data).encode("utf-8"))

    def _problem(self, status: int, problem_type: str, detail: str) -> None:
        body = {
            "type": problem_type,
            "title": HTTPStatus(status).phrase,
            "status": status,
            "detail": detail,
        }
        self._send_body(status, "application/problem+json", json.dumps(body).encode("utf-8"))

    def _not_found(self) -> None:
        self._problem(404, "not_found", "The requested resource was not found.")

    def do_OPTIONS(self) -> None:
        self._start_response(204)
        self.send_header("Allow", _ALLOW)
        self.end_headers()

    def do_GET(self) -> None:
        app = self._app
        path, separator, query = self.path.partition("?")
        if self.base_path and path == self.base_path:
            # The bundled page uses relative asset URLs and needs the trailing slash.
            target = "/" + separator + quote(query, safe="!$&'()*+,;=:@/?%")
            self._start_response(307)
            self.send_header("Location", rewrite_location_header(target, self.base_path))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.base_path and path.startswith(self.base_path + "/"):
            path = path[len(self.base_path) :]

        if path == "/":
            index = app._read_static("index.html")
            html = index if index is not None else _PLACEHOLDER
            self._send_body(
                200,
                "text/html; charset=utf-8",
                html.replace(b"{{BASE_PATH}}", self.base_path.encode()),
            )
        elif path.startswith("/static/"):
            name = unquote(path.removeprefix("/static/"))
            content = app._read_static(name)
            if content is None:
                self._not_found()
            else:
                content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
                self._send_body(200, content_type, content)
        elif path == "/api/health":
            self._json(
                {"ok": True, "version": __version__, "schema_version": SNAPSHOT_SCHEMA_VERSION}
            )
        elif path == "/api/snapshot":
            self._json(app.snapshot_payload())
        elif path == "/api/analytics":
            self._json(scrub_json(app.get_analytics().to_dict()))
        elif path == "/api/analytics.csv":
            self._analytics_csv(query)
        elif path == "/api/reviews":
            index = app.pr_service.list_reviews()
            self._json(
                {
                    bead: [summary.to_dict() for summary in summaries]
                    for bead, summaries in index.items()
                }
            )
        elif path.startswith("/api/reviews/"):
            self._bead_reviews(unquote(path.removeprefix("/api/reviews/")))
        elif path in ("/api/logs", "/api/logs/stream"):
            self._logs(query, stream=path.endswith("/stream"))
        elif path == "/api/events":
            self._serve_events(app._snapshot_events())
        else:
            self._not_found()

    do_HEAD = do_GET

    def _analytics_csv(self, query: str) -> None:
        view = parse_qs(query, keep_blank_values=True).get("view", ["tasks"])[0]
        if view not in CSV_VIEWS:
            self._problem(400, "invalid_view", "view must be one of: " + ", ".join(CSV_VIEWS))
            return
        body = analytics_to_csv(self._app.get_analytics(), view).encode("utf-8")
        self._start_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="analytics-{view}.csv"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _bead_reviews(self, bead_id: str) -> None:
        try:
            bead_id = validate_bead_id(bead_id)
        except ValueError:
            self._problem(400, "invalid_bead_id", "A valid bead ID is required.")
            return
        artifacts = self._app.pr_service.get_bead_reviews(bead_id)
        if artifacts:
            self._json([artifact.to_dict() for artifact in artifacts])
        else:
            self._not_found()

    def _logs(self, query: str, *, stream: bool) -> None:
        params = parse_qs(query, keep_blank_values=True)
        lines = _parse_int(params.get("lines", [""])[0])
        bead = params.get("bead", [""])[0]
        level = params.get("level", ["ALL"])[0]
        app = self._app
        if stream:
            offset = _parse_int(self.headers.get("Last-Event-ID", ""))
            self._serve_events(
                app._log_events(100 if lines is None else lines, bead, level, offset)
            )
            return
        offset = _parse_int(params.get("cursor", [""])[0])
        state_dir = app.config.state_dir
        if offset is None:
            tail = read_log_tail(
                state_dir, lines=200 if lines is None else lines, bead=bead, level=level
            )
        else:
            tail = read_log_delta(state_dir, offset, bead=bead, level=level)
        self._json(tail.to_dict())

    def _event_headers(self) -> None:
        self._start_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

    def _serve_events(self, events: Iterator[bytes]) -> None:
        if self.command == "HEAD":
            self._event_headers()
            return
        app = self._app
        if not app._register_stream(self.connection):
            self._problem(503, "sse_unavailable", "No event stream slots are available.")
            return
        try:
            # Bound writes to disconnected or slow clients while keeping frames unbuffered.
            self.connection.settimeout(1.0)
            self._event_headers()
            for frame in events:
                if app.shutdown_event.is_set():
                    break
                self.wfile.write(frame)
        except OSError:
            pass  # Client disconnected or stopped reading.
        finally:
            app._unregister_stream(self.connection)


def create_server(
    config: DashboardConfig, *, app: DashboardApp | None = None
) -> FactoryDashboardServer:
    """Bind a dashboard server to the configured address."""
    return FactoryDashboardServer(config, app if app is not None else DashboardApp(config))
