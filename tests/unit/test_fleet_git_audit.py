"""Bare mirrors, failure attribution, survival, QAR and anti-gaming scanners."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from factory_dashboard import fleet_git_audit
from factory_dashboard.fleet_git_audit import (
    AuditConfig,
    BeadRecord,
    BlamedLine,
    Commit,
    FileDiff,
    FleetGitAuditor,
    GitAuditError,
    GitAuditWorker,
    GitMirrorManager,
    GitReader,
    Hunk,
    RepoAuditReport,
    _GitRunner,
    analyze_history,
    parse_gate_flags,
    parse_patch,
    persist_report,
    scan_patch,
    scrub_git_text,
    validate_repo_slug,
)
from factory_dashboard.fleet_store import FleetOutcomeStore

NOW = dt.datetime(2026, 12, 17, 10, tzinfo=dt.UTC)
DAY = dt.timedelta(days=1)
HOUR = dt.timedelta(hours=1)
REPO = "owner/project"
TOKEN = "ghp_SECRETSECRETSECRET1234"


def iso(moment: dt.datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S+0000")


def lines(prefix: str, count: int) -> str:
    return "".join(f"{prefix}{i}\n" for i in range(count))


class Work:
    """A scripted working repository with deterministic commit dates."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")

    @property
    def git_dir(self) -> Path:
        return self.path / ".git"

    def git(self, *args: str, when: dt.datetime | None = None) -> str:
        env = {
            "PATH": os.environ["PATH"],
            "HOME": os.devnull,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        if when is not None:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = iso(when)
        done = subprocess.run(
            ["git", *args], cwd=self.path, env=env, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def commit(self, files: Mapping[str, str | None], message: str, when: dt.datetime) -> str:
        for name, text in files.items():
            target = self.path / name
            if text is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message, when=when)
        return self.git("rev-parse", "HEAD")

    def reader(self) -> GitReader:
        return GitReader(_GitRunner(), self.git_dir)


def outcome(
    oid: str,
    sha: str,
    merged: dt.datetime,
    *,
    pr: int | None = None,
    bead: str | None = None,
    convoy: str | None = None,
    cohort: str = "agent_gc",
    work_line: str | None = None,
    level: str | None = "L0",
    l3_subtype: str | None = None,
    gates: Any = None,
) -> dict[str, Any]:
    return {
        "outcome_id": oid,
        "repo_slug": REPO,
        "merge_sha": sha,
        "merged_ts": merged,
        "pr_number": pr,
        "bead_id": bead,
        "convoy_id": convoy,
        "cohort": cohort,
        "work_line": work_line,
        "autonomy_level": level,
        "l3_subtype": l3_subtype,
        "gate_flags": gates,
    }


def analyze(work: Work, rows: Sequence[Mapping[str, Any]], **kwargs: Any) -> RepoAuditReport:
    kwargs.setdefault("now", NOW)
    return analyze_history(REPO, work.reader(), rows, **kwargs)


def kinds(report: RepoAuditReport) -> list[tuple[str, str | None, str, float | None]]:
    return sorted(
        (a.failure_type, a.attribution_tier, a.originating_outcome_id, a.weight)
        for a in report.attributions
    )


def audit_of(report: RepoAuditReport, oid: str) -> Any:
    return next(a for a in report.outcomes if a.outcome_id == oid)


@pytest.fixture
def store(tmp_path: Path) -> FleetOutcomeStore:
    return FleetOutcomeStore(tmp_path / "warehouse.sqlite3")


# --------------------------------------------------------------------------- slugs & scrub
@pytest.mark.parametrize("slug", ["owner/repo", "a-b/c.d_e", "o/_x", "o/a--b", "9/1"])
def test_valid_slugs(slug: str) -> None:
    assert validate_repo_slug(slug) == tuple(slug.split("/"))


@pytest.mark.parametrize(
    "slug",
    ["", "owner", "../x", "a/..", "a/.", "a/b/c", "-a/b", "a-/b", "a--b/c", "a/-b", "a/b.git"]
    + ["a b/c", "a/b c", "a/b\n", "a/" + "x" * 101, "x" * 40 + "/r", "o/;rm", "o/$(x)"]
    + ["o/é", None, 7],
)
def test_invalid_slugs_are_rejected(slug: Any) -> None:
    with pytest.raises(ValueError, match="invalid repository slug"):
        validate_repo_slug(slug)


def test_scrub_removes_tokens_headers_and_url_credentials() -> None:
    import base64

    basic = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    text = (
        f"fatal: https://x-access-token:{TOKEN}@github.com/o/r.git failed "
        f"Authorization: Basic {basic} also {TOKEN} and ghs_abcdefghijkl123"
    )
    scrubbed = scrub_git_text(text, TOKEN)
    for secret in (TOKEN, basic, "ghs_abcdefghijkl123", "x-access-token:"):
        assert secret not in scrubbed
    assert "github.com/o/r.git" in scrubbed
    assert scrub_git_text("plain", "") == "plain"


# --------------------------------------------------------------------------- git runner
class _Recorder:
    def __init__(self, stdout: bytes = b"", stderr: bytes = b"", code: int = 0) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.result = subprocess.CompletedProcess([], code, stdout, stderr)

    def __call__(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.calls.append((command, kwargs))
        return self.result


def test_runner_never_uses_a_shell_and_keeps_the_token_off_argv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _Recorder(stdout=b"ok")
    monkeypatch.setattr(fleet_git_audit.subprocess, "run", recorder)
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    runner = _GitRunner(token=TOKEN, base_url="https://github.com", timeout_s=7)
    assert runner.run("fetch", "--prune", "origin", git_dir=Path("/m/o--r.git")) == "ok"
    command, kwargs = recorder.calls[0]
    assert command[0] == "git" and kwargs["shell"] is False and kwargs["timeout"] == 7
    assert TOKEN not in " ".join(command) and "--git-dir=/m/o--r.git" in command
    env = kwargs["env"]
    assert "GITHUB_TOKEN" not in env and env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_ALLOW_PROTOCOL"] == "https"
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    assert env["GIT_CONFIG_VALUE_0"].startswith("Authorization: Basic ")
    assert kwargs["stdin"] == subprocess.DEVNULL


def test_runner_omits_the_credential_for_non_https_remotes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _Recorder()
    monkeypatch.setattr(fleet_git_audit.subprocess, "run", recorder)
    _GitRunner(token=TOKEN, base_url="file:///tmp/x", allowed_protocols="file").run("status")
    env = recorder.calls[0][1]["env"]
    assert "GIT_CONFIG_COUNT" not in env and env["GIT_ALLOW_PROTOCOL"] == "file"


def test_runner_scrubs_stderr_and_reports_timeouts_and_missing_git(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failing = _Recorder(
        stderr=f"fatal: https://u:{TOKEN}@github.com/x Authorization: Basic abc {TOKEN}".encode(),
        code=128,
    )
    monkeypatch.setattr(fleet_git_audit.subprocess, "run", failing)
    runner = _GitRunner(token=TOKEN, base_url="https://github.com")
    with pytest.raises(GitAuditError, match=r"git fetch failed \(128\)") as caught:
        runner.run("-c", "x=y", "fetch")
    assert TOKEN not in str(caught.value) and "u:" not in str(caught.value)

    def timeout(*_: Any, **__: Any) -> None:
        raise subprocess.TimeoutExpired("git", 1)

    monkeypatch.setattr(fleet_git_audit.subprocess, "run", timeout)
    with pytest.raises(GitAuditError, match="git log timed out"):
        runner.run("log")

    def missing(*_: Any, **__: Any) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(fleet_git_audit.subprocess, "run", missing)
    with pytest.raises(GitAuditError, match="could not run"):
        runner.run("log")


def test_runner_rejects_runaway_output(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet_git_audit, "_MAX_OUTPUT_BYTES", 3)
    monkeypatch.setattr(fleet_git_audit.subprocess, "run", _Recorder(stdout=b"abcd"))
    with pytest.raises(GitAuditError, match="output exceeded"):
        _GitRunner().run("log")


# --------------------------------------------------------------------------- mirrors
@pytest.fixture
def remote(tmp_path: Path) -> tuple[Work, Path]:
    """A work repo plus a ``file://`` origin laid out like ``github.com/<owner>/<repo>.git``."""
    work = Work(tmp_path / "work")
    work.commit({"a.txt": "one\n"}, "init", NOW - 10 * DAY)
    root = tmp_path / "remote"
    (root / "owner").mkdir(parents=True)
    work.git("clone", "-q", "--bare", str(work.path), str(root / "owner" / "project.git"))
    return work, root


def manager(tmp_path: Path, root: Path, **kwargs: Any) -> GitMirrorManager:
    return GitMirrorManager(
        tmp_path / "state", base_url=f"file://{root}", allowed_protocols="file", **kwargs
    )


def test_mirror_clone_then_fetch_prunes_and_never_pushes(
    tmp_path: Path, remote: tuple[Work, Path]
) -> None:
    work, root = remote
    mirrors = manager(tmp_path, root)
    path = mirrors.sync(REPO)
    assert path == tmp_path / "state" / "mirrors" / "owner--project.git"
    assert (tmp_path / "state" / "mirrors").stat().st_mode & 0o777 == 0o700
    runner = mirrors.runner
    assert runner.run("rev-parse", "--is-bare-repository", git_dir=path).strip() == "true"
    assert (
        runner.run("config", "remote.origin.url", git_dir=path)
        .strip()
        .endswith("/owner/project.git")
    )
    assert not [p for p in path.parent.iterdir() if p.name.startswith(".")]

    remote_git = root / "owner" / "project.git"
    work.git("branch", "feature")
    work.commit({"b.txt": "two\n"}, "second", NOW - 9 * DAY)
    work.git("push", "-q", str(remote_git), "main", "feature")
    assert mirrors.sync(REPO) == path
    heads = runner.run("for-each-ref", "--format=%(refname)", "refs/heads", git_dir=path)
    assert set(heads.split()) == {"refs/heads/main", "refs/heads/feature"}
    assert len(GitReader(runner, path).log(10)) == 2

    work.git("push", "-q", str(remote_git), "--delete", "feature")
    mirrors.sync(REPO)
    heads = runner.run("for-each-ref", "--format=%(refname)", "refs/heads", git_dir=path)
    assert heads.split() == ["refs/heads/main"]

    with pytest.raises(GitAuditError, match="git push failed"):
        runner.run("push", "origin", "main", git_dir=path)


def test_hourly_audit_follows_renamed_remote_default_branch(
    tmp_path: Path, remote: tuple[Work, Path], store: FleetOutcomeStore
) -> None:
    work, root = remote
    mirrors = manager(tmp_path, root)
    auditor = FleetGitAuditor(store, mirrors)
    seed(store, [outcome("o1", work.git("rev-parse", "HEAD"), NOW - 10 * DAY)])
    assert [o.outcome_id for o in auditor.audit_repo(REPO, now=NOW).outcomes] == ["o1"]

    bare = root / "owner" / "project.git"
    work.git("--git-dir", str(bare), "branch", "-m", "main", "trunk")
    tip = work.commit({"b.txt": "two\n"}, "feat: new default branch", NOW - 9 * DAY)
    work.git("--git-dir", str(bare), "fetch", "-q", str(work.path), "main:trunk")
    seed(store, [outcome("o2", tip, NOW - 9 * DAY)])

    report = auditor.audit_repo(REPO, now=NOW + HOUR)
    assert [o.outcome_id for o in report.outcomes] == ["o1", "o2"]
    path = mirrors.existing(REPO)
    assert work.git("--git-dir", str(path), "symbolic-ref", "HEAD") == "refs/heads/trunk"
    assert work.git("--git-dir", str(path), "for-each-ref", "refs/heads/main") == ""


def test_mirror_failures_clean_up_and_do_not_leak_credentials(tmp_path: Path) -> None:
    mirrors = GitMirrorManager(
        tmp_path / "state",
        token=TOKEN,
        base_url=f"file://{tmp_path}/missing",
        allowed_protocols="file",
    )
    with pytest.raises(GitAuditError, match="git clone failed") as caught:
        mirrors.sync(REPO)
    assert TOKEN not in str(caught.value)
    assert list((tmp_path / "state" / "mirrors").iterdir()) == []


def test_mirror_rejects_unsafe_paths_and_foreign_origins(
    tmp_path: Path, remote: tuple[Work, Path]
) -> None:
    _, root = remote
    mirrors = manager(tmp_path, root)
    mirrors.sync(REPO)
    path = mirrors.mirror_path(REPO)

    other = manager(tmp_path, root / "owner")  # same mirror path, different origin
    with pytest.raises(GitAuditError, match="origin does not match"):
        other.sync(REPO)
    assert (
        mirrors.runner.run("config", "remote.origin.url", git_dir=path)
        .strip()
        .startswith(f"file://{root}/")
    )

    with pytest.raises(ValueError, match="invalid repository slug"):
        mirrors.sync("../escape/repo")

    target = tmp_path / "elsewhere"
    target.mkdir()
    path.rename(target / "owner--project.git")
    path.symlink_to(target / "owner--project.git")
    with pytest.raises(GitAuditError, match="unsafe mirror path"):
        mirrors.sync(REPO)
    path.unlink()

    plain = path
    plain.mkdir()
    with pytest.raises(GitAuditError):
        mirrors.sync(REPO)
    plain.rmdir()
    path.write_text("not a directory")
    with pytest.raises(GitAuditError, match="unsafe mirror path"):
        mirrors.sync(REPO)


def test_mirror_rejects_symlinked_directories(tmp_path: Path, remote: tuple[Work, Path]) -> None:
    _, root = remote
    real = tmp_path / "real"
    real.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    (state / "mirrors").symlink_to(real)
    with pytest.raises(GitAuditError, match="unsafe mirror directory"):
        manager(tmp_path, root).sync(REPO)

    linked_state = tmp_path / "linked"
    linked_state.symlink_to(real)
    mirrors = GitMirrorManager(linked_state, base_url=f"file://{root}", allowed_protocols="file")
    with pytest.raises(GitAuditError, match="unsafe mirror directory"):
        mirrors.sync(REPO)
    nested = GitMirrorManager(linked_state / "missing" / "state", base_url=f"file://{root}")
    with pytest.raises(GitAuditError, match="unsafe mirror directory"):
        nested.sync(REPO)
    assert list(real.iterdir()) == []


def test_auditor_validates_existing_mirror_before_reuse(
    tmp_path: Path, remote: tuple[Work, Path], store: FleetOutcomeStore
) -> None:
    _, root = remote
    mirrors = manager(tmp_path, root)
    path = mirrors.sync(REPO)
    foreign = manager(tmp_path, root / "owner")
    with pytest.raises(GitAuditError, match="origin does not match"):
        FleetGitAuditor(store, foreign).audit_repo(REPO, fetch=False, now=NOW)
    elsewhere = tmp_path / "elsewhere.git"
    path.rename(elsewhere)
    path.symlink_to(elsewhere)
    with pytest.raises(GitAuditError, match="unsafe mirror path"):
        FleetGitAuditor(store, mirrors).audit_repo(REPO, fetch=False, now=NOW)


def test_mirror_directory_must_belong_to_the_service_user(
    tmp_path: Path, remote: tuple[Work, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, root = remote
    monkeypatch.setattr(fleet_git_audit.os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(GitAuditError, match="another user"):
        manager(tmp_path, root).sync(REPO)


@pytest.mark.parametrize(
    "url", ["ssh://git@github.com", "ext::sh -c id", "https://u:p@github.com", "file:///x?y=1"]
)
def test_mirror_base_url_must_be_plain_https_or_file(tmp_path: Path, url: str) -> None:
    with pytest.raises(ValueError, match="base URL"):
        GitMirrorManager(tmp_path, base_url=url)


def test_mirror_helpers_name_the_remote_and_path(tmp_path: Path) -> None:
    mirrors = GitMirrorManager(tmp_path / "s")
    assert mirrors.remote_url("o/r") == "https://github.com/o/r.git"
    assert mirrors.mirror_path("o/r") == tmp_path / "s" / "mirrors" / "o--r.git"


# --------------------------------------------------------------------------- parsers
PATCH = """\
diff --git a/old.py b/new.py
similarity index 90%
rename from old.py
rename to new.py
index 1..2 100644
--- a/old.py
+++ b/new.py
@@ -2,2 +2 @@ def f():
--- not a header
-two
+TWO
\\ No newline at end of file
diff --git a/pure.py b/moved.py
similarity index 100%
rename from pure.py
rename to moved.py
diff --git a/added.txt b/added.txt
new file mode 100644
--- /dev/null
+++ b/added.txt
@@ -0,0 +1,2 @@
+x
+
diff --git a/gone.txt b/gone.txt
deleted file mode 100644
--- a/gone.txt
+++ /dev/null
@@ -1 +0,0 @@
-bye
diff --git a/bin.png b/bin.png
Binary files a/bin.png and b/bin.png differ
diff --git "a/q\\"x.py" "b/q\\"x.py"
--- "a/q\\"x.py"
+++ "b/q\\"x.py"
@@ -1 +1 @@
-a
+b
"""


def test_parse_patch_trusts_hunk_counts() -> None:
    files = parse_patch(PATCH)
    assert [(f.old_path, f.new_path) for f in files] == [
        ("old.py", "new.py"),
        ("pure.py", "moved.py"),
        (None, "added.txt"),
        ("gone.txt", None),
        (None, None),
        ('q"x.py', 'q"x.py'),
    ]
    renamed = files[0].hunks[0]
    assert (renamed.old_start, renamed.old_count) == (2, 2)
    assert renamed.removed == ["-- not a header", "two"] and renamed.added == ["TWO"]
    assert files[1].hunks == [] and files[4].hunks == []
    assert files[2].hunks[0].added == ["x", ""]
    assert files[3].hunks[0].old_count == 1
    assert parse_patch("garbage\n@@ -1 +1 @@\n") == []


def test_parse_patch_resynchronises_after_malformed_counts() -> None:
    text = "diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1,3 +1 @@\n-a\n+b\n"
    assert parse_patch(text)[0].hunks[0].removed == ["a"]


def test_parse_gate_flags_accepts_csv_json_and_sequences() -> None:
    expected = {"rlean": 2, "vis": 1, "cov": 80}
    assert parse_gate_flags("rlean2,vis1, cov80") == expected
    assert parse_gate_flags('["rlean2", "vis1", "cov80"]') == expected
    assert parse_gate_flags(("rlean2", "vis1", "cov80")) == expected
    assert parse_gate_flags("strict") == {"strict": 1}
    assert parse_gate_flags(None) == {} and parse_gate_flags('{"a": 1}') == {}
    assert parse_gate_flags(["", 3, "a b"]) == {}


def test_bead_record_reads_bd_shapes() -> None:
    bead = BeadRecord.from_mapping(
        {
            "id": "fd-1",
            "issue_type": "bug",
            "labels": ["x", 1],
            "created_at": "2026-12-01T00:00:00Z",
            "parent": "epic-1",
            "title": "T",
            "description": "see #3",
            "dependencies": [
                {"depends_on_id": "epic-2", "type": "parent-child"},
                {"depends_on_id": "fd-0", "type": "discovered-from"},
                {"depends_on_id": "fd-1", "type": "blocks"},
                {"type": "blocks"},
                "junk",
            ],
            "dependents": [{"issue_id": "fd-9", "type": "blocks"}],
        }
    )
    assert bead is not None and bead.is_bug
    assert bead.parents == {"epic-1", "epic-2"} and bead.labels == {"x"}
    assert ("discovered-from", "fd-0") in bead.links and ("blocks", "fd-9") in bead.links
    assert bead.text == "T\nsee #3" and bead.created == dt.datetime(2026, 12, 1, tzinfo=dt.UTC)
    assert BeadRecord.from_mapping({"id": ""}) is None
    labelled = BeadRecord.from_mapping({"bead_id": "b", "labels": ["regression"]})
    assert labelled is not None and labelled.is_bug and labelled.created is None
    plain = BeadRecord.from_mapping({"id": "c", "issue_type": "task"})
    assert plain is not None and not plain.is_bug


# --------------------------------------------------------------------------- scanner
def diff_of(path: str, added: Sequence[str] = (), removed: Sequence[str] = ()) -> FileDiff:
    return FileDiff(path, path, [Hunk(1, len(removed), list(added), list(removed))])


def test_test_deletion_scanner_flags_deleted_tests_and_new_skip_markers() -> None:
    cfg = AuditConfig()
    gutted = scan_patch(
        "o",
        [
            diff_of("tests/unit/test_a.py", removed=[f"assert {i}" for i in range(12)] + [""]),
            diff_of(
                "src/a.py", added=["x = 1  # type: ignore", "y = 2  # noqa: E501", "z  # noqa"]
            ),
        ],
        cfg,
    )
    assert (gutted.test_lines_added, gutted.test_lines_deleted) == (0, 12)
    assert gutted.test_lines_deleted_ratio == 1.0 and gutted.skip_marker_delta == 3
    assert gutted.warning

    healthy = scan_patch(
        "o", [diff_of("tests/test_a.py", added=["a"] * 30, removed=["b"] * 5)], cfg
    )
    assert healthy.test_lines_deleted_ratio == pytest.approx(5 / 35) and not healthy.warning

    small = scan_patch("o", [diff_of("tests/test_a.py", removed=["a"] * 9)], cfg)
    assert small.test_lines_deleted_ratio == 1.0 and not small.warning  # below the line floor

    skips = scan_patch(
        "o",
        [
            diff_of(
                "src/t.py", added=["@pytest.mark.skip", "@pytest.mark.skipif(x)", "pytest.skip()"]
            ),
            diff_of("web/a.test.ts", added=["it.skip('x', f)"], removed=["# noqa"]),
        ],
        cfg,
    )
    assert (skips.skip_marker_added, skips.skip_marker_removed) == (4, 1) and skips.warning

    cleanup = scan_patch("o", [diff_of("src/t.py", removed=["# type: ignore"] * 4)], cfg)
    assert cleanup.skip_marker_delta == -4 and not cleanup.warning
    assert scan_patch("o", [], cfg).test_lines_deleted_ratio is None


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("tests/unit/x.py", True),
        ("pkg/__tests__/x.js", True),
        ("src/test_x.py", True),
        ("src/x_test.py", True),
        ("web/a.spec.tsx", True),
        ("conftest.py", True),
        ("src/testing_utils.py", False),
        ("src/contest.py", False),
        ("docs/readme.md", False),
    ],
)
def test_test_path_detection(path: str, expected: bool) -> None:
    assert fleet_git_audit._is_test_path(path) is expected


# --------------------------------------------------------------------------- git history
def test_disguised_revert_survival_and_unplanned_line_filter(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 40 * DAY
    work.commit({"README.md": "x\n"}, "init", t0 - 60 * DAY)
    a = work.commit({"app.py": lines("a", 10)}, "feat: app (#1)", t0)
    b = work.commit({"app.py": lines("a", 3) + lines("b", 7)}, "feat: rewrite (#2)", t0 + 10 * DAY)

    def rows(convoy: str | None = None) -> list[dict[str, Any]]:
        return [
            outcome("o1", a, t0, pr=1, bead="b1", convoy=convoy),
            outcome("o2", b, t0 + 10 * DAY, pr=2, bead="b2", convoy=convoy),
        ]

    report = analyze(work, rows())
    assert kinds(report) == [("revert", "A", "o1", 1.0)]
    assert report.attributions[0].failure_ref == b
    o1 = audit_of(report, "o1")
    assert o1.added_lines == 10
    assert o1.survived == {7: True, 14: False, 30: False, 90: False}
    assert o1.line_survival[7] == 1.0 and o1.line_survival[30] == pytest.approx(0.3)
    assert o1.unplanned_line_survival[30] == pytest.approx(0.3)
    assert o1.failed == {7: False, 14: True, 30: True, 90: True}
    assert report.cfr[(7, "all")].hits == 0 and report.cfr[(30, "all")] == fleet_git_audit.Rate(
        2, 1, 0.5
    )
    assert report.pr_survival[(30, "all")].rate == 0.5
    assert report.line_survival[(30, "all")].raw == pytest.approx((0.3 * 10 + 1.0 * 7) / 17)
    assert report.rework[(7, "all")] == fleet_git_audit.Rate(2, 0, 0.0)
    assert report.rework[(30, "all")] == report.unplanned_rework[(30, "all")]
    assert report.rework[(30, "all")] == fleet_git_audit.Rate(2, 1, 0.5)

    # The same edit inside one convoy is planned evolution, not rework.
    planned = analyze(work, rows("convoy-1"))
    assert planned.attributions == ()
    o1 = audit_of(planned, "o1")
    assert o1.survived[30] and o1.line_survival[30] == pytest.approx(0.3)
    assert o1.unplanned_line_survival[30] == 1.0 and not o1.failed[30]
    assert planned.rework[(30, "all")] == fleet_git_audit.Rate(2, 1, 0.5)
    assert planned.unplanned_rework[(30, "all")] == fleet_git_audit.Rate(2, 0, 0.0)

    # ...unless the later edit is itself a fix: it is always unplanned.
    work2 = Work(tmp_path / "w2")
    work2.commit({"README.md": "x\n"}, "init", t0 - 60 * DAY)
    a2 = work2.commit({"app.py": lines("a", 10)}, "feat: app (#1)", t0)
    b2 = work2.commit({"app.py": lines("a", 3) + lines("b", 7)}, "fix: rewrite (#2)", t0 + 10 * DAY)
    rows2 = [
        outcome("o1", a2, t0, pr=1, convoy="c"),
        outcome("o2", b2, t0 + 10 * DAY, pr=2, convoy="c"),
    ]
    assert kinds(analyze(work2, rows2)) == [("revert", "A", "o1", 1.0)]


def test_planned_edges_come_from_beads_parents_and_blocks(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 40 * DAY
    work.commit({"README.md": "x\n"}, "init", t0 - DAY)
    a = work.commit({"hub.py": lines("a", 10)}, "feat: hub (#1)", t0)
    b = work.commit({"hub.py": lines("b", 10)}, "feat: grow hub (#2)", t0 + 3 * DAY)
    rows = [
        outcome("o1", a, t0, pr=1, bead="b1"),
        outcome("o2", b, t0 + 3 * DAY, pr=2, bead="b2"),
    ]
    assert kinds(analyze(work, rows)) == [("revert", "A", "o1", 1.0)]  # the 48% false positive
    shared_epic = [
        {"id": "b1", "parent": "e1"},
        {"id": "b2", "dependencies": [{"depends_on_id": "e1", "type": "parent-child"}]},
    ]
    assert analyze(work, rows, beads=shared_epic).attributions == ()
    tracked = [
        {"id": "c", "issue_type": "convoy", "dependencies": [
            {"depends_on_id": "b1", "type": "tracks"},
            {"depends_on_id": "b2", "type": "tracks"},
        ]},
    ]  # fmt: skip
    assert analyze(work, rows, beads=tracked).attributions == ()
    reverse = [
        {"id": member, "dependents": [{"issue_id": "c", "depends_on_id": member, "type": "tracks"}]}
        for member in ("b1", "b2")
    ]
    assert analyze(work, rows, beads=reverse).attributions == ()
    forward = [
        {"id": "b2", "dependencies": [{"depends_on_id": "b1", "type": "blocks"}]},
        {"id": "b1"},
    ]
    assert analyze(work, rows, beads=forward).attributions == ()
    backward = [{"id": "b1", "dependencies": [{"depends_on_id": "b2", "type": "blocks"}]}]
    assert analyze(work, rows, beads=backward).attributions == ()
    unrelated = [{"id": "b1", "parent": "e1"}, {"id": "b2", "parent": "e2"}]
    assert len(analyze(work, rows, beads=unrelated).attributions) == 1
    # Direct pushes (no outcome) are never planned.
    assert len(analyze(work, rows[:1], beads=shared_epic).attributions) == 1


def test_explicit_reverts_by_sha_and_by_pr_reference(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 20 * DAY
    work.commit({"README.md": "x\n"}, "init", t0 - DAY)
    a = work.commit({"app.py": lines("a", 10)}, "feat: app (#1)", t0)
    work.git("revert", "--no-edit", a, when=t0 + 2 * DAY)
    revert = work.git("rev-parse", "HEAD")
    c = work.commit({"other.py": lines("c", 8)}, "feat: other (#5)", t0 + 3 * DAY)
    drop = work.commit({"other.py": None}, 'Revert "feat: other (#5)" (#6)', t0 + 4 * DAY)
    rows = [outcome("o1", a, t0, pr=1), outcome("o5", c, t0 + 3 * DAY, pr=5)]
    report = analyze(work, rows)
    assert kinds(report) == [("revert", "A", "o1", 1.0), ("revert", "A", "o5", 1.0)]
    refs = {a_.originating_outcome_id: a_.failure_ref for a_ in report.attributions}
    assert refs == {"o1": revert, "o5": drop}
    by_origin = {a_.originating_outcome_id: a_.detected for a_ in report.attributions}
    assert by_origin["o1"] == t0 + 2 * DAY
    o1 = audit_of(report, "o1")
    assert o1.failed[7] and not o1.survived[7] and o1.line_survival[7] == 0.0
    assert report.cfr[(7, "all")] == fleet_git_audit.Rate(2, 2, 1.0)


def test_revert_of_a_commit_inside_a_merged_branch(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 20 * DAY
    work.commit({"README.md": "x\n"}, "init", t0 - DAY)
    work.git("checkout", "-q", "-b", "hta/gc/x")
    first = work.commit({"app.py": lines("a", 6)}, "wip 1", t0 - HOUR)
    work.commit({"lib.py": lines("l", 6)}, "wip 2", t0 - HOUR / 2)
    work.git("checkout", "-q", "main")
    work.git(
        "merge",
        "--no-ff",
        "-m",
        "Merge pull request #7 from o/hta/gc/x\n\nfeat: x",
        "hta/gc/x",
        when=t0,
    )
    merge = work.git("rev-parse", "HEAD")
    work.git("revert", "--no-edit", first, when=t0 + DAY)
    rows = [outcome("o7", merge, t0, pr=7)]
    report = analyze(work, rows)
    assert kinds(report) == [("revert", "A", "o7", 1.0)]
    # The first-parent diff of the merge carries both branch commits' lines.
    assert audit_of(report, "o7").added_lines == 12
    assert audit_of(report, "o7").line_survival[7] == pytest.approx(0.5)


def test_disguised_revert_of_three_lines_counts_for_cfr(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 40 * DAY
    original = work.commit({"app.py": lines("a", 3)}, "feat: small", t0)
    work.commit({"app.py": None}, "chore: simplify", t0 + DAY)
    report = analyze(work, [outcome("o1", original, t0, pr=1)])
    assert kinds(report) == [("revert", "A", "o1", 1.0)]
    assert report.cfr[(30, "all")] == fleet_git_audit.Rate(1, 1, 1.0)
    assert not audit_of(report, "o1").survived[30]


@pytest.mark.parametrize("with_trailer", [True, False])
def test_merged_revert_uses_branch_trailer_or_unambiguous_pr_title(
    tmp_path: Path, with_trailer: bool
) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 100 * DAY
    work.commit({"README.md": "x\n"}, "init", t0 - DAY)
    work.git("checkout", "-q", "-b", "origin-feature")
    branch = work.commit({"app.py": lines("a", 3)}, "feat: app", t0 - HOUR)
    work.git("checkout", "-q", "main")
    work.git(
        "merge", "--no-ff", "-m", "Merge pull request #1 from o/feature\n\nfeat: app",
        "origin-feature", when=t0,
    )  # fmt: skip
    original = work.git("rev-parse", "HEAD")
    rows = [outcome("o1", original, t0, pr=1)]
    if with_trailer:
        # The title alone is ambiguous. The revert trailer exists only on the branch.
        duplicate = work.commit({"other.py": "other\n"}, "feat: app", t0 + DAY)
        rows.append(outcome("o2", duplicate, t0 + DAY, pr=2))
    when = t0 + 40 * DAY
    work.git("checkout", "-q", "-b", "revert-feature")
    if with_trailer:
        work.git("revert", "--no-edit", branch, when=when - HOUR)
    else:
        work.commit({"app.py": None}, "chore: remove app", when - HOUR)
    work.git("checkout", "-q", "main")
    work.git(
        "merge", "--no-ff", "-m", 'Merge pull request #3 from o/revert\n\nRevert "feat: app"',
        "revert-feature", when=when,
    )  # fmt: skip
    report = analyze(work, rows)
    assert kinds(report) == [("revert", "A", "o1", 1.0)]
    assert report.attributions[0].failure_ref == work.git("rev-parse", "HEAD")
    assert audit_of(report, "o1").survived[30] and not audit_of(report, "o1").survived[90]


def test_title_only_revert_requires_a_unique_title(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 100 * DAY
    original = work.commit({"app.py": "a\n"}, "feat: app (#1)", t0)
    duplicate = work.commit({"another.py": "b\n"}, "feat: app (#2)", t0 + DAY)
    work.commit({"app.py": None}, 'Revert "feat: app"', t0 + 40 * DAY)
    rows = [outcome("o1", original, t0, pr=1), outcome("o2", duplicate, t0 + DAY, pr=2)]
    assert analyze(work, rows).attributions == ()
    assert kinds(analyze(work, rows[:1])) == [("revert", "A", "o1", 1.0)]


def test_rebase_uses_the_net_landed_patch_for_survival_and_scanner(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 45 * DAY
    work.commit({"tests/test_old.py": lines("test", 12)}, "init", t0 - DAY)
    first = work.commit(
        {"app.py": lines("a", 10), "tests/test_old.py": None}, "feat: app", t0 - HOUR
    )
    tip = work.commit({"app.py": lines("a", 11)}, "feat: finish app", t0)
    work.commit({"app.py": lines("a", 8)}, "chore: trim", t0 + DAY)
    report = analyze(work, [outcome("o1", tip, t0, pr=1)], pr_meta={1: {"commits": [tip, first]}})
    audit = audit_of(report, "o1")
    assert report.attributions == ()
    assert audit.added_lines == 11 and audit.line_survival[7] == pytest.approx(8 / 11)
    assert audit.test.test_lines_deleted == 12 and audit.test.warning


def test_hotfix_primary_fractional_window_and_label(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 20 * DAY
    work.commit({"base.py": lines("z", 20)}, "init", t0 - 90 * DAY)
    a = work.commit({"app.py": lines("a", 10)}, "feat: app (#1)", t0)
    fix = work.commit(
        {"app.py": lines("A", 4) + lines("a", 10)[len(lines("a", 4)) :]},
        "fix: correct app (#2)",
        t0 + 24 * HOUR,
    )
    mixed = work.commit(
        {
            "app.py": lines("A", 4) + lines("Q", 3) + lines("a", 10)[len(lines("a", 7)) :],
            "base.py": lines("y", 5) + lines("z", 20)[len(lines("z", 5)) :],
        },
        "fix: both (#3)",
        t0 + 30 * HOUR,
    )
    rows = [
        outcome("o1", a, t0, pr=1),
        outcome("o2", fix, t0 + 24 * HOUR, pr=2),
        outcome("o3", mixed, t0 + 30 * HOUR, pr=3),
    ]
    report = analyze(work, rows)
    by_ref = {(x.failure_ref, x.originating_outcome_id): x for x in report.attributions}
    primary = by_ref[(fix, "o1")]
    assert (primary.failure_type, primary.attribution_tier, primary.weight) == ("hotfix", "B", 1.0)
    assert primary.detected == t0 + 24 * HOUR
    # `mixed` replaces 3 lines of PR 1 (a4..a6 are still PR 1's) and 5 old base lines.
    fractional = by_ref[(mixed, "o1")]
    assert fractional.weight == pytest.approx(3 / 8)
    assert audit_of(report, "o1").failed[7]
    assert not audit_of(report, "o2").failed[7]

    # Outside 72h only the 7d sensitivity run sees the hotfix.
    late = Work(tmp_path / "late")
    late.commit({"README.md": "x\n"}, "init", t0 - DAY)
    a2 = late.commit({"app.py": lines("a", 10)}, "feat: app (#1)", t0)
    f2 = late.commit(
        {"app.py": lines("A", 2) + lines("a", 10)[len(lines("a", 2)) :]},
        "hotfix: late (#2)",
        t0 + 5 * DAY,
    )
    rows2 = [outcome("o1", a2, t0, pr=1), outcome("o2", f2, t0 + 5 * DAY, pr=2)]
    assert analyze(late, rows2).attributions == ()
    sensitive = analyze(late, rows2, config=AuditConfig(hotfix_window=7 * DAY))
    assert kinds(sensitive) == [("hotfix", "B", "o1", 1.0)]

    # A labelled PR is a hotfix even when its title is not `fix:`.
    labelled = Work(tmp_path / "labelled")
    labelled.commit({"README.md": "x\n"}, "init", t0 - DAY)
    a3 = labelled.commit({"app.py": lines("a", 10)}, "feat: app (#1)", t0)
    f3 = labelled.commit(
        {"app.py": lines("A", 2) + lines("a", 10)[len(lines("a", 2)) :]},
        "chore: tweak (#2)",
        t0 + HOUR,
    )
    rows3 = [outcome("o1", a3, t0, pr=1), outcome("o2", f3, t0 + HOUR, pr=2)]
    assert analyze(labelled, rows3).attributions == ()
    meta = {2: {"labels": [{"name": "Incident"}, "x"]}}
    assert kinds(analyze(labelled, rows3, pr_meta=meta)) == [("hotfix", "B", "o1", 1.0)]
    retitled = {2: {"title": "hotfix(core): tweak"}}
    assert len(analyze(labelled, rows3, pr_meta=retitled).attributions) == 1
    # A related `fix:` PR is still unplanned.
    related = [
        outcome("o1", a3, t0, pr=1, convoy="c"),
        outcome("o2", f3, t0 + HOUR, pr=2, convoy="c"),
    ]
    assert analyze(labelled, related).attributions == ()
    assert len(analyze(labelled, related, pr_meta={2: {"title": "fix: tweak"}}).attributions) == 1


@pytest.mark.parametrize("recent_days", [2, 5])
def test_hotfix_qualifies_separately_from_fractional_origin_lookback(
    tmp_path: Path, recent_days: int
) -> None:
    work = Work(tmp_path / "w")
    fixed_at = NOW - 40 * DAY
    rows = []
    ages = (("too-old", 15), ("older", 10), ("recent1", recent_days), ("recent2", recent_days - 1))
    for name, age in ages:
        when = fixed_at - age * DAY
        added = work.commit({f"{name}.py": lines(name, 6)}, f"feat: {name}", when)
        rows.append(outcome(name, added, when))
    work.commit(
        {f"{name}.py": lines(name, 5) for name in ("too-old", "older", "recent1", "recent2")},
        "fix: repair interaction",
        fixed_at,
    )
    default = analyze(work, rows)
    sensitive = analyze(work, rows, config=AuditConfig(hotfix_window=7 * DAY))
    expected = [("hotfix", "B", name, 0.25) for name in ("older", "recent1", "recent2")]
    assert kinds(default) == (expected if recent_days == 2 else [])
    assert kinds(sensitive) == expected
    assert sensitive.cfr[(30, "all")] == fleet_git_audit.Rate(4, 3, 0.75)
    assert sensitive.cfr[(7, "all")] == fleet_git_audit.Rate(4, 2, 0.5)


def test_escaped_bug_attribution_explicit_and_szz_lite(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 40 * DAY
    work.commit({"README.md": "x\n"}, "init", t0 - DAY)
    a = work.commit({"app.py": lines("a", 10)}, "feat: app (#1)", t0)
    b = work.commit({"lib.py": lines("l", 10)}, "feat: lib (#2)", t0 + DAY)
    # The bug's fix PR (not a `fix:` title) replaces three of PR 1's lines.
    patch = work.commit(
        {"app.py": lines("a", 2) + lines("P", 3) + lines("a", 10)[len(lines("a", 5)) :]},
        "chore: patch app (#3)",
        t0 + 12 * DAY,
    )
    rows = [
        outcome("o1", a, t0, pr=1, bead="feat-1"),
        outcome("o2", b, t0 + DAY, pr=2, bead="feat-2"),
        outcome("o3", patch, t0 + 12 * DAY, pr=3, bead="bug-szz"),
    ]
    created = iso(t0 + 11 * DAY)
    beads: list[Any] = [
        {
            "id": "bug-link",
            "issue_type": "bug",
            "created_at": created,
            "dependencies": [{"depends_on_id": "feat-1", "type": "discovered-from"}],
        },
        {"id": "bug-cause", "issue_type": "task", "labels": ["regression"], "created_at": created},
        {
            "id": "bug-ref",
            "issue_type": "bug",
            "created_at": created,
            "description": "after #2 merged",
        },
        {"id": "bug-word", "issue_type": "bug", "created_at": created, "title": "feat-2, again"},
        {"id": "bug-sha", "issue_type": "bug", "created_at": created, "title": f"from {b[:9]}."},
        {"id": "bug-szz", "issue_type": "bug", "created_at": created},
        {"id": "bug-early", "issue_type": "bug", "created_at": iso(t0 - DAY), "title": "#1"},
        {"id": "bug-undated", "issue_type": "bug", "title": "#1"},
        {"id": "feat-9", "issue_type": "feature", "created_at": created, "title": "#1"},
        {"id": "nobody"},
        "junk",
    ]
    beads[1]["dependencies"] = [{"depends_on_id": "x", "type": "blocks"}]
    # feat-1 declares that it causes bug-cause (the reverse direction).
    beads.append(
        {"id": "feat-1", "dependencies": [{"depends_on_id": "bug-cause", "type": "causes"}]}
    )
    report = analyze(work, rows, beads=beads)
    found = {(a_.failure_ref, a_.originating_outcome_id): a_ for a_ in report.attributions}
    assert {k: (v.failure_type, v.attribution_tier, v.weight) for k, v in found.items()} == {
        ("bug-link", "o1"): ("escaped_bug", "C_explicit", 1.0),
        ("bug-cause", "o1"): ("escaped_bug", "C_explicit", 1.0),
        ("bug-ref", "o2"): ("escaped_bug", "C_explicit", 1.0),
        ("bug-word", "o2"): ("escaped_bug", "C_explicit", 1.0),
        ("bug-sha", "o2"): ("escaped_bug", "C_explicit", 1.0),
        ("bug-szz", "o1"): ("escaped_bug", "C_szz", 1.0),
    }
    assert found[("bug-link", "o1")].detected == t0 + 11 * DAY
    o1 = audit_of(report, "o1")
    assert o1.escaped[14] and o1.failed[14] and not o1.escaped[7]
    assert report.cfr[(30, "all")].hits == 2  # o1 and o2


def test_bug_pr_references_respect_repository_before_szz(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 50 * DAY
    a = work.commit({"app.py": lines("a", 10)}, "feat: app (#1)", t0)
    b = work.commit({"lib.py": lines("b", 10)}, "feat: lib (#42)", t0 + DAY)
    fix = work.commit({"app.py": lines("a", 8) + "new\n"}, "chore: repair (#43)", t0 + 3 * DAY)
    rows = [
        outcome("app", a, t0, pr=1),
        outcome("lib", b, t0 + DAY, pr=42),
        outcome("fix", fix, t0 + 3 * DAY, pr=43, bead="bug-szz"),
    ]
    bugs = [
        {"id": bug, "title": text, "issue_type": "bug", "created_at": iso(t0 + 2 * DAY)}
        for bug, text in [
            ("bug-szz", "It may be related to other/service#42"),
            ("foreign", "See https://github.com/other/service/pull/42 and other/service#42"),
            ("local-short", "See Owner/Project#42"),
            ("local-url", "See https://github.com/Owner/Project/pull/42"),
            ("local-bare", "See #42"),
        ]
    ]
    report = analyze(work, rows, beads=bugs)
    assert {
        a.failure_ref: (a.originating_outcome_id, a.attribution_tier) for a in report.attributions
    } == {
        "bug-szz": ("app", "C_szz"),
        "local-short": ("lib", "C_explicit"),
        "local-url": ("lib", "C_explicit"),
        "local-bare": ("lib", "C_explicit"),
    }


@pytest.mark.parametrize("prefix", ["style", "fix"])
def test_whitespace_only_reformat_preserves_pr_and_line_survival(
    tmp_path: Path, prefix: str
) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 40 * DAY
    original = "def call():\n" + "".join(f"  call_{i}()\n" for i in range(10))
    formatted = original.replace("  call_", "    call_")
    a = work.commit({"tests/test_app.py": original}, "feat: app (#1)", t0)
    b = work.commit({"tests/test_app.py": formatted}, f"{prefix}: reformat (#2)", t0 + 2 * DAY)
    rows = [outcome("o1", a, t0, pr=1, gates=FULL), outcome("o2", b, t0 + 2 * DAY, pr=2)]
    report = analyze(work, rows)
    assert report.attributions == ()
    first = audit_of(report, "o1")
    assert first.survived[30] and not first.reworked[30] and not first.failed[30]
    assert first.line_survival[30] == first.unplanned_line_survival[30] == 1.0
    assert report.qar[30].hits == 1
    assert audit_of(report, "o2").test.test_lines_deleted == 10


def test_reformatting_does_not_inflate_added_lines_for_survival(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 40 * DAY
    work.commit({"app.py": lines("x = ", 20)}, "init", t0 - DAY)
    formatted = lines("x  =  ", 20) + "feature = True\n"
    origin = work.commit({"app.py": formatted}, "feat: add feature (#1)", t0)
    work.commit({"app.py": None}, "chore: delete file", t0 + DAY)

    report = analyze(work, [outcome("o1", origin, t0, pr=1, gates=FULL)])
    audit = audit_of(report, "o1")
    assert audit.added_lines == 1
    assert audit.line_survival[30] == audit.unplanned_line_survival[30] == 0.0
    assert kinds(report) == [("revert", "A", "o1", 1.0)]
    assert report.qar[30] == fleet_git_audit.Rate(1, 0, 0.0)


def test_multi_bead_pr_is_counted_once_and_persists_shared_revert(
    tmp_path: Path, store: FleetOutcomeStore
) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 40 * DAY
    a = work.commit({"app.py": lines("a", 3)}, "feat: app (#1)", t0)
    b = work.commit({"app.py": lines("b", 3)}, "feat: rewrite (#2)", t0 + DAY)
    rows = [
        outcome("o1", a, t0, pr=1, bead="b1"),
        outcome("o2", a[:10], t0, pr=1, bead="b2", level="L3", l3_subtype="L3-gate"),
        outcome("o3", b, t0 + DAY, pr=2, bead="b3"),
        outcome("o4", a, t0, pr=1, bead="b4") | {"merge_sha": None},
    ]
    report = analyze(work, rows)
    assert kinds(report) == [("revert", "A", oid, 1.0) for oid in ("o1", "o2", "o4")]
    assert (
        report.cfr[(30, "all")]
        == report.pr_survival[(30, "all")]
        == fleet_git_audit.Rate(2, 1, 0.5)
    )
    assert report.cfr[(30, "override")] == fleet_git_audit.Rate(1, 1, 1)
    assert report.cfr[(30, "clean")] == fleet_git_audit.Rate(1, 0, 0)
    assert report.line_survival[(30, "all")] == fleet_git_audit.LineSurvival(2, 0.5, 0.5)
    assert report.rework[(30, "all")] == fleet_git_audit.Rate(2, 1, 0.5)
    seed(store, rows)
    persist_report(store, report)
    with store._connect() as db:
        assert [tuple(row) for row in db.execute(
            "SELECT survived_30d, cfr_flag_30d FROM outcomes ORDER BY outcome_id"
        )] == [(0, 1), (0, 1), (1, 0), (0, 1)]  # fmt: skip


def test_attribution_is_idempotent_and_tolerates_unusable_inputs(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 40 * DAY
    work.commit({"README.md": "x\n"}, "init", t0 - DAY)
    a = work.commit({"app.py": lines("a", 10)}, "feat: app (#1)", t0)
    b = work.commit({"app.py": lines("b", 10)}, "feat: rewrite (#2)", t0 + DAY)
    rows: list[dict[str, Any]] = [
        outcome("o1", a, t0, pr=1),
        outcome("o2", b[:10], t0 + DAY, pr=2),  # abbreviated shas resolve
        outcome("ghost", "f" * 40, t0, pr=9),  # not in the mirror
        outcome("dup", a, t0, pr=1) | {"outcome_id": "o1"},
        outcome("old", a, NOW - 400 * DAY),  # outside the horizon
        {"outcome_id": "nosha", "merged_ts": t0, "merge_sha": None},
        {"outcome_id": "bad", "merged_ts": "never", "merge_sha": a},
        {"outcome_id": "short", "merged_ts": t0, "merge_sha": "xyz"},
    ]
    first, second = analyze(work, rows), analyze(work, rows)
    assert first.attributions == second.attributions
    assert len(first.attributions) == 1 and first.unresolved == 2
    assert first.audited == 2
    with pytest.raises(ValueError, match="invalid audit timestamp"):
        analyze_history(REPO, work.reader(), rows, now=cast(Any, "soon"))
    assert analyze_history(REPO, work.reader(), []).audited == 0


def test_time_budget_and_unreadable_commits_fail_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 40 * DAY
    work.commit({"README.md": "x\n"}, "init", t0 - DAY)
    a = work.commit({"app.py": lines("a", 10)}, "feat: app (#1)", t0)
    b = work.commit({"app.py": lines("b", 10)}, "feat: rewrite (#2)", t0 + DAY)
    rows = [outcome("o1", a, t0, pr=1), outcome("o2", b, t0 + DAY, pr=2)]
    with pytest.raises(GitAuditError, match="time budget"):
        analyze(work, rows, config=AuditConfig(deadline_s=-1.0))

    real_patch = GitReader.patch

    def flaky(
        self: GitReader, commit: Commit, *, ignore_whitespace: bool = False
    ) -> list[FileDiff]:
        if commit.sha == b:
            raise GitAuditError("boom")
        return real_patch(self, commit, ignore_whitespace=ignore_whitespace)

    monkeypatch.setattr(GitReader, "patch", flaky)
    report = analyze(work, rows)
    assert report.skipped_commits == 1 and report.attributions == ()
    assert report.incomplete_outcome_ids == ("o1", "o2")

    monkeypatch.setattr(GitReader, "patch", real_patch)
    monkeypatch.setattr(GitReader, "blame", lambda *_: None)
    report = analyze(work, rows)
    assert report.attributions == () and report.incomplete_outcome_ids == ("o1",)


def test_blame_identifies_each_non_blank_origin_line(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 5 * DAY
    first = work.commit({"f.txt": "a\n\nb\n"}, "one", t0)
    second = work.commit({"f.txt": "a\n\nb\nc\n\n"}, "two", t0 + DAY)
    reader = work.reader()
    assert reader.blame(second, "f.txt", [(1, 5)]) == [
        (first, "f.txt", 1), (first, "f.txt", 3), (second, "f.txt", 4),
    ]  # fmt: skip
    assert reader.blame(second, "f.txt", [(4, 4)]) == [(second, "f.txt", 4)]
    assert reader.blame(second, "missing.txt", [(1, 1)]) is None
    assert reader.blame(second, "f.txt", [(r, r) for r in (1, 3, 4)] * 40) is not None
    log = reader.log(5)
    assert [c.sha for c in log] == [second, first] and log[1].parents == ()
    assert log[0].title == "two" and reader.commit_set(log[0]) == {second}
    root_patch = reader.patch(log[1])
    assert root_patch[0].hunks[0].added == ["a", "", "b"]


def test_repeated_edits_to_one_line_count_once_after_a_rename(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 40 * DAY
    origin = work.commit({"f.txt": "one\ntwo\nthree\n"}, "feat: add lines", t0)
    work.git("checkout", "-b", "original-line")
    work.commit({"side.txt": "side\n"}, "feat: independent change", t0 + HOUR)
    work.git("checkout", "main")
    first_edit = work.commit({"f.txt": "new\nchanged\ntwo\nthree\n"}, "feat: first edit", t0 + DAY)
    work.git("merge", "--no-ff", "--no-commit", "original-line")
    work.commit({"f.txt": "new\none\ntwo\nthree\n"}, "feat: restore line from branch", t0 + 2 * DAY)
    work.git("mv", "f.txt", "renamed.txt")
    rename = work.commit({}, "chore: rename", t0 + 3 * DAY)
    assert work.reader().blame(rename, "renamed.txt", [(2, 2)]) == [(origin, "f.txt", 1)]
    work.commit(
        {"renamed.txt": "new\nchanged again\ntwo\nthree\n"}, "chore: edit again", t0 + 4 * DAY
    )
    rows = [outcome("origin", origin, t0, convoy="c"),
            outcome("first_edit", first_edit, t0 + DAY, convoy="c")]  # fmt: skip
    for current in (rows[:1], rows):
        report = analyze(work, current)
        audit = audit_of(report, "origin")
        assert audit.survived[7] and audit.survived[30]
        assert audit.line_survival[7] == pytest.approx(2 / 3)
        assert audit.unplanned_line_survival[7] == pytest.approx(2 / 3)
        assert (
            report.rework[(7, "all")].hits
            == report.unplanned_rework[(7, "all")].hits
            == len(current)
        )


def test_submodule_pointer_updates_and_removals_have_no_source_lines(tmp_path: Path) -> None:
    submodule = Work(tmp_path / "submodule")
    t0 = NOW - 40 * DAY
    old = submodule.commit({"a.txt": "old\n"}, "initial", t0 - 2 * DAY)
    new = submodule.commit({"a.txt": "new\n"}, "update", t0 - DAY)
    work = Work(tmp_path / "w")
    work.git("-c", "protocol.file.allow=always", "submodule", "add", str(submodule.path), "sub")
    work.git("-C", "sub", "checkout", old)
    initial = work.commit({"f.txt": "one\ntwo\nthree\n"}, "feat: add submodule", t0)
    work.git("-C", "sub", "checkout", new)
    bump = work.commit({"f.txt": "one\ntwo\n"}, "chore: bump submodule", t0 + DAY)
    work.git("rm", "sub")
    removed = work.commit({}, "chore: remove submodule", t0 + 2 * DAY)
    rows = [outcome("initial", initial, t0), outcome("bump", bump, t0 + DAY),
            outcome("removed", removed, t0 + 2 * DAY)]  # fmt: skip

    report = analyze(work, rows)
    assert report.skipped_commits == 0 and report.audited == 3
    patches = {commit.sha: work.reader().patch(commit) for commit in work.reader().log(3)}
    assert [[diff.new_path for diff in patches[commit]] for commit in (initial, bump, removed)] == [
        [".gitmodules", "f.txt"], ["f.txt"], [".gitmodules"],
    ]  # fmt: skip
    assert report.rework[(7, "all")].hits == 1


def test_blame_scans_a_commit_larger_than_the_default_file_batch(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 40 * DAY
    count = AuditConfig().max_files_per_commit + 1
    paths = [f"file_{index:04}.txt" for index in range(count)]
    origin = work.commit(dict.fromkeys(paths, "first\nsecond\n"), "feat: add files", t0)
    work.commit(dict.fromkeys(paths, "second\n"), "chore: trim files", t0 + DAY)

    report = analyze(work, [outcome("origin", origin, t0)])
    assert report.skipped_commits == 0 and report.audited == 1
    assert report.line_survival[(7, "all")].raw == pytest.approx(0.5)
    assert report.pr_survival[(7, "all")].hits == report.rework[(7, "all")].hits == 1


def test_commit_title_prefers_the_merge_body() -> None:
    merge = Commit(
        "a" * 40,
        (),
        NOW,
        "Merge pull request #3 from o/b",
        "\n feat: shown \n",
    )
    assert merge.title == "feat: shown"
    bare = Commit("a" * 40, (), NOW, "Merge pull request #3 from o/b", "")
    assert bare.title == "Merge pull request #3 from o/b"


# --------------------------------------------------------------------------- aggregates
class FakeReader(GitReader):
    """Canned history for cohort maths that does not need real blame."""

    def __init__(
        self,
        commits: list[Commit],
        patches: dict[str, list[FileDiff]],
        blames: dict[str, list[BlamedLine]],
    ) -> None:
        self.commits, self.patches, self.blames = commits, patches, blames

    def log(self, limit: int) -> list[Commit]:
        return self.commits

    def commit_set(self, commit: Commit) -> frozenset[str]:
        return frozenset({commit.sha})

    def patch(self, commit: Commit, *, ignore_whitespace: bool = False) -> list[FileDiff]:
        return self.patches.get(commit.sha, [])

    def blame(
        self, rev: str, path: str, ranges: Sequence[tuple[int, int]]
    ) -> list[BlamedLine] | None:
        return self.blames.get(path)


def sha(index: int) -> str:
    return f"{index:040x}"


class Timeline:
    """Outcomes plus fix commits laid out newest-first with synthetic blame."""

    def __init__(self) -> None:
        self.events: list[tuple[dt.datetime, str, dict[str, Any]]] = []
        self.rows: list[dict[str, Any]] = []
        self.blames: dict[str, list[BlamedLine]] = {}
        self.counter = 0

    def _sha(self) -> str:
        self.counter += 1
        return sha(self.counter)

    def add(self, oid: str, merged: dt.datetime, **kwargs: Any) -> str:
        commit = self._sha()
        self.events.append(
            (merged, commit, {"subject": f"feat: {oid} (#{self.counter})", "path": oid})
        )
        self.rows.append(outcome(oid, commit, merged, pr=self.counter, **kwargs))
        return commit

    def fix(self, origin: str, origin_sha: str, when: dt.datetime) -> str:
        commit = self._sha()
        path = f"fix-{commit[-4:]}"
        self.blames[path] = [(origin_sha, origin, line) for line in range(1, 4)]
        self.events.append((when, commit, {"subject": "fix: repair", "path": path, "remove": True}))
        return commit

    def reader(self) -> FakeReader:
        ordered = sorted(self.events, key=lambda e: e[0], reverse=True)
        commits, patches = [], {}
        for index, (when, commit, info) in enumerate(ordered):
            parent = ordered[index + 1][1] if index + 1 < len(ordered) else sha(0)
            commits.append(Commit(commit, (parent,), when, info["subject"], ""))
            if info.get("remove"):
                patches[commit] = [
                    FileDiff(info["path"], info["path"], [Hunk(1, 3, [], ["x"] * 3)])
                ]
            else:
                patches[commit] = [diff_of(f"{info['path']}.py", added=[f"l{i}" for i in range(6)])]
        return FakeReader(commits, patches, self.blames)


FULL = "rlean2,vis1,cov80,runson1,protected1,secrets1,socket1"


def test_cfr_survival_and_qar_are_segmented_and_matured() -> None:
    t = Timeline()
    shas = {}
    for index in range(4):
        shas[f"a{index}"] = t.add(f"a{index}", NOW - (50 - index) * DAY, level="L0", gates=FULL)
    shas["a4"] = t.add("a4", NOW - 20 * DAY, level="L1", gates=FULL)  # 30d-immature
    shas["a5"] = t.add("a5", NOW - 3 * DAY, level="L0", gates=FULL)  # 7d-immature
    shas["h0"] = t.add("h0", NOW - 45 * DAY, cohort="human", level=None)
    shas["h1"] = t.add("h1", NOW - 44 * DAY, cohort="human", level=None)
    shas["x0"] = t.add(
        "x0", NOW - 43 * DAY, cohort="", level="L3", l3_subtype="L3-merge", gates=FULL
    )
    shas["a6"] = t.add("a6", NOW - 42 * DAY, level="L3", l3_subtype="L3-gate", gates="rlean1")
    shas["a7"] = t.add("a7", NOW - 41 * DAY, level="L2", gates=("rlean2",))
    t.fix("a0", shas["a0"], NOW - 49 * DAY + 2 * HOUR)  # hotfix: a0 fails (agent, clean)
    t.fix("h0", shas["h0"], NOW - 45 * DAY + 5 * HOUR)  # hotfix: h0 fails (human)
    t.fix("a6", shas["a6"], NOW - 42 * DAY + 3 * HOUR)  # hotfix: a6 fails (agent, override)
    t.fix("a1", shas["a1"], NOW - 49 * DAY + 20 * DAY)  # too late for a hotfix: no failure
    report = analyze_history(REPO, t.reader(), t.rows, now=NOW)
    assert report.unresolved == 0 and report.skipped_commits == 0
    cfr = report.cfr
    assert cfr[(30, "agent")] == fleet_git_audit.Rate(6, 2, 2 / 6)  # a0..a3, a6, a7; a4 immature
    assert (cfr[(30, "human")].n, cfr[(30, "human")].hits) == (2, 1)
    assert (cfr[(30, "all")].n, cfr[(30, "all")].hits) == (9, 3)
    assert (cfr[(30, "override")].n, cfr[(30, "override")].hits) == (1, 1)
    assert (cfr[(30, "clean")].n, cfr[(30, "clean")].hits) == (6, 1)
    assert (cfr[(7, "agent")].n, cfr[(7, "agent")].hits) == (7, 2)
    assert report.pr_survival[(30, "agent")].rate == 1.0
    assert report.pr_survival[(90, "all")].n == 0 and report.pr_survival[(90, "all")].rate is None
    # QAR: a0..a3 (L0, full gates, survived) + a5 is immature; a6 is L3; a7 lacks gates.
    qar30 = report.qar[30]
    assert (qar30.n, qar30.hits) == (6, 4) and qar30.rate == pytest.approx(4 / 6)
    assert (report.qar[14].n, report.qar[14].hits) == (7, 5)  # a4 (L1) is mature at 14d
    assert report.test_flags == ()
    assert audit_of(report, "a0").test is not None


def test_cfr_uses_gate_evidence_for_human_edits_and_legacy_rows() -> None:
    t = Timeline()
    t.add("edited", NOW - 48 * DAY, level="L4", gates=FULL)
    t.add("edited_override", NOW - 47 * DAY, level="L4", gates='["gate_waived", "rlean2"]')
    t.add("unknown", NOW - 46 * DAY, level="L3")
    report = analyze_history(REPO, t.reader(), t.rows, now=NOW)
    assert report.cfr[(30, "all")].n == 3
    assert report.cfr[(30, "clean")].n == report.cfr[(30, "override")].n == 1


def test_unplanned_cohort_survival_pools_eligible_lines(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 40 * DAY
    hub = work.commit({"hub.py": lines("h", 100)}, "feat: hub", t0)
    other = work.commit({"other.py": lines("o", 10)}, "feat: other", t0 + DAY)
    trim = work.commit({"hub.py": "h0\n"}, "feat: prune hub", t0 + 2 * DAY)
    work.commit({"other.py": lines("o", 8)}, "chore: trim other", t0 + 3 * DAY)
    rows = [
        outcome("hub", hub, t0, convoy="c"),
        outcome("other", other, t0 + DAY),
        outcome("trim", trim, t0 + 2 * DAY, convoy="c"),
    ]
    report = analyze(work, rows)
    assert report.attributions == ()
    assert audit_of(report, "hub").unplanned_line_survival[30] == 1
    assert audit_of(report, "trim").unplanned_line_survival[30] is None
    pooled = report.line_survival[(30, "all")]
    assert pooled.raw == pytest.approx(9 / 110)
    assert pooled.unplanned == pytest.approx(9 / 11)


def test_qar_is_revoked_by_reverts_and_escaped_bugs() -> None:
    t = Timeline()
    keep = t.add("keep", NOW - 40 * DAY, level="L0", gates=FULL)
    bug = t.add("bug", NOW - 39 * DAY, level="L1", gates=FULL)
    gone = t.add("gone", NOW - 38 * DAY, level="L0", gates=FULL)
    assert keep
    revert = t.fix("gone", gone, NOW - 37 * DAY)
    t.blames[f"fix-{revert[-4:]}"] = [(gone, "gone", line) for line in range(1, 7)]
    t.events[-1][2]["subject"] = "chore: swap"
    beads = [{"id": "b-1", "issue_type": "bug", "created_at": iso(NOW - 30 * DAY), "title": "#2"}]
    report = analyze_history(REPO, t.reader(), t.rows, now=NOW, beads=beads)
    assert [(a.failure_type, a.originating_outcome_id) for a in report.attributions] == [
        ("revert", "gone"),
        ("escaped_bug", "bug"),
    ] or sorted((a.failure_type, a.originating_outcome_id) for a in report.attributions) == [
        ("escaped_bug", "bug"),
        ("revert", "gone"),
    ]
    assert (report.qar[30].n, report.qar[30].hits) == (3, 1)
    assert bug and report.pr_survival[(30, "agent")].hits == 2  # the bug does not un-survive a PR


def test_qar_requires_affirmative_policy_gate_evidence() -> None:
    t = Timeline()
    base = "rlean2,vis1,cov80,runson1,socket1"
    t.add("both_failed", NOW - 45 * DAY, gates=f"{base},protected0,secrets0")
    t.add("missing_protected", NOW - 44 * DAY, gates=f"{base},secrets1")
    t.add("missing_secrets", NOW - 43 * DAY, gates=f"{base},protected1")
    t.add("passed", NOW - 42 * DAY, gates=FULL)
    t.add("failed_socket", NOW - 41 * DAY, gates=FULL.replace("socket1", "socket0"))
    t.add("missing_socket", NOW - 40 * DAY, gates=FULL.removesuffix(",socket1"))
    report = analyze_history(REPO, t.reader(), t.rows, now=NOW)
    assert report.qar[14] == report.qar[30] == fleet_git_audit.Rate(6, 1, 1 / 6)


def test_gate_relaxed_needs_softer_gates_and_a_large_tar_jump() -> None:
    def build(
        previous: str, current: Any, *, old_level: str = "L2", new_level: str = "L0", count: int = 4
    ) -> RepoAuditReport:
        t = Timeline()
        for index in range(count):
            t.add(f"p{index}", NOW - (20 + index) * DAY, level=old_level, gates=previous)
            t.add(f"c{index}", NOW - (2 + index) * DAY, level=new_level, gates=current)
        return analyze_history(REPO, t.reader(), t.rows, now=NOW)

    relaxed = build(FULL, FULL.replace("rlean2", "rlean1")).gate_relaxed
    assert relaxed.alert and relaxed.softened_gates == ("rlean",)
    assert relaxed.tar_current == 1.0 and relaxed.tar_previous == 0.0
    assert relaxed.tar_delta_pp == pytest.approx(100.0)
    assert (relaxed.n_current, relaxed.n_previous) == (4, 4)

    assert not build(FULL, FULL).gate_relaxed.alert  # TAR up, gates unchanged
    quiet = build(FULL, "rlean1,vis1,cov80,runson1", old_level="L0")
    assert not quiet.gate_relaxed.alert and quiet.gate_relaxed.tar_delta_pp == 0.0
    assert not build(FULL, "rlean1,vis1,cov70,runson1", count=2).gate_relaxed.alert  # tiny sample
    assert build(FULL, FULL.replace("cov80", "cov70")).gate_relaxed.softened_gates == ("cov",)
    socket = build(FULL, FULL.replace("socket1", "socket0")).gate_relaxed
    assert socket.alert and socket.softened_gates == ("socket",)
    legacy = build(FULL, "").gate_relaxed  # outcomes without gate data are not "softened"
    assert not legacy.alert and legacy.softened_gates == ()
    assert not build(FULL, None).gate_relaxed.alert
    removed = build(FULL, "[]", count=3).gate_relaxed
    assert removed.alert and removed.tar_delta_pp == 100
    assert removed.softened_gates == tuple(gate for gate, _ in AuditConfig().required_gates)
    empty = analyze_history(REPO, Timeline().reader(), [], now=NOW).gate_relaxed
    assert not empty.alert and empty.tar_current is None and empty.tar_delta_pp is None


def test_autonomy_denominators_include_factory_takeovers_and_exclude_manual_work() -> None:
    t = Timeline()
    t.add("qualified", NOW - 45 * DAY, work_line="factory-ready", gates=FULL)
    t.add(
        "takeover",
        NOW - 44 * DAY,
        work_line="pursuits-code",
        cohort="human",
        level="L4",
        gates=FULL,
    )
    t.rows[-1]["merge_sha"] = None  # Direct-to-main shipment without a linked PR.
    t.add("manual", NOW - 43 * DAY, work_line="ops-manual", gates=FULL)
    t.add("unfetched", NOW - 29 * DAY, work_line="factory-ready", level="L1", gates=FULL)
    t.rows[-1]["merge_sha"] = sha(900)
    for index in range(2):
        t.add(f"previous{index}", NOW - (20 + index) * DAY, work_line="factory-ready",
              cohort="human", level="L4", gates=FULL)  # fmt: skip
    socket_failed = FULL.replace("socket1", "socket0")
    t.add("current_auto", NOW - 6 * DAY, work_line="factory-ready", gates=socket_failed)
    t.add("current_takeover", NOW - 5 * DAY, work_line="factory-ready",
          cohort="human", level="L4", gates=socket_failed)  # fmt: skip
    t.add("current_manual", NOW - 4 * DAY, work_line="pursuits-manual", gates=FULL)
    report = analyze_history(REPO, t.reader(), t.rows, now=NOW, config=AuditConfig(gate_min_n=2))
    assert report.qar[30] == fleet_git_audit.Rate(2, 1, 0.5)
    assert report.qar[14] == fleet_git_audit.Rate(4, 1, 0.25)
    assert report.qar_pending == {14: 1, 30: 0}
    assert report.gate_relaxed == fleet_git_audit.GateRelaxed(True, 0.5, 0, 50, ("socket",), 2, 2)


def test_test_deletion_flags_surface_per_outcome(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 10 * DAY
    work.commit({"README.md": "x\n"}, "init", t0 - DAY)
    a = work.commit(
        {"src/mod.py": lines("s", 5), "tests/test_mod.py": lines("t", 25)}, "feat: mod (#1)", t0
    )
    b = work.commit(
        {
            "tests/test_mod.py": lines("t", 5),
            "src/mod.py": lines("s", 2) + "x = 1  # type: ignore\ny = 2  # noqa\nz = 3  # noqa\n",
        },
        "chore: slim (#2)",
        t0 + DAY,
    )
    report = analyze(work, [outcome("o1", a, t0, pr=1), outcome("o2", b, t0 + DAY, pr=2)])
    first, second = audit_of(report, "o1").test, audit_of(report, "o2").test
    assert first is not None and second is not None
    assert (first.test_lines_added, first.test_lines_deleted, first.warning) == (25, 0, False)
    assert first.test_lines_deleted_ratio == 0.0
    assert (second.test_lines_deleted, second.skip_marker_delta, second.warning) == (20, 3, True)
    assert second.test_lines_deleted_ratio == 1.0
    assert [t_.outcome_id for t_ in report.test_flags] == ["o2"]


@pytest.mark.parametrize(
    ("old_path", "new_path", "added", "deleted", "ratio", "warning"),
    [
        ("tests/test_x.py", "archive/old.py", 0, 12, 1.0, True),
        ("archive/old.py", "tests/test_x.py", 2, 0, 0.0, False),
    ],
)
def test_test_line_churn_uses_both_paths_of_a_rename(
    tmp_path: Path,
    old_path: str,
    new_path: str,
    added: int,
    deleted: int,
    ratio: float,
    warning: bool,
) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - DAY
    work.commit({old_path: lines("assert_condition_for_case_", 40)}, "init", t0 - DAY)
    renamed = lines("assert_condition_for_case_", 28) + lines("new_assertion_", 2)
    tip = work.commit({old_path: None, new_path: renamed}, "chore: move file (#1)", t0)
    reader = work.reader()
    [patch] = reader.patch(reader.log(1)[0])
    assert (patch.old_path, patch.new_path) == (old_path, new_path)

    report = analyze(work, [outcome("o1", tip, t0, pr=1)])
    audit = audit_of(report, "o1").test
    assert (audit.test_lines_added, audit.test_lines_deleted) == (added, deleted)
    assert audit.test_lines_deleted_ratio == ratio
    assert audit.warning is warning


# --------------------------------------------------------------------------- store + orchestration
def seed(store: FleetOutcomeStore, rows: Sequence[Mapping[str, Any]]) -> None:
    store.upsert_outcomes(rows, now=NOW)


def build_remote(tmp_path: Path) -> tuple[Path, list[dict[str, Any]]]:
    """origin: PR1 (40d), disguised revert PR2 (30d), young PR3 (3d); returns outcome rows."""
    work = Work(tmp_path / "work")
    t0 = NOW - 40 * DAY
    work.commit({"README.md": "x\n"}, "init", t0 - DAY)
    a = work.commit({"app.py": lines("a", 10)}, "feat: app (#1)", t0)
    b = work.commit({"app.py": lines("a", 3) + lines("b", 7)}, "feat: rewrite (#2)", t0 + 10 * DAY)
    c = work.commit(
        {"new.py": lines("n", 8), "tests/test_new.py": lines("t", 4)},
        "feat: new (#3)",
        NOW - 3 * DAY,
    )
    root = tmp_path / "remote"
    (root / "owner").mkdir(parents=True)
    work.git("clone", "-q", "--bare", str(work.path), str(root / "owner" / "project.git"))
    rows = [
        outcome("o1", a, t0, pr=1, gates=("rlean2", "vis1")),
        outcome("o2", b, t0 + 10 * DAY, pr=2),
        outcome("o3", c, NOW - 3 * DAY, pr=3, level="L2"),
    ]
    return root, rows


def test_auditor_fetches_attributes_and_writes_the_warehouse(
    tmp_path: Path, store: FleetOutcomeStore
) -> None:
    root, rows = build_remote(tmp_path)
    seed(store, rows)
    auditor = FleetGitAuditor(store, manager(tmp_path, root))
    report = auditor.audit_repo(REPO, now=NOW)
    assert [(a.failure_type, a.originating_outcome_id) for a in report.attributions] == [
        ("revert", "o1")
    ]
    with closing(sqlite3.connect(store.path)) as db:
        db.row_factory = sqlite3.Row
        attribution = db.execute("SELECT * FROM failure_attributions").fetchall()
        assert [
            (r["failure_type"], r["attribution_tier"], r["originating_outcome_id"], r["weight"])
            for r in attribution
        ] == [("revert", "A", "o1", 1.0)]
        outcomes = {r["outcome_id"]: r for r in db.execute("SELECT * FROM outcomes")}
        governance = db.execute("SELECT * FROM governance_audits").fetchall()
    o1, o2, o3 = outcomes["o1"], outcomes["o2"], outcomes["o3"]
    assert (o1["survived_7d"], o1["survived_30d"], o1["cfr_flag_30d"]) == (1, 0, 1)
    assert o1["unplanned_line_survival_30d"] == pytest.approx(0.3)
    assert (o2["survived_7d"], o2["survived_30d"], o2["cfr_flag_30d"]) == (1, 1, 0)
    assert o2["first_seen_utc"] == o1["first_seen_utc"]
    assert o3["survived_7d"] is None and o3["survived_30d"] is None and o3["cfr_flag_30d"] is None
    assert [o["test_del_warning"] for o in (o1, o2, o3)] == [0, 0, 0]
    assert o1["gate_flags"] == '["rlean2", "vis1"]' and o1["autonomy_level"] == "L0"
    # override/clean CFR land in the governance table (hour-aligned, one row per hour)
    assert len(governance) == 1 and governance[0]["ts_utc"].startswith("2026-12-17T10:00:00")
    assert governance[0]["override_cfr"] is None and governance[0]["clean_cfr"] == 0.5

    again = auditor.audit_repo(REPO, now=NOW + 10 * 60 * dt.timedelta(seconds=1), fetch=False)
    assert again.attributions == report.attributions
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("SELECT COUNT(*) FROM failure_attributions").fetchone() == (1,)
        assert db.execute("SELECT COUNT(*) FROM governance_audits").fetchone() == (1,)

    assert store.rolling_aggregates(now=NOW, repo_slug=REPO)[90][0]["survival_30d"] == 0.5
    store.upsert_outcomes(
        [{"repo_slug": REPO, "outcome_id": oid, "autonomy_level": "L3"} for oid in ("o1", "o2")]
    )
    auditor.audit_repo(REPO, now=NOW + 10 * 60 * dt.timedelta(seconds=1), fetch=False)
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("SELECT override_cfr, clean_cfr FROM governance_audits").fetchone() == (
            None,
            None,
        )


def test_persist_replaces_only_audited_origins(tmp_path: Path, store: FleetOutcomeStore) -> None:
    root, rows = build_remote(tmp_path)
    seed(store, rows)
    report = FleetGitAuditor(store, manager(tmp_path, root)).audit_repo(REPO, now=NOW)
    stale = {
        "id": "stale",
        "repo_slug": REPO,
        "failure_type": "hotfix",
        "failure_ref": "r",
        "originating_outcome_id": "o3",
        "weight": 1.0,
        "attribution_tier": "B",
        "detected_ts": NOW,
    }
    keep = {**stale, "id": "keep", "originating_outcome_id": "o2"}
    with store._connect() as db:
        fleet_git_audit._upsert(db, "failure_attributions", [stale, keep])
    persist_report(store, report, audited_ids=["o1", "o3"])
    with closing(sqlite3.connect(store.path)) as db:
        ids = {row[0] for row in db.execute("SELECT id FROM failure_attributions")}
    assert "stale" not in ids and "keep" in ids and len(ids) == 2

    empty = analyze_history(REPO, Timeline().reader(), [], now=NOW)
    persist_report(store, empty, audited_ids=["o1", "o2"])
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("SELECT COUNT(*) FROM failure_attributions").fetchone() == (2,)


def test_empty_completed_audit_replaces_stale_quality_summary(
    tmp_path: Path, store: FleetOutcomeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, rows = build_remote(tmp_path)
    seed(store, rows)
    auditor = FleetGitAuditor(store, manager(tmp_path, root))
    report = auditor.audit_repo(REPO, now=NOW)
    report = replace(report, gate_relaxed=replace(report.gate_relaxed, alert=True))
    persist_report(store, report)
    [previous] = store.phase3_evidence(NOW)[3]
    assert previous["gate_relaxed"]["alert"] is True
    assert previous["pr_survival"]["30"]["all"]["n"] == 2

    def missing_patch(*args: Any, **kwargs: Any) -> list[FileDiff]:
        raise GitAuditError("missing patch")

    with monkeypatch.context() as patch:
        patch.setattr(GitReader, "patch", missing_patch)
        incomplete = auditor.audit_repo(REPO, now=NOW + DAY, fetch=False)
    assert incomplete.audited == 0 and incomplete.incomplete_outcome_ids
    assert store.phase3_evidence(NOW + DAY)[3] == [previous]

    late = NOW + 121 * DAY
    empty = auditor.audit_repo(REPO, now=late, fetch=False)
    assert empty.audited == empty.skipped_commits == 0
    persist_report(store, report)  # A delayed write must not restore the stale summary.
    [current] = store.phase3_evidence(late)[3]
    assert current["generated_utc"] != previous["generated_utc"]
    assert current["gate_relaxed"]["alert"] is False
    assert current["pr_survival"]["30"]["all"] == {"n": 0, "hits": 0, "rate": None}


@pytest.mark.parametrize("failed_step", ["patch", "blame"])
def test_incomplete_scan_preserves_affected_outcomes_and_publishes_the_rest(
    tmp_path: Path, store: FleetOutcomeStore, monkeypatch: pytest.MonkeyPatch, failed_step: str
) -> None:
    root, rows = build_remote(tmp_path)
    seed(store, rows)
    mirrors = manager(tmp_path, root)
    auditor = FleetGitAuditor(store, mirrors)
    saved = auditor.audit_repo(REPO, now=NOW)
    path = mirrors.mirror_path(REPO).with_suffix(".audit.json")
    stale = {**saved.attributions[0].as_row(), "id": "stale", "originating_outcome_id": "o3"}
    with store._connect() as db:
        fleet_git_audit._upsert(db, "failure_attributions", [stale])
    patch = GitReader.patch

    def missing_patch(
        reader: GitReader, commit: Commit, *, ignore_whitespace: bool = False
    ) -> list[FileDiff]:
        if commit.sha == rows[1]["merge_sha"]:
            raise GitAuditError("missing patch")
        return patch(reader, commit, ignore_whitespace=ignore_whitespace)

    if failed_step == "patch":
        monkeypatch.setattr(GitReader, "patch", missing_patch)
    else:
        monkeypatch.setattr(GitReader, "blame", lambda *_: None)
    partial = auditor.audit_repo(REPO, now=NOW + 30 * DAY, fetch=False)
    affected = ("o1", "o2") if failed_step == "patch" else ("o1",)
    assert partial.skipped_commits == 1 and partial.incomplete_outcome_ids == affected
    assert partial.cfr[(30, "all")] == fleet_git_audit.Rate(3 - len(affected), 0, 0.0)
    assert partial.qar[30] == fleet_git_audit.Rate(3 - len(affected), 0, 0.0)
    published = json.loads(path.read_text())
    assert published["incomplete_outcome_ids"] == list(affected)
    assert published["pr_survival"]["30"]["all"]["rate"] == 1.0
    assert published["qar_pending"]["30"] == len(affected)
    with store._connect() as db:
        assert [row[0] for row in db.execute("SELECT id FROM failure_attributions")] == [
            saved.attributions[0].id
        ]
        assert [tuple(row) for row in db.execute(
            "SELECT survived_30d, cfr_flag_30d FROM outcomes ORDER BY outcome_id"
        )] == [(0, 1), (1, 0), (1, 0)]  # fmt: skip


def test_persisted_main_ci_breaks_contribute_to_cfr_by_window_and_segment(
    tmp_path: Path, store: FleetOutcomeStore
) -> None:
    root, rows = build_remote(tmp_path)
    t0 = rows[0]["merged_ts"]
    rows[1]["l3_subtype"] = "L3-gate"
    rows[1]["autonomy_level"] = "L3"
    rows[2]["cohort"] = "human"
    seed(store, rows)
    mirrors = manager(tmp_path, root)
    auditor = FleetGitAuditor(store, mirrors)
    initial = auditor.audit_repo(REPO, now=NOW)
    assert initial.cfr[(30, "override")].hits == 0
    main_ci = {
        "id": "main-ci", "repo_slug": REPO, "failure_type": "main_ci_break",
        "originating_outcome_id": "o2", "detected_ts": t0 + 11 * DAY,
    }  # fmt: skip
    outside_window = {
        **main_ci, "id": "late-ci", "originating_outcome_id": "o3", "detected_ts": NOW + 28 * DAY,
    }  # fmt: skip
    with store._connect() as db:
        fleet_git_audit._upsert(db, "failure_attributions", [main_ci, outside_window])

    report = auditor.audit_repo(REPO, now=NOW + 40 * DAY, fetch=False)
    assert audit_of(report, "o2").survived[30]
    assert report.cfr[(30, "all")] == fleet_git_audit.Rate(3, 2, 2 / 3)
    assert report.cfr[(30, "override")] == fleet_git_audit.Rate(1, 1, 1.0)
    assert report.cfr[(7, "override")] == report.cfr[(30, "override")]
    assert report.cfr[(30, "human")] == fleet_git_audit.Rate(1, 0, 0.0)
    ci_attributions = {a.id for a in report.attributions if a.failure_type == "main_ci_break"}
    assert ci_attributions == {"main-ci", "late-ci"}
    published = json.loads(mirrors.mirror_path(REPO).with_suffix(".audit.json").read_text())
    assert published["cfr"]["30"]["override"] == {"n": 1, "hits": 1, "rate": 1.0}
    with store._connect() as db:
        flags = db.execute("SELECT cfr_flag_30d FROM outcomes ORDER BY outcome_id").fetchall()
        assert [row[0] for row in flags] == [1, 1, 0]
        assert (
            db.execute(
                "SELECT COUNT(*) FROM failure_attributions WHERE failure_type = 'main_ci_break'"
            ).fetchone()[0]
            == 2
        )
        assert (
            db.execute(
                "SELECT override_cfr FROM governance_audits ORDER BY ts_utc DESC LIMIT 1"
            ).fetchone()[0]
            == 1.0
        )


def test_attributions_and_outcome_updates_roll_back_together(
    tmp_path: Path, store: FleetOutcomeStore
) -> None:
    root, rows = build_remote(tmp_path)
    seed(store, rows)
    report = FleetGitAuditor(store, manager(tmp_path, root)).audit_repo(REPO, now=NOW)
    with store._connect() as db:
        db.execute("UPDATE failure_attributions SET id = 'prior'")
        db.execute(
            "CREATE TRIGGER reject_survival BEFORE UPDATE OF survived_30d ON outcomes "
            "BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="simulated write failure"):
        persist_report(store, report)
    with store._connect() as db:
        assert [row[0] for row in db.execute("SELECT id FROM failure_attributions")] == ["prior"]


def test_module_entry_point_publishes_a_complete_report(
    tmp_path: Path, store: FleetOutcomeStore
) -> None:
    work = Work(tmp_path / "w")
    t0 = dt.datetime.now(dt.UTC) - 100 * DAY
    a = work.commit({"tests/test_old.py": lines("a", 12)}, "feat: add tests", t0)
    b = work.commit({"tests/test_old.py": None, "app.py": "a\n"}, "feat: app", t0 + DAY)
    seed(store, [
        outcome("o1", a, t0, bead="b1", pr=1, gates=FULL),
        outcome("o2", b, t0 + DAY, bead="b2", pr=2, gates=FULL),
    ])  # fmt: skip
    root = tmp_path / "remote"
    (root / "owner").mkdir(parents=True)
    work.git("clone", "-q", "--bare", str(work.path), str(root / "owner" / "project.git"))
    inputs = tmp_path / "inputs.json"
    inputs.write_text(
        json.dumps(
            {
                REPO: {
                    "beads": [
                        {"id": "b1"},
                        {"id": "b2", "dependencies": [{"depends_on_id": "b1", "type": "blocks"}]},
                        {
                            "id": "bug-1",
                            "issue_type": "bug",
                            "created_at": iso(t0 + 2 * DAY),
                            "title": "Regression from #2",
                        },
                    ]
                },
            }
        )  # fmt: skip
    )
    state = tmp_path / "state"
    command = [
        sys.executable, "-m", "factory_dashboard.fleet_git_audit",
        "--repo", REPO, "--outcomes-db", str(store.path), "--state-dir", str(state),
        "--base-url", root.as_uri(), "--once",
    ]  # fmt: skip
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")}
    env.pop("FACTORY_DASHBOARD_GITHUB_TOKEN_FILE", None)

    def run(*args: str) -> dict[str, Any]:
        done = subprocess.run(
            [*command, *args], env=env, capture_output=True, text=True, timeout=10, check=False
        )
        assert done.returncode == 0, done.stderr
        return json.loads((state / "mirrors" / "owner--project.audit.json").read_text())

    first = run()
    assert first["incomplete_outcome_ids"] == ["o1"]
    assert first["qar"]["30"] == {"n": 1, "hits": 1, "rate": 1.0}
    assert first["qar_pending"]["30"] == 1
    report = run("--inputs", str(inputs))
    assert report["gate_relaxed"]["alert"] is False
    assert report["qar"]["30"]["rate"] == 0.5
    assert report["qar_pending"]["30"] == 0
    assert report["pr_survival"]["90"]["all"]["rate"] == 1.0
    assert report["line_survival"]["90"]["all"]["raw"] == pytest.approx(1 / 13)
    assert report["line_survival"]["90"]["all"]["unplanned"] == 1.0
    assert report["test_flags"][0]["test_lines_deleted"] == 12
    assert report["rework"]["7"]["all"] == {"n": 2, "hits": 1, "rate": 0.5}
    assert report["unplanned_rework"]["30"]["all"] == {"n": 2, "hits": 0, "rate": 0.0}
    escaped = [a for a in report["attributions"] if a["failure_type"] == "escaped_bug"]
    assert len(escaped) == 1 and escaped[0]["attribution_tier"] == "C_explicit"

    def check_escaped(data: dict[str, Any], *, available: bool, present: bool) -> None:
        assert data["beads_available"] is available
        assert [a for a in data["attributions"] if a["failure_type"] == "escaped_bug"] == (
            escaped if present else []
        )
        with store._connect() as db:
            assert db.execute(
                "SELECT COUNT(*) FROM failure_attributions WHERE failure_type = 'escaped_bug'"
            ).fetchone()[0] == int(present)
            assert db.execute(
                "SELECT cfr_flag_30d FROM outcomes WHERE outcome_id = 'o2'"
            ).fetchone()[0] == int(present)
            assert tuple(db.execute(
                "SELECT survived_30d, cfr_flag_30d FROM outcomes WHERE outcome_id = 'o1'"
            ).fetchone()) == (1, 0)  # fmt: skip

    omitted = run()
    check_escaped(omitted, available=False, present=True)
    assert omitted["attributions"] == report["attributions"]
    assert omitted["pr_survival"] == report["pr_survival"]
    assert omitted["unplanned_rework"] == report["unplanned_rework"]
    check_escaped(run("--inputs", str(tmp_path / "missing.json")), available=False, present=True)
    inputs.write_text(json.dumps({"owner/other": {"beads": []}}))
    check_escaped(run("--inputs", str(inputs)), available=False, present=True)
    inputs.write_text(json.dumps({REPO: {"beads": []}}))
    empty = run("--inputs", str(inputs))
    check_escaped(empty, available=True, present=False)
    assert empty["incomplete_outcome_ids"] == ["o1"]


@pytest.mark.parametrize("snapshot", ["cached", "legacy", "supplied"])
def test_beads_snapshot_holds_rework_until_new_bead_is_covered(
    tmp_path: Path,
    store: FleetOutcomeStore,
    snapshot: str,
) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 40 * DAY
    a = work.commit({"app.py": lines("a", 10)}, "feat: app (#1)", t0)
    seed(store, [outcome("o1", a, t0, bead="b1", pr=1, gates=FULL)])
    root = tmp_path / "remote"
    bare = root / "owner" / "project.git"
    bare.parent.mkdir(parents=True)
    work.git("clone", "-q", "--bare", str(work.path), str(bare))
    auditor = FleetGitAuditor(store, manager(tmp_path, root))
    old_bead = {"id": "b1"}
    before = auditor.audit_repo(REPO, now=NOW, beads=[old_bead])
    assert before.cfr[(30, "all")] == fleet_git_audit.Rate(1, 0, 0.0)
    if snapshot == "legacy":
        with store._connect() as db:
            db.execute(
                "UPDATE git_audit_inputs SET bead_plan = '[{}, {}]' WHERE repo_slug = ?", (REPO,)
            )

    b = work.commit({"app.py": lines("b", 10)}, "feat: planned rewrite (#2)", t0 + DAY)
    work.git("--git-dir", str(bare), "fetch", "-q", str(work.path), "main:main")
    seed(store, [outcome("o2", b, t0 + DAY, bead="b2", pr=2, gates=FULL)])

    stale = auditor.audit_repo(
        REPO, now=NOW + HOUR, beads=[old_bead] if snapshot == "supplied" else None
    )
    assert stale.incomplete_outcome_ids == ("o1",)
    assert stale.attributions == ()
    assert stale.cfr[(30, "all")] == fleet_git_audit.Rate(1, 0, 0.0)
    assert stale.qar_pending[30] == 1
    with store._connect() as db:
        assert tuple(db.execute(
            "SELECT survived_30d, cfr_flag_30d FROM outcomes WHERE outcome_id = 'o1'"
        ).fetchone()) == (1, 0)  # fmt: skip

    new_bead = {"id": "b2", "dependencies": [{"depends_on_id": "b1", "type": "blocks"}]}
    fresh = auditor.audit_repo(REPO, now=NOW + 2 * HOUR, fetch=False, beads=[old_bead, new_bead])
    assert fresh.incomplete_outcome_ids == () and fresh.attributions == ()
    assert fresh.cfr[(30, "all")] == fleet_git_audit.Rate(2, 0, 0.0)
    assert fresh.qar_pending[30] == 0

    unrelated = auditor.audit_repo(
        REPO, now=NOW + 3 * HOUR, fetch=False, beads=[old_bead, {"id": "b2"}]
    )
    cached = auditor.audit_repo(REPO, now=NOW + 4 * HOUR, fetch=False)
    assert cached.incomplete_outcome_ids == ()
    assert cached.attributions == unrelated.attributions
    assert kinds(cached) == [("revert", "A", "o1", 1.0)]


def test_missing_pr_metadata_keeps_verified_hotfix_until_authoritative_refresh(
    tmp_path: Path, store: FleetOutcomeStore
) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 40 * DAY
    a = work.commit({"app.py": lines("a", 10)}, "feat: app (#1)", t0)
    b = work.commit({"app.py": lines("a", 8) + "new\n"}, "chore: tweak (#2)", t0 + DAY)
    seed(store, [
        outcome("o1", a, t0, pr=1, convoy="convoy"),
        outcome("o2", b, t0 + DAY, pr=2, convoy="convoy"),
    ])  # fmt: skip
    root = tmp_path / "remote"
    (root / "owner").mkdir(parents=True)
    work.git("clone", "-q", "--bare", str(work.path), str(root / "owner" / "project.git"))
    mirrors = manager(tmp_path, root)
    verified = FleetGitAuditor(store, mirrors).audit_repo(
        REPO, now=NOW, pr_meta={2: {"labels": [{"name": "hotfix"}]}}
    )
    assert verified.pr_meta_available and kinds(verified) == [("hotfix", "B", "o1", 1.0)]
    auditor = FleetGitAuditor(store, mirrors)
    omitted = auditor.audit_repo(REPO, now=NOW + HOUR, fetch=False, beads=[])
    assert not omitted.pr_meta_available and omitted.attributions == verified.attributions
    assert omitted.cfr == verified.cfr and omitted.unplanned_rework == verified.unplanned_rework
    with store._connect() as db:
        assert db.execute("SELECT cfr_flag_30d FROM outcomes WHERE outcome_id = 'o1'").fetchone()[0]
        db.execute("DELETE FROM git_audit_inputs WHERE repo_slug = ?", (REPO,))
    unfetched = auditor.audit_repo(REPO, now=NOW + HOUR, fetch=False)
    assert unfetched.incomplete_outcome_ids == ("o1",)
    with store._connect() as db:
        assert db.execute("SELECT cfr_flag_30d FROM outcomes WHERE outcome_id = 'o1'").fetchone()[0]
        assert db.execute("SELECT failure_type FROM failure_attributions").fetchone()[0] == "hotfix"
    refreshed = auditor.audit_repo(REPO, now=NOW + 2 * HOUR, fetch=False, pr_meta={})
    assert refreshed.pr_meta_available and refreshed.attributions == ()
    assert refreshed.cfr[(30, "all")].hits == 0
    assert refreshed.unplanned_rework[(30, "all")].hits == 0
    assert auditor.audit_repo(REPO, now=NOW + 3 * HOUR, fetch=False).attributions == ()


def test_auditor_validates_inputs(tmp_path: Path, store: FleetOutcomeStore) -> None:
    root, _ = build_remote(tmp_path)
    auditor = FleetGitAuditor(store, manager(tmp_path, root), config=AuditConfig(max_commits=50))
    with pytest.raises(ValueError, match="invalid audit timestamp"):
        auditor.audit_repo(REPO, now=cast(Any, "soon"))
    with pytest.raises(ValueError, match="invalid repository slug"):
        auditor.audit_repo("../x")
    with pytest.raises(GitAuditError):
        auditor.audit_repo(REPO, fetch=False, now=NOW)  # mirror was never cloned
    assert auditor.audit_repo(REPO).audited == 0  # live clock, empty store


def test_worker_audits_every_repo_and_survives_failures(caplog: pytest.LogCaptureFixture) -> None:
    stop = threading.Event()
    seen: list[tuple[str, tuple[Any, ...], Any]] = []

    class Auditor:
        def audit_repo(self, slug: str, *, beads: Any, pr_meta: Any) -> None:
            seen.append((slug, tuple(beads), pr_meta))
            if slug == "o/bad":
                raise GitAuditError(f"leaky {TOKEN}")
            if slug == "o/last":
                stop.set()

    worker = GitAuditWorker(
        Auditor(),
        lambda: ["o/bad", "o/ok", "o/last", "o/skipped"],
        stop,
        beads=lambda slug: [{"id": slug}],
        pr_meta=lambda slug: {1: {"title": slug}},
        interval_s=0.01,
    )
    with caplog.at_level(logging.WARNING):
        worker.start()
        worker.join(5)
    assert not worker.is_alive() and worker.daemon
    assert [s for s, *_ in seen] == ["o/bad", "o/ok", "o/last"]
    assert seen[1] == ("o/ok", ({"id": "o/ok"},), {1: {"title": "o/ok"}})
    assert "Fleet git audit failed (GitAuditError)" in caplog.text and TOKEN not in caplog.text


def test_worker_without_providers_and_with_broken_discovery(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stop = threading.Event()
    calls = []

    def repos() -> list[str]:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("discovery")
        return ["o/r"]

    seen: list[Any] = []

    class Auditor:
        def audit_repo(self, slug: str, *, beads: Any, pr_meta: Any) -> None:
            seen.append((slug, beads, pr_meta))
            stop.set()

    worker = GitAuditWorker(Auditor(), repos, stop, interval_s=0.0)
    with caplog.at_level(logging.WARNING):
        worker.start()
        worker.join(5)
    assert seen == [("o/r", None, None)] and "repo discovery failed (RuntimeError)" in caplog.text

    done = threading.Event()
    done.set()
    idle = GitAuditWorker(Auditor(), repos, done)
    idle.run()  # already shut down: returns immediately

    mid = threading.Event()

    def stopping() -> list[str]:
        mid.set()
        return ["o/r"]

    GitAuditWorker(Auditor(), stopping, mid).run()
    assert len(seen) == 1


def test_prebuilt_bead_records_are_accepted(tmp_path: Path) -> None:
    work = Work(tmp_path / "w")
    t0 = NOW - 40 * DAY
    work.commit({"README.md": "x\n"}, "init", t0 - DAY)
    a = work.commit({"app.py": lines("a", 10)}, "feat: app (#1)", t0)
    rows = [outcome("o1", a, t0, pr=1, bead="feat-1")]
    bug = BeadRecord("bug-1", "bug", created=t0 + DAY, links=(("discovered-from", "feat-1"),))
    report = analyze(work, rows, beads=[bug])
    assert kinds(report) == [("escaped_bug", "C_explicit", "o1", 1.0)]


def test_log_skips_records_with_unusable_timestamps(monkeypatch: pytest.MonkeyPatch) -> None:
    good, bad = "a" * 40, "b" * 40
    out = f"{good}\x1f\x1f1700000000\x1fs\x1fb\x1e\n{bad}\x1f\x1f99999999999999999999\x1fs\x1fb\x1e"
    monkeypatch.setattr(fleet_git_audit.subprocess, "run", _Recorder(stdout=out.encode()))
    commits = GitReader(_GitRunner(), Path("/m")).log(10)
    assert [c.sha for c in commits] == [good]
