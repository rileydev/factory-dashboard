"""Shared, read-only GitHub REST collection for the fleet host."""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import time
from collections.abc import Callable, Iterable, Iterator
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from email.message import Message
from http.client import HTTPException
from itertools import islice
from pathlib import Path
from threading import Event, Lock
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from factory_dashboard.analytics import _parse_ts
from factory_dashboard.telemetry import scrub_secret

GITHUB_API_ORIGIN = "https://api.github.com"
POLL_INTERVAL_S = 300
# Outcomes use a rolling 30-day window. Keep extra evidence for boundary joins.
_HISTORY_WINDOW = timedelta(days=35)
_PENDING_CHECK_WINDOW = timedelta(days=1)
_PENDING_CHECKS_PER_POLL = 20
_HISTORICAL_CHECK_INTERVAL = timedelta(days=1)
_PAGE_SIZE = 100
_ACTION_RUN_PAGE_LIMIT = 10  # GitHub caps filtered workflow-run lists at 1,000.
_RELEASE_DEPLOYMENT_PAGE_LIMIT = 3
_OUTCOME_EVENT_LIMIT = 40
_OUTCOME_COMMIT_PAGE_LIMIT = 3
_OPEN_PR_PAGE_LIMIT = 3
_PR_COMMIT_PAGE_LIMIT = 3  # GitHub returns at most 250 PR commits.
_PR_FILE_PAGE_LIMIT = 30  # GitHub returns at most 3,000 PR files.
_MAX_TOKEN_BYTES = 4096
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_REPO_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]*/[a-zA-Z0-9._-]+")
_SHA_RE = re.compile(r"[0-9a-f]{7,64}", re.IGNORECASE)
_TOKEN_RE = re.compile(rb"[a-zA-Z0-9._~+/-]+=*")
_NEXT_LINK_RE = re.compile(r'<([^<>]+)>\s*;\s*rel\s*=\s*(?:"next"|next)(?=\s*(?:[,;]|$))')
_BOT_MARK_RE = re.compile(
    r"<!--\s*(?:gc-bot:v1(?:[ \t]+[^<>\r\n]*?)?|gc-visual-evidence)\s*-->|"
    r"^[ \t]*(?:###[ \t]*(?:(?:`R_lean` Feedback|R_lean Feedback|Draft Polish Pass)\b|"
    r"`(?:EXTERNAL_BLOCKER|NEEDS_OWNER)`(?=[ \t]|$))|"
    r"Draft polish pass(?:.*zero diff| \d+/\d+ failed:)|Gas City shepherd\b)",
    re.IGNORECASE | re.MULTILINE,
)
_TRAILER_RE = re.compile(r"([a-zA-Z0-9-]+):[ \t]*(.*)")
_LOG = logging.getLogger(__name__)

type GitHubRecord = dict[str, Any]


class GitHubCollectionError(RuntimeError):
    """A collection failure with a credential-free message."""


class GitHubRateLimited(GitHubCollectionError):
    """The collector is waiting for the rate-limit budget to recover."""


class _GitHubHTTPError(GitHubCollectionError):
    def __init__(self, status: int) -> None:
        super().__init__(f"GitHub API returned HTTP {status}")
        self.status = status


class _CollectionStopped(Exception):
    """The fleet service shut down during a poll."""


