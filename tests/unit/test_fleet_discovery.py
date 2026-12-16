from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from factory_dashboard.fleet_discovery import (
    FleetDiscoveryService,
    _NoRedirectHandler,
    build_coder_app_url,
    discover_coder_workspaces,
    load_coder_token,
    load_static_fleet_targets,
    normalize_coder_url,
)

SECRET = "sekret-token-123"
BASE = "https://coder.example.com"


def _tokfile(tmp_path: Path, content: bytes, mode: int = 0o600) -> Path:
    p = tmp_path / "tok"
    p.write_bytes(content)
    p.chmod(mode)
    return p


def test_token_file_valid(tmp_path: Path) -> None:
    assert load_coder_token(token_file=_tokfile(tmp_path, b" abc\n")) == ("abc", "")


def test_token_file_mode_0644(tmp_path: Path) -> None:
    tok, err = load_coder_token(token_file=_tokfile(tmp_path, SECRET.encode(), 0o644))
    assert tok == ""
    assert err == "coder token file must be mode 0600 or stricter"
    assert SECRET not in err


def test_token_file_symlink(tmp_path: Path) -> None:
    real = _tokfile(tmp_path, SECRET.encode())
    link = tmp_path / "link"
    link.symlink_to(real)
    tok, err = load_coder_token(token_file=link)
    assert tok == "" and err and SECRET not in err


def test_token_file_fifo(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo, 0o600)
    tok, err = load_coder_token(token_file=fifo)
    assert tok == "" and "regular" in err


def test_token_file_missing(tmp_path: Path) -> None:
    assert load_coder_token(token_file=tmp_path / "nope")[0] == ""


@pytest.mark.parametrize(
    "content",
    [b"", b"  \n", b"a\nb", b"ab\x01cd", b"\xff\xfe", b"x" * 5000],
)
def test_token_file_rejects(tmp_path: Path, content: bytes) -> None:
    tok, err = load_coder_token(token_file=_tokfile(tmp_path, content))
    assert tok == "" and err


def test_token_env() -> None:
    assert load_coder_token({"CODER_API_TOKEN": " t1 "}) == ("t1", "")
    assert load_coder_token({})[0] == ""
    tok, err = load_coder_token({"CODER_API_TOKEN": "a\x07b"})
    assert tok == "" and "a" not in err.replace("control characters", "").replace(
        "coder token contains ", ""
    )


def test_token_env_default_os_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODER_API_TOKEN", "fromenv")
    assert load_coder_token() == ("fromenv", "")


def test_normalize_url() -> None:
    assert normalize_coder_url("https://c.example.com/") == "https://c.example.com"
    assert normalize_coder_url("http://localhost:8443/") == "http://localhost:8443"
    assert normalize_coder_url("https://[2001:db8::1]:8443/coder/") == (
        "https://[2001:db8::1]:8443/coder"
    )
    for bad in [
        "ftp://x",
        "https://u:p@x",
        "https://x y",
        "https://x\n",
        "https://",
        "x",
        "https://x?q=1",
        "https://x:99999999",
        "https://%",
        "https://exa<mple.test",
        "https://bad|host",
        "https://x:",
        "https://[::1]suffix",
    ]:
        assert normalize_coder_url(bad) == ""
    assert normalize_coder_url(5) == ""  # type: ignore[arg-type]


def test_build_app_url() -> None:
    assert (
        build_coder_app_url(BASE + "/", "al", "ws1")
        == f"{BASE}/@al/ws1.main/apps/factory-dashboard"
    )
    for args in [("bad", "al", "ws"), (BASE, "a/b", "ws"), (BASE, "al", "Bad_Name")]:
        with pytest.raises(ValueError):
            build_coder_app_url(*args)
    with pytest.raises(ValueError):
        build_coder_app_url(BASE, "al", "ws", agent_name="a/b")
    with pytest.raises(ValueError):
        build_coder_app_url(BASE, "al", "ws", app_slug="../x")


