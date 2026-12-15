"""Offline tests for dashboard Host validation and Coder subpaths."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from factory_dashboard.models import DashboardConfig, HttpSecurityPolicy
from factory_dashboard.security import (
    SECURITY_HEADERS,
    build_security_policy,
    canonical_host,
    is_loopback_host,
    load_supervisor_allowlist,
    parse_external_access_url,
    resolve_base_path,
    rewrite_location_header,
    sanitize_base_path,
    validate_host_headers,
)

CODER_PATH = "/@owner/workspace.main/apps/factory-dashboard"


def test_security_headers() -> None:
    assert SECURITY_HEADERS == {
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'",
    }


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("localhost", "localhost"),
        ("LOCALHOST.:8374", "localhost"),
        ("127.0.0.2:1", "127.0.0.2"),
        ("192.0.2.10:65535", "192.0.2.10"),
        ("[::1]", "::1"),
        ("[0:0:0:0:0:0:0:1]:8374", "::1"),
        ("2001:DB8:0::1", "2001:db8::1"),
        ("Coder-1.Example.COM.:00443", "coder-1.example.com"),
        pytest.param("host:" + "0" * 5000 + "1", "host", id="zero-padded-port"),
    ],
)
def test_canonical_host(raw: str, expected: str) -> None:
    assert canonical_host(raw) == expected


def test_canonical_host_normalizes_ipv4_mapped_ipv6() -> None:
    canon = canonical_host("[::FFFF:192.0.2.10]:443")
    assert canon in {"::ffff:c000:20a", "::ffff:192.0.2.10"}
    assert canonical_host("::ffff:c000:20a") == canon


@pytest.mark.parametrize(
    "raw",
    [
        "",
        ".",
        "example.com..",
        "example..com",
        "-example.com",
        "a" * 64 + ".example.com",
        ".".join(["a" * 63] * 4),
        "*",
        "*.example.com",
        "example.*",
        " example.com",
        "example.com ",
        "example.com\t:80",
        "example.com\r\nInjected: yes",
        "example.com\x00",
        "example.com/path",
        "example.com\\path",
        "example.com?query",
        "example.com#fragment",
        "user:pass@example.com",
        "user@example.com",
        "example.com,localhost",
        ":8374",
        "example.com:",
        "example.com:0",
        "example.com:65536",
        "example.com:-1",
        "example.com:+80",
        "example.com:http",
        "example.com:８０",
        pytest.param("example.com:" + "9" * 5000, id="overlong-port"),
        "[::1",
        "::1]",
        "[[::1]]",
        "[::1]localhost",
        "[::1]:",
        "[::1]:65536",
        "[v1.a]:80",
        "[example.com]",
        "[127.0.0.1]",
        ":::",
        "fe80::1%eth0",
    ],
)
def test_canonical_host_rejects_invalid_values(raw: str) -> None:
    assert canonical_host(raw) is None


@pytest.mark.parametrize("host", ["LOCALHOST.:8374", "::1", "[::1]:8374", "127.255.2.3:9"])
def test_loopback_hosts(host: str) -> None:
    assert is_loopback_host(host)


@pytest.mark.parametrize(
    "host",
    [
        "",
        "localhost.example.com",
        "localhost:0",
        "126.255.255.255",
        "128.0.0.0",
        "127.1",
        "127.0.0.01",
        "127.0.0.256",
        "127.example.com",
        "[::ffff:127.0.0.1]",
        "[2001:db8::1]",
    ],
)
def test_non_loopback_hosts(host: str) -> None:
    assert not is_loopback_host(host)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://Coder.Example.COM.:443/prefix", "coder.example.com"),
        ("http://192.0.2.10:8374", "192.0.2.10"),
        ("HTTPS://[2001:DB8::1]:443/prefix", "2001:db8::1"),
    ],
)
def test_parse_external_access_url(url: str, expected: str) -> None:
    assert parse_external_access_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        "coder.example.com",
        "//coder.example.com",
        "https:///coder.example.com",
        "ftp://coder.example.com",
        "https://*.example.com",
        "https://localhost.:443/prefix",
        "http://127.2.0.1",
        "https://[::1]",
        "https://user:secret@coder.example.com",
        "https://coder.example.com:",
        "https://coder.example.com:65536",
        "https://coder.example.com:invalid",
        "https://[::1",
        "https://[2001:db8::1]suffix",
        "https://2001:db8::1",
        "\x00https://coder.example.com",
        "https://co\tder.example.com",
        "https://coder.example.com/\r\n",
        "https://coder.example.com\\evil.example.com",
    ],
)
def test_parse_external_access_url_rejects_invalid_or_local_urls(url: str) -> None:
    assert parse_external_access_url(url) is None


def test_load_supervisor_allowlist(tmp_path: Path) -> None:
    path = tmp_path / "supervisor.toml"
    path.write_text(
        """
        allowed_hosts = ["root.example.com"]
        [supervisor]
        allowed_hosts = [
            "Allowed.EXAMPLE.COM.:8374", "allowed.example.com", "[2001:DB8::1]",
            "*", "*.wild.example.com", "bad.*.example.com", "bad host", "user@host",
            "LOCALHOST.", "127.10.2.3:80", "[::1]", 99, { host = "ignored.example.com" },
        ]
        allowed_origins = [
            "https://ORIGIN.example.com:443", "https://allowed.example.com",
            "http://other.example.com:80/", "https://*.wild.example.com", "*",
            "https://coder.example.com:0", "https://[::1]:8374", "not-an-origin", false,
        ]
        """,
        encoding="utf-8",
    )
    assert load_supervisor_allowlist(path) == frozenset(
        {"allowed.example.com", "2001:db8::1", "origin.example.com", "other.example.com"}
    )


@pytest.mark.parametrize(
    "content",
    [
        b"[supervisor\nallowed_hosts = ['example.com']",
        b"[supervisor]\nallowed_hosts = ['example.com'",
        b"[supervisor]\nallowed_hosts = ['\xff']",
        b"allowed_hosts = ['example.com']",
        b"supervisor = ['example.com']",
        b"[supervisor]\nallowed_hosts = 'example.com'\nallowed_origins = 17",
    ],
)
def test_load_supervisor_allowlist_invalid_or_missing_settings(
    tmp_path: Path, content: bytes
) -> None:
    path = tmp_path / "supervisor.toml"
    path.write_bytes(content)
    assert load_supervisor_allowlist(path) == frozenset()


def test_load_supervisor_allowlist_refuses_symlink(tmp_path: Path) -> None:
    target = tmp_path / "other.toml"
    target.write_text("[supervisor]\nallowed_hosts = ['example.com']", encoding="utf-8")
    path = tmp_path / "supervisor.toml"
    path.symlink_to(target)
    assert load_supervisor_allowlist(target) == frozenset({"example.com"})
    assert load_supervisor_allowlist(path) == frozenset()


def test_load_supervisor_allowlist_missing_unreadable_or_non_file(tmp_path: Path) -> None:
    path = tmp_path / "supervisor.toml"
    assert load_supervisor_allowlist(path) == frozenset()
    assert load_supervisor_allowlist(tmp_path) == frozenset()

    path.write_text("[supervisor]\nallowed_hosts = ['example.com']", encoding="utf-8")
    with patch("factory_dashboard.security.os.open", side_effect=PermissionError):
        assert load_supervisor_allowlist(path) == frozenset()


def test_build_security_policy_combines_all_sources(tmp_path: Path) -> None:
    path = tmp_path / "supervisor.toml"
    path.write_text(
        "[supervisor]\n"
        "allowed_hosts = ['supervisor.example.com', '*.wild.example.com']\n"
        "allowed_origins = ['https://origin.example.com']\n",
        encoding="utf-8",
    )
    policy = build_security_policy(
        DashboardConfig(
            supervisor_toml=path,
            external_access_url="https://CODER.example.com:443/prefix",
            allowed_hosts=(
                "Override.example.com.:80",
                "supervisor.example.com",
                "*.wild.example.com",
                "*",
                "[::1]:8374",
                "LOCALHOST",
                "127.2.3.4",
                "bad host",
            ),
            base_path=CODER_PATH + "/",
        )
    )
    assert policy == HttpSecurityPolicy(
        allowed_hosts=frozenset(
            {
                "supervisor.example.com",
                "origin.example.com",
                "coder.example.com",
                "override.example.com",
            }
        ),
        configured_base_path=CODER_PATH,
    )
    for host in policy.allowed_hosts:
        assert validate_host_headers([f"{host.upper()}.:443"], policy) == (None, host, "")
    for rejected_host in ("wild.example.com", "sub.wild.example.com"):
        assert validate_host_headers([rejected_host], policy)[0] == 421


def test_build_security_policy_discards_invalid_optional_sources(tmp_path: Path) -> None:
    path = tmp_path / "supervisor.toml"
    path.write_text("[supervisor] invalid", encoding="utf-8")
    policy = build_security_policy(
        DashboardConfig(
            supervisor_toml=path,
            external_access_url="https://*.example.com",
            allowed_hosts=("ONLY.example.com",),
            base_path="//injected.example.com",
        )
    )
    assert policy == HttpSecurityPolicy(allowed_hosts=frozenset({"only.example.com"}))


@pytest.mark.parametrize("headers", [("localhost", "localhost"), ("", "external.example.com")])
def test_validate_host_headers_rejects_duplicates(headers: tuple[str, ...]) -> None:
    assert validate_host_headers(headers, HttpSecurityPolicy()) == (
        400,
        "duplicate_host",
        "Multiple Host headers are not permitted.",
    )


@pytest.mark.parametrize("headers", [[], [""], ["allowed.example.com,localhost"], ["localhost:0"]])
def test_validate_host_headers_rejects_missing_or_invalid(headers: list[str]) -> None:
    assert validate_host_headers(headers, HttpSecurityPolicy()) == (
        421,
        "host_not_allowed",
        "Missing or invalid Host header.",
    )


@pytest.mark.parametrize("host", ["denied.example.com", "sub.allowed.example.com", "192.0.2.10"])
def test_validate_host_headers_rejects_disallowed_host(host: str) -> None:
    policy = HttpSecurityPolicy(allowed_hosts=frozenset({"allowed.example.com"}))
    assert validate_host_headers([host.upper() + ".:443"], policy) == (
        421,
        "host_not_allowed",
        f"Host '{host}' is not allowed.",
    )


@pytest.mark.parametrize(
    ("raw", "canon"),
    [
        ("LOCALHOST.:8374", "localhost"),
        ("127.10.2.3:8374", "127.10.2.3"),
        ("[0:0:0:0:0:0:0:1]:8374", "::1"),
        ("ALLOWED.example.com.:443", "allowed.example.com"),
        ("[2001:DB8:0::1]:443", "2001:db8::1"),
    ],
)
def test_validate_host_headers_accepts_loopback_and_allowlist(raw: str, canon: str) -> None:
    policy = HttpSecurityPolicy(allowed_hosts=frozenset({"allowed.example.com", "2001:db8::1"}))
    assert validate_host_headers([raw], policy) == (None, canon, "")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("", ""), ("/", ""), (CODER_PATH + "/", CODER_PATH), ("/App_1/v2.0-rc", "/App_1/v2.0-rc")],
)
def test_sanitize_base_path(raw: str, expected: str) -> None:
    assert sanitize_base_path(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "relative/path",
        "//other.example.com",
        "/prefix//child",
        "/prefix//",
        "/../private",
        "/prefix/..",
        "/prefix..suffix",
        "/%2e%2e/private",
        "/prefix%2fchild",
        "/prefix\\private",
        "/prefix?debug=1",
        "/prefix#fragment",
        "/prefix,other",
        "/prefix\r\nLocation:/injected",
        "/prefix\n",
        "/prefix\tchild",
        "/prefix\x00",
        "/prefix\x7f",
        "/prefix with spaces",
    ],
)
def test_sanitize_base_path_rejects_invalid_values(raw: str) -> None:
    assert sanitize_base_path(raw) == ""


@pytest.mark.parametrize(
    ("forwarded_prefix", "expected"),
    [
        ("/from-proxy/", "/from-proxy"),
        (None, CODER_PATH),
        ("", CODER_PATH),
        ("/", CODER_PATH),
        ("/prefix/../bad", CODER_PATH),
        ("/prefix//bad", CODER_PATH),
        ("/prefix\r\nLocation:/evil", CODER_PATH),
    ],
)
def test_resolve_base_path(forwarded_prefix: str | None, expected: str) -> None:
    policy = HttpSecurityPolicy(configured_base_path=CODER_PATH)
    assert resolve_base_path("coder.example.com:443", forwarded_prefix, policy) == expected


@pytest.mark.parametrize("host", ["LOCALHOST.:8374", "127.0.0.9:8374", "[::1]:8374"])
def test_resolve_base_path_suppresses_loopback_prefixes(host: str) -> None:
    policy = HttpSecurityPolicy(configured_base_path=CODER_PATH)
    assert resolve_base_path(host, "/forwarded", policy) == ""
    assert resolve_base_path(host, None, policy) == ""


@pytest.mark.parametrize(
    ("location", "base_path", "expected"),
    [
        ("/", "/proxy", "/proxy/"),
        ("/api?view=all#rest", "/proxy", "/proxy/api?view=all#rest"),
        ("/proxying/api", "/proxy", "/proxy/proxying/api"),
        ("/proxy", "/proxy", "/proxy"),
        ("/proxy/api", "/proxy", "/proxy/api"),
        ("/proxy?view=all", "/proxy", "/proxy?view=all"),
        ("/proxy#rest", "/proxy", "/proxy#rest"),
        ("/api", "", "/api"),
        ("/api", "/", "/api"),
        ("/api", "/proxy/", "/proxy/api"),
        ("/api", "//other.example.com", "/api"),
        ("api", "/proxy", "api"),
        ("https://other.example.com/api", "/proxy", "https://other.example.com/api"),
        ("//other.example.com/api", "/proxy", "//other.example.com/api"),
    ],
)
def test_rewrite_location_header(location: str, base_path: str, expected: str) -> None:
    assert rewrite_location_header(location, base_path) == expected
