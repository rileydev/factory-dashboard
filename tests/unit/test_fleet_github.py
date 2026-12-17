from __future__ import annotations

import io
import json
import os
from collections import Counter
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path
from threading import Event
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPSHandler, Request, build_opener

import pytest

from factory_dashboard import fleet_aggregator as fleet
from factory_dashboard import fleet_github as gh

TOKEN = "github_pat_fixture123456"
ROOT = "/repos/rileydev/factory-dashboard"
REPO = "rileydev/factory-dashboard"
HEAD = "a" * 40
MERGE = "b" * 40
NOW = datetime.fromisoformat("2026-12-17T00:00:00Z").timestamp()
RUN_UPDATED_AT = "2026-12-16T12:00:00Z"


@pytest.fixture
def token_file(tmp_path: Path) -> Path:
    path = tmp_path / "credential"
    path.write_text(TOKEN + "\n")
    path.chmod(0o600)
    return path


class Response(io.BytesIO):
    def __init__(self, data: bytes, status: int, headers: Message):
        super().__init__(data)
        self.status = status
        self.code = status
        self.msg = ""
        self.headers = headers

    def getcode(self) -> int:
        return self.status

    def info(self) -> Message:
        return self.headers


class GitHub:
    def __init__(self) -> None:
        self.data: dict[tuple[str, int], tuple[Any, dict[str, str], int]] = {}
        self.requests: list[Request] = []

    def set(
        self,
        path: str,
        data: Any,
        *,
        page: int = 1,
        status: int = 200,
        response_headers: dict[str, str] | None = None,
        **headers: str,
    ) -> None:
        self.data[ROOT + path, page] = data, (response_headers or {}) | headers, status

    def __call__(self, req: Request, *, timeout: float) -> Response:
        assert timeout > 0
        assert req.get_method() == "GET" and req.data is None
        assert req.unredirected_hdrs["Authorization"] == f"Bearer {TOKEN}"
        assert "Authorization" not in req.headers
        self.requests.append(req)
        url = urlsplit(req.full_url)
        assert (url.scheme, url.netloc) == ("https", "api.github.com")
        query = parse_qs(url.query)
        assert query["per_page"] == ["100"]
        data, headers, status = self.data[url.path, int(query["page"][0])]
        message = Message()
        for key, value in headers.items():
            message[key] = value
        if etag := message.get("ETag"):
            if req.get_header("If-none-match") == etag and status == 200:
                raise HTTPError(req.full_url, 304, "Not Modified", message, io.BytesIO())
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        return Response(body, status, message)

    def paths(self) -> Counter[str]:
        return Counter(urlsplit(req.full_url).path.removeprefix(ROOT) for req in self.requests)


def empty_repo(api: GitHub) -> None:
    api.set("/pulls", [], ETag='"empty"')
    api.set("/actions/runs", {"workflow_runs": []})
    api.set("/releases", [], ETag='"rels"')
    api.set("/deployments", [], ETag='"deploys"')


def full_repo(api: GitHub) -> None:
    empty_repo(api)
    api.set(
        "/pulls",
        [{"number": 1, "updated_at": "2026-12-16T12:00:00Z"}],
        ETag='"pr-list"',
        Link=('<https://api.github.com/repositories/345/pulls?page=2&per_page=100>; rel="next"'),
    )
    api.set("/pulls", [{"number": 2, "updated_at": "2026-12-15T12:00:00Z"}], page=2, ETag='"p2"')
    api.set(
        "/pulls/1",
        {
            "number": 1,
            "created_at": "2026-12-16T10:00:00Z",
            "closed_at": "2026-12-16T12:00:00Z",
            "merged_at": "2026-12-16T12:00:00Z",
            "head": {"ref": "hta/gc/fd-2k8", "sha": HEAD},
            "merge_commit_sha": MERGE,
            "merged_by": {"login": "mergify[bot]"},
            "additions": 150,
            "deletions": 0,
            "commits": 2,
            "changed_files": 1,
        },
        ETag='"detail"',
    )
    api.set("/pulls/2", {"number": 2, "head": {"ref": "bb/example", "sha": HEAD}})
    for number in (1, 2):
        api.set(f"/issues/{number}/timeline", [{"event": "ready_for_review"}], ETag='"timeline"')
        api.set(f"/issues/{number}/comments", [], ETag='"comments"')
        api.set(f"/pulls/{number}/commits", [], ETag='"commits"')
        api.set(f"/pulls/{number}/files", [{"filename": "src/example.py"}], ETag='"files"')
    api.set(
        "/issues/1/comments",
        [
            {"user": {"login": "rileydev", "type": "User"}, "body": "/retry"},
            {
                "user": {"login": "rileydev", "type": "User"},
                "body": "QA finished.\n<!-- gc-bot:v1 kind=visual bead=fd-2k8 -->",
            },
            {"user": {"login": "harold", "type": "User"}, "body": "### R_lean Feedback\nApproved."},
            {
                "user": {"login": "operator", "type": "User"},
                "body": "### `R_lean` Feedback\n\n## Chair 1 (Astra high) Round 1\nFix this.",
            },
            {
                "user": {"login": "operator", "type": "User"},
                "body": "### `EXTERNAL_BLOCKER` (`fd-5ka`)\n\n> Waiting pilot.\n\n"
                "Labels: external-blocker, needs-owner; `/retry` resume.",
            },
            {
                "user": {"login": "operator", "type": "User"},
                "body": "### `NEEDS_OWNER` (`fd-5ka`)\n\n> Owner decision required.",
            },
            {
                "user": {"login": "operator", "type": "User"},
                "body": "Draft polish pass 2/3 failed:\n> Draft p2 fail: tests failed",
            },
            {"user": {"login": "svc", "type": "Bot"}, "body": "Queued"},
            {"user": {"login": "something[bot]", "type": "User"}, "body": "Queued"},
            {"user": {"login": "harold", "type": "User"}, "body": "Please add a test."},
        ],
        ETag='"comments"',
    )
    api.set(
        "/pulls/1/commits",
        [
            {
                "commit": {
                    "message": "Build\n\nX-GC-Actor: factory-drain\nX-GC-Stage: build",
                    "verification": {"verified": True, "reason": "valid", "signature": "pgp"},
                },
                "author": {"login": "rileydev"},
            },
            {
                "commit": {"message": "feat(factory): human subject"},
                "author": {"login": "rileydev"},
                "committer": {"login": "web-flow"},
            },
        ],
        ETag='"commits"',
    )
    api.set(
        "/actions/runs",
        {
            "workflow_runs": [
                {"id": 1, "status": "completed", "updated_at": RUN_UPDATED_AT, "head_sha": HEAD},
                {"id": 2, "status": "in_progress", "updated_at": RUN_UPDATED_AT, "head_sha": HEAD},
            ]
        },
        ETag='"runs"',
    )
    api.set(
        "/actions/runs/1/jobs",
        {
            "jobs": [
                {
                    "runner_name": "runs-on-ec2",
                    "labels": ["runs-on=123"],
                    "started_at": "2026-12-16T10:00:00Z",
                    "completed_at": "2026-12-16T11:00:00Z",
                }
            ]
        },
        ETag='"j1"',
    )
    api.set("/actions/runs/2/jobs", {"jobs": [{"started_at": None}]}, ETag='"j2"')
    api.set(
        f"/commits/{HEAD}/check-runs",
        {
            "check_runs": [
                {
                    "name": "Dependency scan",
                    "app": {"slug": "socket-security"},
                    "status": "in_progress",
                },
                {"name": "socket-security", "app": {"slug": "another-app"}, "status": "completed"},
                {"name": "socket-security"},
            ]
        },
        ETag='"check-head"',
    )
    api.set(
        f"/commits/{MERGE}/check-runs",
        {
            "check_runs": [
                {
                    "name": "Socket Security: Project scan",
                    "app": {"slug": "socket-security"},
                    "status": "completed",
                    "conclusion": "success",
                }
            ]
        },
        ETag='"check-merge"',
    )
    api.set("/releases", [{"tag_name": "v0.5.0", "published_at": RUN_UPDATED_AT}], ETag='"rels"')
    api.set(
        "/deployments",
        [{"id": 1234, "environment": "production", "created_at": RUN_UPDATED_AT}],
        ETag='"deploys"',
    )


