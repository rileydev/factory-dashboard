"""Offline tests for the fleet aggregator."""

from __future__ import annotations

import io
import json
import os
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import pytest

from factory_dashboard import fleet_aggregator as fa
from factory_dashboard.fleet_aggregator import (
    FleetAggregator,
    aggregate_fleet,
    is_memory_pressure,
    parse_workspace_snapshot,
)
from factory_dashboard.models import (
    FleetBlockerAlert,
    FleetTarget,
    FleetWorkspaceSummary,
)
from factory_dashboard.telemetry import REDACTED

CODER = "https://coder.example.com"
TOKEN = "coder-token-SENTINEL"
LLM = "sk-litellm-SENTINEL"


class Resp:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._b = io.BytesIO(body)
        self.status = status

    def read(self, n: int = -1) -> bytes:
        return self._b.read(n)

    def __enter__(self) -> Resp:
        return self

    def __exit__(self, *a: Any) -> None:
        return None


def tgt(slug: str, base: str | None = None, **kw: Any) -> FleetTarget:
    return FleetTarget(
        slug=slug,
        api_base_url=base if base is not None else f"{CODER}/@o/{slug}.main/apps/fd",
        app_url=f"{CODER}/@o/{slug}",
        **kw,
    )


def snap(**kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "drain": {
            "available": True,
            "state": "running",
            "workers_configured": 3,
            "active_workers": [{"state": "building"}, {"state": "idle"}, {"state": ""}],
        },
        "prs": {"repo_slug": "o/r", "prs": [{"number": 1}]},
        "beads": {"factory_ready": 2, "in_progress": 1, "blocked": 1},
        "budget": {},
        "telemetry": {},
    }
    d.update(kw)
    return d


def summ(slug: str, **kw: Any) -> FleetWorkspaceSummary:
    kw.setdefault("reachable", True)
    kw.setdefault("status", "running")
    return FleetWorkspaceSummary(slug=slug, **kw)


# --- memory pressure ---
@pytest.mark.parametrize(
    ("m", "s", "a", "exp"),
    [
        (None, None, None, False),
        (79.9, 49.9, 1500.0, False),
        (80.0, None, None, True),
        (None, 50.0, None, True),
        (None, None, 1499.9, True),
        (10.0, 10.0, 5000.0, False),
    ],
)
def test_memory_pressure(m: Any, s: Any, a: Any, exp: bool) -> None:
    assert is_memory_pressure(m, s, a) is exp


# --- parsing ---
def test_parse_status_and_builders() -> None:
    s, alerts = parse_workspace_snapshot(tgt("a"), snap(), checked_utc="t")
    assert (s.status, s.active_builders, s.open_prs, s.workers_configured) == ("running", 1, 1, 3)
    assert s.reachable and s.checked_utc == "t" and alerts == ()
    assert s.beads_factory_ready == 2


@pytest.mark.parametrize(
    ("drain", "exp"),
    [
        ({"paused": True, "state": "running", "available": True}, "paused"),
        ({"state": "paused"}, "paused"),
        ({"available": True, "state": "running"}, "running"),
        ({"available": False, "state": "running"}, "idle"),
        ({"state": "stopped"}, "stopped"),
        ({"state": "idle"}, "stopped"),
        ({"state": "error"}, "error"),
        ({"state": "weird"}, "idle"),
        ({}, "idle"),
    ],
)
def test_parse_status_matrix(drain: dict[str, Any], exp: str) -> None:
    s, _ = parse_workspace_snapshot(tgt("a"), {"drain": drain}, checked_utc="t")
    assert s.status == exp


def test_parse_defensive() -> None:
    bad: Any = {"drain": [], "prs": {"prs": ["x", 3]}, "beads": "x", "telemetry": {"mem_pct": True}}
    s, a = parse_workspace_snapshot(tgt("a"), bad, checked_utc="t")
    assert s.status == "idle" and s.mem_pct is None and a == ()
    s2, _ = parse_workspace_snapshot(
        tgt("a"), {"telemetry": {"mem_pct": float("nan")}}, checked_utc="t"
    )
    assert s2.mem_pct is None


def test_parse_alerts_and_pressure() -> None:
    payload = snap(
        prs={
            "prs": [
                {"number": 5, "bead_id": "b", "title": "T", "has_needs_owner": True},
                {"number": 6, "has_external_blocker": True, "url": "u"},
                {"number": 7},
            ]
        },
        telemetry={"mem_pct": 90.0, "mem_avail_mb": 100},
    )
    s, alerts = parse_workspace_snapshot(tgt("a", repo_slug="x/y"), payload, checked_utc="t")
    assert [a.pr_number for a in alerts] == [5, 6]
    assert alerts[0].has_needs_owner and alerts[1].has_external_blocker
    assert alerts[0].repo_slug == "x/y" and alerts[0].workspace_slug == "a"
    assert s.blocker_prs == 2 and s.open_prs == 3 and s.memory_pressure


