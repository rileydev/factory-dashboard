"""Offline coverage for the fleet drill-down proxy."""

from __future__ import annotations

import json
import socket
from codecs import BOM_UTF8
from collections.abc import Generator
from email.message import Message
from io import BytesIO
from threading import Event
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPHandler, Request
from urllib.response import addinfourl

import pytest

from factory_dashboard import fleet_proxy
from factory_dashboard.fleet_proxy import (
    STRIPPED_RESPONSE_HEADERS,
    FleetProxy,
    ProxyError,
    ProxyResult,
    ProxyRoute,
    parse_fleet_proxy_path,
    strip_upstream_headers,
)
from factory_dashboard.models import FleetTarget

ORIGIN = "https://coder.example"
BASE = f"{ORIGIN}/@owner/team.main/apps/factory-dashboard/"
TOKEN = "coder/test+token"
BUDGET_KEY = "llm/test+key"
SNAPSHOT = parse_fleet_proxy_path("/api/fleet/team/snapshot")
LOGS = parse_fleet_proxy_path("/api/fleet/team/logs")
STREAM = parse_fleet_proxy_path("/api/fleet/team/logs/stream")


def _headers(*items: tuple[str, str]) -> Message:
    headers = Message()
    for name, value in items:
        headers[name] = value
    return headers


class Response(BytesIO):
    def __init__(
        self, body: bytes = b"", *, status: int = 200, headers: Message | None = None
    ) -> None:
        super().__init__(body)
        self.status = status
        self.headers = headers if headers is not None else Message()
        self.read_sizes: list[int | None] = []
        self.chunk_sizes: list[int | None] = []

    def read(self, size: int | None = -1, /) -> bytes:
        self.read_sizes.append(size)
        return super().read(size)

    def read1(self, size: int | None = -1, /) -> bytes:
        self.chunk_sizes.append(size)
        return super().read1(size)


def _call(proxy: FleetProxy, sse: bool) -> object:
    return proxy.stream_sse(STREAM) if sse else proxy.fetch(SNAPSHOT)


@pytest.mark.parametrize("part", ["..", "%2f", "%2F", "%5c", "%5C", "\\", "\x00"])
@pytest.mark.parametrize("path", ["/api/fleet/te{}am/snapshot", "/api/fleet/team/reviews/fd{}1"])
def test_unsafe_paths_are_rejected(part: str, path: str) -> None:
    with pytest.raises(ProxyError) as captured:
        parse_fleet_proxy_path(path.format(part))
    assert (captured.value.status, captured.value.problem_type) == (400, "invalid_workspace_slug")


@pytest.mark.parametrize("slug", ["", "Team", "-team", "team_name", "a" * 65, "secret?token=123"])
def test_invalid_workspace_slug_detail_does_not_echo_input(slug: str) -> None:
    with pytest.raises(ProxyError) as captured:
        parse_fleet_proxy_path(f"/api/fleet/{slug}/snapshot")
    error = captured.value
    assert error.status == 400
    assert error.problem_type == "invalid_workspace_slug"
    assert str(error) == error.detail == "A valid workspace slug is required."


@pytest.mark.parametrize("bead", ["", "-fd1", "token%20secret", "fd?x=secret"])
def test_invalid_bead_id(bead: str) -> None:
    with pytest.raises(ProxyError) as captured:
        parse_fleet_proxy_path(f"/api/fleet/team/reviews/{bead}")
    assert (captured.value.status, captured.value.problem_type, captured.value.detail) == (
        400,
        "invalid_bead_id",
        "A valid bead ID is required.",
    )


@pytest.mark.parametrize(
    "path",
    [
        "/api/fleet/team",
        "/api/fleet/team/",
        "/api/fleet/team/snapshot/",
        "/api/fleet/team/reviews/fd-1/extra",
        "/api/fleet/team/logs/stream/extra",
        "/api/fleet/team/events",
        "/api/fleet/team/api/snapshot",
        "/other/team/snapshot",
    ],
)
def test_unlisted_routes_are_not_found(path: str) -> None:
    with pytest.raises(ProxyError) as captured:
        parse_fleet_proxy_path(path)
    assert (captured.value.status, captured.value.problem_type) == (404, "not_found")


@pytest.mark.parametrize(
    ("suffix", "endpoint", "query", "sse"),
    [
        ("snapshot", "snapshot", "", False),
        ("reviews", "reviews", "", False),
        ("reviews/fd.A-1_2", "bead_reviews", "", False),
        ("logs", "logs", "lines=20&bead=fd%26x%3D1&level=&cursor=50&lines=5", False),
        ("logs/stream", "logs_stream", "lines=20&bead=fd%26x%3D1&level=&lines=5", True),
    ],
)
def test_route_allowlist_and_log_query(suffix: str, endpoint: str, query: str, sse: bool) -> None:
    assert parse_fleet_proxy_path(
        f"/api/fleet/team/{suffix}",
        "lines=20&bead=fd%26x%3D1&level=&cursor=50&token=hidden&LINES=99&lines=5",
    ) == ProxyRoute("team", endpoint, f"/api/{suffix}", query, sse)