def test_collects_terminal_prs_and_fleet_evidence(token_file: Path) -> None:
    api = GitHub()
    full_repo(api)
    collector = gh.FleetGitHubCollector(token_file, opener=api, clock=lambda: NOW)
    snapshot = collector.collect_repo("RileyDev/Factory-Dashboard")
    assert snapshot.repo_slug == REPO
    assert api.paths()[f"/commits/{HEAD}/check-runs"] == 1
    pr, closed = snapshot.pull_requests
    assert pr.created_at == "2026-12-16T10:00:00Z"
    assert pr.updated_at == pr.closed_at == pr.merged_at == "2026-12-16T12:00:00Z"
    assert pr.head_ref_name == "hta/gc/fd-2k8" and pr.merged_by == "mergify[bot]"
    assert (pr.additions, pr.deletions, pr.changed_files) == (150, 0, 1)
    assert pr.incomplete_sections == closed.incomplete_sections == ()
    assert pr.timeline == ({"event": "ready_for_review"},)
    assert pr.files == ({"filename": "src/example.py"},)
    assert [comment.data["body"] for comment in pr.human_comments] == [
        "/retry",
        "Please add a test.",
    ]
    factory, human = pr.commits
    assert (factory.actor, factory.stage, factory.is_factory) == ("factory-drain", "build", True)
    assert factory.verification == {"verified": True, "reason": "valid", "signature": "pgp"}
    assert not human.is_factory and human.verification == {}
    assert closed.merged_at is None and closed.merged_by is None
    assert closed.head_ref_name == "bb/example"
    job = snapshot.action_runs[0].jobs[0]
    assert job == {
        "runner_name": "runs-on-ec2",
        "labels": ["runs-on=123"],
        "started_at": "2026-12-16T10:00:00Z",
        "completed_at": "2026-12-16T11:00:00Z",
    }
    assert snapshot.socket_security_checks[MERGE][0]["conclusion"] == "success"
    assert len(snapshot.check_runs[HEAD]) == 3
    assert [check["name"] for check in snapshot.socket_security_checks[HEAD]] == ["Dependency scan"]
    assert snapshot.releases[0]["tag_name"] == "v0.5.0"
    assert snapshot.deployments[0]["environment"] == "production"
    for request in api.requests:
        url = urlsplit(request.full_url)
        if url.path == f"{ROOT}/pulls":
            query = parse_qs(url.query)
            assert query["state"] == ["closed"] and query["sort"] == ["updated"]
        if url.path == f"{ROOT}/actions/runs":
            assert parse_qs(url.query)["created"] == [">=2026-11-12T00:00:00Z"]
        if url.path.endswith("/jobs"):
            assert parse_qs(url.query)["filter"] == ["all"]


def test_etags_and_watermarks_survive_304_and_refresh_changed_evidence(token_file: Path) -> None:
    api = GitHub()
    full_repo(api)
    collector = gh.FleetGitHubCollector(token_file, opener=api, clock=lambda: NOW)
    assert collector.get_snapshot(REPO) is None
    first = collector.collect_repo(REPO)
    first.pull_requests[0].files[0]["filename"] = "changed by caller"
    first.action_runs[1].jobs[0]["started_at"] = "changed by caller"
    api.requests.clear()
    api.set(
        f"/commits/{HEAD}/check-runs",
        {
            "check_runs": [
                {
                    "name": "Dependency scan",
                    "app": {"slug": "socket-security"},
                    "status": "completed",
                }
            ]
        },
        ETag='"check-head-completed"',
    )
    second = collector.collect_repo(REPO)
    assert api.paths() == {
        "/pulls": 2,
        "/actions/runs": 1,
        "/actions/runs/2/jobs": 1,
        f"/commits/{HEAD}/check-runs": 1,
        "/releases": 1,
        "/deployments": 1,
    }
    assert all(req.get_header("If-none-match") for req in api.requests)
    assert second.pull_requests[0].files[0]["filename"] == "src/example.py"
    assert second.action_runs[1].jobs[0]["started_at"] is None
    assert second.socket_security_checks[HEAD][0]["status"] == "completed"
    assert second.socket_security_checks[MERGE] == first.socket_security_checks[MERGE]

    api.requests.clear()
    api.set("/pulls", [{"number": 1, "updated_at": "later"}], ETag='"new-list"')
    api.set("/issues/1/comments", [{"body": "new human comment"}], ETag='"new-comment"')
    api.set(
        "/actions/runs",
        {
            "workflow_runs": [
                {"id": 1, "status": "completed", "updated_at": RUN_UPDATED_AT, "run_attempt": 2}
            ]
        },
        ETag='"re-run"',
    )
    third = collector.collect_repo(REPO)
    assert [pr.number for pr in third.pull_requests] == [1]
    assert third.pull_requests[0].updated_at == "later"
    assert third.pull_requests[0].human_comments[0].data["body"] == "new human comment"
    assert api.paths()["/pulls/1"] == api.paths()["/pulls/1/files"] == 1
    assert api.paths()["/pulls/2"] == 0 and api.paths()["/actions/runs/1/jobs"] == 1
    assert all(req.get_header("If-none-match") for req in api.requests)
    assert collector.get_snapshot(REPO) == third