# --- aggregation ---
def test_counting_invariant_with_error() -> None:
    sums = [
        summ("a"),
        summ("b", status="idle"),
        summ("c", status="paused"),
        summ("d", status="stopped"),
        summ("e", status="error"),
        summ("f", status="weird"),
        summ("g", reachable=False, status="stopped"),
        summ("h", reachable=False, status="unavailable"),
    ]
    m = aggregate_fleet(sums, [], generated_utc="g").aggregates
    assert (m.running_factories, m.paused_factories, m.stopped_factories) == (2, 1, 2)
    assert m.unavailable_factories == 3
    assert (
        m.running_factories + m.paused_factories + m.stopped_factories + m.unavailable_factories
        == m.total_factories
        == 8
    )


def test_key_alias_dedup() -> None:
    sums = [
        summ("a", key_alias="k", spend_usd=10.0, max_budget_usd=100.0),
        summ("b", key_alias="k", spend_usd=12.0, max_budget_usd=100.0),
        summ("c", spend_usd=5.0, max_budget_usd=50.0),
        summ("d", spend_usd=1.0, max_budget_usd=50.0),
        summ("e"),
    ]
    m = aggregate_fleet(sums, []).aggregates
    assert m.combined_spend_usd == 18.0
    assert m.combined_max_budget_usd == 200.0
    assert m.combined_remaining_usd == 182.0
    assert m.combined_utilization_pct == 9.0


def test_no_budget() -> None:
    m = aggregate_fleet([summ("a", spend_usd=3.0)], []).aggregates
    assert m.combined_max_budget_usd is None and m.combined_utilization_pct is None
    assert m.combined_spend_usd == 3.0
    m0 = aggregate_fleet([summ("a", spend_usd=3.0, max_budget_usd=0.0)], []).aggregates
    assert m0.combined_max_budget_usd == 0.0 and m0.combined_remaining_usd is None


@pytest.mark.parametrize(
    ("budgets", "spend", "maximum", "remaining", "utilization"),
    [
        ([(1e308, 1e308), (1e308, 1e308)], 0.0, None, None, None),
        ([(-1e308, 1e308)], -1e308, 1e308, None, -100.0),
        ([(1e308, 1.0)], 1e308, 1.0, 0.0, None),
    ],
)
def test_budget_overflow_keeps_overview_serializable(
    budgets: list[tuple[float, float]],
    spend: float,
    maximum: float | None,
    remaining: float | None,
    utilization: float | None,
) -> None:
    summaries = [
        summ(str(i), spend_usd=spent, max_budget_usd=limit, active_builders=1, open_prs=2)
        for i, (spent, limit) in enumerate(budgets)
    ]
    overview = aggregate_fleet(summaries, [])
    metrics = overview.aggregates
    assert metrics.combined_spend_usd == spend
    assert metrics.combined_max_budget_usd == maximum
    assert metrics.combined_remaining_usd == remaining
    assert metrics.combined_utilization_pct == utilization
    assert metrics.total_active_builders == len(budgets)
    assert metrics.total_open_prs == 2 * len(budgets)
    json.dumps(overview.to_dict(), allow_nan=False)


def test_sums_hotspots_ordering() -> None:
    sums = [
        summ(
            "z",
            active_builders=2,
            open_prs=1,
            beads_factory_ready=1,
            memory_pressure=True,
            mem_pct=85.0,
        ),
        summ(
            "b",
            active_builders=1,
            beads_in_progress=2,
            beads_blocked=3,
            memory_pressure=True,
            swap_pct=90.0,
        ),
        summ("a", memory_pressure=True, mem_pct=85.0),
        summ("q", mem_pct=99.0),
    ]
    alerts = [
        FleetBlockerAlert("w2", "r", 1, "b", "t", has_needs_owner=True),
        FleetBlockerAlert("w1", "r", 2, "b", "t", has_needs_owner=True),
        FleetBlockerAlert("w3", "r", 1, "b", "t", has_external_blocker=True),
        FleetBlockerAlert("w1", "r", 1, "b", "t", has_external_blocker=True),
    ]
    o = aggregate_fleet(sums, alerts, coder_url="c", discovery_source="coder", discovery_error="e")
    m = o.aggregates
    assert m.hotspots == ("b", "a", "z")
    assert m.total_active_builders == 3 and m.total_open_prs == 1
    assert m.total_beads_in_progress == 2 and m.total_beads_blocked == 3
    assert m.total_beads_factory_ready == 1 and m.total_blocker_alerts == 4
    assert [(a.workspace_slug, a.pr_number) for a in o.alerts] == [
        ("w1", 1),
        ("w3", 1),
        ("w1", 2),
        ("w2", 1),
    ]
    assert [w.slug for w in o.workspaces] == ["a", "b", "q", "z"]
    assert (o.coder_url, o.discovery_source, o.discovery_error) == ("c", "coder", "e")
    assert o.generated_utc


# --- poll_target ---
class Recorder:
    def __init__(self, fn: Any) -> None:
        self.fn = fn
        self.reqs: list[Any] = []

    def __call__(self, req: Any, timeout: float | None = None) -> Any:
        self.reqs.append((req, timeout))
        return self.fn(req)


