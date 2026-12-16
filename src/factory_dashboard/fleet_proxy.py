"""Read-only proxy for the fleet dashboard's workspace drill-down routes."""

from __future__ import annotations

import json
import os
import re
from codecs import BOM_UTF8
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from email.message import Message
from http.client import HTTPException, HTTPResponse
from itertools import islice
from threading import Event
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import SplitResult, parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from factory_dashboard.models import FleetTarget, validate_workspace_slug
from factory_dashboard.pr_reviews import validate_bead_id
from factory_dashboard.telemetry import REDACTED, scrub_secret

STRIPPED_RESPONSE_HEADERS = frozenset(
    {
        "accept-ch",
        "alt-svc",
        "authentication-info",
        "authorization",
        "clear-site-data",
        "coder-session-token",
        "connection",
        "content-disposition",
        "cookie",
        "critical-ch",
        "feature-policy",
        "keep-alive",
        "link",
        "location",
        "nel",
        "origin-agent-cluster",
        "origin-trial",
        "proxy-authenticate",
        "proxy-authentication-info",
        "proxy-authorization",
        "proxy-connection",
        "referrer-policy",
        "refresh",
        "report-to",
        "reporting-endpoints",
        "service-worker-allowed",
        "set-cookie",
        "set-login",
        "strict-transport-security",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "www-authenticate",
        "x-content-type-options",
        "x-frame-options",
        "x-xss-protection",
    }
)
_STRIPPED_HEADER_PREFIXES = (
    "access-control-",
    "content-security-policy",
    "cross-origin-",
    "document-policy",
    "permissions-policy",
    "set-cookie",
    "x-accel-",
    "x-coder-",
)
ALLOWED_LOG_QUERY_KEYS = frozenset({"lines", "bead", "level", "cursor"})
ALLOWED_LOG_STREAM_QUERY_KEYS = frozenset({"lines", "bead", "level"})

_UNSAFE_PATH = re.compile(r"\.\.|%2f|%5c|\\|\x00", re.IGNORECASE)
_LAST_EVENT_ID = re.compile(r"[A-Za-z0-9._~-]+")
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_UNSAFE_HEADER_VALUE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
_UNSAFE_URL = re.compile(r"[\s\x00-\x1f\x7f\\]")
_SSE_LINE_END = re.compile(rb"\r\n|\n|\r")
_JSON = "application/json"
_JSON_TYPES = (_JSON, "application/problem+json")
_SSE = "text/event-stream"
_Response = HTTPResponse | HTTPError