@pytest.mark.parametrize(
    ("commits", "files", "incomplete"),
    [(250, 3000, ()), (251, 3000, ("commits",)), (250, 3001, ("files",))],
)
def test_large_pr_reports_missing_commits_and_files(
    token_file: Path, commits: int, files: int, incomplete: tuple[str, ...]
) -> None:
    api = GitHub()
    full_repo(api)
    api.set("/pulls", [{"number": 1, "updated_at": RUN_UPDATED_AT}])
    api.set("/pulls/1", {"number": 1, "commits": commits, "changed_files": files})
    for page, count in enumerate((100, 100, 50), start=1):
        api.set("/pulls/1/commits", [{"sha": f"{page}-{i}"} for i in range(count)], page=page)
    for page in range(1, 31):
        api.set("/pulls/1/files", [{"filename": f"{page}-{i}.py"} for i in range(100)], page=page)

    collector = gh.FleetGitHubCollector(token_file, opener=api, clock=lambda: NOW)
    (pr,) = collector.collect_repo(REPO).pull_requests
    assert (len(pr.commits), len(pr.files), pr.changed_files) == (250, 3000, files)
    assert pr.incomplete_sections == incomplete
    assert api.paths()["/pulls/1/commits"] == 3
    assert api.paths()["/pulls/1/files"] == 30
    api.requests.clear()
    assert collector.collect_repo(REPO).pull_requests == (pr,)
    assert api.paths()["/pulls/1/commits"] == api.paths()["/pulls/1/files"] == 0


def test_closed_prs_stop_at_the_window_and_skip_old_prs_with_recent_updates(
    token_file: Path,
) -> None:
    api = GitHub()
    full_repo(api)
    api.set(
        "/pulls",
        [
            {"number": 9, "updated_at": RUN_UPDATED_AT, "closed_at": "2026-11-01T12:00:00Z"},
            {"number": 1, "updated_at": RUN_UPDATED_AT, "closed_at": RUN_UPDATED_AT},
        ],
        Link='<https://api.github.com/repositories/345/pulls?page=2>; rel="next"',
    )
    api.set(
        "/pulls",
        [{"number": 8, "updated_at": "2026-11-10T12:00:00Z"}],
        page=2,
        Link='<https://api.github.com/repositories/345/pulls?page=3>; rel="next"',
    )
    now = NOW
    collector = gh.FleetGitHubCollector(token_file, opener=api, clock=lambda: now)
    assert [pr.number for pr in collector.collect_repo(REPO).pull_requests] == [1]
    assert api.paths()["/pulls"] == 2
    assert api.paths()["/pulls/8"] == api.paths()["/pulls/9"] == 0

    now += 35 * 86400
    api.requests.clear()
    api.set("/actions/runs", {"workflow_runs": []})
    snapshot = collector.collect_repo(REPO)
    assert snapshot.pull_requests == snapshot.action_runs == ()
    assert snapshot.check_runs == {}
    assert api.paths()["/pulls"] == 1


def test_successful_refresh_evicts_expired_pages_for_only_that_repo(token_file: Path) -> None:
    api = GitHub()
    full_repo(api)
    other_repo = REPO + "-mirror"
    other_root = f"/repos/{other_repo}"
    for (path, page), response in list(api.data.items()):
        api.data[(path.replace(ROOT, other_root), page)] = response
    now = NOW
    collector = gh.FleetGitHubCollector(token_file, opener=api, clock=lambda: now)
    collector.collect_repo(other_repo)
    other_pages = set(collector._pages)
    collector.collect_repo(REPO)
    populated_pages = set(collector._pages) - other_pages
    assert len(populated_pages) > 4

    now += 40 * 86400
    api.set("/actions/runs", {"workflow_runs": []})
    api.set("/releases", {}, status=429, response_headers={"Retry-After": "300"})
    with pytest.raises(gh.GitHubRateLimited):
        collector.collect_repo(REPO)
    assert populated_pages < set(collector._pages) - other_pages

    now += 300
    api.set("/releases", [], ETag='"empty-releases"')
    for _ in range(7):
        snapshot = collector.collect_repo(REPO)
        assert snapshot.pull_requests == snapshot.action_runs == ()
        assert snapshot.check_runs == {}
        assert len(collector._pages) == len(other_pages) + 4
        assert other_pages <= collector._pages.keys()
        paths = {urlsplit(url).path for url in collector._pages.keys() - other_pages}
        assert paths == {
            f"{ROOT}/{path}" for path in ("pulls", "actions/runs", "releases", "deployments")
        }
        now += 86400