def test_strip_upstream_headers() -> None:
    preserved = (("Content-Type", "application/json"), ("X-Safe", "1"), ("X-Safe", "2"))
    stripped = (
        *((name.title(), "sensitive") for name in STRIPPED_RESPONSE_HEADERS),
        ("sEt-CoOkIe", "secret"),
        ("AUTHORIZATION", "secret"),
        ("aUtHeNtIcAtIoN-iNfO", "session metadata"),
        ("pRoXy-AuThEnTiCaTiOn-InFo", "proxy session metadata"),
        ("Coder-Session-Token", "secret"),
        ("X-CODER-Metadata", "secret"),
        ("SeT-CoOkIe2", "secret"),
        ("Connection", "X-Hop, Another-Hop"),
        ("X-Hop", "secret"),
        ("another-hop", "secret"),
        ("X-Folded", "first\r\n second"),
        ("Invalid:Name", "secret"),
    )
    assert strip_upstream_headers((*stripped, *preserved)) == preserved


def test_workspace_cannot_set_fleet_browser_or_proxy_policy() -> None:
    response = Response(
        b"{}",
        headers=_headers(
            ("Content-Type", "application/json"),
            ("cLeAr-SiTe-DaTa", '"cookies", "storage"'),
            ("Access-Control-Allow-Origin", "*"),
            ("Content-Security-Policy-Report-Only", "default-src 'self'"),
            ("Cross-Origin-Opener-Policy", "same-origin"),
            ("Permissions-Policy", "camera=()"),
            ("Refresh", "0; url=/"),
            ("Strict-Transport-Security", "max-age=31536000"),
            ("x-AcCeL-ReDiReCt", "/internal"),
            ("X-Accel-Buffering", "yes"),
            ("X-Accel-Limit-Rate", "1"),
            ("X-Safe", "kept"),
        ),
    )
    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=BASE), opener=lambda *args, **kwargs: response
    )
    assert proxy.fetch(SNAPSHOT).headers == (("X-Safe", "kept"),)


@pytest.mark.parametrize("sse", [False, True], ids=["fetch", "stream"])
@pytest.mark.parametrize(
    ("target", "status", "problem"),
    [
        (None, 404, "workspace_not_found"),
        (FleetTarget("team", status="stopped"), 503, "workspace_unavailable"),
    ],
)
def test_target_resolution(
    sse: bool, target: FleetTarget | None, status: int, problem: str
) -> None:
    def opener(request: Request, *, timeout: float) -> Response:
        pytest.fail("unexpected upstream request")

    with pytest.raises(ProxyError) as captured:
        _call(FleetProxy(lambda slug: target, opener=opener), sse)
    assert (captured.value.status, captured.value.problem_type) == (status, problem)


@pytest.mark.parametrize("sse", [False, True], ids=["fetch", "stream"])
@pytest.mark.parametrize(
    ("upstream_status", "problem"),
    [(302, "upstream_redirect_refused"), (403, "upstream_error"), (500, "upstream_error")],
)
def test_http_errors_are_mapped_before_returning(
    sse: bool, upstream_status: int, problem: str
) -> None:
    location = f"https://other.example/{TOKEN}"
    fp = Response(TOKEN.encode())

    def opener(request: Request, *, timeout: float) -> Response:
        raise HTTPError(
            request.full_url, upstream_status, TOKEN, _headers(("Location", location)), fp
        )

    proxy = FleetProxy(lambda slug: FleetTarget(slug, api_base_url=BASE), opener=opener)
    with pytest.raises(ProxyError) as captured:
        _call(proxy, sse)
    error = captured.value
    assert (error.status, error.problem_type) == (502, problem)
    assert TOKEN not in str(error)
    assert location not in error.detail
    assert fp.closed and not fp.read_sizes and not fp.chunk_sizes


@pytest.mark.parametrize("sse", [False, True], ids=["fetch", "stream"])
@pytest.mark.parametrize("status", [301, 302, 303, 304, 305, 307, 308])
def test_default_opener_refuses_redirects_without_parsing_location(
    sse: bool, status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    fp = Response()

    class RedirectResponse(addinfourl):
        msg = "Redirect"

    def fake_http_open(handler: HTTPHandler, request: Request) -> addinfourl:
        calls.append(request.full_url)
        assert request.unredirected_hdrs["Coder-session-token"] == TOKEN
        assert not request.has_proxy()
        # A valid URI could be followed and an invalid Location could fail before status mapping.
        headers = _headers(("Location", "http://["), ("URI", "http://other.example/"))
        return RedirectResponse(fp, headers, request.full_url, status)

    monkeypatch.setattr(HTTPHandler, "http_open", fake_http_open)
    monkeypatch.setenv("http_proxy", "http://proxy.example")
    monkeypatch.setenv("no_proxy", "")
    base = BASE.replace("https://", "http://")
    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=base),
        coder_url=base,
        token_provider=lambda: TOKEN,
    )
    with pytest.raises(ProxyError) as captured:
        _call(proxy, sse)
    assert (captured.value.status, captured.value.problem_type) == (
        502,
        "upstream_redirect_refused",
    )
    assert calls == [base.rstrip("/") + (STREAM if sse else SNAPSHOT).upstream_path]
    assert fp.closed and not fp.read_sizes