class ProxyError(Exception):
    def __init__(self, status: int, problem_type: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.problem_type = problem_type
        self.detail = detail


@dataclass(frozen=True)
class ProxyRoute:
    """A validated route produced by parse_fleet_proxy_path."""

    workspace_slug: str
    endpoint: str
    upstream_path: str
    query: str
    is_sse: bool


@dataclass(frozen=True)
class ProxyResult:
    status: int
    content_type: str
    body: bytes
    headers: tuple[tuple[str, str], ...] = ()
    problem_type: str = ""
    problem_detail: str = ""


def parse_fleet_proxy_path(subpath: str, query: str = "") -> ProxyRoute:
    """Resolve a raw fleet path to an allowlisted workspace endpoint."""
    if _UNSAFE_PATH.search(subpath):
        raise ProxyError(400, "invalid_workspace_slug", "A valid workspace slug is required.")
    prefix = "/api/fleet/"
    if not subpath.startswith(prefix):
        raise ProxyError(404, "not_found", "The requested fleet route was not found.")

    slug, _, rest = subpath.removeprefix(prefix).partition("/")
    try:
        validate_workspace_slug(slug)
    except ValueError:
        raise ProxyError(
            400, "invalid_workspace_slug", "A valid workspace slug is required."
        ) from None

    match rest.split("/"):
        case ["snapshot" | "reviews" as endpoint]:
            return ProxyRoute(slug, endpoint, f"/api/{endpoint}", "", False)
        case ["reviews", bead_id]:
            try:
                validate_bead_id(bead_id)
            except ValueError:
                raise ProxyError(400, "invalid_bead_id", "A valid bead ID is required.") from None
            return ProxyRoute(slug, "bead_reviews", f"/api/reviews/{bead_id}", "", False)
        case ["logs"] | ["logs", "stream"]:
            is_sse = rest == "logs/stream"
            allowed = ALLOWED_LOG_STREAM_QUERY_KEYS if is_sse else ALLOWED_LOG_QUERY_KEYS
            filtered = urlencode(
                [
                    (key, value)
                    for key, value in parse_qsl(query, keep_blank_values=True)
                    if key in allowed
                ]
            )
            endpoint = "logs_stream" if is_sse else "logs"
            return ProxyRoute(slug, endpoint, f"/api/{rest}", filtered, is_sse)
        case _:
            raise ProxyError(404, "not_found", "The requested fleet route was not found.")


def strip_upstream_headers(headers: Sequence[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    """Remove sensitive and hop-by-hop headers and browser or downstream proxy controls."""
    blocked = STRIPPED_RESPONSE_HEADERS | {
        option.strip().lower()
        for name, value in headers
        if name.lower() == "connection"
        for option in value.split(",")
    }
    return tuple(
        (name, value)
        for name, value in headers
        if name.lower() not in blocked
        and not name.lower().startswith(_STRIPPED_HEADER_PREFIXES)
        and _HEADER_NAME.fullmatch(name)
        and not _UNSAFE_HEADER_VALUE.search(value)
    )


class _NoRedirectHandler(HTTPRedirectHandler):
    # Leave all 3xx responses to urllib's default HTTPError handler without parsing Location.
    def http_error_302(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> None:
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _http_url(url: str) -> SplitResult:
    parts = urlsplit(url)
    if (
        _UNSAFE_URL.search(url)
        or parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError("An HTTP(S) base URL is required.")
    return parts


def _timeout_error() -> ProxyError:
    return ProxyError(504, "upstream_timeout", "The workspace did not respond in time.")


def _connection_error() -> ProxyError:
    return ProxyError(502, "upstream_error", "The workspace could not be reached.")


def _body_too_large() -> ProxyError:
    return ProxyError(502, "upstream_response_too_large", "The workspace response was too large.")


def _unsanitizable() -> ProxyError:
    return ProxyError(502, "upstream_error", "The workspace response could not be sanitized.")


def _truncated() -> ProxyError:
    return ProxyError(502, "upstream_error", "The workspace response was truncated.")


def _scrub(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        text = scrub_secret(text, secret)
    return text


def _response_headers(
    raw_headers: Sequence[tuple[str, str]], secrets: tuple[str, ...]
) -> tuple[tuple[str, str], ...]:
    return tuple(
        (name, _scrub(value, secrets))
        for name, value in strip_upstream_headers(raw_headers)
        if name.lower() != "content-length" and _scrub(name, secrets) == name
    )


def _media_type(content_type: str) -> str:
    return content_type.partition(";")[0].strip().lower()


def _require_media_type(headers: Sequence[tuple[str, str]], expected: str) -> None:
    media_types = [_media_type(value) for name, value in headers if name.lower() == "content-type"]
    if media_types != [expected]:
        raise ProxyError(
            502, "upstream_content_type_invalid", "The workspace returned an unexpected media type."
        )


def _collect_json_strings(value: Any, strings: set[str]) -> None:
    if isinstance(value, str):
        strings.add(value)
    elif isinstance(value, list):
        for item in value:
            _collect_json_strings(item, strings)
    elif isinstance(value, dict):
        strings.update(value)
        for item in value.values():
            _collect_json_strings(item, strings)


def _replace_json_strings(value: Any, replacements: dict[str, str]) -> Any:
    if isinstance(value, str):
        return replacements.get(value, value)
    if isinstance(value, list):
        return [_replace_json_strings(item, replacements) for item in value]
    if isinstance(value, dict):
        return {
            replacements.get(key, key): _replace_json_strings(item, replacements)
            for key, item in value.items()
        }
    return value


def _secret_replacements(unique_strings: set[str], secrets: tuple[str, ...]) -> dict[str, str]:
    if not unique_strings:
        return {}
    strings = list(unique_strings)
    # Scrub decoded strings in one batch. Choose a separator that cannot appear in a
    # secret's literal or encoded forms, so redaction cannot change string boundaries.
    separator = "\x00"
    while any(separator in secret for secret in secrets):
        separator = "\ue000" if separator == "\x00" else chr(ord(separator) + 1)
    joined = separator.join(strings)
    scrubbed = _scrub(joined, secrets)
    if scrubbed == joined:
        return {}

    parts = iter(scrubbed.split(separator))
    replacements = {}
    for original in strings:
        # Any separators inside a string survive redaction too.
        redacted = separator.join(islice(parts, original.count(separator) + 1))
        if redacted != original:
            replacements[original] = redacted
    return replacements


def _scrub_json(text: str, secrets: tuple[str, ...], *, reject_nested_escapes: bool = False) -> str:
    """Scrub a JSON document through its decoded strings.

    Replace strings with unresolved escapes, which may hide a secret in nested JSON.
    Error responses can request a safe fallback for the entire body instead.
    Raises json.JSONDecodeError when ``text`` is not JSON, and ValueError when it is JSON
    that cannot be scrubbed reliably.
    """
    duplicate_keys = False

    def read_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal duplicate_keys
        obj = dict(pairs)
        duplicate_keys |= len(obj) != len(pairs)
        return obj

    try:
        value = json.loads(text, object_pairs_hook=read_object)
        replacements: dict[str, str] = {}
        if any(secrets):
            strings: set[str] = set()
            _collect_json_strings(value, strings)
            replacements = _secret_replacements(strings, secrets)
            if "\\" in text:
                for string in strings:
                    if "\\" not in replacements.get(string, string):
                        continue
                    if reject_nested_escapes:
                        raise ValueError("JSON contains unresolved escapes in decoded strings.")
                    replacements[string] = REDACTED
            if replacements:
                value = _replace_json_strings(value, replacements)
        # Reserialize duplicates so discarded entries cannot carry escaped credentials.
        result = (
            json.dumps(value, separators=(",", ":")) if duplicate_keys or replacements else text
        )
    except RecursionError:
        raise ValueError("JSON is nested too deeply to scrub.") from None
    if _scrub(result, secrets) != result:
        # A secret outside any JSON string cannot be removed without corrupting the document.
        raise ValueError("JSON still contains a secret.")
    return result


def _identity_encoded(headers: Sequence[tuple[str, str]]) -> bool:
    return all(
        value.strip().lower() == "identity"
        for name, value in headers
        if name.lower() == "content-encoding"
    )


def _scrub_body(
    body: bytes,
    raw_headers: Sequence[tuple[str, str]],
    content_type: str,
    secrets: tuple[str, ...],
    *,
    reject_nested_escapes: bool = False,
) -> bytes | None:
    """Scrub a buffered body as JSON or text, or return None when that cannot be done reliably."""
    if not _identity_encoded(raw_headers):
        return None
    metadata = Message()
    metadata["Content-Type"] = content_type
    if metadata.get_content_charset("utf-8") not in ("utf-8", "utf8", "us-ascii", "ascii"):
        return None
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    if text.startswith("\ufeff") or "\x00" in text:
        return None
    media_type = _media_type(content_type)
    try:
        # Error bodies can contain JSON even when the upstream omits or mislabels the type.
        scrubbed = _scrub_json(text, secrets, reject_nested_escapes=reject_nested_escapes)
        return scrubbed.encode("utf-8")
    except json.JSONDecodeError:
        if media_type == _JSON or media_type.endswith("+json"):
            return None
        scrubbed = _scrub(text, secrets)
        # Remaining escapes could hide a credential in a partial or embedded JSON string.
        if "\\" in scrubbed and any(secrets):
            return None
        return scrubbed.encode("utf-8")
    except ValueError:
        return None


def _scrub_sse_event(lines: Sequence[bytes], secrets: tuple[str, ...]) -> bytes:
    kept: list[str] = []
    data: list[str] = []
    data_at = 0
    for raw in lines:
        try:
            line = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise _unsanitizable() from None
        if "\x00" in line:
            raise _unsanitizable()
        field, _, value = line.partition(":")
        if field.startswith("\ufeff"):
            # Ignore BOM-prefixed fields so a downstream parser cannot activate one.
            continue
        if field != "data":
            kept.append(line)
            continue
        if not data:
            data_at = len(kept)
        data.append(value.removeprefix(" "))

    if any(secrets):
        replacements = _secret_replacements(set(kept), secrets)
        if replacements:
            kept = [replacements.get(line, line) for line in kept]

    if data:
        joined = "\n".join(data)
        try:
            scrubbed = _scrub_json(joined, secrets)
        except json.JSONDecodeError:
            scrubbed = _scrub(joined, secrets)
            if "\\" in scrubbed and any(secrets):
                scrubbed = REDACTED
        except ValueError:
            raise _unsanitizable() from None
        kept[data_at:data_at] = [f"data: {part}" for part in scrubbed.split("\n")]
    return ("\n".join(kept) + "\n\n").encode("utf-8")


class _SseScrubber:
    """Scrub SSE output one complete event at a time.

    Events are held until their terminating blank line, so a secret split across reads is
    matched, and each ``data`` payload is scrubbed as decoded JSON when it parses as JSON.
    Events are re-emitted with LF line endings. Like an SSE client, an event that is still
    incomplete at EOF is discarded.
    """

    def __init__(self, secrets: tuple[str, ...]) -> None:
        self._secrets = secrets
        self._buffer = bytearray()
        self._lines: list[bytes] = []
        self._at_start = True

    def feed(self, chunk: bytes, *, final: bool = False) -> bytes:
        # The buffer holds no complete line, apart from a trailing CR that may start a CRLF.
        scan_from = max(0, len(self._buffer) - 1)
        self._buffer += chunk
        if self._at_start:
            if (
                not final
                and len(self._buffer) < len(BOM_UTF8)
                and BOM_UTF8.startswith(self._buffer)
            ):
                return b""
            self._at_start = False
            if self._buffer.startswith(BOM_UTF8):
                del self._buffer[: len(BOM_UTF8)]
            scan_from = 0

        events: list[bytes] = []
        consumed = 0
        for match in _SSE_LINE_END.finditer(self._buffer, scan_from):
            if not final and match.end() == len(self._buffer) and match.group() == b"\r":
                break
            line = bytes(self._buffer[consumed : match.start()])
            consumed = match.end()
            if line:
                self._lines.append(line)
            elif self._lines:
                events.append(_scrub_sse_event(self._lines, self._secrets))
                self._lines = []
        del self._buffer[:consumed]
        return b"".join(events)


def _stream_chunks(
    response: _Response,
    stop_event: Event | None,
    max_body_bytes: int,
    declared_size: int | None,
    secrets: tuple[str, ...],
) -> Iterator[bytes]:
    scrubber = _SseScrubber(secrets)
    received = 0
    started = False
    try:
        while stop_event is None or not stop_event.is_set():
            chunk = response.read1(min(4096, max_body_bytes - received + 1))
            if stop_event is not None and stop_event.is_set():
                return
            received += len(chunk)
            if received > max_body_bytes:
                raise _body_too_large()
            if declared_size is not None and (
                received > declared_size or (not chunk and received != declared_size)
            ):
                raise _truncated()
            output = scrubber.feed(chunk, final=not chunk)
            if output:
                if not started:
                    started = True
                    # Prime the generator with output pending, so close() releases the response.
                    yield b""
                if stop_event is not None and stop_event.is_set():
                    return
                yield output
            if not chunk:
                return
    except (OSError, HTTPException):
        # An interrupted upstream read ends the stream; the client can reconnect.
        if not started and (stop_event is None or not stop_event.is_set()):
            raise
    finally:
        response.close()


class FleetProxy:
    def __init__(
        self,
        target_lookup: Callable[[str], FleetTarget | None],
        *,
        coder_url: str = "",
        token_provider: Callable[[], str] | None = None,
        timeout_s: float = 5.0,
        sse_timeout_s: float = 30.0,
        max_body_bytes: int = 4 * 1024 * 1024,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        if max_body_bytes < 0:
            raise ValueError("max_body_bytes cannot be negative.")
        self._target_lookup = target_lookup
        try:
            parts = _http_url(coder_url)
            self._coder_origin = (parts.scheme, parts.netloc)
        except ValueError:
            self._coder_origin = None
        self._token_provider = token_provider
        self._timeout_s = timeout_s
        self._sse_timeout_s = sse_timeout_s
        self._max_body_bytes = max_body_bytes
        self._opener = (
            opener
            if opener is not None
            else build_opener(ProxyHandler({}), _NoRedirectHandler()).open
        )

    def _open(
        self, route: ProxyRoute, *, timeout: float, last_event_id: str = ""
    ) -> tuple[_Response, int, tuple[str, ...]]:
        target = self._target_lookup(route.workspace_slug)
        if target is None:
            raise ProxyError(404, "workspace_not_found", "The workspace was not found.")
        if target.status != "running":
            raise ProxyError(503, "workspace_unavailable", "The workspace is not running.")

        try:
            base = _http_url(target.api_base_url)
            path = base.path.rstrip("/") + route.upstream_path
            url = urlunsplit((base.scheme, base.netloc, path, route.query, ""))
            request = Request(url, method="GET")
            request.add_header("Accept", _SSE if route.is_sse else _JSON)
            if last_event_id:
                request.add_header("Last-Event-ID", last_event_id)
            token = self._token_provider() if self._token_provider is not None else ""
            if token and (base.scheme, base.netloc) == self._coder_origin:
                if not token.isascii() or not token.isprintable():
                    raise ValueError("Invalid Coder session token.")
                request.add_unredirected_header("Coder-Session-Token", token)
            secrets = (
                token,
                os.environ.get("CODER_API_TOKEN", ""),
                os.environ.get("LITELLM_API_KEY", ""),
            )
            try:
                response = self._opener(request, timeout=timeout)
            except HTTPError as error:
                response = error
        except TimeoutError:
            raise _timeout_error() from None
        except URLError as error:
            if isinstance(error.reason, TimeoutError):
                raise _timeout_error() from None
            raise _connection_error() from None
        except (OSError, HTTPException, ValueError):
            raise _connection_error() from None

        status = response.status
        if isinstance(status, int) and 300 <= status < 400:
            response.close()
            raise ProxyError(502, "upstream_redirect_refused", "The workspace returned a redirect.")
        if not isinstance(status, int) or (status != 404 and not 200 <= status < 300):
            response.close()
            raise ProxyError(502, "upstream_error", "The workspace returned an error.")
        return response, status, secrets

    def _checked_headers(
        self, response: _Response
    ) -> tuple[tuple[tuple[str, str], ...], int | None]:
        """Return the raw headers and the validated declared body length, if any."""
        headers = tuple(response.headers.items()) if response.headers is not None else ()
        declared_sizes: set[int] = set()
        limit = str(self._max_body_bytes)
        for name, value in headers:
            if name.lower() != "content-length":
                continue
            length = value.strip()
            if not length.isascii() or not length.isdecimal():
                raise ProxyError(502, "upstream_error", "Invalid workspace response length.")
            length = length.lstrip("0") or "0"
            if (len(length), length) > (len(limit), limit):
                raise _body_too_large()
            declared_sizes.add(int(length))
        if len(declared_sizes) > 1:
            raise ProxyError(502, "upstream_error", "Invalid workspace response length.")
        return headers, next(iter(declared_sizes), None)

    def _read_result(
        self, response: _Response, status: int, secrets: tuple[str, ...], expected_type: str
    ) -> ProxyResult:
        with response:
            raw_headers, declared_size = self._checked_headers(response)
            headers = _response_headers(raw_headers, secrets)
            if status != 404:
                _require_media_type(headers, expected_type)
                if expected_type == _SSE and not _identity_encoded(raw_headers):
                    raise _unsanitizable()
            try:
                body = response.read(self._max_body_bytes + 1)
            except TimeoutError:
                raise _timeout_error() from None
            except (OSError, HTTPException):
                raise _connection_error() from None
            if len(body) > self._max_body_bytes:
                raise _body_too_large()
            if declared_size is not None and len(body) != declared_size:
                # read() returns fewer bytes than declared when upstream closes early.
                raise _truncated()

            content_type = expected_type
            upstream_type = next(
                (value for name, value in headers if name.lower() == "content-type"),
                "text/plain",
            )
            if status == 404:
                scrubbed = _scrub_body(
                    body, raw_headers, upstream_type, secrets, reject_nested_escapes=True
                )
                if scrubbed is None:
                    # Opaque error bodies cannot be scrubbed reliably.
                    return ProxyResult(404, "text/plain", b"The workspace resource was not found.")
                body = scrubbed
                content_type = _media_type(upstream_type)
                if content_type not in _JSON_TYPES:
                    content_type = "text/plain"
            elif expected_type == _SSE:
                body = _SseScrubber(secrets).feed(body, final=True)
            else:
                scrubbed = _scrub_body(body, raw_headers, upstream_type, secrets)
                if scrubbed is None:
                    raise _unsanitizable()
                body = scrubbed
            headers = tuple(
                (name, value) for name, value in headers if name.lower() != "content-type"
            )
            return ProxyResult(status, content_type, body, headers)

    def fetch(self, route: ProxyRoute) -> ProxyResult:
        return self._read_result(
            *self._open(route, timeout=self._timeout_s), _SSE if route.is_sse else _JSON
        )

    def stream_sse(
        self, route: ProxyRoute, *, last_event_id: str = "", stop_event: Event | None = None
    ) -> tuple[int, str, Iterator[bytes]]:
        """Read through the first complete SSE frame or EOF before returning status.

        A declared Content-Length or first-frame probe exceeding ``max_body_bytes`` raises
        ProxyError(502) before returning status. The rest of the stream is read incrementally.
        If a stream without Content-Length exceeds the cap after yielding the first frame,
        the iterator closes the upstream response and raises ProxyError. The caller aborts
        the client connection after the committed status.

        Clean EOF, cancellation via ``stop_event``, and interrupted reads after status end
        the iterator. A declared-length mismatch or a frame that cannot be scrubbed raises
        ProxyError. The upstream response is always closed when the iterator ends or is closed.
        """
        if last_event_id and not _LAST_EVENT_ID.fullmatch(last_event_id):
            raise ProxyError(400, "invalid_last_event_id", "A valid Last-Event-ID is required.")

        response, status, secrets = self._open(
            route, timeout=self._sse_timeout_s, last_event_id=last_event_id
        )
        if status == 404:
            result = self._read_result(response, status, secrets, _SSE)
            return (
                result.status,
                result.content_type,
                iter((result.body,)) if result.body else iter(()),
            )

        try:
            raw_headers, declared_size = self._checked_headers(response)
            _require_media_type(strip_upstream_headers(raw_headers), _SSE)
            if not _identity_encoded(raw_headers):
                raise _unsanitizable()
        except BaseException:
            response.close()
            raise

        chunks = _stream_chunks(response, stop_event, self._max_body_bytes, declared_size, secrets)
        try:
            next(chunks, None)
        except TimeoutError:
            raise _timeout_error() from None
        except (OSError, HTTPException):
            raise _connection_error() from None
        return status, _SSE, chunks