def test_unchanged_workflow_window_does_not_recheck_historical_shas(token_file: Path) -> None:
    api = GitHub()
    empty_repo(api)
    runs = [
        {
            "id": i,
            "status": "completed",
            "updated_at": "2026-12-16T23:55:00Z",
            "head_sha": f"{i:040x}",
        }
        for i in range(1, 121)
    ]
    api.set("/actions/runs", {"workflow_runs": runs[:100]}, ETag='"first"')
    api.set("/actions/runs", {"workflow_runs": runs[100:]}, page=2, ETag='"second"')
    for run in runs:
        api.set(f"/actions/runs/{run['id']}/jobs", {"jobs": []})
        api.set(
            f"/commits/{run['head_sha']}/check-runs",
            {"check_runs": [{"status": "completed"}]},
            ETag='"check"',
        )

    now = NOW
    collector = gh.FleetGitHubCollector(token_file, opener=api, clock=lambda: now)
    first = collector.collect_repo(REPO)
    assert len(first.check_runs) == len(runs)
    api.requests.clear()
    assert collector.collect_repo(REPO) == first
    assert api.paths() == {"/pulls": 1, "/actions/runs": 2, "/releases": 1, "/deployments": 1}

    changed_sha = runs[50]["head_sha"]
    now += 300
    runs[50]["updated_at"] = "2026-12-17T00:05:00Z"
    api.set("/actions/runs", {"workflow_runs": runs[:100]}, ETag='"first-updated"')
    api.set(
        f"/commits/{changed_sha}/check-runs",
        {"check_runs": [{"status": "completed", "conclusion": "success"}]},
        ETag='"check-updated"',
    )
    api.requests.clear()
    assert collector.collect_repo(REPO).check_runs[changed_sha][0]["conclusion"] == "success"
    assert [path for path in api.paths() if path.endswith("/check-runs")] == [
        f"/commits/{changed_sha}/check-runs"
    ]

    now += 86400
    for run in runs[:2]:
        api.requests.clear()
        collector.collect_repo(REPO)
        assert [path for path in api.paths() if path.endswith("/check-runs")] == [
            f"/commits/{run['head_sha']}/check-runs"
        ]


def test_filtered_workflow_limit_reports_incomplete_actions_coverage(
    token_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gh, "_ACTION_RUN_PAGE_LIMIT", 1)
    api = GitHub()
    empty_repo(api)
    runs = [{"id": i, "status": "completed"} for i in range(1, 101)]
    api.set("/actions/runs", {"workflow_runs": runs, "total_count": 101})
    for run in runs:
        api.set(f"/actions/runs/{run['id']}/jobs", {"jobs": []})
    collector = gh.FleetGitHubCollector(token_file, opener=api, clock=lambda: NOW)
    snapshot = collector.collect_repo(REPO)
    assert len(snapshot.action_runs) == 100
    assert snapshot.incomplete_sections == ("action_runs",)
    assert api.paths()["/actions/runs"] == 1


def test_new_page_when_full_page_has_unchanged_etag(token_file: Path) -> None:
    api = GitHub()
    empty_repo(api)
    releases = [{"id": index} for index in range(100)]
    api.set("/releases", releases, ETag='"full"')
    api.set("/releases", [], page=2, ETag='"empty-p2"')
    collector = gh.FleetGitHubCollector(token_file, opener=api)
    assert len(collector.collect_repo(REPO).releases) == 100
    api.set("/releases", [{"id": 100}], page=2, ETag='"full-p2"')
    assert len(collector.collect_repo(REPO).releases) == 101


def test_release_and_deployment_history_is_bounded_and_reports_caps(token_file: Path) -> None:
    api = GitHub()
    empty_repo(api)
    old = "2026-11-11T23:59:59Z"
    cutoff = "2026-11-12T00:00:00Z"
    for path in ("/releases", "/deployments"):
        records = [{"id": i, "created_at": old} for i in range(305)]
        if path == "/releases":
            records[200]["published_at"] = cutoff
        else:
            records[0]["created_at"] = cutoff
        for index in range(0, len(records), 100):
            page = index // 100 + 1
            api.set(path, records[index : index + 100], page=page, ETag=f'"p{page}"')

    collector = gh.FleetGitHubCollector(token_file, opener=api, clock=lambda: NOW)
    snapshot = collector.collect_repo(REPO)
    assert [release["id"] for release in snapshot.releases] == [200]
    assert [deployment["id"] for deployment in snapshot.deployments] == [0]
    assert snapshot.incomplete_sections == ("releases", "deployments")
    api.requests.clear()
    assert collector.collect_repo(REPO) == snapshot
    assert api.paths()["/releases"] == api.paths()["/deployments"] == 3
    assert all(
        req.get_header("If-none-match") for req in api.requests if "/actions/" not in req.full_url
    )

    api.set("/releases", [], ETag='"releases-now-empty"')
    api.set("/deployments", [], ETag='"deployments-now-empty"')
    snapshot = collector.collect_repo(REPO)
    assert snapshot.releases == snapshot.deployments == snapshot.incomplete_sections == ()
    assert len(collector._pages) == 4


@pytest.mark.parametrize(
    "body",
    [
        "<!-- gc-bot:v1 -->",
        "<!-- gc-visual-evidence -->",
        "### `R_lean` Feedback",
        "### Draft Polish Pass #2",
        "Draft polish pass with zero diff",
        "Gas City shepherd skipped a stage",
    ],
)
def test_legacy_and_versioned_bot_markers(body: str) -> None:
    assert gh._comment({"user": {"login": "harold", "type": "User"}, "body": body}).is_bot


def test_incomplete_bot_marker_does_not_classify_a_human_as_bot() -> None:
    assert not gh._comment({"body": "I am documenting the start marker <!-- gc-bot:v1 "}).is_bot


def test_missing_check_ref_keeps_other_repository_evidence(token_file: Path) -> None:
    api = GitHub()
    full_repo(api)
    api.set(f"/commits/{HEAD}/check-runs", {"message": "Not Found"}, status=404)
    collector = gh.FleetGitHubCollector(token_file, opener=api, clock=lambda: NOW)
    snapshot = collector.collect_repo(REPO)
    assert snapshot.unavailable_check_refs == (HEAD,)
    assert set(snapshot.check_runs) == {MERGE}
    assert len(snapshot.pull_requests) == 2 and len(snapshot.action_runs) == 2


@pytest.mark.parametrize(
    ("message", "is_factory"),
    [
        ("X-GC-Actor: factory-drain", False),
        ("Discuss trailers\n\nX-GC-Actor: factory-drain\n\nThis is an example.", False),
        ("Example\n\n> X-GC-Actor: factory-drain", False),
        ("Build\n\nX-GC-Actor: factory-drain\nX-GC-Actor: human", False),
        ("Build\n\nX-GC-Actor: factory-drain\nSigned-off-by: bot\n bot@example.com", True),
    ],
)
def test_factory_trailer_has_to_attest_the_commit(message: str, is_factory: bool) -> None:
    assert gh._commit({"commit": {"message": message}}).is_factory is is_factory