def test_invalid_app_workspace_does_not_retain_token_in_exception() -> None:
    with pytest.raises(ValueError, match="^invalid workspace name$") as exc:
        build_coder_app_url(BASE, "al", f"invalid/{SECRET}")
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None


def test_redirect_refused() -> None:
    req = urllib.request.Request(BASE)
    with pytest.raises(urllib.error.HTTPError) as ei:
        _NoRedirectHandler().redirect_request(req, None, 302, "Found", {}, "http://evil")  # type: ignore[arg-type]
    assert ei.value.code == 302
    assert ei.value.msg == "redirects refused"


class _Resp:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *a: object) -> None:
        return None

    def read(self, n: int = -1) -> bytes:
        return self._body


class _Opener:
    def __init__(self, payload: Any = None, exc: Exception | None = None) -> None:
        self.payload = payload
        self.exc = exc
        self.requests: list[urllib.request.Request] = []

    def __call__(self, req: urllib.request.Request, timeout: float = 0) -> _Resp:
        self.requests.append(req)
        if self.exc:
            raise self.exc
        if isinstance(self.payload, bytes):
            return _Resp(self.payload)
        return _Resp(json.dumps(self.payload).encode())


def _ws(name: str, owner: str = "al", status: str = "running", agent: str | None = None) -> dict:
    agents = [{"name": agent}] if agent else []
    return {
        "id": f"id-{owner}-{name}",
        "name": name,
        "owner_name": owner,
        "latest_build": {"status": status, "resources": [{"agents": agents}]},
    }


def test_discover_dict_and_list_and_headers() -> None:
    op = _Opener({"workspaces": [_ws("b", agent="dev"), _ws("a")]})
    targets, err = discover_coder_workspaces(BASE, SECRET, opener=op)
    assert err == ""
    assert [t.slug for t in targets] == ["a", "b"]
    assert targets[1].agent_name == "dev"
    assert targets[1].app_url == f"{BASE}/@al/b.dev/apps/factory-dashboard"
    req = op.requests[0]
    assert req.full_url == f"{BASE}/api/v2/workspaces"
    assert req.unredirected_hdrs.get("Coder-session-token") == SECRET
    assert "Coder-session-token" not in req.headers
    t2, _ = discover_coder_workspaces(BASE, SECRET, opener=_Opener([_ws("a")]))
    assert t2[0].agent_name == "main"


@pytest.mark.parametrize("request_fails", [False, True])
def test_public_coder_discovery_discards_results_if_environment_token_rotates(
    monkeypatch: pytest.MonkeyPatch, request_fails: bool
) -> None:
    rotated = "token-rotated-during-discovery"
    monkeypatch.setenv("CODER_API_TOKEN", "initial-environment-token")
    workspace = _ws("unsafe")
    workspace["id"] = rotated
    opener = _Opener([workspace], exc=OSError(rotated) if request_fails else None)

    def rotate_during_request(req: urllib.request.Request, timeout: float) -> _Resp:
        monkeypatch.setenv("CODER_API_TOKEN", rotated)
        return opener(req, timeout)

    assert discover_coder_workspaces(BASE, SECRET, opener=rotate_during_request) == (
        (),
        "coder credentials changed during discovery",
    )
    assert opener.requests[0].get_header("Coder-session-token") == SECRET


def test_query_appended_only_when_set() -> None:
    op = _Opener([])
    discover_coder_workspaces(BASE, SECRET, query="owner:me status:running", opener=op)
    assert op.requests[0].full_url.endswith("/api/v2/workspaces?q=owner%3Ame+status%3Arunning")