@pytest.mark.parametrize("sse", [False, True], ids=["fetch", "stream"])
def test_404_passthrough_scrubs_body_and_headers(
    sse: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", BUDGET_KEY)
    body = f'{{"detail":"missing: {TOKEN} {quote(TOKEN, safe="")} {BUDGET_KEY}"}}'.encode()
    headers = _headers(
        ("Content-Type", "application/problem+json"),
        ("Content-Length", str(len(body))),
        ("X-Note", TOKEN),
        ("X-Coder-Trace", TOKEN),
        ("Authentication-Info", 'nextnonce="workspace-session"'),
        ("Proxy-Authentication-Info", 'nextnonce="proxy-session"'),
        ("Location", f"{ORIGIN}/{TOKEN}"),
    )
    fp = Response(body)

    def opener(request: Request, *, timeout: float) -> Response:
        raise HTTPError(request.full_url, 404, TOKEN, headers, fp)

    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=BASE),
        coder_url=ORIGIN,
        token_provider=lambda: TOKEN,
        opener=opener,
    )
    expected = b'{"detail":"missing: [REDACTED] [REDACTED] [REDACTED]"}'
    if sse:
        status, content_type, chunks = proxy.stream_sse(STREAM)
        assert fp.closed
        assert (status, content_type, b"".join(chunks)) == (
            404,
            "application/problem+json",
            expected,
        )
    else:
        assert proxy.fetch(SNAPSHOT) == ProxyResult(
            404, "application/problem+json", expected, (("X-Note", "[REDACTED]"),)
        )
        assert fp.closed


@pytest.mark.parametrize("sse", [False, True], ids=["fetch", "stream"])
@pytest.mark.parametrize(
    ("error_type", "wrapped", "status", "problem"),
    [
        pytest.param(socket.timeout, False, 504, "upstream_timeout", id="socket-timeout"),
        pytest.param(TimeoutError, True, 504, "upstream_timeout", id="wrapped-timeout"),
        pytest.param(ConnectionRefusedError, False, 502, "upstream_error", id="connection-refused"),
        pytest.param(ConnectionRefusedError, True, 502, "upstream_error", id="wrapped-connection"),
    ],
)
def test_network_errors_are_mapped_before_returning(
    sse: bool, error_type: type[OSError], wrapped: bool, status: int, problem: str
) -> None:
    def opener(request: Request, *, timeout: float) -> Response:
        error = error_type(TOKEN)
        raise URLError(error) if wrapped else error

    proxy = FleetProxy(lambda slug: FleetTarget(slug, api_base_url=BASE), opener=opener)
    with pytest.raises(ProxyError) as captured:
        _call(proxy, sse)
    assert (captured.value.status, captured.value.problem_type) == (status, problem)
    assert TOKEN not in captured.value.detail


@pytest.mark.parametrize("sse", [False, True], ids=["fetch", "stream"])
@pytest.mark.parametrize("status", [200, 404])
def test_declared_oversize_response_is_refused_before_reading(sse: bool, status: int) -> None:
    response = Response(status=status, headers=_headers(("Content-Length", "5")))
    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=BASE),
        max_body_bytes=4,
        opener=lambda *args, **kwargs: response,
    )
    with pytest.raises(ProxyError) as captured:
        _call(proxy, sse)
    assert (captured.value.status, captured.value.problem_type) == (
        502,
        "upstream_response_too_large",
    )
    assert response.closed and not response.read_sizes and not response.chunk_sizes


@pytest.mark.parametrize("sse", [False, True], ids=["fetch", "stream"])
@pytest.mark.parametrize(
    "content_types",
    [("text/html",), ("application/xhtml+xml",), ("application/json", "text/event-stream"), ()],
    ids=["html", "xhtml", "ambiguous", "missing"],
)
def test_unexpected_success_media_type_is_refused(
    sse: bool, content_types: tuple[str, ...]
) -> None:
    response = Response(
        b"<script>alert(1)</script>",
        headers=_headers(*(("Content-Type", value) for value in content_types)),
    )
    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=BASE), opener=lambda *args, **kwargs: response
    )
    with pytest.raises(ProxyError) as captured:
        _call(proxy, sse)
    assert (captured.value.status, captured.value.problem_type) == (
        502,
        "upstream_content_type_invalid",
    )
    assert response.closed and not response.read_sizes and not response.chunk_sizes


@pytest.mark.parametrize("sse", [False, True], ids=["fetch", "stream"])
@pytest.mark.parametrize("media_type", ["text/html", "application/xhtml+xml", "image/svg+xml"])
def test_active_media_type_on_404_is_served_as_plain_text(sse: bool, media_type: str) -> None:
    response = Response(
        f"<script>{TOKEN}</script>".encode(),
        status=404,
        headers=_headers(("Content-Type", f"{media_type}; charset=utf-8")),
    )
    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=BASE),
        token_provider=lambda: TOKEN,
        opener=lambda *args, **kwargs: response,
    )
    expected = b"<script>[REDACTED]</script>"
    if sse:
        status, content_type, stream = proxy.stream_sse(STREAM)
        assert (status, content_type, list(stream)) == (404, "text/plain", [expected])
    else:
        assert proxy.fetch(SNAPSHOT) == ProxyResult(404, "text/plain", expected)
    assert response.closed


@pytest.mark.parametrize("value", ["-1", "unavailable"])
def test_invalid_length_is_refused_before_streaming(value: str) -> None:
    response = Response(headers=_headers(("Content-Length", value)))
    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=BASE), opener=lambda *args, **kwargs: response
    )
    with pytest.raises(ProxyError) as captured:
        proxy.stream_sse(STREAM)
    assert captured.value.status == 502
    assert response.closed and not response.chunk_sizes


@pytest.mark.parametrize(("sse", "status"), [(False, 200), (False, 404), (True, 404)])
def test_buffered_body_cap_without_length(sse: bool, status: int) -> None:
    response = Response(
        b"123456789", status=status, headers=_headers(("Content-Type", "application/json"))
    )
    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=BASE),
        max_body_bytes=4,
        opener=lambda *args, **kwargs: response,
    )
    with pytest.raises(ProxyError) as captured:
        _call(proxy, sse)
    assert (captured.value.status, captured.value.problem_type) == (
        502,
        "upstream_response_too_large",
    )
    assert response.closed and response.read_sizes == [5]