def test_token_loader_rejects_symlinks_fifos_and_non_private_files(token_file: Path) -> None:
    assert gh.load_github_token(token_file) == TOKEN
    token_file.chmod(0o400)
    assert gh.load_github_token(token_file) == TOKEN
    path = token_file.with_name("link")
    path.symlink_to(token_file)
    fifo = token_file.with_name("fifo")
    os.mkfifo(fifo, 0o600)
    for unsafe in (path, fifo, token_file.parent, token_file.with_name(TOKEN)):
        with pytest.raises(gh.GitHubCollectionError) as exc:
            gh.load_github_token(unsafe)
        assert TOKEN not in str(exc.value)
    token_file.chmod(0o640)
    with pytest.raises(gh.GitHubCollectionError, match="private regular file"):
        gh.load_github_token(token_file)


@pytest.mark.parametrize("contents", [b"", b"two\nlines", b"binary\xff", b"a" * 4097])
def test_token_loader_rejects_unsafe_contents(token_file: Path, contents: bytes) -> None:
    token_file.write_bytes(contents)
    with pytest.raises(gh.GitHubCollectionError, match="Invalid GitHub token file contents"):
        gh.load_github_token(token_file)


@pytest.mark.parametrize("target", ["https://api.github.com/other", "https://evil.example/pulls"])
def test_redirects_are_never_followed(token_file: Path, target: str) -> None:
    class Redirect(HTTPSHandler):
        def __init__(self) -> None:
            super().__init__()
            self.requests: list[Request] = []

        def https_open(self, req: Request) -> Any:
            self.requests.append(req)
            headers = Message()
            headers["Location"] = target
            response = Response(b"", 302, headers)
            response.msg = "Found"
            return response

    handler = Redirect()
    opener = build_opener(handler, gh._NoRedirectHandler())
    collector = gh.FleetGitHubCollector(token_file, opener=opener.open)
    with pytest.raises(gh.GitHubCollectionError, match="HTTP 302"):
        collector.collect_repo(REPO)
    assert len(handler.requests) == 1
    assert handler.requests[0].unredirected_hdrs["Authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example/repos/rileydev/factory-dashboard/pulls?page=2",
        "https://api.github.com/repos/other/repo/pulls?page=2",
        f"https://api.github.com{ROOT}/pulls?page=1",
        f"https://api.github.com{ROOT}/pulls?page=2#fragment",
    ],
)
def test_pagination_rejects_unexpected_origin_route_and_page(
    token_file: Path, location: str
) -> None:
    api = GitHub()
    api.set("/pulls", [], Link=f'<{location}>; rel="next"')
    collector = gh.FleetGitHubCollector(token_file, opener=api)
    with pytest.raises(gh.GitHubCollectionError, match="Invalid GitHub pagination link"):
        collector.collect_repo(REPO)
    assert api.paths() == {"/pulls": 1}


def test_scrubs_upstream_data_headers_and_failures(token_file: Path) -> None:
    api = GitHub()
    empty_repo(api)
    api.set(
        "/releases", [{TOKEN: [TOKEN, TOKEN.replace("_", "%5F"), {"nested": TOKEN}]}], ETag=TOKEN
    )
    collector = gh.FleetGitHubCollector(token_file, opener=api)
    snapshot = collector.collect_repo(REPO)
    assert TOKEN not in repr(snapshot)
    assert list(snapshot.releases[0]) == ["[REDACTED]"]
    assert "%5F" not in repr(snapshot)
    collector.collect_repo(REPO)
    release_requests = [
        req for req in api.requests if urlsplit(req.full_url).path.endswith("releases")
    ]
    assert all(req.get_header("If-none-match") is None for req in release_requests)

    api.set("/deployments", {"message": TOKEN}, status=500)
    with pytest.raises(gh.GitHubCollectionError, match="HTTP 500") as exc:
        collector.collect_repo(REPO)
    assert TOKEN not in str(exc.value)
    assert collector.get_snapshot(REPO) == snapshot

    def transport_failure(*args: Any, **kwargs: Any) -> Response:
        raise OSError(TOKEN)

    collector = gh.FleetGitHubCollector(token_file, opener=transport_failure)
    with pytest.raises(gh.GitHubCollectionError, match="request failed") as exc:
        collector.collect_repo(REPO)
    assert exc.value.__context__ is None


@pytest.mark.parametrize(
    ("path", "data", "status", "message"),
    [
        ("/pulls", [], 304, "304 without a cached page"),
        ("/pulls", b"invalid json " + TOKEN.encode(), 200, "Invalid GitHub API response"),
        ("/pulls", {"unexpected": []}, 200, "Invalid GitHub collection response"),
        ("/pulls", [{"number": 0}], 200, "Invalid GitHub pull request number"),
        ("/actions/runs", {"workflow_runs": [{}]}, 200, "Invalid GitHub Actions run ID"),
    ],
)
def test_malformed_responses_keep_last_good_snapshot(
    token_file: Path, path: str, data: Any, status: int, message: str
) -> None:
    api = GitHub()
    empty_repo(api)
    collector = gh.FleetGitHubCollector(token_file, opener=api)
    if status == 304:
        with pytest.raises(gh.GitHubCollectionError, match=message):
            api.set(path, data, status=status)
            collector.collect_repo(REPO)
        assert collector.get_snapshot(REPO) is None
        return
    snapshot = collector.collect_repo(REPO)
    api.set(path, data, status=status)
    with pytest.raises(gh.GitHubCollectionError, match=message):
        collector.collect_repo(REPO)
    assert collector.get_snapshot(REPO) == snapshot


@pytest.mark.parametrize(
    ("status", "body", "headers", "seconds"),
    [
        (403, {"message": TOKEN}, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "400"}, 300),
        (429, {"message": TOKEN}, {"Retry-After": "42"}, 42),
        (403, {"message": "secondary rate limit"}, {"X-RateLimit-Remaining": "99"}, 60),
    ],
)
def test_rate_limits_stop_requests_until_reset(
    token_file: Path, status: int, body: Any, headers: dict[str, str], seconds: int
) -> None:
    api = GitHub()
    empty_repo(api)
    now = 100.0
    api.set("/pulls", body, status=status, response_headers=headers)
    collector = gh.FleetGitHubCollector(token_file, opener=api, clock=lambda: now)
    for _ in range(2):
        with pytest.raises(gh.GitHubRateLimited, match="rate limit reached"):
            collector.collect_repo(REPO)
    assert len(api.requests) == 1 and collector.rate_limit.retry_at == now + seconds
    now += seconds
    empty_repo(api)
    assert collector.collect_repo(REPO).repo_slug == REPO