def test_stopped_and_filter() -> None:
    payload = [_ws("a"), _ws("b", status="stopped")]
    targets, _ = discover_coder_workspaces(BASE, SECRET, opener=_Opener(payload))
    assert {t.slug: t.status for t in targets} == {"a": "running", "b": "stopped"}
    only, _ = discover_coder_workspaces(
        BASE, SECRET, include_non_running=False, opener=_Opener(payload)
    )
    assert [t.slug for t in only] == ["a"]


def test_invalid_and_reserved_skipped() -> None:
    payload = [_ws("Bad_Name"), _ws("overview"), _ws("events"), _ws("ok"), "junk"]
    targets, err = discover_coder_workspaces(BASE, SECRET, opener=_Opener(payload))
    assert [t.slug for t in targets] == ["ok"]
    assert "reserved slug" in err and "invalid workspace name" in err


def test_cross_owner_duplicates() -> None:
    payload = [_ws("dev", "al"), _ws("dev", "bo"), _ws("solo", "al")]
    targets, err = discover_coder_workspaces(BASE, SECRET, opener=_Opener(payload))
    assert err == ""
    assert [t.slug for t in targets] == ["al-dev", "bo-dev", "solo"]


def test_unresolvable_collision_and_too_long() -> None:
    payload = [
        _ws("dev", "al"),
        _ws("dev", "bo"),
        _ws("al-dev", "zed"),  # collides with al-dev
        _ws("n" * 62, "al"),
        _ws("n" * 62, "bo"),  # owner prefix pushes >64
    ]
    targets, err = discover_coder_workspaces(BASE, SECRET, opener=_Opener(payload))
    assert [t.slug for t in targets] == ["bo-dev"]
    assert "slug collision" in err and "slug too long" in err


def test_errors_scrub_token() -> None:
    exc = urllib.error.URLError(f"boom {SECRET}")
    targets, err = discover_coder_workspaces(BASE, SECRET, opener=_Opener(exc=exc))
    assert targets == () and err and SECRET not in err
    _, err = discover_coder_workspaces(BASE, SECRET, opener=_Opener(payload=b"{not json"))
    assert err and SECRET not in err
    _, err = discover_coder_workspaces(BASE, SECRET, opener=_Opener({"x": 1}))
    assert "shape" in err
    assert discover_coder_workspaces("nope", SECRET)[1] == "invalid coder url"
    _, err = discover_coder_workspaces(BASE, SECRET, opener=_Opener(b"x" * 5_000_001))
    assert err and SECRET not in err


def test_payload_skips_bad_owner() -> None:
    targets, err = discover_coder_workspaces(BASE, SECRET, opener=_Opener([_ws("a", owner="b/d")]))
    assert targets == () and "invalid owner" in err


def _static(tmp_path: Path, data: Any, name: str = "s.json") -> Path:
    p = tmp_path / name
    p.write_text(json.dumps(data))
    return p


def test_static_ok_list_and_dict(tmp_path: Path) -> None:
    entry = {"slug": "w2", "api_base_url": "http://h:1/", "repo_slug": "o/r"}
    entry2 = {"slug": "w1", "api_base_url": "https://x", "app_url": "https://y/"}
    targets, err = load_static_fleet_targets(_static(tmp_path, {"targets": [entry, entry2]}))
    assert err == ""
    assert [t.slug for t in targets] == ["w1", "w2"]
    assert targets[1].app_url == "http://h:1" and targets[1].source == "static"
    assert targets[0].app_url == "https://y" and targets[0].workspace_name == "w1"
    assert load_static_fleet_targets(_static(tmp_path, [entry], "l.json"))[1] == ""


@pytest.mark.parametrize(
    "data",
    [
        [{"slug": "Bad", "api_base_url": "http://x"}],
        [{"slug": "overview", "api_base_url": "http://x"}],
        [{"slug": "events", "api_base_url": "http://x"}],
        [{"slug": "a", "api_base_url": "ftp://x"}],
        [{"slug": "a", "api_base_url": "https://%"}],
        [{"slug": "a"}],
        [{"slug": "a", "api_base_url": "http://x", "app_url": "bad"}],
        [{"slug": "a", "api_base_url": "http://x"}, {"slug": "a", "api_base_url": "http://x"}],
        ["str"],
        {"targets": "no"},
        5,
    ],
)
def test_static_invalid(tmp_path: Path, data: Any) -> None:
    targets, err = load_static_fleet_targets(_static(tmp_path, data))
    assert targets == () and err


