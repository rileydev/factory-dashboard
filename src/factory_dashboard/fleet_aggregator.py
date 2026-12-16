"""Parallel fleet snapshot aggregator for always-on fleet mode."""

from __future__ import annotations

import dataclasses
import http.client
import json
import math
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import suppress
from typing import Any
from urllib.parse import urlsplit

from factory_dashboard.models import (
    FLEET_SCHEMA_VERSION,
    FleetAggregateMetrics,
    FleetBlockerAlert,
    FleetOverviewSnapshot,
    FleetTarget,
    FleetWorkspaceSummary,
    utc_now,
)
from factory_dashboard.telemetry import scrub_secret

MEMORY_PRESSURE_RAM_PCT = 80.0
MEMORY_PRESSURE_SWAP_PCT = 50.0
MEMORY_PRESSURE_MIN_AVAIL_MB = 1500.0

MAX_BODY_BYTES = 2 * 1024 * 1024
_IDLE_WORKER_STATES = frozenset({"", "idle", "idle_waiting", "stopped"})
_RUNNING_STATUSES = frozenset({"running", "idle"})
_DEADLINE_MESSAGE = "snapshot request deadline exceeded"

type _PollResult = tuple[FleetWorkspaceSummary, tuple[FleetBlockerAlert, ...]]


def is_memory_pressure(
    mem_pct: float | None, swap_pct: float | None, mem_avail_mb: float | None
) -> bool:
    """True when RAM or swap usage is high, or available memory is low."""
    if mem_pct is not None and mem_pct >= MEMORY_PRESSURE_RAM_PCT:
        return True
    if swap_pct is not None and swap_pct >= MEMORY_PRESSURE_SWAP_PCT:
        return True
    return mem_avail_mb is not None and mem_avail_mb < MEMORY_PRESSURE_MIN_AVAIL_MB