@pytest.mark.parametrize("sse", [False, True], ids=["fetch", "stream"])
@pytest.mark.parametrize(("error", "status"), [(TimeoutError(TOKEN), 504), (OSError(TOKEN), 502)])
def test_buffered_404_read_errors_are_mapped_before_returning(
    sse: bool, error: OSError, status: int
) -> None:
    class ReadError(Response):
        def read(self, size: int | None = -1, /) -> bytes:
            raise error

    response = ReadError(status=404)
    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=BASE), opener=lambda *args, **kwargs: response
    )
    with pytest.raises(ProxyError) as captured:
        _call(proxy, sse)
    assert captured.value.status == status
    assert TOKEN not in captured.value.detail
    assert response.closed


@pytest.mark.parametrize(
    ("headers", "body"),
    [
        (_headers(("Content-Encoding", "gzip")), TOKEN.encode()),
        (_headers(("Content-Type", "text/plain; charset=utf-16")), TOKEN.encode("utf-16")),
        (Message(), TOKEN.encode("utf-16le")),
        (Message(), b"\xff" + TOKEN.encode()),
    ],
)
def test_opaque_404_uses_safe_body(headers: Message, body: bytes) -> None:
    response = Response(body, status=404, headers=headers)
    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=BASE), opener=lambda *args, **kwargs: response
    )
    assert proxy.fetch(SNAPSHOT) == ProxyResult(
        404, "text/plain", b"The workspace resource was not found."
    )
    assert response.closed


@pytest.mark.parametrize("base", ["file:///tmp/secret", "https://user:secret@coder.example/app"])
def test_only_credential_free_http_urls_are_opened(base: str) -> None:
    def opener(request: Request, *, timeout: float) -> Response:
        pytest.fail("unexpected upstream request")

    proxy = FleetProxy(lambda slug: FleetTarget(slug, api_base_url=base), opener=opener)
    with pytest.raises(ProxyError) as captured:
        proxy.fetch(SNAPSHOT)
    assert captured.value.status == 502
    assert "secret" not in captured.value.detail


@pytest.mark.parametrize("sse", [False, True], ids=["fetch", "stream"])
@pytest.mark.parametrize(
    ("base", "coder_url", "has_token"),
    [
        (BASE, f"{ORIGIN}/other", True),
        ("http://coder.example/app", ORIGIN, False),
        ("https://coder.example:8443/app", ORIGIN, False),
        ("https://coder.example.other.test/app", ORIGIN, False),
        (BASE, "", False),
    ],
)
def test_same_origin_token_guard_and_request(
    sse: bool, base: str, coder_url: str, has_token: bool
) -> None:
    upstream_type = "Text/Event-Stream" if sse else "Application/JSON"
    response = Response(
        b"data: {}\n\n" if sse else b"{}",
        headers=_headers(("X-Safe", "ok"), ("Content-Type", f"{upstream_type}; charset=UTF-8")),
    )
    route = parse_fleet_proxy_path(
        f"/api/fleet/team/logs{'/stream' if sse else ''}", "lines=1&discarded=yes"
    )

    def opener(request: Request, *, timeout: float) -> Response:
        assert request.full_url == f"{base.rstrip('/')}{route.upstream_path}?lines=1"
        assert request.get_method() == "GET"
        assert timeout == (29.0 if sse else 4.0)
        assert request.unredirected_hdrs.get("Coder-session-token") == (
            TOKEN if has_token else None
        )
        assert "Coder-session-token" not in request.headers
        assert request.headers["Accept"] == ("text/event-stream" if sse else "application/json")
        return response

    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=base, source="static"),
        coder_url=coder_url,
        token_provider=lambda: TOKEN,
        timeout_s=4.0,
        sse_timeout_s=29.0,
        max_body_bytes=64,
        opener=opener,
    )
    if sse:
        status, content_type, stream = proxy.stream_sse(route)
        assert response.chunk_sizes == [65] and not response.read_sizes
        assert (status, content_type, list(stream)) == (200, "text/event-stream", [b"data: {}\n\n"])
    else:
        assert proxy.fetch(route) == ProxyResult(
            200, "application/json", b"{}", (("X-Safe", "ok"),)
        )
    assert response.closed


@pytest.mark.parametrize(
    "last_event_id", ["7\rInjected: secret", "7\nInjected: secret", "7\r\n", "１２", "x y"]
)
def test_invalid_last_event_id_rejected_before_open(last_event_id: str) -> None:
    def opener(request: Request, *, timeout: float) -> Response:
        pytest.fail("unexpected upstream request")

    proxy = FleetProxy(lambda slug: FleetTarget(slug, api_base_url=BASE), opener=opener)
    with pytest.raises(ProxyError) as captured:
        proxy.stream_sse(STREAM, last_event_id=last_event_id)
    assert (captured.value.status, captured.value.problem_type) == (400, "invalid_last_event_id")
    assert last_event_id not in captured.value.detail


def test_stream_stop_event_closes_upstream() -> None:
    event = Event()
    first = b"data: " + b"a" * 4088 + b"\n\n"
    response = Response(
        first + b"data: second\n\n", headers=_headers(("Content-Type", "text/event-stream"))
    )

    def opener(request: Request, *, timeout: float) -> Response:
        assert request.get_header("Last-event-id") == "42-a_1.~"
        return response

    proxy = FleetProxy(lambda slug: FleetTarget(slug, api_base_url=BASE), opener=opener)
    status, content_type, stream = proxy.stream_sse(
        STREAM, stop_event=event, last_event_id="42-a_1.~"
    )
    assert (status, content_type) == (200, "text/event-stream")
    assert response.chunk_sizes == [4096] and not response.read_sizes and not response.closed
    assert next(stream) == first
    event.set()
    assert list(stream) == []
    assert response.closed and response.chunk_sizes == [4096]