@pytest.mark.parametrize("blocked_path", ["/actions/runs/2/jobs", f"/commits/{MERGE}/check-runs"])
def test_rate_limit_publishes_progress_and_resumes(token_file: Path, blocked_path: str) -> None:
    api = GitHub()
    full_repo(api)
    good_response, headers, status = api.data[ROOT + blocked_path, 1]
    api.set(blocked_path, {}, status=429, response_headers={"Retry-After": "300"})
    now = NOW
    collector = gh.FleetGitHubCollector(token_file, opener=api, clock=lambda: now)
    with pytest.raises(gh.GitHubRateLimited):
        collector.collect_repo(REPO)
    partial = collector.get_snapshot(REPO)
    assert partial is not None
    assert [pr.number for pr in partial.pull_requests] == [1, 2]
    if blocked_path.endswith("/jobs"):
        assert [run.data["id"] for run in partial.action_runs] == [1]
        assert partial.incomplete_sections == (
            "action_runs",
            "check_runs",
            "releases",
            "deployments",
        )
    else:
        assert set(partial.check_runs) == {HEAD}
        assert partial.incomplete_sections == ("check_runs", "releases", "deployments")

    now += 300
    api.requests.clear()
    api.set(blocked_path, good_response, status=status, response_headers=headers)
    complete = collector.collect_repo(REPO)
    assert complete.incomplete_sections == ()
    assert len(complete.action_runs) == 2 and set(complete.check_runs) == {HEAD, MERGE}
    assert api.paths()["/pulls/1"] == api.paths()["/actions/runs/1/jobs"] == 0


def test_304_preserves_known_budget_and_zero_budget_pauses(token_file: Path) -> None:
    api = GitHub()
    empty_repo(api)
    collector = gh.FleetGitHubCollector(token_file, opener=api, clock=lambda: 100.0)
    api.set(
        "/pulls",
        [],
        ETag='"empty"',
        response_headers={"X-RateLimit-Remaining": "4", "X-RateLimit-Reset": "900"},
    )
    collector.collect_repo(REPO)
    api.set("/pulls", [], ETag='"empty"')
    collector.collect_repo(REPO)
    assert collector.rate_limit.remaining == 4
    api.set("/pulls", [], ETag='"empty"', response_headers={"X-RateLimit-Remaining": "0"})
    api.requests.clear()
    with pytest.raises(gh.GitHubRateLimited):
        collector.collect_repo(REPO)
    assert len(api.requests) == 1
    assert collector.rate_limit.retry_at == 900


