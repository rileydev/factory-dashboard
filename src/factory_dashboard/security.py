"""Validate dashboard hosts and resolve Coder proxy paths."""

from __future__ import annotations

import os
import re
import stat
import tomllib
from collections.abc import Iterator, Sequence
from ipaddress import AddressValueError, IPv4Address, IPv6Address
from pathlib import Path
from urllib.parse import urlsplit

from factory_dashboard.models import DashboardConfig, HttpSecurityPolicy

SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'",
}

_DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_BRACKETED_HOST = re.compile(r"\[([0-9A-Fa-f:.]+)\](?::([0-9]+))?")
_BASE_PATH = re.compile(r"/[A-Za-z0-9._/@-]+")
_INVALID_URL_CHAR = re.compile(r"[\s\x00-\x1f\x7f\\]")


def _valid_port(port: str) -> bool:
    if not (port.isascii() and port.isdecimal()):
        return False
    digits = port.lstrip("0")
    return 0 < len(digits) <= 5 and int(digits) <= 65535


def canonical_host(raw: str) -> str | None:
    """Return the canonical DNS name or IP address, without a port."""
    if raw.startswith("["):
        match = _BRACKETED_HOST.fullmatch(raw)
        if match is None:
            return None
        host, port = match.groups()
        if port is not None and not _valid_port(port):
            return None
    elif raw.count(":") > 1:
        # A bare IPv6 address is also the canonical form of a bracketed literal.
        host = raw
    else:
        host, separator, port = raw.partition(":")
        if separator and not _valid_port(port):
            return None
        host = host.removesuffix(".")
        if len(host) > 253 or not all(_DNS_LABEL.fullmatch(label) for label in host.split(".")):
            return None
        return host.lower()

    if "%" in host:
        return None
    try:
        return IPv6Address(host).compressed
    except AddressValueError:
        return None


def is_loopback_host(host: str) -> bool:
    """Recognize localhost and literal loopback addresses."""
    canon = canonical_host(host)
    if canon in ("localhost", "::1"):
        return True
    if canon is None or not canon.startswith("127."):
        return False
    try:
        return IPv4Address(canon).is_loopback
    except AddressValueError:
        return False


def sanitize_base_path(raw: str) -> str:
    """Return a safe subpath with its trailing slash removed."""
    if ".." in raw or "//" in raw or _BASE_PATH.fullmatch(raw) is None:
        return ""
    return raw.removesuffix("/")


def _external_host(raw: str) -> str | None:
    host = canonical_host(raw)
    return None if host is None or is_loopback_host(host) else host


def parse_external_access_url(url: str) -> str | None:
    """Extract an external host from an HTTP(S) URL."""
    if _INVALID_URL_CHAR.search(url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    authority = parts.netloc
    if authority.count(":") > 1 and not authority.startswith("["):
        return None
    return _external_host(authority)


def _string_entries(value: object) -> Iterator[str]:
    if isinstance(value, list):
        yield from (entry for entry in value if isinstance(entry, str))


def load_supervisor_allowlist(toml_path: Path) -> frozenset[str]:
    """Read external hosts and origins from a regular supervisor.toml file."""
    try:
        # Refuse a final symlink during open and avoid blocking on special files.
        fd = os.open(toml_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return frozenset()
            with open(fd, "rb", closefd=False) as stream:
                data = tomllib.load(stream)
        finally:
            os.close(fd)
    except (OSError, ValueError, RecursionError):
        return frozenset()

    supervisor = data.get("supervisor")
    if not isinstance(supervisor, dict):
        return frozenset()

    allowed_hosts = {
        host
        for entry in _string_entries(supervisor.get("allowed_hosts"))
        if (host := _external_host(entry)) is not None
    }
    allowed_hosts.update(
        host
        for entry in _string_entries(supervisor.get("allowed_origins"))
        if (host := parse_external_access_url(entry)) is not None
    )
    return frozenset(allowed_hosts)


def build_security_policy(config: DashboardConfig) -> HttpSecurityPolicy:
    """Build the Host allowlist and configured subpath from dashboard settings."""
    allowed_hosts = set(load_supervisor_allowlist(config.supervisor_toml))
    allowed_hosts.update(
        host for entry in config.allowed_hosts if (host := _external_host(entry)) is not None
    )
    external_host = parse_external_access_url(config.external_access_url)
    if external_host is not None:
        allowed_hosts.add(external_host)

    return HttpSecurityPolicy(
        allowed_hosts=frozenset(allowed_hosts),
        configured_base_path=sanitize_base_path(config.base_path),
    )


def validate_host_headers(
    host_headers: Sequence[str], policy: HttpSecurityPolicy
) -> tuple[int | None, str, str]:
    """Return a canonical host on success or an HTTP error with problem details."""
    if len(host_headers) > 1:
        return (400, "duplicate_host", "Multiple Host headers are not permitted.")
    canon = canonical_host(host_headers[0]) if host_headers else None
    if canon is None:
        return (421, "host_not_allowed", "Missing or invalid Host header.")
    if is_loopback_host(canon) or canon in policy.allowed_hosts:
        return (None, canon, "")
    return (421, "host_not_allowed", f"Host '{canon}' is not allowed.")


def resolve_base_path(
    host_header: str, forwarded_prefix: str | None, policy: HttpSecurityPolicy
) -> str:
    """Resolve the request subpath while keeping loopback requests at the root."""
    if is_loopback_host(host_header):
        return ""
    return sanitize_base_path(forwarded_prefix or "") or policy.configured_base_path


def rewrite_location_header(location: str, base_path: str) -> str:
    """Prefix root-relative redirects that are outside the resolved subpath."""
    base_path = sanitize_base_path(base_path)
    if not base_path or not location.startswith("/") or location.startswith("//"):
        return location
    if location == base_path or location.startswith(
        (f"{base_path}/", f"{base_path}?", f"{base_path}#")
    ):
        return location
    return base_path + location