def test_public_static_loader_filters_environment_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODER_API_TOKEN", f" {SECRET} ")
    path = _static(
        tmp_path,
        [
            {"slug": "literal", "api_base_url": BASE, "repo_slug": f"owner/{SECRET}"},
            {"slug": "encoded", "api_base_url": f"{BASE}/%73ekret-token%2D123"},
            {"slug": "fine", "api_base_url": BASE},
        ],
    )
    targets, err = load_static_fleet_targets(path)
    assert [target.slug for target in targets] == ["fine"]
    assert "#0" in err and "#1" in err and SECRET not in err


def test_public_static_loader_discards_results_if_environment_token_rotates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rotated = "token-rotated-during-discovery"
    monkeypatch.setenv("CODER_API_TOKEN", "initial-environment-token")
    path = _static(tmp_path, [{"slug": "unsafe", "api_base_url": BASE, "workspace_id": rotated}])
    read = os.read

    def rotate_during_read(fd: int, size: int) -> bytes:
        monkeypatch.setenv("CODER_API_TOKEN", rotated)
        return read(fd, size)

    with monkeypatch.context() as patch:
        patch.setattr(os, "read", rotate_during_read)
        assert load_static_fleet_targets(path) == ((), "coder credentials changed during discovery")


@pytest.mark.parametrize("field", ["api_base_url", "app_url"])
def test_public_static_loader_uses_index_in_url_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    monkeypatch.setenv("CODER_API_TOKEN", SECRET)
    entry = {"slug": SECRET, "api_base_url": BASE}
    entry[field] = "invalid"
    assert load_static_fleet_targets(_static(tmp_path, [entry])) == (
        (),
        f"static target #0: invalid {field}",
    )


def test_static_file_problems(tmp_path: Path) -> None:
    assert load_static_fleet_targets(tmp_path / "missing")[1]
    real = _static(tmp_path, [])
    link = tmp_path / "ln"
    link.symlink_to(real)
    assert load_static_fleet_targets(link)[1]
    fifo = tmp_path / "ff"
    os.mkfifo(fifo)
    assert "regular" in load_static_fleet_targets(fifo)[1]
    bad = tmp_path / "bad.json"
    bad.write_text("{")
    assert "JSON" in load_static_fleet_targets(bad)[1]
    big = tmp_path / "big.json"
    big.write_bytes(b" " * 5_000_001)
    assert "large" in load_static_fleet_targets(big)[1]


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_service_ttl_cache() -> None:
    op = _Opener([_ws("a")])
    clock = _Clock()
    svc = FleetDiscoveryService(
        coder_url=BASE, token=SECRET, cache_ttl_s=10, opener=op, clock=clock
    )
    first = svc.get_targets()
    assert first[1] == "coder" and first[2] == ""
    clock.now = 9
    assert svc.get_targets() is first
    assert len(op.requests) == 1
    clock.now = 11
    svc.get_targets()
    assert len(op.requests) == 2
    assert svc.get_token() == SECRET
    assert set(svc.get_target_map()) == {"a"}


def test_service_hybrid_overlay(tmp_path: Path) -> None:
    static = _static(
        tmp_path,
        [
            {"slug": "a", "api_base_url": "http://override"},
            {"slug": "z", "api_base_url": "http://z"},
        ],
    )
    svc = FleetDiscoveryService(
        coder_url=BASE,
        token=SECRET,
        static_targets_file=static,
        opener=_Opener([_ws("a"), _ws("b")]),
        clock=_Clock(),
    )
    targets, source, err = svc.get_targets()
    assert (source, err) == ("hybrid", "")
    assert [t.slug for t in targets] == ["a", "b", "z"]
    assert targets[0].source == "static" and targets[0].api_base_url == "http://override"
    assert targets[1].source == "coder"