def load_github_token(path: Path) -> str:
    """Read a single bearer token from a private, regular file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            mode = os.fstat(fd).st_mode
            if not stat.S_ISREG(mode) or mode & 0o077:
                raise GitHubCollectionError("GitHub token file must be a private regular file")
            with open(fd, "rb", closefd=False) as stream:
                raw = stream.read(_MAX_TOKEN_BYTES + 1)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        pass
    else:
        token = raw.strip()
        if len(raw) <= _MAX_TOKEN_BYTES and _TOKEN_RE.fullmatch(token):
            return token.decode("ascii")
        raise GitHubCollectionError("Invalid GitHub token file contents")
    raise GitHubCollectionError("Could not read GitHub token file")


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl) -> None:
        return None


@dataclass(frozen=True)
class GitHubComment:
    data: GitHubRecord
    is_bot: bool


@dataclass(frozen=True)
class GitHubCommit:
    data: GitHubRecord
    actor: str | None
    stage: str | None
    verification: GitHubRecord

    @property
    def is_factory(self) -> bool:
        return self.actor == "factory-drain"


@dataclass(frozen=True)
class GitHubPullRequest:
    number: int
    created_at: str
    updated_at: str
    closed_at: str
    merged_at: str | None
    head_ref_name: str
    head_sha: str
    merge_commit_sha: str
    merged_by: str | None
    additions: int | None
    deletions: int | None
    changed_files: int | None
    data: GitHubRecord
    timeline: tuple[GitHubRecord, ...]
    comments: tuple[GitHubComment, ...]
    commits: tuple[GitHubCommit, ...]
    files: tuple[GitHubRecord, ...]
    incomplete_sections: tuple[str, ...] = ()

    @property
    def human_comments(self) -> tuple[GitHubComment, ...]:
        return tuple(comment for comment in self.comments if not comment.is_bot)


@dataclass(frozen=True)
class GitHubActionRun:
    data: GitHubRecord
    jobs: tuple[GitHubRecord, ...]


@dataclass(frozen=True)
class GitHubRepoSnapshot:
    repo_slug: str
    pull_requests: tuple[GitHubPullRequest, ...]
    action_runs: tuple[GitHubActionRun, ...]
    check_runs: dict[str, tuple[GitHubRecord, ...]]
    releases: tuple[GitHubRecord, ...]
    deployments: tuple[GitHubRecord, ...]
    unavailable_check_refs: tuple[str, ...] = ()
    incomplete_sections: tuple[str, ...] = ()
    open_pull_requests: tuple[GitHubPullRequest, ...] | None = None
    deployments_present: bool | None = None
    action_runs_since: datetime | None = None

    @property
    def socket_security_checks(self) -> dict[str, tuple[GitHubRecord, ...]]:
        return {
            sha: tuple(c for c in checks if _record(c.get("app")).get("slug") == "socket-security")
            for sha, checks in self.check_runs.items()
        }


@dataclass(frozen=True)
class GitHubRateLimit:
    remaining: int | None = None
    reset_at: int | None = None
    retry_at: float = 0.0


@dataclass(frozen=True)
class _Page:
    etag: str
    data: Any
    has_next: bool


@dataclass(frozen=True)
class _CheckObservation:
    source_updated_at: datetime
    checked_at: datetime
    runs: tuple[GitHubRecord, ...] | None


def _record(value: Any) -> GitHubRecord:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _outcome_time(record: GitHubRecord, *, deployments: bool) -> datetime | None:
    if not deployments:
        if record.get("draft") or record.get("prerelease"):
            return None
        return _parse_ts(_text(record.get("published_at")))
    if record.get("transient_environment") is True:
        return None
    statuses = record.get("statuses", ())
    return min(
        (
            at
            for value in (statuses if isinstance(statuses, (list, tuple)) else ())
            if (status := _record(value)).get("state") == "success"
            if (at := _parse_ts(_text(status.get("created_at")))) is not None
        ),
        default=None,
    )


def _int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _header_int(headers: Message, name: str) -> int | None:
    value = headers.get(name, "")
    return int(value) if value.isascii() and value.isdecimal() and len(value) <= 16 else None


def _repo_slug(value: str) -> str:
    if not _REPO_RE.fullmatch(value) or value.endswith(("/.", "/..")):
        raise GitHubCollectionError("Invalid GitHub repository slug")
    return value.lower()


def _comment(record: GitHubRecord) -> GitHubComment:
    user = _record(record.get("user"))
    is_bot = (
        _text(user.get("type")).strip().lower() == "bot"
        or _text(user.get("login")).strip().lower().endswith("[bot]")
        or bool(_BOT_MARK_RE.search(_text(record.get("body"))))
    )
    return GitHubComment(record, is_bot)


def _commit(record: GitHubRecord) -> GitHubCommit:
    commit = _record(record.get("commit"))
    # Git trailers belong to the last paragraph. Prose and quoted examples elsewhere
    # in the message cannot attest a commit.
    lines = _text(commit.get("message")).strip("\r\n").splitlines()
    start = max((i + 1 for i, line in enumerate(lines) if not line.strip()), default=0)
    trailers: dict[str, list[str]] = {}
    if start:
        key = ""
        for line in lines[start:]:
            if match := _TRAILER_RE.fullmatch(line):
                key = match[1].lower()
                trailers.setdefault(key, []).append(match[2].strip())
            elif key and line.startswith((" ", "\t")):
                trailers[key][-1] += "\n" + line.strip()
            else:
                trailers.clear()
                break
    actor = trailers.get("x-gc-actor", [])
    stage = trailers.get("x-gc-stage", [])
    return GitHubCommit(
        record,
        actor[0] if len(actor) == 1 else None,
        stage[0] if len(stage) == 1 else None,
        _record(commit.get("verification")),
    )


class FleetGitHubCollector:
    """Keep one conditional-request cache and one rate budget for the fleet."""

    def __init__(
        self,
        token_file: Path,
        *,
        timeout: float = 5.0,
        opener: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.time,
        enrich_deployment_statuses: bool = False,
        collect_outcome_evidence: bool = False,
    ) -> None:
        self._token = load_github_token(token_file)
        self._timeout = timeout
        self._open = opener or build_opener(ProxyHandler({}), _NoRedirectHandler()).open
        self._clock = clock
        self._enrich_deployment_statuses = enrich_deployment_statuses
        self._collect_outcome_evidence = collect_outcome_evidence
        self._pages: dict[str, _Page] = {}
        self._requested_pages: set[str] = set()
        self._reused_paths: set[str] = set()
        self._checks: dict[str, dict[str, _CheckObservation]] = {}
        self._snapshots: dict[str, GitHubRepoSnapshot] = {}
        self._collection_lock = Lock()
        self._collection_stop: Event | None = None
        self._snapshot_lock = Lock()
        self.rate_limit = GitHubRateLimit()

    def _scrub(self, value: Any) -> Any:
        if isinstance(value, str):
            return scrub_secret(value, self._token)
        if isinstance(value, list):
            return [self._scrub(item) for item in value]
        if isinstance(value, dict):
            return {self._scrub(key): self._scrub(item) for key, item in value.items()}
        return value

    def _update_rate_limit(self, headers: Message, status: int) -> None:
        old = self.rate_limit
        remaining = _header_int(headers, "X-RateLimit-Remaining")
        reset = _header_int(headers, "X-RateLimit-Reset")
        retry_after = _header_int(headers, "Retry-After")
        now = self._clock()
        expired = (old.reset_at is not None and old.reset_at <= now) or (
            old.remaining == 0 and 0 < old.retry_at <= now
        )
        if remaining is None and not expired:
            remaining = old.remaining
        if reset is None and old.reset_at is not None and old.reset_at > now:
            reset = old.reset_at
        retry_at = 0.0
        if remaining == 0:
            retry_at = reset if reset is not None and reset > now else now + 60
        if status == 429 or (status == 403 and retry_after is not None):
            retry_at = max(retry_at, now + (retry_after or 60))
        self.rate_limit = GitHubRateLimit(remaining, reset, retry_at)

    def _has_next(self, link: str, path: str, page: int) -> bool:
        match = _NEXT_LINK_RE.search(link)
        if match is None:
            return False
        try:
            url = urlsplit(match[1])
        except ValueError:
            url = None
        endpoint = path.split("/", 4)[-1]
        # GitHub can use its numeric repository route in Link headers. Retain the
        # requested route and filters, using only the expected next page number.
        if (
            url is None
            or (url.scheme, url.netloc) != ("https", "api.github.com")
            or (
                url.path != path
                and not re.fullmatch(rf"/repositories/\d+/{re.escape(endpoint)}", url.path)
            )
            or url.fragment
            or parse_qs(url.query).get("page") != [str(page + 1)]
        ):
            raise GitHubCollectionError("Invalid GitHub pagination link")
        return True

    def _get_page(self, path: str, page: int, params: dict[str, str]) -> _Page:
        if self._collection_stop is not None and self._collection_stop.is_set():
            raise _CollectionStopped
        url = f"{GITHUB_API_ORIGIN}{path}?{urlencode(dict(params, per_page=_PAGE_SIZE, page=page))}"
        if scrub_secret(url, self._token) != url:
            raise GitHubCollectionError("Credential material in GitHub request URL")
        cached = self._pages.get(url)
        if self._clock() < self.rate_limit.retry_at:
            raise GitHubRateLimited("GitHub rate limit reached")
        req = Request(
            url,
            method="GET",
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "factory-dashboard",
            },
        )
        req.add_unredirected_header("Authorization", f"Bearer {self._token}")
        if cached is not None and cached.etag:
            req.add_header("If-None-Match", cached.etag)

        response: Any
        try:
            try:
                response = self._open(req, timeout=self._timeout)
            except HTTPError as exc:
                response = exc
            with response:
                status = response.getcode()
                headers = response.headers
                self._update_rate_limit(headers, status)
                if status == 304:
                    if cached is None or not cached.etag:
                        raise GitHubCollectionError("GitHub returned 304 without a cached page")
                    if link := headers.get("Link"):
                        cached = replace(cached, has_next=self._has_next(link, path, page))
                        self._pages[url] = cached
                    self._requested_pages.add(url)
                    return cached
                if status == 403 and not self.rate_limit.retry_at:
                    # Secondary limits may omit Retry-After and report primary budget.
                    body = response.read(4096).lower()
                    if b"rate limit" in body:
                        self.rate_limit = replace(self.rate_limit, retry_at=self._clock() + 60)
                if status in (403, 429) and self.rate_limit.retry_at:
                    raise GitHubRateLimited("GitHub rate limit reached")
                if status != 200:
                    raise _GitHubHTTPError(status)
                body = response.read(_MAX_RESPONSE_BYTES + 1)
                if len(body) > _MAX_RESPONSE_BYTES:
                    raise GitHubCollectionError("GitHub response exceeds the size limit")
                etag = headers.get("ETag", "")
                if etag != scrub_secret(etag, self._token):
                    etag = ""
                result = _Page(
                    etag,
                    self._scrub(json.loads(body)),
                    self._has_next(headers.get("Link", ""), path, page),
                )
        except (OSError, HTTPException):
            error = "GitHub API request failed"
        except (ValueError, RecursionError):
            error = "Invalid GitHub API response"
        else:
            self._pages[url] = result
            self._requested_pages.add(url)
            return result
        raise GitHubCollectionError(error)

    def _list_pages(
        self, path: str, params: dict[str, str], *, wrapper: str = ""
    ) -> Iterator[tuple[list[GitHubRecord], bool]]:
        page = 1
        while True:
            result = self._get_page(path, page, params)
            data = _record(result.data).get(wrapper) if wrapper else result.data
            if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
                raise GitHubCollectionError("Invalid GitHub collection response")
            # A page that was exactly full can get a successor while its body
            # (and possibly its ETag) stays unchanged.
            more = result.has_next or len(data) >= _PAGE_SIZE
            yield data, more
            if not more:
                return
            page += 1

    def _iter_list(
        self,
        path: str,
        params: dict[str, str],
        *,
        wrapper: str = "",
        page_limit: int | None = None,
    ) -> Iterator[GitHubRecord]:
        for data, _ in islice(self._list_pages(path, params, wrapper=wrapper), page_limit):
            yield from data

    def _list(
        self, path: str, *, wrapper: str = "", page_limit: int | None = None, **params: str
    ) -> tuple[GitHubRecord, ...]:
        return tuple(self._iter_list(path, params, wrapper=wrapper, page_limit=page_limit))

    def _recent_history(
        self, path: str, cutoff: datetime, *, timestamp_field: str, include_older: bool = False
    ) -> tuple[tuple[GitHubRecord, ...], bool, bool]:
        records: list[GitHubRecord] = []
        more = present = False
        # A release may be published long after it was created. Check each
        # record's timestamp and bound requests independently of date order.
        for page, has_next in islice(self._list_pages(path, {}), _RELEASE_DEPLOYMENT_PAGE_LIMIT):
            more = has_next
            present |= bool(page)
            for item in page:
                timestamp = _parse_ts(
                    _text(item.get(timestamp_field)) or _text(item.get("created_at"))
                )
                if include_older or timestamp is None or timestamp >= cutoff:
                    records.append(item)
        return tuple(records), more, present

    def _deployment_status_history(
        self, root: str, records: tuple[GitHubRecord, ...], cutoff: datetime
    ) -> tuple[tuple[GitHubRecord, ...], bool]:
        enriched = []
        incomplete = False
        requests = 0
        boundaries: set[str] = set()
        ordered = sorted(
            records,
            key=lambda record: (
                _parse_ts(_text(record.get("created_at"))) or datetime.max.replace(tzinfo=UTC)
            ),
            reverse=True,
        )
        for record in ordered:
            item = dict(record)
            created = _parse_ts(_text(item.get("created_at")))
            recent = created is None or created >= cutoff
            if recent:
                enriched.append(item)
            if item.get("transient_environment") is True:
                continue
            environment = _text(item.get("environment"))
            # An older deployment may have succeeded recently. Look back to
            # the first pre-window success in each environment for comparison.
            if not recent and environment in boundaries:
                continue
            if requests >= _OUTCOME_EVENT_LIMIT or not (deployment_id := _int(item.get("id"))):
                incomplete = True
                continue
            requests += 1
            try:
                pages = self._list_pages(f"{root}/deployments/{deployment_id}/statuses", {})
                statuses = []
                more = False
                for page, has_next in islice(pages, _RELEASE_DEPLOYMENT_PAGE_LIMIT):
                    more = has_next
                    statuses.extend(page)
                # A later inactive status can come from deployment rotation.
                item["statuses"] = statuses
                incomplete |= more
            except GitHubRateLimited:
                raise
            except GitHubCollectionError:
                incomplete = True
                continue
            if (success := _outcome_time(item, deployments=True)) is not None:
                if not recent:
                    enriched.append(item)
                    if success < cutoff and not more:
                        boundaries.add(environment)
            elif any(status.get("state") == "success" for status in statuses):
                incomplete = True
        return tuple(enriched), incomplete

    def _comparison_pages(
        self, root: str, base: str, ref: str
    ) -> Iterator[tuple[list[GitHubRecord], bool]]:
        comparison = f"{quote(base, safe='')}...{quote(ref, safe='')}"
        path = f"{root}/compare/{comparison}"
        expected = None
        count = 0
        for index in range(1, _OUTCOME_COMMIT_PAGE_LIMIT + 1):
            page = self._get_page(path, index, {})
            data = _record(page.data)
            commits = data.get("commits")
            total = _int(data.get("total_commits"))
            if not isinstance(commits, list) or total is None or expected not in (None, total):
                raise GitHubCollectionError("Invalid GitHub comparison response")
            expected = total
            count += len(commits)
            yield commits, page.has_next or count != expected
            if not page.has_next:
                return

    def _outcome_commits(
        self, root: str, ref: str, base: str | None, cutoff: datetime
    ) -> tuple[list[str], bool]:
        pages = (
            self._list_pages(f"{root}/commits", {"sha": ref})
            if base is None
            else self._comparison_pages(root, base, ref)
        )
        shas = []
        more = incomplete = False
        for page, has_next in islice(pages, _OUTCOME_COMMIT_PAGE_LIMIT):
            more = has_next
            for value in page:
                commit = _record(value)
                sha = _text(commit.get("sha"))
                date = _parse_ts(
                    _text(_record(_record(commit.get("commit")).get("committer")).get("date"))
                )
                if sha:
                    shas.append(sha)
                incomplete |= not sha or date is None or date < cutoff
        incomplete |= len(set(shas)) != len(shas) or (base is None and not shas)
        return shas, more or incomplete

    def _outcome_history(
        self,
        root: str,
        records: tuple[GitHubRecord, ...],
        cutoff: datetime,
        *,
        history_complete: bool,
        deployments: bool = False,
    ) -> tuple[GitHubRecord, ...]:
        items = [dict(record) for record in records]
        events = sorted(
            (at, index)
            for index, item in enumerate(items)
            if (at := _outcome_time(item, deployments=deployments)) is not None
        )
        previous: dict[str, str] = {}
        ranges = []
        for at, index in events:
            item = items[index]
            environment = _text(item.get("environment")) if deployments else ""
            ref = _text(item.get("sha" if deployments else "tag_name"))
            base = previous.get(environment)
            previous[environment] = ref
            if at >= cutoff:
                ranges.append((at, index, base, ref))

        for position, (_, index, base, ref) in enumerate(reversed(ranges)):
            item = items[index]
            item["commit_shas"] = []
            item["commit_shas_complete"] = False
            if (
                position >= _OUTCOME_EVENT_LIMIT
                or not ref
                or base == ""
                or (base is None and not history_complete)
            ):
                continue
            try:
                item["commit_shas"], gap = self._outcome_commits(root, ref, base, cutoff)
                item["commit_shas_complete"] = not gap
            except GitHubRateLimited:
                raise
            except GitHubCollectionError:
                continue
        # Keep the older delivery only as a comparison boundary.
        recent_events = {index for _, index, _, _ in ranges}
        time_field = "created_at" if deployments else "published_at"
        return tuple(
            item
            for index, item in enumerate(items)
            if (at := _parse_ts(_text(item.get(time_field)) or _text(item.get("created_at"))))
            is None
            or at >= cutoff
            or index in recent_events
        )

    def _recent_closed_prs(self, root: str, cutoff: datetime) -> Iterator[GitHubRecord]:
        params = {"state": "closed", "sort": "updated", "direction": "desc"}
        for pr in self._iter_list(f"{root}/pulls", params):
            updated = _parse_ts(_text(pr.get("updated_at")))
            if updated is not None and updated < cutoff:
                break
            closed = _parse_ts(_text(pr.get("closed_at")))
            if closed is None or closed >= cutoff:
                yield pr

    def _pull_request(
        self, root: str, summary: GitHubRecord, previous: dict[int, GitHubPullRequest]
    ) -> GitHubPullRequest:
        number = _int(summary.get("number"))
        if not number:
            raise GitHubCollectionError("Invalid GitHub pull request number")
        updated_at = _text(summary.get("updated_at"))
        path = f"{root}/pulls/{number}"
        issue = f"{root}/issues/{number}"
        old = previous.get(number)
        if old is not None and updated_at and updated_at == old.updated_at:
            self._reused_paths.update(
                (path, f"{issue}/timeline", f"{issue}/comments", f"{path}/commits", f"{path}/files")
            )
            return old
        detail = self._get_page(path, 1, {}).data
        if not isinstance(detail, dict) or detail.get("number") != number:
            raise GitHubCollectionError("Invalid GitHub pull request detail")
        head = _record(detail.get("head"))
        timeline = self._list(f"{issue}/timeline")
        comments = tuple(map(_comment, self._list(f"{issue}/comments")))
        commits = tuple(
            map(_commit, self._list(f"{path}/commits", page_limit=_PR_COMMIT_PAGE_LIMIT))
        )
        files = self._list(f"{path}/files", page_limit=_PR_FILE_PAGE_LIMIT)
        commit_count = _int(detail.get("commits"))
        changed_files = _int(detail.get("changed_files"))
        incomplete = tuple(
            section
            for section, count, collected in (
                ("commits", commit_count, len(commits)),
                ("files", changed_files, len(files)),
            )
            if count is not None and collected < count
        )
        return GitHubPullRequest(
            number=number,
            created_at=_text(detail.get("created_at")),
            # Store the list watermark observed before fetching the child endpoints.
            updated_at=updated_at,
            closed_at=_text(detail.get("closed_at")),
            merged_at=_text(detail.get("merged_at")) or None,
            head_ref_name=_text(head.get("ref")),
            head_sha=_text(head.get("sha")),
            merge_commit_sha=_text(detail.get("merge_commit_sha")),
            merged_by=_text(_record(detail.get("merged_by")).get("login")) or None,
            additions=_int(detail.get("additions")),
            deletions=_int(detail.get("deletions")),
            changed_files=changed_files,
            data=detail,
            timeline=timeline,
            comments=comments,
            commits=commits,
            files=files,
            incomplete_sections=incomplete,
        )

    def _action_run(
        self, root: str, run: GitHubRecord, previous: dict[int, GitHubActionRun]
    ) -> GitHubActionRun:
        run_id = _int(run.get("id"))
        if not run_id:
            raise GitHubCollectionError("Invalid GitHub Actions run ID")
        path = f"{root}/actions/runs/{run_id}/jobs"
        old = previous.get(run_id)
        if (
            old is not None
            and run.get("status") == "completed"
            and run.get("updated_at")
            and all(
                run.get(field) == old.data.get(field)
                for field in ("updated_at", "run_attempt", "status")
            )
        ):
            self._reused_paths.add(path)
            return GitHubActionRun(run, old.jobs)
        return GitHubActionRun(run, self._list(path, wrapper="jobs", filter="all"))

    def _check_refs(self, snapshot: GitHubRepoSnapshot) -> dict[str, datetime]:
        evidence = []
        for pr in snapshot.pull_requests:
            evidence.append((pr.head_sha, pr.updated_at))
            if pr.merged_at:
                evidence.append((pr.merge_commit_sha, pr.updated_at))
        evidence.extend(
            (_text(run.data.get("head_sha")), _text(run.data.get("updated_at")))
            for run in snapshot.action_runs
        )
        refs: dict[str, datetime] = {}
        earliest = datetime.min.replace(tzinfo=UTC)
        for sha, updated_at in evidence:
            if _SHA_RE.fullmatch(sha):
                sha = sha.lower()
                updated = _parse_ts(updated_at) or earliest
                refs[sha] = max(refs.get(sha, earliest), updated)
        return refs

    def _refresh_checks(
        self,
        root: str,
        checks: dict[str, _CheckObservation],
        refs: dict[str, datetime],
        now: datetime,
    ) -> None:
        due: list[str] = []
        pending: list[str] = []
        historical: list[str] = []
        for sha, updated in refs.items():
            old = checks.get(sha)
            if old is None or updated > old.source_updated_at:
                due.append(sha)
            elif updated >= now - _PENDING_CHECK_WINDOW and (
                not old.runs or any(run.get("status") != "completed" for run in old.runs)
            ):
                pending.append(sha)
            elif old.checked_at <= now - _HISTORICAL_CHECK_INTERVAL:
                historical.append(sha)

        due.extend(
            sorted(pending, key=lambda sha: checks[sha].checked_at)[:_PENDING_CHECKS_PER_POLL]
        )
        # Rotate older refs one per pass so external check reruns can still
        # surface without a burst of requests when the cache ages.
        if historical:
            due.append(min(historical, key=lambda sha: checks[sha].checked_at))
        self._reused_paths.update(f"{root}/commits/{sha}/check-runs" for sha in refs.keys() - due)
        for sha in due:
            try:
                runs = self._list(
                    f"{root}/commits/{sha}/check-runs", wrapper="check_runs", filter="all"
                )
            except _GitHubHTTPError as exc:
                # A deleted fork or discarded workflow commit may no longer
                # resolve. Keep the rest of the repository's evidence usable.
                if exc.status != 404:
                    raise
                checks[sha] = _CheckObservation(refs[sha], now, None)
            else:
                checks[sha] = _CheckObservation(refs[sha], now, runs)

    def _with_checks(
        self,
        snapshot: GitHubRepoSnapshot,
        checks: dict[str, _CheckObservation],
        refs: dict[str, datetime],
    ) -> GitHubRepoSnapshot:
        return replace(
            snapshot,
            check_runs={
                sha: runs
                for sha in refs
                if sha in checks and (runs := checks[sha].runs) is not None
            },
            unavailable_check_refs=tuple(
                sha for sha in refs if sha in checks and checks[sha].runs is None
            ),
        )

    def _publish(self, snapshot: GitHubRepoSnapshot) -> GitHubRepoSnapshot:
        with self._snapshot_lock:
            self._snapshots[snapshot.repo_slug] = snapshot
        return snapshot

    def _prune_pages(self, root: str) -> None:
        origin = GITHUB_API_ORIGIN
        # Keep ETags for hydrated evidence reused by the watermark and check
        # schedules. Drop unvisited pages for endpoints that were refreshed.
        obsolete = [
            url
            for url in self._pages
            if url.startswith(f"{origin}{root}/")
            and url not in self._requested_pages
            and url[len(origin) :].partition("?")[0] not in self._reused_paths
        ]
        for url in obsolete:
            del self._pages[url]

    def _collect(self, slug: str) -> GitHubRepoSnapshot:
        self._requested_pages.clear()
        self._reused_paths.clear()
        root = f"/repos/{slug}"
        now = datetime.fromtimestamp(self._clock(), UTC)
        cutoff = (now - _HISTORY_WINDOW).replace(hour=0, minute=0, second=0, microsecond=0)
        previous = self._snapshots.get(slug) or GitHubRepoSnapshot(slug, (), (), {}, (), ())
        prs_by_number = {pr.number: pr for pr in previous.pull_requests}
        runs_by_id = {run.data["id"]: run for run in previous.action_runs}
        pull_requests: dict[int, GitHubPullRequest] = {}
        action_runs: dict[int, GitHubActionRun] = {}
        checks = self._checks.setdefault(slug, {})
        pending = ["pull_requests", "action_runs", "check_runs", "releases", "deployments"]
        if self._collect_outcome_evidence:
            pending.append("open_pull_requests")
        capped: list[str] = []
        snapshot = previous
        refs: dict[str, datetime] = {}

        try:
            for pr in self._recent_closed_prs(root, cutoff):
                collected = self._pull_request(root, pr, prs_by_number)
                pull_requests[collected.number] = collected
            snapshot = replace(snapshot, pull_requests=tuple(pull_requests.values()))
            pending.pop(0)

            run_pages = self._list_pages(
                f"{root}/actions/runs",
                {"created": cutoff.strftime(">=%Y-%m-%dT%H:%M:%SZ")},
                wrapper="workflow_runs",
            )
            more = False
            for page, has_next in islice(run_pages, _ACTION_RUN_PAGE_LIMIT):
                more = has_next
                for run in page:
                    collected_run = self._action_run(root, run, runs_by_id)
                    action_runs[collected_run.data["id"]] = collected_run
            if more:
                capped.append("action_runs")
            snapshot = replace(
                snapshot, action_runs=tuple(action_runs.values()), action_runs_since=cutoff
            )
            pending.pop(0)

            refs = self._check_refs(snapshot)
            self._refresh_checks(root, checks, refs, now)
            snapshot = self._with_checks(snapshot, checks, refs)
            self._checks[slug] = {sha: checks[sha] for sha in refs}
            pending.pop(0)

            try:
                releases, more, _ = self._recent_history(
                    f"{root}/releases",
                    cutoff,
                    timestamp_field="published_at",
                    include_older=self._collect_outcome_evidence,
                )
            except _GitHubHTTPError as exc:
                if not self._collect_outcome_evidence or exc.status not in (403, 404):
                    raise
                releases, more = (), True
            if self._collect_outcome_evidence:
                releases = self._outcome_history(root, releases, cutoff, history_complete=not more)
            if more:
                capped.append("releases")
            snapshot = replace(snapshot, releases=releases)
            pending.pop(0)
            try:
                deployments, more, present = self._recent_history(
                    f"{root}/deployments",
                    cutoff,
                    timestamp_field="created_at",
                    include_older=self._collect_outcome_evidence
                    and self._enrich_deployment_statuses,
                )
            except _GitHubHTTPError as exc:
                if not self._collect_outcome_evidence or exc.status not in (403, 404):
                    raise
                deployments, more, present = (), True, None
            if self._enrich_deployment_statuses:
                deployments, incomplete = self._deployment_status_history(root, deployments, cutoff)
                if self._collect_outcome_evidence:
                    deployments = self._outcome_history(
                        root,
                        deployments,
                        cutoff,
                        history_complete=not (more or incomplete),
                        deployments=True,
                    )
                more |= incomplete
            if more:
                capped.append("deployments")
            snapshot = replace(snapshot, deployments=deployments, deployments_present=present)
            pending.pop(0)
            if self._collect_outcome_evidence:
                open_prs = []
                previous_open = {pr.number: pr for pr in previous.open_pull_requests or ()}
                pages = self._list_pages(f"{root}/pulls", {"state": "open"})
                more = False
                for page, has_next in islice(pages, _OPEN_PR_PAGE_LIMIT):
                    more = has_next
                    for pr in page:
                        open_prs.append(self._pull_request(root, pr, previous_open))
                if more:
                    capped.append("open_pull_requests")
                snapshot = replace(snapshot, open_pull_requests=tuple(open_prs))
        except GitHubRateLimited:
            # Checkpoint hydrated records so retrying a cold collection after a
            # rate limit can finish the remaining work without refetching them.
            if pending[0] == "pull_requests" and pull_requests:
                snapshot = replace(
                    snapshot, pull_requests=tuple((prs_by_number | pull_requests).values())
                )
            elif pending[0] == "action_runs" and action_runs:
                snapshot = replace(snapshot, action_runs=tuple((runs_by_id | action_runs).values()))
            elif pending[0] == "check_runs":
                snapshot = self._with_checks(snapshot, checks, refs)
            if snapshot is not previous:
                self._publish(replace(snapshot, incomplete_sections=(*capped, *pending)))
            raise

        self._prune_pages(root)
        return self._publish(replace(snapshot, incomplete_sections=tuple(capped)))

    def collect_repo(self, repo_slug: str) -> GitHubRepoSnapshot:
        """Refresh one repository, retaining progress if GitHub rate-limits the requests."""
        slug = _repo_slug(repo_slug)
        with self._collection_lock:
            return deepcopy(self._collect(slug))

    def get_snapshot(self, repo_slug: str) -> GitHubRepoSnapshot | None:
        """Return the latest snapshot and any sections marked incomplete."""
        slug = _repo_slug(repo_slug)
        with self._snapshot_lock:
            snapshot = self._snapshots.get(slug)
        return deepcopy(snapshot)

    def run(self, repositories: Callable[[], Iterable[str]], stop: Event) -> None:
        """Poll tracked repositories until the fleet service shuts down."""
        while not stop.is_set():
            seen: set[str] = set()
            for repo in repositories():
                if stop.is_set():
                    return
                try:
                    slug = _repo_slug(repo)
                    if slug not in seen:
                        seen.add(slug)
                        with self._collection_lock:
                            self._collection_stop = stop
                            try:
                                self._collect(slug)
                            finally:
                                self._collection_stop = None
                except _CollectionStopped:
                    return
                except GitHubRateLimited:
                    break
                except GitHubCollectionError as exc:
                    _LOG.warning(
                        "%s",
                        scrub_secret(f"GitHub collection failed for {repo}: {exc}", self._token),
                    )
            stop.wait(POLL_INTERVAL_S)