def agg(opener: Any, targets: Any = (), **kw: Any) -> FleetAggregator:
    return FleetAggregator(
        lambda: (tuple(targets), "coder", ""), coder_url=CODER, opener=opener, **kw
    )


def test_stopped_no_network() -> None:
    def boom(req: Any) -> Any:
        raise AssertionError("network")

    rec = Recorder(boom)
    s, a = agg(rec).poll_target(tgt("a", status="stopping"), TOKEN)
    assert (s.reachable, s.status, a) == (False, "stopped", ())
    assert rec.reqs == [] and s.checked_utc


def test_token_same_origin_only() -> None:
    rec = Recorder(lambda r: Resp(json.dumps(snap()).encode()))
    a = agg(rec, request_timeout_s=3.0)
    a.poll_target(tgt("a"), TOKEN)
    a.poll_target(tgt("b", base="https://static.example.org/x/"), TOKEN)
    a.poll_target(tgt("c", base="http://coder.example.com/x"), TOKEN)
    a.poll_target(tgt("d"), "")
    sent = [r.get_header("Coder-session-token") for r, _ in rec.reqs]
    assert sent == [TOKEN, None, None, None]
    assert rec.reqs[0][0].full_url.endswith("/apps/fd/api/snapshot")
    assert rec.reqs[1][0].full_url == "https://static.example.org/x/api/snapshot"
    assert rec.reqs[0][1] == 3.0
    assert "Coder-session-token" not in rec.reqs[0][0].headers  # unredirected only


@pytest.mark.parametrize(
    "body",
    [b"{not json", b"[1]", b"\xff\xfe"],
)
def test_bad_bodies(body: bytes) -> None:
    s, a = agg(Recorder(lambda r: Resp(body))).poll_target(tgt("a"), TOKEN)
    assert (s.reachable, s.status, a) == (False, "unavailable", ())
    assert s.error


def test_body_size_cap() -> None:
    pad = json.dumps(snap()).encode()
    body = pad + b" " * (fa.MAX_BODY_BYTES - len(pad))
    s, _ = agg(Recorder(lambda r: Resp(body))).poll_target(tgt("a"), "")
    assert s.reachable
    s2, _ = agg(Recorder(lambda r: Resp(body + b" "))).poll_target(tgt("a"), "")
    assert not s2.reachable and "exceeds 2 MiB" in s2.error


def test_http_error_response_is_closed() -> None:
    body = io.BytesIO(b"unauthorized")

    def fail(req: urllib.request.Request) -> Resp:
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", Message(), body)

    s, _ = agg(Recorder(fail)).poll_target(tgt("a"), "")
    assert not s.reachable and "401" in s.error and body.closed


def test_non200_response() -> None:
    s, _ = agg(Recorder(lambda r: Resp(b"{}", status=500))).poll_target(tgt("a"), "")
    assert not s.reachable and "500" in s.error


def test_large_json_integer_does_not_discard_snapshot() -> None:
    response = Resp(json.dumps(snap(telemetry={"mem_pct": 10**400})).encode())
    s, _ = agg(Recorder(lambda r: response)).poll_target(tgt("a"), "")
    assert s.reachable and s.mem_pct is None
    assert (s.active_builders, s.open_prs, s.beads_factory_ready) == (1, 1, 2)


def test_error_scrubbed_and_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", LLM)

    def fail(req: Any) -> Any:
        raise OSError(f"x {TOKEN} {LLM} " + "y" * 500)

    s, _ = agg(Recorder(fail)).poll_target(tgt("a"), TOKEN)
    assert TOKEN not in s.error and LLM not in s.error and len(s.error) <= 240


# --- overview ---
def test_overview_running_stopped_timeout() -> None:
    def fn(req: Any) -> Any:
        if "/run/" in req.full_url:
            return Resp(json.dumps(snap()).encode())
        raise TimeoutError("timed out")

    targets = [
        tgt("run", base=f"{CODER}/run"),
        tgt("stop", status="stopped"),
        tgt("slow", base=f"{CODER}/slow"),
    ]
    targets[0] = tgt("run", base=f"{CODER}/run/")
    o = agg(Recorder(fn), targets).get_overview()
    m = o.aggregates
    assert (m.running_factories, m.stopped_factories, m.unavailable_factories) == (1, 1, 1)
    assert m.total_factories == 3 and o.discovery_source == "coder"
    assert {w.slug: w.status for w in o.workspaces} == {
        "run": "running",
        "stop": "stopped",
        "slow": "unavailable",
    }


