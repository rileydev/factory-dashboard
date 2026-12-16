"""Coder workspace discovery, static fleet targets, and a 0600 token loader."""

from __future__ import annotations

import json
import os
import re
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from factory_dashboard.models import FleetTarget, validate_workspace_slug
from factory_dashboard.telemetry import scrub_secret

type _DiscoveryResult = tuple[tuple[FleetTarget, ...], str, str]
type _CredentialState = tuple[tuple[str, str], str]

RESERVED_SLUGS = frozenset({"overview", "events"})
TOKEN_MODE_ERROR = "coder token file must be mode 0600 or stricter"
_CREDENTIALS_CHANGED_ERROR = "coder credentials changed during discovery"
_MAX_TOKEN_BYTES = 4096
_MAX_BODY_BYTES = 5_000_000
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_AGENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_HOST_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_AUTHORITY_RE = re.compile(
    rf"(?:{_HOST_LABEL}(?:\.{_HOST_LABEL})*\.?|\[[0-9A-Fa-f:.]+(?:%25[A-Za-z0-9_.~-]+)?\])"
    r"(?::[0-9]+)?"
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so the session token is never forwarded."""

    def redirect_request(  # type: ignore[override]
        self,
        req: Any,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Any:
        raise urllib.error.HTTPError(req.full_url, 302, "redirects refused", headers, fp)


def _has_control(text: str) -> bool:
    return any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in text)


def _clean_token(raw: str) -> tuple[str, str]:
    """Validate the raw value (no pre-strip); only plain spaces are trimmed."""
    if "\n" in raw or "\r" in raw:
        return "", "coder token must be a single line"
    if _has_control(raw):
        return "", "coder token contains control characters"
    token = raw.strip(" ")
    if not token:
        return "", "coder token is empty"
    return token, ""


def _read_token_file(path: Path) -> tuple[str, str]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (OSError, ValueError):
        return "", "cannot open coder token file"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return "", "coder token file must be a regular file"
        if (st.st_mode & 0o077) != 0:
            return "", TOKEN_MODE_ERROR
        data = os.read(fd, _MAX_TOKEN_BYTES + 1)
    except OSError:
        return "", "cannot read coder token file"
    finally:
        os.close(fd)
    if len(data) > _MAX_TOKEN_BYTES:
        return "", "coder token file too large"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return "", "coder token file is not valid UTF-8"
    # A single trailing line ending is permitted in the file.
    if text.endswith("\r\n"):
        text = text[:-2]
    elif text.endswith("\n"):
        text = text[:-1]
    return _clean_token(text)


def _environment_token(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    return source.get("CODER_API_TOKEN", "")


def load_coder_token(
    env: Mapping[str, str] | None = None, token_file: Path | None = None
) -> tuple[str, str]:
    """Return ``(token, error)``; the error never contains the token."""
    if token_file is not None:
        return _read_token_file(Path(token_file))
    raw = _environment_token(env)
    if not raw:
        return "", "CODER_API_TOKEN is not set"
    return _clean_token(raw)


def normalize_coder_url(raw: str) -> str:
    """Return a normalized http(s) base URL, or ``""`` when invalid."""
    if not isinstance(raw, str):
        return ""
    if _has_control(raw) or any(ch.isspace() for ch in raw) or "?" in raw or "#" in raw:
        return ""
    try:
        parts = urllib.parse.urlsplit(raw)
        _ = parts.port
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not _AUTHORITY_RE.fullmatch(parts.netloc):
        return ""
    return raw.rstrip("/")


def build_coder_app_url(
    coder_url: str,
    owner: str,
    workspace_name: str,
    *,
    agent_name: str = "main",
    app_slug: str = "factory-dashboard",
) -> str:
    base = normalize_coder_url(coder_url)
    if not base:
        raise ValueError("invalid coder url")
    if not isinstance(owner, str) or _NAME_RE.fullmatch(owner) is None:
        raise ValueError("invalid coder owner")
    try:
        workspace_name = validate_workspace_slug(workspace_name)
    except ValueError:
        workspace_name = ""
    if not workspace_name:
        raise ValueError("invalid workspace name")
    if not isinstance(agent_name, str) or _AGENT_RE.fullmatch(agent_name) is None:
        raise ValueError("invalid agent name")
    if not isinstance(app_slug, str) or _AGENT_RE.fullmatch(app_slug) is None:
        raise ValueError("invalid app slug")
    return f"{base}/@{owner}/{workspace_name}.{agent_name}/apps/{app_slug}"


def _primary_agent(workspace: Mapping[str, Any]) -> str:
    """Prefer a connected+ready agent; else first validly named agent; else main."""
    first_valid = ""
    build = workspace.get("latest_build")
    if isinstance(build, Mapping):
        resources = build.get("resources")
        if isinstance(resources, list):
            for resource in resources:
                agents = resource.get("agents") if isinstance(resource, Mapping) else None
                if not isinstance(agents, list):
                    continue
                for agent in agents:
                    if not isinstance(agent, Mapping):
                        continue
                    name = agent.get("name")
                    if not (isinstance(name, str) and _AGENT_RE.fullmatch(name)):
                        continue
                    first_valid = first_valid or name
                    state = agent.get("status")
                    life = agent.get("lifecycle_state")
                    if state is not None and state != "connected":
                        continue
                    if life is not None and life != "ready":
                        continue
                    return name
    return first_valid or "main"


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _leaks_token(target: FleetTarget, tokens: tuple[str, ...]) -> bool:
    return any(
        token in value or scrub_secret(value, token) != value
        for value in target.to_dict().values()
        if isinstance(value, str)
        for token in tokens
        if token
    )


def _scrub_error(error: str, tokens: tuple[str, ...]) -> str:
    for token in sorted(tokens, key=len, reverse=True):
        error = scrub_secret(error, token)
    return error[:300]


def discover_coder_workspaces(
    coder_url: str,
    token: str,
    *,
    query: str = "",
    app_slug: str = "factory-dashboard",
    include_non_running: bool = True,
    opener: Callable[..., Any] | None = None,
    timeout_s: float = 5.0,
) -> tuple[tuple[FleetTarget, ...], str]:
    env_token = _environment_token().strip(" ")
    tokens = (token, env_token)
    result = _discover_coder_workspaces(
        coder_url,
        token,
        tokens=tokens,
        query=query,
        app_slug=app_slug,
        include_non_running=include_non_running,
        opener=opener,
        timeout_s=timeout_s,
    )
    current_env_token = _environment_token().strip(" ")
    if current_env_token != env_token:
        return (), _scrub_error(_CREDENTIALS_CHANGED_ERROR, (*tokens, current_env_token))
    return result


def _discover_coder_workspaces(
    coder_url: str,
    token: str,
    *,
    tokens: tuple[str, ...],
    query: str,
    app_slug: str,
    include_non_running: bool,
    opener: Callable[..., Any] | None,
    timeout_s: float,
) -> tuple[tuple[FleetTarget, ...], str]:
    base = normalize_coder_url(coder_url)
    if not base:
        return (), _scrub_error("invalid coder url", tokens)
    url = f"{base}/api/v2/workspaces"
    if query:
        url += "?" + urllib.parse.urlencode({"q": query})
    try:
        request = urllib.request.Request(url, method="GET")
        request.add_header("Accept", "application/json")
        request.add_unredirected_header("Coder-Session-Token", token)
        open_fn = opener or urllib.request.build_opener(_NoRedirectHandler).open
        with open_fn(request, timeout=timeout_s) as response:
            body = response.read(_MAX_BODY_BYTES + 1)
        if len(body) > _MAX_BODY_BYTES:
            raise ValueError("response too large")
        payload = json.loads(body)
    except Exception as exc:  # noqa: BLE001 - boundary: never raise, never leak
        return (), _scrub_error(f"{type(exc).__name__}: {exc}", tokens)

    items = payload.get("workspaces") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return (), _scrub_error("unexpected coder response shape", tokens)

    entries: list[dict[str, str]] = []
    notes: list[str] = []
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            continue
        name = _str(item.get("name"))
        owner = _str(item.get("owner_name"))
        build = item.get("latest_build")
        status = _str(build.get("status")) if isinstance(build, Mapping) else ""
        try:
            validate_workspace_slug(name)
        except ValueError:
            notes.append(f"skipped entry #{index}: invalid workspace name")
            continue
        if _NAME_RE.fullmatch(owner) is None:
            notes.append(f"skipped entry #{index}: invalid owner")
            continue
        entries.append(
            {
                "id": _str(item.get("id")),
                "name": name,
                "owner": owner,
                "status": status or "unknown",
                "agent": _primary_agent(item),
            }
        )

    owners_by_name: dict[str, set[str]] = {}
    for entry in entries:
        owners_by_name.setdefault(entry["name"], set()).add(entry["owner"])
    for entry in entries:
        shared = len(owners_by_name[entry["name"]]) > 1
        entry["slug"] = f"{entry['owner']}-{entry['name']}" if shared else entry["name"]
    slug_counts: dict[str, int] = {}
    for entry in entries:
        slug_counts[entry["slug"]] = slug_counts.get(entry["slug"], 0) + 1

    targets: list[FleetTarget] = []
    for entry in entries:
        slug = entry["slug"]
        if not include_non_running and entry["status"] != "running":
            continue
        reason = ""
        if slug in RESERVED_SLUGS:
            reason = "reserved slug"
        elif len(slug) > 64:
            reason = "slug too long"
        elif slug_counts[slug] > 1:
            reason = "slug collision"
        else:
            try:
                validate_workspace_slug(slug)
            except ValueError:
                reason = "invalid slug"
        if reason:
            notes.append(f"skipped {entry['name']}: {reason}")
            continue
        try:
            app_url = build_coder_app_url(
                base, entry["owner"], entry["name"], agent_name=entry["agent"], app_slug=app_slug
            )
        except ValueError:
            notes.append(f"skipped {entry['name']}: invalid app url")
            continue
        candidate = FleetTarget(
            slug=slug,
            owner=entry["owner"],
            workspace_name=entry["name"],
            workspace_id=entry["id"],
            agent_name=entry["agent"],
            status=entry["status"],
            app_url=app_url,
            api_base_url=app_url,
            source="coder",
        )
        if _leaks_token(candidate, tokens):
            notes.append("skipped coder target: credential material in target")
            continue
        targets.append(candidate)
    targets.sort(key=lambda t: t.slug)
    error = _scrub_error("; ".join(notes), tokens)
    return tuple(targets), error


def load_static_fleet_targets(path: Path) -> tuple[tuple[FleetTarget, ...], str]:
    """Load static targets from a JSON file; never raises."""
    env_token = _environment_token().strip(" ")
    tokens = (env_token,)
    targets, error = _load_static_fleet_targets(path, tokens)
    current_env_token = _environment_token().strip(" ")
    if current_env_token != env_token:
        return (), _scrub_error(_CREDENTIALS_CHANGED_ERROR, (*tokens, current_env_token))
    return targets, _scrub_error(error, tokens)


def _load_static_fleet_targets(
    path: Path, tokens: tuple[str, ...]
) -> tuple[tuple[FleetTarget, ...], str]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (OSError, ValueError):
        return (), "cannot open static targets file"
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return (), "static targets file must be a regular file"
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_BODY_BYTES:
                return (), "static targets file too large"
            chunks.append(chunk)
    except OSError:
        return (), "cannot read static targets file"
    finally:
        os.close(fd)
    try:
        payload = json.loads(b"".join(chunks).decode("utf-8"))
    except (ValueError, RecursionError):
        return (), "static targets file is not valid JSON"
    items = payload.get("targets") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return (), "static targets must be a list or {'targets': [...]}"

    targets: list[FleetTarget] = []
    notes: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            return (), f"static target #{index} must be an object"
        slug = _str(item.get("slug"))
        try:
            validate_workspace_slug(slug)
        except ValueError:
            return (), f"static target #{index}: invalid slug"
        if slug in RESERVED_SLUGS:
            return (), f"static target #{index}: reserved slug"
        if slug in seen:
            return (), f"static target #{index}: duplicate slug"
        seen.add(slug)
        api_base = normalize_coder_url(_str(item.get("api_base_url")))
        if not api_base:
            return (), f"static target #{index}: invalid api_base_url"
        raw_app = _str(item.get("app_url"))
        app_url = normalize_coder_url(raw_app) if raw_app else api_base
        if not app_url:
            return (), f"static target #{index}: invalid app_url"
        candidate = FleetTarget(
            slug=slug,
            owner=_str(item.get("owner")),
            workspace_name=_str(item.get("workspace_name")) or slug,
            workspace_id=_str(item.get("workspace_id")),
            agent_name=_str(item.get("agent_name")) or "main",
            status=_str(item.get("status")) or "running",
            app_url=app_url,
            api_base_url=api_base,
            repo_slug=_str(item.get("repo_slug")),
            source="static",
        )
        if _leaks_token(candidate, tokens):
            notes.append(f"static target #{index} skipped: credential material in target")
            continue
        targets.append(candidate)
    targets.sort(key=lambda t: t.slug)
    return tuple(targets), "; ".join(notes)


class FleetDiscoveryService:
    """TTL-cached combination of Coder-discovered and static fleet targets."""

    def __init__(
        self,
        *,
        coder_url: str = "",
        token: str = "",
        token_file: Path | None = None,
        query: str = "",
        app_slug: str = "factory-dashboard",
        static_targets_file: Path | None = None,
        cache_ttl_s: float = 10.0,
        timeout_s: float = 5.0,
        env: Mapping[str, str] | None = None,
        opener: Callable[..., Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._coder_url = coder_url
        self._explicit_token = token
        self._token_file = token_file
        self._query = query
        self._app_slug = app_slug
        self._static_file = static_targets_file
        self._ttl = cache_ttl_s
        self._timeout = timeout_s
        self._env = env
        self._opener = opener
        self._clock = clock or time.monotonic
        self._cached: tuple[float, _CredentialState, _DiscoveryResult] | None = None

    def get_token(self) -> str:
        """Internal only; never serialize."""
        return self._explicit_token or load_coder_token(self._env, self._token_file)[0]

    def _resolve_credentials(self) -> _CredentialState:
        token = self._explicit_token
        token_error = ""
        if not token and (self._coder_url or self._static_file is not None):
            token, token_error = load_coder_token(self._env, self._token_file)
        return (token, _environment_token(self._env).strip(" ")), token_error

    def _refresh(self, tokens: tuple[str, str], token_error: str) -> _DiscoveryResult:
        # Static target fields can contain the credential from a configured token file.
        if self._token_file is not None and token_error:
            return (), "none", _scrub_error(token_error, tokens)

        errors: list[str] = []
        coder: tuple[FleetTarget, ...] = ()
        static: tuple[FleetTarget, ...] = ()
        token = tokens[0]
        if self._coder_url:
            if token:
                coder, err = _discover_coder_workspaces(
                    self._coder_url,
                    token,
                    tokens=tokens,
                    query=self._query,
                    app_slug=self._app_slug,
                    include_non_running=True,
                    opener=self._opener,
                    timeout_s=self._timeout,
                )
                if err:
                    errors.append(err)
            else:
                errors.append(token_error)
        if self._static_file is not None:
            static, err = _load_static_fleet_targets(self._static_file, tokens)
            if err:
                errors.append(err)
        merged = {t.slug: t for t in coder}
        merged.update({t.slug: t for t in static})
        targets = tuple(merged[slug] for slug in sorted(merged))
        if coder and static:
            source = "hybrid"
        elif coder:
            source = "coder"
        elif static:
            source = "static"
        else:
            source = "none"
        error = _scrub_error("; ".join(errors), tokens)
        return targets, source, error

    def get_targets(self) -> tuple[tuple[FleetTarget, ...], str, str]:
        now = self._clock()
        credentials = self._resolve_credentials()
        cached = self._cached
        if cached is not None:
            cached_at, cached_credentials, cached_result = cached
            if now - cached_at < self._ttl and credentials == cached_credentials:
                return cached_result

        tokens, token_error = credentials
        result = self._refresh(tokens, token_error)
        current_credentials = self._resolve_credentials()
        if current_credentials != credentials:
            current_tokens, _ = current_credentials
            error = _scrub_error(_CREDENTIALS_CHANGED_ERROR, (*tokens, *current_tokens))
            return (), "none", error
        self._cached = now, credentials, result
        return result

    def get_target_map(self) -> dict[str, FleetTarget]:
        return {t.slug: t for t in self.get_targets()[0]}