def test_service_static_none_and_errors(tmp_path: Path) -> None:
    static = _static(tmp_path, [{"slug": "a", "api_base_url": "http://x"}])
    assert FleetDiscoveryService(static_targets_file=static, env={}).get_targets()[1:] == (
        "static",
        "",
    )
    assert FleetDiscoveryService().get_targets() == ((), "none", "")
    svc = FleetDiscoveryService(coder_url=BASE, env={})
    assert svc.get_targets()[2] == "CODER_API_TOKEN is not set"
    assert svc.get_token() == ""
    bad = FleetDiscoveryService(
        coder_url=BASE,
        env={"CODER_API_TOKEN": SECRET},
        opener=_Opener(exc=OSError(SECRET)),
        static_targets_file=tmp_path / "missing",
    )
    targets, source, err = bad.get_targets()
    assert (targets, source) == ((), "none")
    assert err and SECRET not in err
    assert bad.get_token() == SECRET


@pytest.mark.parametrize("workspace_id", [SECRET, "%73ekret-token%2D123"])
def test_target_serialization_never_contains_token(workspace_id: str) -> None:
    ws = _ws("a")
    ws["id"] = workspace_id
    ok = _ws("b")
    targets, err = discover_coder_workspaces(BASE, SECRET, opener=_Opener([ws, ok]))
    assert [t.slug for t in targets] == ["b"]
    assert workspace_id not in json.dumps([t.to_dict() for t in targets]) + err


@pytest.mark.parametrize("token_source", ["explicit", "environment", "file"])
def test_service_filters_static_targets_with_token(tmp_path: Path, token_source: str) -> None:
    path = _static(
        tmp_path,
        [
            {"slug": "literal", "api_base_url": BASE, "workspace_id": SECRET},
            {"slug": "encoded", "api_base_url": f"{BASE}/%73ekret-token%2D123"},
            {"slug": "fine", "api_base_url": BASE},
        ],
    )
    svc = FleetDiscoveryService(
        token=SECRET if token_source == "explicit" else "",
        env={"CODER_API_TOKEN": SECRET} if token_source == "environment" else {},
        token_file=_tokfile(tmp_path, SECRET.encode()) if token_source == "file" else None,
        static_targets_file=path,
    )
    targets, source, err = svc.get_targets()
    assert [t.slug for t in targets] == ["fine"]
    assert source == "static"
    assert "credential material" in err and SECRET not in err


@pytest.mark.parametrize("coder_url", ["", BASE])
def test_service_withholds_static_targets_if_token_file_permissions_change(
    tmp_path: Path, coder_url: str
) -> None:
    path = _static(
        tmp_path,
        [
            {"slug": "unsafe", "api_base_url": BASE, "workspace_id": SECRET},
            {"slug": "safe", "api_base_url": BASE},
        ],
    )
    token_file = _tokfile(tmp_path, SECRET.encode())
    opener = _Opener([_ws("coder")])
    clock = _Clock()
    svc = FleetDiscoveryService(
        coder_url=coder_url,
        env={},
        token_file=token_file,
        static_targets_file=path,
        opener=opener,
        clock=clock,
    )
    first = svc.get_targets()
    assert {target.slug for target in first[0]} == ({"safe", "coder"} if coder_url else {"safe"})

    token_file.chmod(0o644)
    clock.now = 1
    assert svc.get_targets() == ((), "none", "coder token file must be mode 0600 or stricter")
    assert len(opener.requests) == int(bool(coder_url))

    token_file.chmod(0o600)
    clock.now = 2
    assert svc.get_targets() == first