def test_poll_target_deadline_checks_trickling_body(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 0.0
    timeout = 0.1

    class TricklingResponse(Resp):
        def read1(self, n: int) -> bytes:
            nonlocal now
            now += timeout / 4
            return self.read(1)

    monkeypatch.setattr(fa, "time", SimpleNamespace(monotonic=lambda: now))
    response = TricklingResponse(json.dumps(snap()).encode())
    s, _ = agg(Recorder(lambda r: response), request_timeout_s=timeout).poll_target(tgt("a"), "")
    assert not s.reachable and "deadline exceeded" in s.error


def test_overview_deadline_keeps_healthy_results_and_releases_callers() -> None:
    reading = threading.Event()
    release = threading.Event()
    body = json.dumps(snap()).encode()

    class StalledResponse(Resp):
        def read(self, n: int = -1) -> bytes:
            reading.set()
            assert release.wait(5)
            return super().read(n)

    def opener(req: Any) -> Resp:
        return StalledResponse(body) if "/slow/" in req.full_url else Resp(body)

    rec = Recorder(opener)
    a = agg(
        rec,
        [tgt("slow", base=f"{CODER}/slow"), tgt("healthy-1"), tgt("healthy-2")],
        request_timeout_s=0.2,
        max_workers=2,
    )
    with ThreadPoolExecutor(max_workers=2) as callers:
        first = callers.submit(a.get_overview)
        try:
            assert reading.wait(2)
            second = callers.submit(a.get_overview)
            overview = first.result(timeout=2)
            assert second.result(timeout=2) is overview
            refreshed = callers.submit(a.get_overview, force_refresh=True).result(timeout=2)
            assert sum("/slow/" in req.full_url for req, _ in rec.reqs) == 1
        finally:
            release.set()

    for result in (overview, refreshed):
        healthy1, healthy2, slow = result.workspaces
        assert healthy1.reachable and healthy2.reachable
        assert not slow.reachable
    assert "deadline exceeded" in overview.workspaces[-1].error
    assert "previous snapshot poll is still active" in refreshed.workspaces[-1].error


def test_stalled_opener_keeps_its_slot_after_direct_poll_times_out() -> None:
    opening = threading.Event()
    release = threading.Event()

    def opener(req: Any) -> Resp:
        opening.set()
        assert release.wait(5)
        return Resp(b"{}")

    rec = Recorder(opener)
    stalled = tgt("stalled")
    a = agg(
        rec,
        [stalled, tgt("next-1"), tgt("next-2"), tgt("next-3")],
        max_workers=1,
        request_timeout_s=0.1,
    )
    with ThreadPoolExecutor(max_workers=1) as caller:
        try:
            direct = caller.submit(a.poll_target, stalled, "")
            assert opening.wait(2)
            summary, _ = direct.result(timeout=2)
            assert not summary.reachable and "deadline exceeded" in summary.error
            overview = caller.submit(a.get_overview).result(timeout=2)
            assert overview.aggregates.unavailable_factories == 4
            assert len(rec.reqs) == 1
        finally:
            release.set()


@pytest.mark.parametrize("stage", ["headers", "body"])
def test_http_deadline_closes_connection_and_frees_worker(
    stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    started = threading.Event()
    disconnected = threading.Event()
    release = threading.Event()
    body = json.dumps(snap()).encode()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            if self.path == "/healthy/api/snapshot":
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            try:
                if stage == "headers":
                    self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                else:
                    self.send_response(200)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Connection", "close")
                    self.end_headers()
                started.set()
                # Keep the header or chunk length line incomplete.
                while not release.wait(0.01):
                    self.wfile.write(b"1")
            except (BrokenPipeError, ConnectionResetError):
                disconnected.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server_thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}
        )
        server_thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            healthy = tgt("healthy", base=f"{base}/healthy")
            a = FleetAggregator(
                lambda: ((healthy,), "static", ""), max_workers=1, request_timeout_s=0.2
            )
            slow, _ = a.poll_target(tgt("slow", base=f"{base}/slow"), "")
            assert started.is_set()
            assert not slow.reachable and "deadline exceeded" in slow.error
            assert disconnected.wait(2)
            assert a.get_overview(force_refresh=True).workspaces[0].status == "running"
        finally:
            release.set()
            server.shutdown()
            server_thread.join()