@pytest.mark.parametrize("consume_chunk", [False, True])
def test_stream_close_on_client_disconnect(consume_chunk: bool) -> None:
    response = Response(b"data: first\n\n", headers=_headers(("Content-Type", "text/event-stream")))
    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=BASE), opener=lambda *args, **kwargs: response
    )
    _, _, stream = proxy.stream_sse(STREAM)
    if consume_chunk:
        assert next(stream) == b"data: first\n\n"
    assert isinstance(stream, Generator)
    stream.close()
    assert response.closed


@pytest.mark.parametrize(
    ("error", "status", "problem"),
    [(TimeoutError(TOKEN), 504, "upstream_timeout"), (OSError(TOKEN), 502, "upstream_error")],
)
@pytest.mark.parametrize("partial", [b"", b"data: partial\n"], ids=["empty", "partial-event"])
def test_first_stream_read_failure_is_mapped_before_returning(
    error: OSError, status: int, problem: str, partial: bytes
) -> None:
    class InterruptedStream(Response):
        def read1(self, size: int | None = -1, /) -> bytes:
            if partial and not self.chunk_sizes:
                return super().read1(size)
            raise error

    response = InterruptedStream(partial, headers=_headers(("Content-Type", "text/event-stream")))
    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=BASE), opener=lambda *args, **kwargs: response
    )
    with pytest.raises(ProxyError) as captured:
        proxy.stream_sse(STREAM)
    assert (captured.value.status, captured.value.problem_type) == (status, problem)
    assert TOKEN not in captured.value.detail
    assert response.closed


def test_later_stream_read_failure_ends_stream() -> None:
    class InterruptedStream(Response):
        def read1(self, size: int | None = -1, /) -> bytes:
            if self.chunk_sizes:
                raise TimeoutError
            return super().read1(size)

    first = b"data: first\n\n"
    response = InterruptedStream(first, headers=_headers(("Content-Type", "text/event-stream")))
    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=BASE), opener=lambda *args, **kwargs: response
    )
    status, _, stream = proxy.stream_sse(STREAM)
    assert status == 200 and list(stream) == [first]
    assert response.closed


@pytest.mark.parametrize("prefix_size", [0, 4096], ids=["one-read", "multi-read"])
def test_first_stream_event_probe_over_cap_returns_502(prefix_size: int) -> None:
    response = Response(
        b"data: " + b"x" * prefix_size + b"first\n\n",
        headers=_headers(("Content-Type", "text/event-stream")),
    )
    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=BASE),
        max_body_bytes=prefix_size + 4,
        opener=lambda *args, **kwargs: response,
    )
    with pytest.raises(ProxyError) as captured:
        proxy.stream_sse(STREAM)
    assert (captured.value.status, captured.value.problem_type) == (
        502,
        "upstream_response_too_large",
    )
    assert response.closed
    assert response.chunk_sizes == ([4096, 5] if prefix_size else [5])


def test_late_undeclared_stream_overrun_closes_upstream_and_signals_abort() -> None:
    """A stream without Content-Length aborts on a cap breach after yielding event one."""
    first = b"data: " + b"a" * 4088 + b"\n\n"
    response = Response(
        first + b"data: second\n\n", headers=_headers(("Content-Type", "text/event-stream"))
    )
    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=BASE),
        max_body_bytes=len(first) + 5,
        opener=lambda *args, **kwargs: response,
    )
    status, _, stream = proxy.stream_sse(STREAM)
    assert response.chunk_sizes == [4096]
    assert status == 200 and next(stream) == first
    # The iterator error tells the HTTP caller to close its connection after the committed 200.
    with pytest.raises(ProxyError) as captured:
        next(stream)
    assert (captured.value.status, captured.value.problem_type) == (
        502,
        "upstream_response_too_large",
    )
    assert response.closed and response.chunk_sizes == [4096, 6]
    assert list(stream) == []


class Chunked(Response):
    """Serve each read1() call from one pre-split chunk."""

    def __init__(self, chunks: list[bytes], headers: Message) -> None:
        super().__init__(headers=headers)
        self._chunks = chunks

    def read1(self, size: int | None = -1, /) -> bytes:
        self.chunk_sizes.append(size)
        return self._chunks.pop(0) if self._chunks else b""


def _sse_proxy(response: Response, token: str = TOKEN) -> FleetProxy:
    return FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=BASE),
        coder_url=ORIGIN,
        token_provider=lambda: token,
        opener=lambda *args, **kwargs: response,
    )


SSE_HEADERS = (("Content-Type", "text/event-stream"),)


@pytest.mark.parametrize("split", [0, 1, 2, 3], ids=["buffered", "byte-1", "byte-2", "byte-3"])
def test_sse_consumes_utf8_bom_before_scrubbing_first_event(split: int) -> None:
    body = BOM_UTF8 + b'data: {"msg":"coder\\/test+token"}\n\n'
    expected = b'data: {"msg":"[REDACTED]"}\n\n'
    if split:
        response = Chunked([body[:split], body[split:]], _headers(*SSE_HEADERS))
        status, _, stream = _sse_proxy(response).stream_sse(STREAM)
        assert status == 200 and b"".join(stream) == expected
    else:
        response = Response(body, headers=_headers(*SSE_HEADERS))
        assert _sse_proxy(response).fetch(STREAM).body == expected
    assert response.closed