def test_service_scrubs_token_from_static_validation_error(tmp_path: Path) -> None:
    path = _static(tmp_path, [{"slug": SECRET, "api_base_url": "invalid"}])
    svc = FleetDiscoveryService(token=SECRET, static_targets_file=path)
    targets, source, err = svc.get_targets()
    assert (targets, source) == ((), "none")
    assert "invalid api_base_url" in err and SECRET not in err


@pytest.mark.parametrize("token_source", ["explicit", "file"])
def test_service_filters_environment_token_when_it_is_not_used_for_authentication(
    tmp_path: Path, token_source: str
) -> None:
    active_token = "different-active-token"
    path = _static(tmp_path, [{"slug": "static", "api_base_url": BASE, "workspace_id": SECRET}])
    workspace = _ws("unsafe")
    workspace["id"] = SECRET
    opener = _Opener([workspace, _ws("safe")])
    svc = FleetDiscoveryService(
        coder_url=BASE,
        token=active_token if token_source == "explicit" else "",
        token_file=_tokfile(tmp_path, active_token.encode()) if token_source == "file" else None,
        env={"CODER_API_TOKEN": SECRET},
        static_targets_file=path,
        opener=opener,
    )
    targets, source, err = svc.get_targets()
    assert "credential material" in err and SECRET not in err
    assert [target.slug for target in targets] == ["safe"] and source == "coder"
    assert opener.requests[-1].get_header("Coder-session-token") == active_token


def test_service_scrubs_both_tokens_before_truncating_coder_error() -> None:
    env_token = "inactive-environment-credential-" * 15
    svc = FleetDiscoveryService(
        coder_url=BASE,
        token=SECRET,
        env={"CODER_API_TOKEN": env_token},
        opener=_Opener(exc=OSError(f"{SECRET}: {env_token}")),
    )
    assert svc.get_targets() == ((), "none", "OSError: [REDACTED]: [REDACTED]")


@pytest.mark.parametrize("source", ["environment", "file"])
@pytest.mark.parametrize("rotation_time", [5, 11])
def test_service_resolves_rotated_and_removed_token(
    tmp_path: Path, source: str, rotation_time: int
) -> None:
    rotated = "newly-rotated-token"
    env = {"CODER_API_TOKEN": SECRET} if source == "environment" else {}
    token_file = _tokfile(tmp_path, SECRET.encode()) if source == "file" else None
    path = _static(tmp_path, [{"slug": "static", "api_base_url": BASE, "workspace_id": rotated}])
    opener = _Opener([_ws("coder")])
    clock = _Clock()
    svc = FleetDiscoveryService(
        coder_url=BASE,
        env=env,
        token_file=token_file,
        static_targets_file=path,
        cache_ttl_s=10,
        opener=opener,
        clock=clock,
    )
    assert svc.get_token() == SECRET
    assert svc.get_targets()[1:] == ("hybrid", "")
    if token_file is None:
        env["CODER_API_TOKEN"] = rotated
    else:
        token_file.write_text(rotated)
    clock.now = rotation_time
    assert svc.get_token() == rotated
    targets, discovery_source, err = svc.get_targets()
    assert [target.slug for target in targets] == ["coder"] and discovery_source == "coder"
    assert "credential material" in err and rotated not in err
    assert [req.get_header("Coder-session-token") for req in opener.requests] == [SECRET, rotated]
    if token_file is None:
        env.clear()
    else:
        token_file.unlink()
    _static(tmp_path, [{"slug": "static", "api_base_url": BASE}])
    clock.now = rotation_time + 1
    assert svc.get_token() == ""
    if token_file is None:
        assert svc.get_targets()[1] == "static"
    else:
        assert svc.get_targets() == ((), "none", "cannot open coder token file")
    assert len(opener.requests) == 2