def test_no_leak(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", LLM)

    def fn(req: Any) -> Any:
        if "/ok/" in req.full_url:
            body = snap(budget={"spend_usd": 1.0, "error": LLM, "key_alias": LLM})
            body["prs"] = {
                "prs": [{"number": 1, "title": f"t {TOKEN}", "has_external_blocker": True}]
            }
            return Resp(json.dumps(body).encode())
        raise OSError(f"conn {TOKEN} {LLM}")

    targets = [
        replace(tgt("ok", base=f"{CODER}/ok/"), app_url=f"{CODER}/{TOKEN}/{LLM}"),
        replace(tgt("bad"), app_url=f"{CODER}/{LLM}/{TOKEN}", owner=TOKEN),
        replace(tgt("stop", status="stopped"), app_url=f"{CODER}/{TOKEN}/{LLM}", source=LLM),
    ]
    a = FleetAggregator(
        lambda: (tuple(targets), f"coder {TOKEN} {LLM}", f"disc {TOKEN} {LLM}"),
        coder_url=f"{CODER}/{TOKEN}/{LLM}",
        token_provider=lambda: TOKEN,
        opener=Recorder(fn),
    )
    o = a.get_overview()
    blob = json.dumps(o.to_dict())
    assert TOKEN not in blob and LLM not in blob
    assert {w.slug: w.status for w in o.workspaces} == {
        "bad": "unavailable",
        "ok": "running",
        "stop": "stopped",
    }
    assert all("[REDACTED]" in w.app_url for w in o.workspaces)
    assert o.workspaces[0].error and o.alerts


def test_cache_ttl_and_force() -> None:
    now = [100.0]
    calls = [0]

    def provider() -> Any:
        calls[0] += 1
        return (), "none", ""

    a = FleetAggregator(provider, cache_ttl_s=8.0, clock=lambda: now[0])
    first = a.get_overview()
    assert a.get_overview() is first and calls[0] == 1
    now[0] += 7.9
    assert a.get_overview() is first
    now[0] += 0.2
    second = a.get_overview()
    assert second is not first and calls[0] == 2
    a.get_overview(force_refresh=True)
    assert calls[0] == 3
    now[0] -= 50  # clock going backwards invalidates
    a.get_overview()
    assert calls[0] == 4


def test_never_raises_and_token_provider_failure() -> None:
    def boom() -> Any:
        raise RuntimeError(f"nope {TOKEN}")

    o = FleetAggregator(boom).get_overview()
    assert o.aggregates.total_factories == 0 and "RuntimeError" in o.discovery_error

    def bad_tok() -> str:
        raise RuntimeError("x")

    rec = Recorder(lambda r: Resp(json.dumps(snap()).encode()))
    a = FleetAggregator(
        lambda: ((tgt("a"),), "static", ""), coder_url=CODER, token_provider=bad_tok, opener=rec
    )
    assert a.get_overview().aggregates.running_factories == 1
    assert rec.reqs[0][0].get_header("Coder-session-token") is None


def test_poll_exception_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    a = agg(Recorder(lambda r: Resp(b"{}")), [tgt("a")])

    def explode(target: FleetTarget, token: str, deadline: Any) -> Any:
        raise RuntimeError("x")

    monkeypatch.setattr(a, "_fetch_target", explode)
    o = a.get_overview()
    assert o.aggregates.unavailable_factories == 1


def test_max_workers_bound() -> None:
    active = [0]
    peak = [0]
    lock = threading.Lock()
    overlap = threading.Barrier(2)

    def fn(req: Any) -> Any:
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        try:
            overlap.wait(timeout=2)
        finally:
            with lock:
                active[0] -= 1
        return Resp(json.dumps(snap()).encode())

    targets = [tgt(f"w{i}") for i in range(8)]
    o = agg(Recorder(fn), targets, max_workers=2).get_overview()
    assert o.aggregates.running_factories == 8
    assert peak[0] == 2
    o1 = agg(Recorder(lambda r: Resp(b"{}")), targets, max_workers=0).get_overview()
    assert o1.aggregates.running_factories == 8


def test_default_opener_refuses_redirect() -> None:
    h = fa._NoRedirectHandler()
    req = urllib.request.Request("http://a/x")
    with pytest.raises(urllib.error.HTTPError):
        h.redirect_request(req, io.BytesIO(b""), 302, "Found", {}, "http://evil/")  # type: ignore[arg-type]
    assert FleetAggregator(lambda: ((), "none", ""))._opener is not None
    assert fa._origin("http://[bad") == ("", "")
    assert replace(summ("a"), slug="b").slug == "b"
    assert os is not None


def test_discovery_exception_scrubs_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", LLM)

    def provider() -> Any:
        raise RuntimeError(f"boom {TOKEN} {LLM}")

    o = FleetAggregator(
        provider, coder_url=f"{CODER}/{TOKEN}/{LLM}", token_provider=lambda: TOKEN
    ).get_overview()
    blob = json.dumps(o.to_dict())
    assert o.discovery_error and TOKEN not in blob and LLM not in blob


def test_overflow_count_defaults() -> None:
    assert fa._int(float("inf")) == 0
    assert fa._int(float("nan")) == 0
    assert fa._int(1e400) == 0


def test_clock_failure_returns_overview() -> None:
    def clock() -> float:
        raise OSError("clock")

    a = FleetAggregator(lambda: ((), "none", ""), clock=clock)
    assert a.get_overview().aggregates.total_factories == 0
    assert a.get_overview().aggregates.total_factories == 0


# --- V03-3: disk, previews, analytics, host ---
def _analytics_payload(**kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "available": True,
        "total_raw_cost_usd": 3.0,
        "total_attributed_cost_usd": 2.0,
        "total_wall_s": 100.0,
        "generated_utc": "2026-12-16T00:00:00Z",
        "tasks": [
            {
                "bead_id": "b1",
                "title": "T1",
                "merged": True,
                "attributed_cost_usd": 2.0,
                "runs": [{"ts_utc": "t", "outcome": "merged", "wall_s": 5, "pr_url": "u"}, 3],
            },
            {"bead_id": "b2", "merged": False},
            "junk",
        ],
        "epics": [{"epic_id": "e1", "title": "E", "attributed_cost_usd": 2.0}, 1],
        "hourly": [{"bucket": "h1", "runs": 1, "merged_runs": 1, "wall_s": 5.0}, {"x": 1}],
        "daily": [{"bucket": "d1", "runs": 2, "attributed_cost_usd": 1.5}],
        "monthly": [{"bucket": "m1", "runs": 2}],
    }
    d.update(kw)
    return d


def test_disk_extraction_and_hotspots() -> None:
    tel = {
        "disks": [
            {"mount": "/", "used_pct": 91.5, "free_gb": 3.0, "low_disk": True},
            {"mount": "/home", "used_pct": 40.0, "free_gb": 100.0},
            "junk",
        ],
        "disk_pressure": False,
    }
    s, _ = parse_workspace_snapshot(tgt("a"), snap(telemetry=tel), checked_utc="t")
    assert (s.disk_used_pct, s.disk_free_gb, s.disk_pressure) == (91.5, 3.0, True)
    assert s.memory_pressure is False
    s2, _ = parse_workspace_snapshot(
        tgt("b"), snap(telemetry={"disk_pressure": True}), checked_utc="t"
    )
    assert s2.disk_pressure and s2.disk_used_pct is None and s2.disk_free_gb is None
    s3, _ = parse_workspace_snapshot(tgt("c"), snap(), checked_utc="t")
    assert not s3.disk_pressure
    o = aggregate_fleet([s, s2, s3, summ("m", memory_pressure=True, mem_pct=95.0)], [])
    assert o.aggregates.hotspots == ("m", "a", "b")


def test_workspace_disk_readings_and_alert_use_the_same_mount() -> None:
    tel = {
        "workspace_disk_path": "/repo",
        "disks": [
            {"mount": "/", "used_pct": 99.0, "free_gb": 1.0, "low_disk": True},
            {"mount": "/repo", "used_pct": 40.0, "free_gb": 60.0, "low_disk": False},
        ],
        "disk_pressure": True,
    }
    summary, alerts = parse_workspace_snapshot(tgt("a"), snap(telemetry=tel), checked_utc="t")
    assert (summary.disk_used_pct, summary.disk_free_gb, summary.disk_pressure) == (40, 60, False)
    assert not alerts

    tel["workspace_disk_path"] = "/missing"
    summary, alerts = parse_workspace_snapshot(tgt("a"), snap(telemetry=tel), checked_utc="t")
    assert summary.disk_used_pct is None and summary.disk_free_gb is None
    assert not summary.disk_pressure
    assert not alerts


def test_previews_bounded_and_scrubbed() -> None:
    workers = [
        {"worker_id": f"w{i}", "state": "building", "bead_id": f"b{i}", "elapsed_s": float(i)}
        for i in range(12)
    ] + [{"worker_id": "idle", "state": "idle"}]
    workers[0]["bead_id"] = f"x{TOKEN}" + "y" * 500
    prs = [
        {"number": i, "title": "t" * 500, "is_draft": i == 0, "ci_state": "passed", "url": "u"}
        for i in range(15)
    ]
    prs[1]["has_needs_owner"] = True
    payload = snap(drain={"active_workers": workers}, prs={"prs": prs})
    s, _ = parse_workspace_snapshot(
        tgt("a"), payload, checked_utc="t", scrub=lambda t: t.replace(TOKEN, "[R]")
    )
    assert len(s.active_worker_details) == 8
    assert len(s.open_pr_details) == 10 and s.open_prs == 15
    assert TOKEN not in json.dumps(s.to_dict()) and "[R]" in s.active_worker_details[0].bead_id
    assert len(s.active_worker_details[0].bead_id) <= 80
    assert len(s.open_pr_details[0].title) == 200
    assert s.open_pr_details[0].is_draft and s.open_pr_details[1].has_blocker
    assert s.open_pr_details[0].ci_status == "passed"


def test_workspace_analytics_and_fallback() -> None:
    s, _ = parse_workspace_snapshot(
        tgt("a"), snap(analytics=_analytics_payload(), budget={"spend_usd": 9.0}), checked_utc="t"
    )
    assert s.total_attributed_cost_usd == 2.0 and s.tasks_merged == 1
    assert s.cost_per_merged_task_usd == 2.0 and s.total_wall_s == 100.0
    old = snap(
        drain={"metrics": {"total_runs": 4, "merged_count": 2, "total_cost_usd": 1.0}},
        budget={"spend_usd": 7.5},
    )
    a = fa.parse_workspace_analytics(tgt("old"), old, repo_slug="o/r")
    p = a.projects[0]
    assert (p.total_tasks, p.merged_tasks, p.raw_cost_usd) == (4, 2, 1.0)
    assert (p.attributed_cost_usd, p.litellm_spend_usd) == (1.0, 7.5)
    assert p.cost_per_merged_task_usd == 0.5 and a.tasks == ()
    empty = fa.parse_workspace_analytics(tgt("e"), {})
    assert empty.projects[0].cost_per_merged_task_usd is None


def test_fleet_analytics_rollup_via_aggregator() -> None:
    def fn(req: Any) -> Any:
        if "/w1." in req.full_url:
            body = snap(analytics=_analytics_payload(), budget={"spend_usd": 5.0})
        else:
            body = snap(
                drain={"metrics": {"total_runs": 1, "merged_count": 1, "total_cost_usd": 4}}
            )
        return Resp(json.dumps(body).encode())

    o = agg(Recorder(fn), [tgt("w1"), tgt("w2"), tgt("w3", status="stopped")]).get_overview()
    an = o.analytics
    assert an is not None
    assert {p.slug for p in an.projects} == {"w1", "w2"}
    assert {t.project_slug for t in an.tasks} == {"w1"}
    assert [t.bead_id for t in an.tasks] == ["b1", "b2"]
    assert len(an.tasks[0].runs) == 1
    assert [e.project_slug for e in an.epics] == ["w1"]
    assert [b.bucket for b in an.hourly] == ["h1"] and an.daily[0].attributed_cost_usd == 1.5
    assert an.monthly[0].runs == 2 and an.generated_utc


def test_aggregate_analytics_merges_buckets() -> None:
    def part(slug: str) -> Any:
        return fa.parse_workspace_analytics(tgt(slug), snap(analytics=_analytics_payload()))

    merged = fa.aggregate_analytics([part("a"), part("b")], generated_utc="g")
    assert merged.generated_utc == "g"
    assert merged.hourly[0].runs == 2 and merged.hourly[0].wall_s == 10.0
    assert merged.daily[0].attributed_cost_usd == 3.0
    assert [t.project_slug for t in merged.tasks] == ["a", "b", "a", "b"]


def test_analytics_secrets_scrubbed(monkeypatch: pytest.MonkeyPatch) -> None:
    ana = _analytics_payload()
    ana["tasks"][0]["title"] = f"leak {TOKEN}"
    ana["epics"][0]["title"] = f"leak {LLM}"
    monkeypatch.setenv("LITELLM_API_KEY", LLM)
    body = json.dumps(snap(analytics=ana)).encode()
    a = FleetAggregator(
        lambda: ((tgt("a"),), "static", ""),
        coder_url=CODER,
        token_provider=lambda: TOKEN,
        opener=Recorder(lambda r: Resp(body)),
    )
    blob = json.dumps(a.get_overview().to_dict())
    assert TOKEN not in blob and LLM not in blob and "leak" in blob


def test_host_sampler_attached_and_failures_isolated() -> None:
    from factory_dashboard.models import HostTelemetrySnapshot

    host = HostTelemetrySnapshot(available=True, hostname=f"h-{TOKEN}", cpu_pct=1.0)
    a = FleetAggregator(
        lambda: ((), "none", ""), token_provider=lambda: TOKEN, host_sampler=lambda: host
    )
    h = a.get_overview().host
    assert h is not None and h.available and TOKEN not in h.hostname

    def boom() -> Any:
        raise RuntimeError(f"bad {TOKEN}")

    o = FleetAggregator(
        lambda: ((), "none", ""), token_provider=lambda: TOKEN, host_sampler=boom
    ).get_overview()
    assert o.host is not None and not o.host.available
    assert "RuntimeError" in o.host.error and TOKEN not in o.host.error

    bad = FleetAggregator(lambda: ((), "none", ""), host_sampler=lambda: "x")  # type: ignore[arg-type,return-value]
    assert bad.get_overview().host is not None and not bad.get_overview().host.available  # type: ignore[union-attr]
    assert FleetAggregator(lambda: ((), "none", "")).get_overview().host is None

    def targets_boom() -> Any:
        raise RuntimeError("x")

    o2 = FleetAggregator(targets_boom, host_sampler=lambda: host).get_overview()
    assert o2.host is not None and o2.analytics is not None
    json.dumps(o2.to_dict(), allow_nan=False)


def test_disk_only_pressure_raises_alert_without_blocker_count() -> None:
    s, alerts = parse_workspace_snapshot(
        tgt("d"), snap(telemetry={"disk_pressure": True}), checked_utc="t"
    )
    assert s.blocker_prs == 0
    assert len(alerts) == 1 and alerts[0].pr_number == 0
    assert not alerts[0].has_external_blocker and not alerts[0].has_needs_owner
    o = aggregate_fleet([s], list(alerts))
    assert o.aggregates.hotspots == ("d",)
    assert o.aggregates.total_blocker_alerts == 0 and len(o.alerts) == 1


def test_fleet_analytics_preserves_all_task_and_epic_rollups() -> None:
    costs = {"raw_cost_usd": 1200.0, "attributed_cost_usd": 1000.0}
    tasks = [{"bead_id": f"b{i}"} for i in range(500)] + [
        {"bead_id": "b500", "epic_id": "e200", "merged": True, **costs}
    ]
    epics = [{"epic_id": f"e{i}"} for i in range(200)] + [{"epic_id": "e200", **costs}]
    payload = snap(
        analytics=_analytics_payload(
            tasks=tasks,
            epics=epics,
            total_raw_cost_usd=costs["raw_cost_usd"],
            total_attributed_cost_usd=costs["attributed_cost_usd"],
        )
    )
    body = json.dumps(payload).encode()
    overview = agg(Recorder(lambda r: Resp(body)), [tgt("p")]).get_overview()

    assert overview.workspaces[0].reachable
    analytics = overview.analytics
    assert analytics is not None
    project = analytics.projects[0]
    assert (project.total_tasks, project.merged_tasks) == (501, 1)
    assert project.cost_per_merged_task_usd == 1000.0
    assert len(analytics.tasks) == 501
    assert len(analytics.epics) == 201
    assert (analytics.tasks[0].project_slug, analytics.tasks[0].bead_id) == ("p", "b500")
    assert (analytics.epics[0].project_slug, analytics.epics[0].epic_id) == ("p", "e200")
    for rows in (analytics.tasks, analytics.epics):
        assert sum(row.raw_cost_usd for row in rows) == project.raw_cost_usd == 1200.0
        assert sum(row.attributed_cost_usd for row in rows) == project.attributed_cost_usd == 1000.0


def test_bucket_merge_stays_finite() -> None:
    b = fa.TimeBucketMetrics(bucket="h", runs=1, merged_runs=0, wall_s=1e308)
    snap_b = fa.FleetAnalyticsSnapshot(hourly=(b,))
    out = fa.aggregate_analytics([snap_b, snap_b])
    json.dumps(out.to_dict(), allow_nan=False)


GH = "ghp_SENTINEL_github_token"


def test_overview_scrubs_all_credentials_in_new_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    from factory_dashboard.models import DiskMountMetrics, HostTelemetrySnapshot, TelemetrySample

    env_token = "environment-session-secret-ALPHA"
    monkeypatch.setenv("CODER_API_TOKEN", env_token)
    monkeypatch.setenv("LITELLM_API_KEY", LLM)
    monkeypatch.setenv("GITHUB_TOKEN", GH)
    leak = f"{TOKEN}|{env_token}|{LLM}|{GH}"
    ana = _analytics_payload()
    ana["tasks"][0]["title"] = leak
    ana["epics"][0]["title"] = leak
    payload = snap(
        analytics=ana,
        prs={"prs": [{"number": 1, "title": leak, "url": leak}]},
        workspace={"repo_slug": leak},
    )
    host = HostTelemetrySnapshot(
        available=True,
        disks=(DiskMountMetrics(mount=f"/m/{leak}"),),
        checked_utc=f"checked {leak}",
        history=(TelemetrySample(ts_utc=f"sample {leak}", cpu_pct=17.5),),
    )
    body = json.dumps(payload).encode()
    a = FleetAggregator(
        lambda: ((tgt(f"s-{TOKEN}"),), "static", ""),
        coder_url=CODER,
        token_provider=lambda: TOKEN,
        host_sampler=lambda: host,
        opener=Recorder(lambda r: Resp(body)),
    )
    overview = a.get_overview()
    blob = json.dumps(overview.to_dict())
    assert not any(secret in blob for secret in (TOKEN, env_token, LLM, GH))
    assert overview.host is not None and overview.host.available
    assert overview.host.history[0].cpu_pct == 17.5


@pytest.mark.parametrize("env_token", ["environment-session-secret-ALPHA", f"{TOKEN}-env"])
def test_overview_scrubs_coder_tokens_before_preview_cap(
    monkeypatch: pytest.MonkeyPatch, env_token: str
) -> None:
    monkeypatch.setenv("CODER_API_TOKEN", f" {env_token} ")
    prefix = "x" * (201 - len(env_token))
    suffix = "y" * 200
    title = f"{prefix}{env_token} {TOKEN}{suffix}"
    body = json.dumps(snap(prs={"prs": [{"number": 1, "title": title}]})).encode()
    opener = Recorder(lambda r: Resp(body))
    a = agg(opener, [tgt("a")], token_provider=lambda: TOKEN)

    preview = a.get_overview().workspaces[0].open_pr_details[0]

    assert preview.title == f"{prefix}{REDACTED} {REDACTED}{suffix}"[:200]
    assert opener.reqs[0][0].get_header("Coder-session-token") == TOKEN


def test_large_analytics_fetch_stays_within_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", LLM)
    monkeypatch.setenv("GITHUB_TOKEN", GH)
    tasks = [
        {
            "bead_id": f"b{i}",
            "title": "t" * 20,
            "runs": [{"ts_utc": "t", "outcome": "x", "wall_s": 1, "pr_url": "u"}] * 4,
        }
        for i in range(500)
    ]
    body = json.dumps(snap(analytics={"available": True, "tasks": tasks})).encode()
    a = FleetAggregator(
        lambda: ((tgt("big"),), "static", ""),
        coder_url=CODER,
        token_provider=lambda: TOKEN,
        opener=Recorder(lambda r: Resp(body)),
    )
    o = a.get_overview()
    assert o.workspaces[0].reachable and o.analytics is not None
    assert len(o.analytics.tasks) == 500