def test_sse_does_not_expose_a_second_bom_as_the_downstream_stream_prefix() -> None:
    body = BOM_UTF8 * 2 + b'data: {"msg":"coder\\/test+token"}\n\ndata: visible\n\n'
    response = Response(body, headers=_headers(*SSE_HEADERS))
    _, _, stream = _sse_proxy(response).stream_sse(STREAM)
    assert b"".join(stream) == b"\n\ndata: visible\n\n"


@pytest.mark.parametrize("split", range(1, len(TOKEN)))
def test_stream_scrubs_token_split_across_reads(split: int) -> None:
    event = f"id: 1\ndata: echoed {TOKEN} and {quote(TOKEN, safe='')}\n\n".encode()
    cut = event.index(TOKEN.encode()) + split
    response = Chunked([event[:cut], event[cut:]], _headers(*SSE_HEADERS))
    status, _, stream = _sse_proxy(response).stream_sse(STREAM)
    assert status == 200
    body = b"".join(stream)
    assert body == b"id: 1\ndata: echoed [REDACTED] and [REDACTED]\n\n"


def test_stream_scrubs_json_escaped_data_and_normalizes_events() -> None:
    escaped = r"coder\/test+token"
    events = (
        f'data: {{"msg":"{escaped}","{escaped}":1,"n":[{{"x":"ok"}}]}}\r\n\r\n'
        f'event: log\r\ndata: {{"a":\r\ndata: "{escaped}"}}\r\r'
        ": note " + TOKEN + '\n\ndata\n\ndata: {"keep":  1}\n\n\n'
        "data: dangling"
    ).encode()
    response = Chunked([events[:50], events[50:]], _headers(*SSE_HEADERS))
    _, _, stream = _sse_proxy(response).stream_sse(STREAM)
    body = b"".join(stream)
    assert TOKEN.encode() not in body and b"u002b" not in body
    assert body == (
        b'data: {"msg":"[REDACTED]","[REDACTED]":1,"n":[{"x":"ok"}]}\n\n'
        b'event: log\ndata: {"a":"[REDACTED]"}\n\n'
        b": note [REDACTED]\n\n"
        b"data: \n\n"
        b'data: {"keep":  1}\n\n'
    )


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
def test_sse_event_batches_metadata_redaction(
    stream: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    comments = "".join(f": note {number}\n" for number in range(4096))
    event = f"{comments}id: {TOKEN}\ndata: ok\n: {quote(TOKEN, safe='')}\n\n"
    response = Response(event.encode(), headers=_headers(*SSE_HEADERS))
    original_scrub = fleet_proxy.scrub_secret
    calls = 0

    def count_calls(text: str, secret: str) -> str:
        nonlocal calls
        if secret == TOKEN:
            calls += 1
        return original_scrub(text, secret)

    monkeypatch.setattr(fleet_proxy, "scrub_secret", count_calls)
    proxy = _sse_proxy(response)
    if stream:
        status, _, chunks = proxy.stream_sse(STREAM)
        assert status == 200
        body = b"".join(chunks)
    else:
        body = proxy.fetch(STREAM).body
    assert body == comments.encode() + b"id: [REDACTED]\ndata: ok\n: [REDACTED]\n\n"
    assert calls < 10
    assert response.closed


@pytest.mark.parametrize(
    "event",
    [b"data: \xff\n\n", b"data: a\x00b\n\n", b"data: " + b"[" * 100_000 + b"\n\n", b"data: 12\n\n"],
    ids=["invalid-utf8", "nul", "too-deep", "secret-outside-string"],
)
@pytest.mark.parametrize("later", [False, True])
def test_unscrubbable_stream_event_fails_before_or_after_status(event: bytes, later: bool) -> None:
    ok = b"data: ok\n\n"
    response = Chunked([ok, event] if later else [event], _headers(*SSE_HEADERS))
    proxy = _sse_proxy(response, token="12")
    if later:
        status, _, stream = proxy.stream_sse(STREAM)
        assert status == 200 and next(stream) == ok
        with pytest.raises(ProxyError) as captured:
            next(stream)
    else:
        with pytest.raises(ProxyError) as captured:
            proxy.stream_sse(STREAM)
    assert (captured.value.status, captured.value.problem_type) == (502, "upstream_error")
    assert response.closed


def test_buffered_event_stream_is_scrubbed() -> None:
    response = Response(f"data: {TOKEN}\n\ndata: dangling".encode(), headers=_headers(*SSE_HEADERS))
    result = _sse_proxy(response).fetch(STREAM)
    assert result == ProxyResult(200, "text/event-stream", b"data: [REDACTED]\n\n")


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
def test_sse_dispatches_a_final_cr_terminated_event_at_eof(stream: bool) -> None:
    response = Response(b"data: complete\r\r", headers=_headers(*SSE_HEADERS))
    proxy = _sse_proxy(response)
    if stream:
        status, _, chunks = proxy.stream_sse(STREAM)
        assert status == 200 and list(chunks) == [b"data: complete\n\n"]
    else:
        assert proxy.fetch(STREAM).body == b"data: complete\n\n"
    assert response.closed


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
def test_sse_rejects_unsupported_encoding_before_reading(stream: bool) -> None:
    response = Response(headers=_headers(*SSE_HEADERS, ("Content-Encoding", "gzip")))
    proxy = _sse_proxy(response)
    with pytest.raises(ProxyError) as captured:
        if stream:
            proxy.stream_sse(STREAM)
        else:
            proxy.fetch(STREAM)
    assert captured.value.status == 502
    assert response.closed and not response.read_sizes and not response.chunk_sizes


@pytest.mark.parametrize("stream", [False, True], ids=["fetch", "stream"])
@pytest.mark.parametrize(
    ("content_type", "body", "expected"),
    [
        (None, BOM_UTF8 + b'{"msg":"coder\\/test+token"}', b'{"msg":"[REDACTED]"}'),
        ("text/plain", BOM_UTF8 + b'{"msg":"\\u0063oder/test+token"}', b'{"msg":"[REDACTED]"}'),
        ("application/vnd.error+json", b'{"msg":"coder\\/test+token"}', b'{"msg":"[REDACTED]"}'),
        ("application/vnd.error+json", b'{"msg":"coder\\/test+token"', None),
        ("text/plain", b'workspace diagnostic: {"msg":"coder\\/test+token"}', None),
        (None, b'{"msg":"\\u0063oder/test+token', None),
    ],
    ids=[
        "missing-type-bom",
        "plain-text-bom",
        "vendor-json",
        "malformed-vendor-json",
        "prefixed-json",
        "truncated-json",
    ],
)
def test_404_scrubs_json_independent_of_media_type(
    stream: bool, content_type: str | None, body: bytes, expected: bytes | None
) -> None:
    headers = _headers(("Content-Type", content_type)) if content_type is not None else Message()
    response = Response(body, status=404, headers=headers)
    proxy = _sse_proxy(response)
    expected = expected if expected is not None else b"The workspace resource was not found."
    if stream:
        status, returned_type, chunks = proxy.stream_sse(STREAM)
        assert (status, returned_type, b"".join(chunks)) == (404, "text/plain", expected)
    else:
        assert proxy.fetch(SNAPSHOT) == ProxyResult(404, "text/plain", expected)
    assert response.closed


ESCAPED_DIAGNOSTICS = [
    pytest.param(r'{"credential":"\u0063oder\/test+token"}', id="serialized-json"),
    pytest.param(
        r'workspace diagnostic: {"credential":"\u0063oder\/test+token', id="truncated-json"
    ),
    pytest.param(
        json.dumps(r'{"credential":"\u0063oder\/test+token"}'), id="doubly-serialized-json"
    ),
]


@pytest.mark.parametrize("stream", [False, True], ids=["fetch", "stream"])
@pytest.mark.parametrize("diagnostic", ESCAPED_DIAGNOSTICS)
def test_404_with_unresolved_escapes_in_json_diagnostic_uses_safe_body(
    stream: bool, diagnostic: str
) -> None:
    response = Response(
        json.dumps({"diagnostics": [diagnostic]}).encode(),
        status=404,
        headers=_headers(("Content-Type", "application/problem+json")),
    )
    proxy = _sse_proxy(response)
    expected = b"The workspace resource was not found."
    if stream:
        status, content_type, chunks = proxy.stream_sse(STREAM)
        assert (status, content_type, b"".join(chunks)) == (404, "text/plain", expected)
    else:
        assert proxy.fetch(SNAPSHOT) == ProxyResult(404, "text/plain", expected)
    assert response.closed


@pytest.mark.parametrize("delivery", ["logs", "buffered-sse", "live-sse"])
@pytest.mark.parametrize("diagnostic", ESCAPED_DIAGNOSTICS)
def test_successful_logs_redact_nested_diagnostic_without_losing_other_fields(
    delivery: str, diagnostic: str
) -> None:
    payload = json.dumps({"message": diagnostic, "level": "warn"}).encode()
    if delivery == "logs":
        response = Response(payload, headers=_headers(("Content-Type", "application/json")))
        result = _sse_proxy(response).fetch(LOGS)
        assert result.status == 200
        body = result.body
    else:
        event = b"id: 1\ndata: " + payload + b"\n\n"
        response = Response(event, headers=_headers(*SSE_HEADERS))
        proxy = _sse_proxy(response)
        if delivery == "live-sse":
            status, _, chunks = proxy.stream_sse(STREAM)
            assert status == 200
            body = b"".join(chunks)
        else:
            result = proxy.fetch(STREAM)
            assert result.status == 200
            body = result.body
        assert body.startswith(b"id: 1\ndata: ") and body.endswith(b"\n\n")
        body = body.removeprefix(b"id: 1\ndata: ").removesuffix(b"\n\n")
    assert json.loads(body) == {"message": "[REDACTED]", "level": "warn"}
    assert response.closed


def test_sse_redacts_unresolved_escapes_in_plain_text_diagnostic() -> None:
    event = rb'diagnostic: {"credential":"\u0063oder\/test+token"}'
    response = Response(b"data: " + event + b"\n\ndata: ready\n\n", headers=_headers(*SSE_HEADERS))
    status, _, chunks = _sse_proxy(response).stream_sse(STREAM)
    assert status == 200
    assert b"".join(chunks) == b"data: [REDACTED]\n\ndata: ready\n\n"
    assert response.closed


@pytest.mark.parametrize("status", [200, 404])
def test_json_escaped_token_is_scrubbed_from_buffered_json(status: int) -> None:
    escaped = r"coder\/test+token"
    body = f'{{"{escaped}":"{escaped}","list":["{TOKEN}",1,null],"ok":"fine"}}'.encode()
    response = Response(
        body,
        status=status,
        headers=_headers(
            ("Content-Type", "application/problem+json" if status == 404 else "application/json"),
            ("Content-Length", str(len(body))),
        ),
    )
    result = _sse_proxy(response).fetch(SNAPSHOT)
    assert result.status == status
    assert json.loads(result.body) == {
        "[REDACTED]": "[REDACTED]",
        "list": ["[REDACTED]", 1, None],
        "ok": "fine",
    }
    assert TOKEN.encode() not in result.body and b"u002b" not in result.body


def test_clean_json_body_is_returned_unchanged() -> None:
    body = b'{ "a" : [1, 2.50] }'
    response = Response(body, headers=_headers(("Content-Type", "application/json")))
    assert _sse_proxy(response).fetch(SNAPSHOT).body == body


def test_json_redaction_batches_unique_strings_even_when_a_token_is_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    safe = [f"item {number}" for number in range(1_000)]
    body = json.dumps([*safe, f"\x00{TOKEN}\x00", TOKEN]).replace(TOKEN, r"coder\/test+token")
    response = Response(body.encode(), headers=_headers(("Content-Type", "application/json")))
    original_scrub = fleet_proxy.scrub_secret
    calls = 0

    def count_calls(text: str, secret: str) -> str:
        nonlocal calls
        if secret == TOKEN:
            calls += 1
        return original_scrub(text, secret)

    monkeypatch.setattr(fleet_proxy, "scrub_secret", count_calls)
    result = _sse_proxy(response).fetch(SNAPSHOT)
    assert json.loads(result.body) == [*safe, "\x00[REDACTED]\x00", "[REDACTED]"]
    assert calls < 10


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
def test_duplicate_json_key_cannot_hide_a_token(stream: bool) -> None:
    body = b'{"a":"coder\\/test+token","a":"ok"}'
    expected = b'{"a":"ok"}'
    if stream:
        response = Response(b"data: " + body + b"\n\n", headers=_headers(*SSE_HEADERS))
        _, _, chunks = _sse_proxy(response).stream_sse(STREAM)
        assert list(chunks) == [b"data: " + expected + b"\n\n"]
    else:
        response = Response(body, headers=_headers(("Content-Type", "application/json")))
        assert _sse_proxy(response).fetch(SNAPSHOT).body == expected


@pytest.mark.parametrize(
    "body",
    [b"not json", b"[" * 100_000, b"", b'{"n": 12}'],
    ids=["invalid", "deep", "empty", "number"],
)
def test_unscrubbable_json_uses_safe_fallback(body: bytes) -> None:
    def proxy(status: int) -> FleetProxy:
        return _sse_proxy(
            Response(body, status=status, headers=_headers(("Content-Type", "application/json"))),
            token="12",
        )

    assert proxy(404).fetch(SNAPSHOT) == ProxyResult(
        404, "text/plain", b"The workspace resource was not found."
    )
    with pytest.raises(ProxyError) as captured:
        proxy(200).fetch(SNAPSHOT)
    assert (captured.value.status, captured.value.problem_type) == (502, "upstream_error")


@pytest.mark.parametrize("status", [200, 404])
def test_truncated_buffered_body_is_a_bad_gateway(status: int) -> None:
    response = Response(
        b'{"a":',
        status=status,
        headers=_headers(("Content-Type", "application/json"), ("Content-Length", "10")),
    )
    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=BASE), opener=lambda *args, **kwargs: response
    )
    with pytest.raises(ProxyError) as captured:
        proxy.fetch(SNAPSHOT)
    assert (captured.value.status, captured.value.problem_type) == (502, "upstream_error")
    assert response.closed