def test_poll_deduplicates_repos_and_logs_credential_free_failures(
    token_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    api = GitHub()
    empty_repo(api)
    collector = gh.FleetGitHubCollector(token_file, opener=api)

    class StopAfterPoll(Event):
        def wait(self, timeout: float | None = None) -> bool:
            assert timeout == 300
            self.set()
            return True

    collector.run(lambda: (REPO, REPO.upper(), f"invalid/{TOKEN}#"), StopAfterPoll())
    assert api.paths()["/pulls"] == 1
    assert TOKEN not in caplog.text and "[REDACTED]" in caplog.text


def test_stopping_mid_poll_cancels_remaining_requests(token_file: Path) -> None:
    api = GitHub()
    empty_repo(api)
    stop = Event()

    def stop_after_first_request(req: Request, *, timeout: float) -> Response:
        response = api(req, timeout=timeout)
        stop.set()
        return response

    collector = gh.FleetGitHubCollector(token_file, opener=stop_after_first_request)
    collector.run(lambda: [REPO], stop)
    assert collector.get_snapshot(REPO) is None
    assert api.paths() == {"/pulls": 1}
    assert collector.collect_repo(REPO).repo_slug == REPO


def test_outcome_collection_enriches_successful_deployments_and_release_tags(
    token_file: Path,
) -> None:
    api = GitHub()
    empty_repo(api)
    api.set(
        "/releases",
        [
            {
                "id": 10,
                "tag_name": "v1",
                "published_at": RUN_UPDATED_AT,
                "created_at": "2025-01-01T00:00:00Z",
            },
            {"id": 11, "tag_name": "v2-rc", "published_at": RUN_UPDATED_AT, "prerelease": True},
        ],
    )
    api.set(
        "/deployments",
        [
            {"id": 15, "sha": MERGE, "created_at": RUN_UPDATED_AT},
            {"id": 16, "sha": HEAD, "created_at": RUN_UPDATED_AT},
        ],
    )
    api.set(
        "/deployments/15/statuses",
        [
            {"state": "inactive", "created_at": "2026-12-16T13:00:00Z"},
            {"state": "success", "created_at": RUN_UPDATED_AT},
        ],
        ETag='"success"',
    )
    api.set("/deployments/16/statuses", [{"state": "failure", "created_at": RUN_UPDATED_AT}])
    recent_commit = {"sha": MERGE, "commit": {"committer": {"date": RUN_UPDATED_AT}}}
    api.set("/commits", [recent_commit], ETag='"commits"')
    collector = gh.FleetGitHubCollector(
        token_file,
        opener=api,
        clock=lambda: NOW,
        enrich_deployment_statuses=True,
        collect_outcome_evidence=True,
    )
    snapshot = collector.collect_repo(REPO)
    assert snapshot.deployments_present
    assert snapshot.open_pull_requests == ()
    assert snapshot.deployments[0]["commit_shas"] == [MERGE]
    assert snapshot.deployments[0]["statuses"][1]["state"] == "success"
    assert "commit_shas" not in snapshot.deployments[1]
    assert snapshot.releases[0]["commit_shas"] == [MERGE]
    assert "commit_shas" not in snapshot.releases[1]
    assert not snapshot.incomplete_sections
    queries = [
        parse_qs(urlsplit(req.full_url).query)
        for req in api.requests
        if urlsplit(req.full_url).path == f"{ROOT}/commits"
    ]
    assert [query["sha"] for query in queries] == [["v1"], [MERGE]]
    assert all("since" not in query for query in queries)
    api.requests.clear()
    assert collector.collect_repo(REPO) == snapshot
    statuses = next(req for req in api.requests if "/deployments/15/statuses" in req.full_url)
    assert statuses.get_header("If-none-match") == '"success"'


def test_unavailable_deployment_evidence_keeps_the_release_snapshot(token_file: Path) -> None:
    api = GitHub()
    empty_repo(api)
    api.set("/releases", [{"id": 1, "published_at": RUN_UPDATED_AT, "tag_name": "v1"}])
    api.set("/commits", [{"sha": MERGE, "commit": {"committer": {"date": RUN_UPDATED_AT}}}])
    api.set("/deployments", {}, status=404)
    collector = gh.FleetGitHubCollector(
        token_file,
        opener=api,
        clock=lambda: NOW,
        collect_outcome_evidence=True,
        enrich_deployment_statuses=True,
    )
    snapshot = collector.collect_repo(REPO)
    assert snapshot.incomplete_sections == ("deployments",)
    assert snapshot.deployments_present is None
    assert snapshot.releases[0]["published_at"] == RUN_UPDATED_AT
    api.set("/deployments", [{"id": 16, "sha": HEAD, "created_at": RUN_UPDATED_AT}])
    api.set("/deployments/16/statuses", {}, status=404)
    snapshot = collector.collect_repo(REPO)
    assert snapshot.incomplete_sections == ("deployments",)
    assert snapshot.deployments_present
    assert "statuses" not in snapshot.deployments[0]


def test_release_membership_is_incomplete_when_ancestry_predates_pr_history(
    token_file: Path,
) -> None:
    api = GitHub()
    empty_repo(api)
    old = "2026-11-07T12:00:00Z"
    api.set("/releases", [{"id": 1, "published_at": RUN_UPDATED_AT, "tag_name": "v1"}])
    api.set("/commits", [{"sha": MERGE, "commit": {"committer": {"date": old}}}])
    collector = gh.FleetGitHubCollector(
        token_file, opener=api, clock=lambda: NOW, collect_outcome_evidence=True
    )
    snapshot = collector.collect_repo(REPO)
    assert snapshot.pull_requests == ()
    assert snapshot.releases[0]["commit_shas"] == [MERGE]
    assert snapshot.releases[0]["commit_shas_complete"] is False
    result = fleet._aggregate_outcomes([])
    fleet._phase2_dora(result, [snapshot], set(), datetime.fromtimestamp(NOW, UTC), True)
    assert not result["dora"]["releases"]["collection_complete"]
    assert not result["dora"]["releases"]["lead_time_complete"]


@pytest.mark.parametrize("status_available", [True, False])
def test_dora_checks_older_deployments_for_recent_success(
    token_file: Path, status_available: bool
) -> None:
    api = GitHub()
    full_repo(api)
    api.set("/releases", [])
    api.set(
        "/deployments",
        [
            {
                "id": 15,
                "sha": MERGE,
                "environment": "production",
                "created_at": "2026-11-01T12:00:00Z",
            }
        ],
    )
    if status_available:
        api.set("/deployments/15/statuses", [{"state": "success", "created_at": RUN_UPDATED_AT}])
        api.set("/commits", [{"sha": MERGE, "commit": {"committer": {"date": RUN_UPDATED_AT}}}])
    else:
        api.set("/deployments/15/statuses", {}, status=404)
    collector = gh.FleetGitHubCollector(
        token_file,
        opener=api,
        clock=lambda: NOW,
        enrich_deployment_statuses=True,
        collect_outcome_evidence=True,
    )
    snapshot = collector.collect_repo(REPO)
    assert api.paths()["/deployments/15/statuses"] == 1
    result = fleet._aggregate_outcomes([])
    fleet._phase2_dora(result, [snapshot], set(), datetime.fromtimestamp(NOW, UTC), True)
    for kind in ("deployments", "delivery"):
        assert result["dora"][kind]["collection_complete"] == status_available
        assert result["dora"][kind]["30"]["count"] == int(status_available)


def test_dora_stops_at_an_old_success_in_each_environment(token_file: Path) -> None:
    api = GitHub()
    full_repo(api)
    old = "2026-09-30T12:00:00Z"
    older = "2026-09-29T12:00:00Z"
    old_sha = "c" * 40
    production = {"sha": old_sha, "environment": "production", "created_at": older}
    api.set(
        "/deployments",
        [
            {"id": 1, **production, "sha": MERGE, "created_at": RUN_UPDATED_AT},
            {"id": 2, **production, "created_at": old},
            *({"id": number, **production} for number in range(3, 48)),
            {"id": 48, **production, "sha": MERGE, "environment": "staging"},
        ],
    )
    for number in range(1, 49):
        success = RUN_UPDATED_AT if number in (1, 48) else old
        api.set(f"/deployments/{number}/statuses", [{"state": "success", "created_at": success}])
    commit = {"sha": MERGE, "commit": {"committer": {"date": RUN_UPDATED_AT}}}
    api.set(f"/compare/{old_sha}...{MERGE}", {"total_commits": 1, "commits": [commit]})
    api.set("/commits", [commit])
    collector = gh.FleetGitHubCollector(
        token_file,
        opener=api,
        clock=lambda: NOW,
        enrich_deployment_statuses=True,
        collect_outcome_evidence=True,
    )
    snapshot = collector.collect_repo(REPO)
    status_paths = {path for path in api.paths() if path.endswith("/statuses")}
    assert status_paths == {f"/deployments/{n}/statuses" for n in (1, 2, 48)}
    result = fleet._aggregate_outcomes([])
    fleet._phase2_dora(result, [snapshot], set(), datetime.fromtimestamp(NOW, UTC), True)
    for kind in ("deployments", "delivery"):
        assert result["dora"][kind]["collection_complete"]
        assert result["dora"][kind]["30"]["count"] == 2


@pytest.mark.parametrize(
    "previous_at, visible_deliveries", [("2026-11-01T12:00:00Z", 1), ("2026-11-15T12:00:00Z", 2)]
)
def test_dora_compares_against_the_preceding_delivery(
    token_file: Path, previous_at: str, visible_deliveries: int
) -> None:
    api = GitHub()
    full_repo(api)
    old_merge = "c" * 40
    api.set(
        "/releases",
        [
            {"id": 2, "tag_name": "v2", "published_at": "2026-12-16T13:00:00Z"},
            {"id": 3, "tag_name": "v3-rc", "published_at": RUN_UPDATED_AT, "prerelease": True},
            {"id": 1, "tag_name": "v1", "published_at": previous_at},
        ],
    )
    api.set(
        "/deployments",
        [
            {"id": 2, "sha": MERGE, "environment": "production", "created_at": RUN_UPDATED_AT},
            {"id": 1, "sha": old_merge, "environment": "production", "created_at": previous_at},
        ],
    )
    api.set("/deployments/2/statuses", [{"state": "success", "created_at": "2026-12-16T13:00:00Z"}])
    api.set("/deployments/1/statuses", [{"state": "success", "created_at": previous_at}])
    new_commit = {"sha": MERGE, "commit": {"committer": {"date": RUN_UPDATED_AT}}}
    old_commit = {"sha": old_merge, "commit": {"committer": {"date": "2026-09-28T00:00:00Z"}}}
    for comparison in ("v1...v2", f"{old_merge}...{MERGE}"):
        api.set(f"/compare/{comparison}", {"total_commits": 1, "commits": [new_commit]})

    def open_api(req: Request, *, timeout: float) -> Response:
        url = urlsplit(req.full_url)
        if url.path == f"{ROOT}/commits":
            (ref,) = parse_qs(url.query)["sha"]
            api.set(
                "/commits", [old_commit] if ref in ("v1", old_merge) else [new_commit, old_commit]
            )
        return api(req, timeout=timeout)

    collector = gh.FleetGitHubCollector(
        token_file,
        opener=open_api,
        clock=lambda: NOW,
        enrich_deployment_statuses=True,
        collect_outcome_evidence=True,
    )
    snapshot = collector.collect_repo(REPO)
    assert snapshot.incomplete_sections == ()
    assert snapshot.releases[0]["commit_shas"] == snapshot.deployments[0]["commit_shas"] == [MERGE]
    assert len(snapshot.deployments) == visible_deliveries
    assert len(snapshot.releases) == visible_deliveries + 1  # Includes the prerelease.
    result = fleet._aggregate_outcomes([])
    fleet._phase2_dora(result, [snapshot], set(), datetime.fromtimestamp(NOW, UTC), True)
    assert result["scorecard"]["speed"]["dora_releases_30d"] == 1
    for kind in ("releases", "deployments", "delivery"):
        assert result["dora"][kind]["collection_complete"]
        assert result["dora"][kind]["30"]["count"] == 1


@pytest.mark.parametrize("old_change, truncated", [(False, False), (True, False), (False, True)])
@pytest.mark.parametrize("known_pr", [True, False])
def test_release_ranges_check_new_changes_and_paginate(
    token_file: Path, old_change: bool, truncated: bool, known_pr: bool
) -> None:
    api = GitHub()
    full_repo(api)
    api.set("/deployments", [])
    # Release list order can differ from publication order.
    api.set(
        "/releases",
        [
            {"tag_name": "v1", "published_at": "2026-12-16T13:00:00Z"},
            {"tag_name": "v2", "published_at": "2026-12-16T14:00:00Z", "target_commitish": MERGE},
            {"tag_name": "v0", "published_at": "2026-10-01T12:00:00Z"},
        ],
    )
    api.set(
        "/pulls/1/commits",
        [
            {"sha": HEAD, "commit": {"author": {"date": "2026-12-14T12:00:00Z"}}},
            {"sha": "f" * 40, "commit": {"author": {"date": "2026-12-15T12:00:00Z"}}},
        ],
    )
    api.set("/compare/v1...v2", {"total_commits": 0, "commits": []})
    path = "/compare/v0...v1"
    date = "2026-11-07T12:00:00Z" if old_change else "2026-12-13T12:00:00Z"
    api.set(
        path,
        {
            "total_commits": 3,
            "commits": [
                {"sha": HEAD, "commit": {"committer": {"date": date}}},
                {
                    "sha": MERGE if known_pr else "d" * 40,
                    "commit": {"committer": {"date": RUN_UPDATED_AT}},
                },
            ],
        },
        Link=f'<https://api.github.com{ROOT}{path}?page=2>; rel="next"',
    )
    api.set(
        path,
        {
            "total_commits": 3,
            "commits": []
            if truncated
            else [{"sha": "e" * 40, "commit": {"committer": {"date": "2026-12-14T12:00:00Z"}}}],
        },
        page=2,
    )
    collector = gh.FleetGitHubCollector(
        token_file, opener=api, clock=lambda: NOW, collect_outcome_evidence=True
    )
    snapshot = collector.collect_repo(REPO)
    assert api.paths()[path] == 2
    assert snapshot.releases[1]["commit_shas"] == []
    result = fleet._aggregate_outcomes([])
    fleet._phase2_dora(result, [snapshot], set(), datetime.fromtimestamp(NOW, UTC), True)
    assert snapshot.releases[0]["commit_shas_complete"] == (not old_change and not truncated)
    verified_count = known_pr or not (old_change or truncated)
    for kind in ("releases", "delivery"):
        assert result["dora"][kind]["collection_complete"] == verified_count
        assert result["dora"][kind]["lead_time_complete"] == (not old_change and not truncated)
        assert result["dora"][kind]["30"]["count"] == int(known_pr)
    assert result["scorecard"]["speed"]["dora_releases_30d"] == (
        int(known_pr) if verified_count else None
    )


def test_release_membership_withholds_unknown_boundary(
    token_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gh, "_RELEASE_DEPLOYMENT_PAGE_LIMIT", 1)
    api = GitHub()
    empty_repo(api)
    api.set(
        "/releases",
        [{"tag_name": "v2", "published_at": RUN_UPDATED_AT}],
        Link=f'<https://api.github.com{ROOT}/releases?page=2>; rel="next"',
    )
    collector = gh.FleetGitHubCollector(
        token_file, opener=api, clock=lambda: NOW, collect_outcome_evidence=True
    )
    snapshot = collector.collect_repo(REPO)
    assert snapshot.incomplete_sections == ("releases",)
    assert snapshot.releases[0]["commit_shas"] == []
    assert api.paths()["/commits"] == 0