# --- defensive extraction helpers ---
def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _str(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        return int(value)
    except (OverflowError, ValueError):
        return default


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _derive_status(drain: dict[str, Any]) -> str:
    state = _str(drain.get("state"))
    if drain.get("paused") or state == "paused":
        return "paused"
    if drain.get("available") and state == "running":
        return "running"
    if state in {"stopped", "idle"}:
        return "stopped"
    if state == "error":
        return "error"
    return "idle"


def parse_workspace_snapshot(
    target: FleetTarget, payload: dict[str, Any], *, checked_utc: str
) -> tuple[FleetWorkspaceSummary, tuple[FleetBlockerAlert, ...]]:
    """Convert a ``factory-dashboard.snapshot.v1`` payload to a summary and alerts."""
    payload = _dict(payload)
    workspace = _dict(payload.get("workspace"))
    drain = _dict(payload.get("drain"))
    prs = _dict(payload.get("prs"))
    beads = _dict(payload.get("beads"))
    budget = _dict(payload.get("budget"))
    tel = _dict(payload.get("telemetry"))

    workers = [w for w in _list(drain.get("active_workers")) if isinstance(w, dict)]
    active = sum(1 for w in workers if _str(w.get("state")) not in _IDLE_WORKER_STATES)
    repo_slug = (
        target.repo_slug
        or _str(prs.get("repo_slug"))
        or _str(drain.get("repo_slug"))
        or _str(workspace.get("repo_slug"))
    )

    pr_items = [p for p in _list(prs.get("prs")) if isinstance(p, dict)]
    alerts: list[FleetBlockerAlert] = []
    for pr in pr_items:
        ext = bool(pr.get("has_external_blocker"))
        owner = bool(pr.get("has_needs_owner"))
        if not (ext or owner):
            continue
        alerts.append(
            FleetBlockerAlert(
                workspace_slug=target.slug,
                repo_slug=repo_slug,
                pr_number=_int(pr.get("number")),
                bead_id=_str(pr.get("bead_id")),
                title=_str(pr.get("title")),
                pr_url=_str(pr.get("url")),
                app_url=target.app_url,
                has_external_blocker=ext,
                has_needs_owner=owner,
                mergify_state=_str(pr.get("mergify_state"), "none"),
                ci_state=_str(pr.get("ci_state"), "none"),
                updated_at=_str(pr.get("updated_at")),
            )
        )

    mem_pct = _num(tel.get("mem_pct"))
    swap_pct = _num(tel.get("swap_pct"))
    mem_avail = _num(tel.get("mem_avail_mb"))
    status = _derive_status(drain)

    summary = FleetWorkspaceSummary(
        slug=target.slug,
        owner=target.owner or _str(workspace.get("owner")),
        workspace_name=target.workspace_name or _str(workspace.get("workspace_name")),
        workspace_id=target.workspace_id or _str(workspace.get("workspace_id")),
        repo_slug=repo_slug,
        app_url=target.app_url,
        source=target.source,
        reachable=True,
        status=status,
        drain_state=_str(drain.get("state"), "missing") or "missing",
        stale=bool(drain.get("stale")),
        paused=status == "paused",
        active_builders=active,
        workers_configured=_int(drain.get("workers_configured")),
        open_prs=len(pr_items),
        blocker_prs=len(alerts),
        beads_ready=_int(beads.get("ready")),
        beads_factory_ready=_int(beads.get("factory_ready")),
        beads_in_progress=_int(beads.get("in_progress")),
        beads_blocked=_int(beads.get("blocked")),
        beads_closed=_int(beads.get("closed")),
        beads_total=_int(beads.get("total")),
        beads_merged_session=_int(drain.get("beads_merged")),
        spend_usd=_num(budget.get("spend_usd")),
        max_budget_usd=_num(budget.get("max_budget_usd")),
        remaining_usd=_num(budget.get("remaining_usd")),
        utilization_pct=_num(budget.get("utilization_pct")),
        key_alias=_str(budget.get("key_alias")),
        cpu_pct=_num(tel.get("cpu_pct")),
        mem_used_mb=_num(tel.get("mem_used_mb")),
        mem_limit_mb=_num(tel.get("mem_limit_mb")),
        mem_avail_mb=mem_avail,
        mem_pct=mem_pct,
        swap_used_mb=_num(tel.get("swap_used_mb")),
        swap_limit_mb=_num(tel.get("swap_limit_mb")),
        swap_pct=swap_pct,
        memory_pressure=is_memory_pressure(mem_pct, swap_pct, mem_avail),
        generated_utc=_str(payload.get("generated_utc")),
        checked_utc=checked_utc,
    )
    return summary, tuple(alerts)


def _pressure_key(s: FleetWorkspaceSummary) -> tuple[float, str]:
    return (-max(s.mem_pct or 0.0, s.swap_pct or 0.0), s.slug)


def aggregate_fleet(
    summaries: Sequence[FleetWorkspaceSummary],
    alerts: Sequence[FleetBlockerAlert],
    *,
    coder_url: str = "",
    discovery_source: str = "none",
    discovery_error: str = "",
    generated_utc: str | None = None,
) -> FleetOverviewSnapshot:
    """Combine per-workspace summaries into a fleet overview."""
    running = paused = stopped = unavailable = 0
    for s in summaries:
        if not s.reachable:
            if s.status == "stopped":
                stopped += 1
            else:
                unavailable += 1
        elif s.status in _RUNNING_STATUSES:
            running += 1
        elif s.status == "paused":
            paused += 1
        elif s.status == "stopped":
            stopped += 1
        else:
            unavailable += 1

    # Deduplicate budgets by shared key alias; unnamed keys are summed individually.
    alias_spend: dict[str, float] = {}
    alias_max: dict[str, float] = {}
    spend = 0.0
    max_budget = 0.0
    has_budget = False
    for s in summaries:
        if s.spend_usd is None and s.max_budget_usd is None:
            continue
        if s.key_alias:
            if s.spend_usd is not None:
                alias_spend[s.key_alias] = max(alias_spend.get(s.key_alias, 0.0), s.spend_usd)
            if s.max_budget_usd is not None:
                alias_max[s.key_alias] = max(alias_max.get(s.key_alias, 0.0), s.max_budget_usd)
        else:
            spend += s.spend_usd or 0.0
            if s.max_budget_usd is not None:
                max_budget += s.max_budget_usd
        if s.max_budget_usd is not None:
            has_budget = True
    spend += sum(alias_spend.values())
    max_budget += sum(alias_max.values())

    combined_spend = _num(spend)
    combined_max = _num(max_budget) if has_budget else None
    remaining: float | None = None
    utilization: float | None = None
    if combined_spend is not None and combined_max is not None and combined_max > 0:
        remaining = _num(max(combined_max - combined_spend, 0.0))
        utilization = _num(round(combined_spend / combined_max * 100.0, 2))

    hotspots = tuple(
        s.slug for s in sorted((s for s in summaries if s.memory_pressure), key=_pressure_key)
    )
    sorted_alerts = tuple(
        sorted(
            alerts,
            key=lambda a: (
                not a.has_external_blocker,
                not a.has_needs_owner,
                a.workspace_slug,
                a.pr_number,
            ),
        )
    )
    metrics = FleetAggregateMetrics(
        total_factories=len(summaries),
        running_factories=running,
        paused_factories=paused,
        stopped_factories=stopped,
        unavailable_factories=unavailable,
        total_active_builders=sum(s.active_builders for s in summaries),
        total_open_prs=sum(s.open_prs for s in summaries),
        total_blocker_alerts=len(sorted_alerts),
        total_beads_factory_ready=sum(s.beads_factory_ready for s in summaries),
        total_beads_in_progress=sum(s.beads_in_progress for s in summaries),
        total_beads_blocked=sum(s.beads_blocked for s in summaries),
        # The DTO uses a non-nullable spend field with a zero default.
        combined_spend_usd=combined_spend if combined_spend is not None else 0.0,
        combined_max_budget_usd=combined_max,
        combined_remaining_usd=remaining,
        combined_utilization_pct=utilization,
        hotspots=hotspots,
    )
    return FleetOverviewSnapshot(
        schema_version=FLEET_SCHEMA_VERSION,
        generated_utc=generated_utc if generated_utc is not None else utc_now(),
        coder_url=coder_url,
        discovery_source=discovery_source,
        discovery_error=discovery_error,
        aggregates=metrics,
        alerts=sorted_alerts,
        workspaces=tuple(sorted(summaries, key=lambda s: s.slug)),
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        raise urllib.error.HTTPError(req.full_url, 302, "redirects refused", headers, fp)


class _RequestDeadline:
    def __init__(self, timeout: float) -> None:
        self.expires_at = time.monotonic() + timeout
        self._lock = threading.Lock()
        self._socket: socket.socket | None = None

    def connect(
        self, address: tuple[str, int], timeout: float, source_address: tuple[str, int] | None
    ) -> socket.socket:
        remaining = self.expires_at - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(_DEADLINE_MESSAGE)
        connection = socket.create_connection(address, min(timeout, remaining), source_address)
        try:
            with self._lock:
                if time.monotonic() >= self.expires_at:
                    raise TimeoutError(_DEADLINE_MESSAGE)
                # Keep a shutdown handle through TLS wrapping and response ownership.
                self._socket = connection.dup()
        except BaseException:
            connection.close()
            raise
        return connection

    def cancel(self) -> None:
        with self._lock:
            if self._socket is not None:
                with suppress(OSError):
                    self._socket.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        with self._lock:
            if self._socket is not None:
                self._socket.close()
                self._socket = None


class _SnapshotRequest(urllib.request.Request):
    def __init__(self, url: str, deadline: _RequestDeadline) -> None:
        super().__init__(url, headers={"Accept": "application/json"})
        self.deadline = deadline


class _DeadlineHTTPConnection(http.client.HTTPConnection):
    def set_deadline(self, deadline: _RequestDeadline) -> None:
        self._create_connection = deadline.connect


class _DeadlineHTTPSConnection(http.client.HTTPSConnection, _DeadlineHTTPConnection):
    pass


class _DeadlineHandler(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    def do_open(
        self,
        http_class: Callable[..., http.client.HTTPConnection],
        req: urllib.request.Request,
        **http_conn_args: Any,
    ) -> http.client.HTTPResponse:
        if not isinstance(req, _SnapshotRequest):
            return super().do_open(http_class, req, **http_conn_args)

        deadline = req.deadline
        connection_type = (
            _DeadlineHTTPSConnection
            if http_class is http.client.HTTPSConnection
            else _DeadlineHTTPConnection
        )

        def make_connection(host: str, **kwargs: Any) -> http.client.HTTPConnection:
            connection = connection_type(host, **kwargs)
            connection.set_deadline(deadline)
            return connection

        return super().do_open(make_connection, req, **http_conn_args)


def _origin(url: str) -> tuple[str, str]:
    try:
        parts = urlsplit(url)
    except ValueError:
        return ("", "")
    return (parts.scheme.lower(), parts.netloc.lower())


class FleetAggregator:
    def __init__(
        self,
        targets_provider: Callable[[], tuple[tuple[FleetTarget, ...], str, str]],
        *,
        coder_url: str = "",
        token_provider: Callable[[], str] | None = None,
        cache_ttl_s: float = 8.0,
        request_timeout_s: float = 5.0,
        max_workers: int = 8,
        opener: Callable[..., Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._targets_provider = targets_provider
        self._coder_url = coder_url
        self._token_provider = token_provider
        self._ttl = cache_ttl_s
        self._timeout = request_timeout_s
        self._max_workers = max(1, max_workers)
        self._pool = ThreadPoolExecutor(max_workers=self._max_workers)
        self._polls: dict[str, Future[_PollResult]] = {}
        self._pool_lock = threading.Lock()
        self._opener = (
            opener or urllib.request.build_opener(_DeadlineHandler(), _NoRedirectHandler()).open
        )
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._cached: FleetOverviewSnapshot | None = None
        self._cached_at = 0.0

    def _scrub(self, text: str, token: str) -> str:
        text = scrub_secret(text, token)
        litellm = os.environ.get("LITELLM_API_KEY", "")
        return scrub_secret(text, litellm)

    def _scrub_text_fields[T: FleetWorkspaceSummary | FleetBlockerAlert](
        self, obj: T, token: str
    ) -> T:
        changes = {
            f.name: self._scrub(v, token)
            for f in dataclasses.fields(obj)
            if isinstance(v := getattr(obj, f.name), str)
        }
        return dataclasses.replace(obj, **changes)

    def _inactive_result(
        self, target: FleetTarget, status: str, token: str, *, error: str = ""
    ) -> _PollResult:
        summary = FleetWorkspaceSummary(
            slug=target.slug,
            owner=target.owner,
            workspace_name=target.workspace_name,
            workspace_id=target.workspace_id,
            repo_slug=target.repo_slug,
            app_url=target.app_url,
            source=target.source,
            reachable=False,
            status=status,
            error=error,
            checked_utc=utc_now(),
        )
        summary = self._scrub_text_fields(summary, token)
        return dataclasses.replace(summary, error=summary.error[:240]), ()

    def poll_target(self, target: FleetTarget, token: str) -> _PollResult:
        return self._poll_targets((target,), token)[0]

    def _fetch_target(
        self, target: FleetTarget, token: str, deadline: _RequestDeadline
    ) -> _PollResult:
        try:
            url = target.api_base_url.rstrip("/") + "/api/snapshot"
            req = _SnapshotRequest(url, deadline)
            if token and self._coder_url and _origin(url) == _origin(self._coder_url):
                req.add_unredirected_header("Coder-Session-Token", token)
            if time.monotonic() >= deadline.expires_at:
                raise TimeoutError(_DEADLINE_MESSAGE)
            with self._opener(req, timeout=self._timeout) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                if status != 200:
                    raise ValueError(f"HTTP {status}")
                body = bytearray()
                # Check the deadline between reads of the data already available.
                read_chunk = getattr(resp, "read1", resp.read)
                while len(body) <= MAX_BODY_BYTES and time.monotonic() < deadline.expires_at:
                    chunk = read_chunk(min(64 * 1024, MAX_BODY_BYTES + 1 - len(body)))
                    if not chunk:
                        break
                    body.extend(chunk)
            if time.monotonic() >= deadline.expires_at:
                raise TimeoutError(_DEADLINE_MESSAGE)
            if len(body) > MAX_BODY_BYTES:
                raise ValueError("response body exceeds 2 MiB")
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("snapshot is not a JSON object")
            summary, alerts = parse_workspace_snapshot(target, payload, checked_utc=utc_now())
            return (
                self._scrub_text_fields(summary, token),
                tuple(self._scrub_text_fields(a, token) for a in alerts),
            )
        except Exception as exc:  # noqa: BLE001 - isolate every per-target failure
            if isinstance(exc, urllib.error.HTTPError):
                with suppress(OSError):
                    exc.close()
            if time.monotonic() >= deadline.expires_at:
                return self._timeout_result(target, token)
            return self._inactive_result(
                target, "unavailable", token, error=f"{type(exc).__name__}: {exc}"
            )
        finally:
            deadline.close()

    def _timeout_result(self, target: FleetTarget, token: str) -> _PollResult:
        return self._inactive_result(
            target, "unavailable", token, error=f"TimeoutError: {_DEADLINE_MESSAGE}"
        )

    def _poll_targets(self, targets: Sequence[FleetTarget], token: str) -> list[_PollResult]:
        results: list[_PollResult] = []
        pending: deque[FleetTarget] = deque()
        for target in targets:
            if target.status == "running":
                pending.append(target)
            else:
                results.append(self._inactive_result(target, "stopped", token))

        active: dict[Future[_PollResult], tuple[FleetTarget, _RequestDeadline]] = {}
        while pending or active:
            with self._pool_lock:
                self._polls = {slug: f for slug, f in self._polls.items() if not f.done()}
                # A fetch holds its slot and slug until it exits, even after timeout.
                while pending:
                    target = pending[0]
                    if target.slug in self._polls:
                        results.append(
                            self._inactive_result(
                                target,
                                "unavailable",
                                token,
                                error="previous snapshot poll is still active",
                            )
                        )
                    elif len(self._polls) < self._max_workers:
                        deadline = _RequestDeadline(self._timeout)
                        future = self._pool.submit(self._fetch_target, target, token, deadline)
                        self._polls[target.slug] = future
                        active[future] = (target, deadline)
                    else:
                        break
                    pending.popleft()
                occupied = set(self._polls.values())

            if not active:
                if (
                    not pending
                    or not wait(occupied, timeout=self._timeout, return_when=FIRST_COMPLETED).done
                ):
                    break
                continue

            next_deadline = min(deadline.expires_at for _, deadline in active.values())
            wait(
                active.keys() | occupied,
                timeout=max(0.0, next_deadline - time.monotonic()),
                return_when=FIRST_COMPLETED,
            )
            now = time.monotonic()
            for future, (target, deadline) in tuple(active.items()):
                if future.done():
                    try:
                        results.append(future.result())
                    except Exception as exc:  # noqa: BLE001 - isolate the failed worker
                        error = f"{type(exc).__name__}: {exc}"
                        results.append(
                            self._inactive_result(target, "unavailable", token, error=error)
                        )
                elif now >= deadline.expires_at:
                    deadline.cancel()
                    results.append(self._timeout_result(target, token))
                else:
                    continue
                del active[future]

        for target in pending:
            results.append(
                self._inactive_result(
                    target, "unavailable", token, error="snapshot poll workers are busy"
                )
            )
        return results

    def _build(self) -> FleetOverviewSnapshot:
        token = ""
        if self._token_provider is not None:
            try:
                token = self._token_provider()
            except Exception:  # noqa: BLE001
                token = ""
            if not isinstance(token, str):
                token = ""
        try:
            targets, source, error = self._targets_provider()
            results = self._poll_targets(targets, token)
            summaries = [r[0] for r in results]
            alerts = [a for r in results for a in r[1]]
            return aggregate_fleet(
                summaries,
                alerts,
                coder_url=self._scrub(self._coder_url, token),
                discovery_source=self._scrub(source, token),
                discovery_error=self._scrub(error, token)[:300],
            )
        except Exception as exc:  # noqa: BLE001
            return aggregate_fleet(
                [],
                [],
                coder_url=self._scrub(self._coder_url, token),
                discovery_source=self._scrub("none", token),
                discovery_error=self._scrub(f"{type(exc).__name__}: {exc}", token)[:300],
            )

    def get_overview(self, *, force_refresh: bool = False) -> FleetOverviewSnapshot:
        with self._lock:
            try:
                now: float | None = self._clock()
            except Exception:  # noqa: BLE001
                now = None
            if (
                not force_refresh
                and self._cached is not None
                and now is not None
                and 0 <= now - self._cached_at < self._ttl
            ):
                return self._cached
            snap = self._build()
            try:
                self._cached_at = self._clock()
                self._cached = snap
            except Exception:  # noqa: BLE001
                self._cached = None
            return snap