def test_conflicting_content_lengths_are_refused() -> None:
    response = Response(b"{}", headers=_headers(("Content-Length", "2"), ("Content-Length", "3")))
    proxy = FleetProxy(
        lambda slug: FleetTarget(slug, api_base_url=BASE), opener=lambda *args, **kwargs: response
    )
    with pytest.raises(ProxyError) as captured:
        proxy.fetch(SNAPSHOT)
    assert captured.value.status == 502
    assert response.closed


@pytest.mark.parametrize("sse", [False, True], ids=["fetch", "stream"])
def test_oversized_decimal_content_length_returns_502(sse: bool) -> None:
    response = Response(headers=_headers(("Content-Length", "9" * 5_000)))
    with pytest.raises(ProxyError) as captured:
        _call(_sse_proxy(response), sse)
    assert (captured.value.status, captured.value.problem_type) == (
        502,
        "upstream_response_too_large",
    )
    assert response.closed and not response.read_sizes and not response.chunk_sizes


@pytest.mark.parametrize("body", [b"", b"data: first\n\n"], ids=["pre-status", "post-status"])
def test_truncated_sse_reports_declared_length_mismatch(body: bytes) -> None:
    response = Response(
        body, headers=_headers(*SSE_HEADERS, ("Content-Length", str(len(body) + 1)))
    )
    proxy = _sse_proxy(response)
    if body:
        status, _, chunks = proxy.stream_sse(STREAM)
        assert status == 200 and next(chunks) == body
        with pytest.raises(ProxyError) as captured:
            next(chunks)
    else:
        with pytest.raises(ProxyError) as captured:
            proxy.stream_sse(STREAM)
    assert (captured.value.status, captured.value.problem_type) == (502, "upstream_error")
    assert response.closed


def test_stream_defers_trailing_cr_until_crlf_is_complete() -> None:
    chunks = [b"data: a\r", b"\n\r", b"\ndata: b\r\n\r\n"]
    response = Chunked(chunks, _headers(*SSE_HEADERS))
    _, _, stream = _sse_proxy(response).stream_sse(STREAM)
    assert b"".join(stream) == b"data: a\n\ndata: b\n\n"