def test_service_invalidates_cache_when_inactive_environment_token_changes(tmp_path: Path) -> None:
    rotated = "rotated-environment-token"
    env = {"CODER_API_TOKEN": "initial-environment-token"}
    path = _static(tmp_path, [{"slug": "static", "api_base_url": BASE, "workspace_id": rotated}])
    opener = _Opener(exc=OSError(rotated))
    svc = FleetDiscoveryService(
        coder_url=BASE,
        token=SECRET,
        env=env,
        static_targets_file=path,
        opener=opener,
        clock=_Clock(),
    )
    targets, source, err = svc.get_targets()
    assert [target.slug for target in targets] == ["static"]
    assert source == "static" and err == f"OSError: {rotated}"

    env["CODER_API_TOKEN"] = rotated
    targets, source, err = svc.get_targets()
    assert (targets, source) == ((), "none")
    assert "OSError: [REDACTED]" in err and rotated not in err
    assert [req.get_header("Coder-session-token") for req in opener.requests] == [SECRET, SECRET]


def test_service_discards_refresh_if_token_rotates_in_flight() -> None:
    rotated = "token-rotated-during-discovery"
    env = {"CODER_API_TOKEN": SECRET}
    workspace = _ws("unsafe")
    workspace["id"] = rotated
    opener = _Opener([workspace, _ws("safe")])

    def rotate_during_request(req: urllib.request.Request, timeout: float) -> _Resp:
        env["CODER_API_TOKEN"] = rotated
        return opener(req, timeout)

    svc = FleetDiscoveryService(coder_url=BASE, env=env, opener=rotate_during_request)
    assert svc.get_targets() == ((), "none", "coder credentials changed during discovery")
    targets, source, err = svc.get_targets()
    assert [target.slug for target in targets] == ["safe"] and source == "coder"
    assert "credential material" in err and rotated not in err
    assert [req.get_header("Coder-session-token") for req in opener.requests] == [SECRET, rotated]


def test_invalid_name_error_does_not_leak_token_prefix() -> None:
    tok = "T" * 75
    ws = _ws("a")
    ws["name"] = tok
    targets, err = discover_coder_workspaces(BASE, tok, opener=_Opener([ws]))
    assert targets == () and "T" * 8 not in err and "#0" in err


def test_agent_selection_prefers_connected_ready() -> None:
    ws = _ws("a")
    ws["latest_build"]["resources"] = [
        {
            "agents": [
                {"name": "down", "status": "disconnected", "lifecycle_state": "ready"},
                {"name": "boot", "status": "connected", "lifecycle_state": "starting"},
                {"name": "good", "status": "connected", "lifecycle_state": "ready"},
            ]
        }
    ]
    targets, _ = discover_coder_workspaces(BASE, SECRET, opener=_Opener([ws]))
    assert targets[0].agent_name == "good"
    assert ".good/" in targets[0].app_url


@pytest.mark.parametrize("value", ["\tabc", "abc\n", "ab\x80c", "abc\r"])
def test_env_token_rejects_raw_control(value: str) -> None:
    tok, err = load_coder_token({"CODER_API_TOKEN": value})
    assert tok == "" and err


def test_token_file_allows_single_trailing_newline(tmp_path: Path) -> None:
    assert load_coder_token(token_file=_tokfile(tmp_path, b"abc\n")) == ("abc", "")
    assert load_coder_token(token_file=_tokfile(tmp_path, b"abc\n\n"))[0] == ""
    assert load_coder_token(token_file=_tokfile(tmp_path, b"\tabc\n"))[0] == ""


def test_url_rejects_empty_query_or_fragment() -> None:
    assert normalize_coder_url("https://example.test/#") == ""
    assert normalize_coder_url("https://example.test/?") == ""


def test_nul_paths_do_not_raise(tmp_path: Path) -> None:
    assert load_static_fleet_targets(Path(str(tmp_path / "a") + "\0b"))[1]
    assert load_coder_token(token_file=Path(str(tmp_path / "a") + "\0b"))[1]
