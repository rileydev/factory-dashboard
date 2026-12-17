"""Read-only git mirrors and longitudinal quality auditing on the Fleet host.

The Fleet host keeps one bare mirror per tracked repository under
``<state_dir>/mirrors/<owner>--<repo>.git`` and fetches it hourly. From the mirror
alone (no workspace has to be online) this module computes:

* Tier A/B/C failure attribution (revert, hotfix, escaped bug / SZZ-lite) with the
  planned-vs-unplanned filter that removes hub-file false positives.
* Matured-cohort ``CFR`` (7d/30d; agent vs human; override vs clean), ``PR_Survival``
  and ``Line_Survival`` (7d/30d/90d), and raw and unplanned ``Rework`` (7d/30d).
* ``QAR`` and the ``GATE_RELAXED`` alert.
* The ``test_lines_deleted_ratio`` / ``skip_marker_delta`` anti-gaming scanner.

Findings are written to :class:`FleetOutcomeStore` and reports are published as JSON
beside each mirror, with any incomplete outcomes identified. The hourly runner's options are
available via ``python -m factory_dashboard.fleet_git_audit --help``. Git runs through
``subprocess`` with an argument vector, strict timeouts, and a scrubbed environment.

Design notes
------------
* A single pass over the first-parent history blames the deleted/replaced hunks of every
  commit ``C`` at ``C^1`` and maps each blamed line back to the pull request that
  introduced it. Those *loss events* feed survival, disguised reverts, hotfix attribution
  and SZZ-lite, so no per-window re-blaming is needed.
* A pull request's commit set is ``M ^M^1`` for merge commits, ``{M}`` for squash merges,
  and a first-parent range for rebase merges with landed SHAs supplied through ``pr_meta``.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from itertools import batched, chain
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from factory_dashboard.analytics import EPIC_TYPES
from factory_dashboard.fleet_github import GitHubCollectionError, load_github_token
from factory_dashboard.fleet_store import FleetOutcomeStore, Row, _instant, _upsert, _utc
from factory_dashboard.outcomes_quality import _FACTORY_LINES, _GATE_OVERRIDE, _PR_URL, gate_flags
from factory_dashboard.telemetry import scrub_secret

logger = logging.getLogger(__name__)

AUDIT_INTERVAL_S = 3600
MATURITY_WINDOWS = (7, 14, 30, 90)
CFR_WINDOWS = (7, 30)
REWORK_WINDOWS = (7, 30)
SURVIVAL_WINDOWS = (7, 30, 90)
QAR_WINDOWS = (14, 30)
DAY = dt.timedelta(days=1)

_OWNER_RE = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")
_REPO_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}")
_HEX_RE = re.compile(r"[0-9a-f]{7,64}", re.IGNORECASE)
_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_USERINFO_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@")
_AUTH_RE = re.compile(r"(?i)(authorization:\s*(?:basic|bearer|token)?\s*)[^\s\"']+")
_TOKEN_PREFIX_RE = re.compile(r"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{8,}")
_FIX_RE = re.compile(r"(?:fix|hotfix)(?:\([^)\n]*\))?!?:", re.IGNORECASE)
_REVERT_SUBJECT_RE = re.compile(r'Revert "(.*)"', re.DOTALL)
_REVERTS_COMMIT_RE = re.compile(r"This reverts commit ([0-9a-f]{7,64})", re.IGNORECASE)
_MERGE_SUBJECT_RE = re.compile(r"Merge pull request #\d+")
_PR_REF_RE = re.compile(r"#(\d+)\b")
_BUG_PR_REF_RE = re.compile(r"(?<![\w./-])(?:([\w.-]+/[\w.-]+))?#(\d{1,12})\b")
_SQUASH_SUFFIX_RE = re.compile(r" \(#(\d+)\)$")
_WORD_RE = re.compile(r"[\w.-]+")
_HUNK_RE = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_BLAME_HEADER_RE = re.compile(r"([0-9a-f]{40}(?:[0-9a-f]{24})?) (\d+) \d+(?: \d+)?")
_GITLINK_MODE_RE = re.compile(r"(?:index \S+|(?:new|deleted) file mode) 160000")
_GATE_TOKEN_RE = re.compile(r"([A-Za-z_]+)(\d*)")
_C_ESCAPE_RE = re.compile(r"\\([0-7]{3}|.)")
_SKIP_MARKER_RE = re.compile(
    r"@pytest\.mark\.(?:skip|skipif|xfail)\b|\bpytest\.(?:skip|xfail)\(|@unittest\.skip"
    r"|\b(?:it|test|describe)\.skip\b|#\s*type:\s*ignore|#\s*noqa\b"
)
_TEST_DIRS = frozenset({"test", "tests", "__tests__", "spec", "specs"})
_TEST_SUFFIXES = (
    "_test.py", "_test.go", ".test.js", ".test.jsx", ".test.ts", ".test.tsx",
    ".spec.js", ".spec.jsx", ".spec.ts", ".spec.tsx",
)  # fmt: skip
_BUG_LABELS = frozenset({"bug", "regression", "escaped-defect"})
_HOTFIX_LABELS = frozenset({"hotfix", "regression", "incident"})
_ESCAPE_LINKS = frozenset({"discovered-from", "causes"})
_PARENT_LINKS = frozenset({"parent-child", "parent_child", "parent", "child-of"})
_LEVELS_AUTONOMOUS = frozenset({"L0", "L1"})
_LEVELS_CLEAN = frozenset({"L0", "L1", "L2"})
_ENV_PASSTHROUGH = (
    "PATH", "TMPDIR", "LANG", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy",
)  # fmt: skip
_NO_PUSH_URL = "disabled://read-only-mirror"
_MAX_OUTPUT_BYTES = 128 * 1024 * 1024


class GitAuditError(RuntimeError):
    """A git or mirror failure with a credential-free message."""


@dataclass(frozen=True)
class AuditConfig:
    """Thresholds from plan sections 2.1B, 2.2 (Dim 2/3.2) and 7.3."""

    horizon_days: int = 120
    max_commits: int = 5000
    max_files_per_commit: int = 200  # blame batch size, not a limit on audited files
    deadline_s: float = 900.0
    revert_line_ratio: float = 0.6
    revert_window: dt.timedelta = 30 * DAY
    explicit_revert_window: dt.timedelta = 90 * DAY
    hotfix_window: dt.timedelta = dt.timedelta(hours=72)  # 7 days for the sensitivity run
    hotfix_origin_lookback: dt.timedelta = 14 * DAY
    szz_lookback: dt.timedelta = 30 * DAY
    bug_link_window: dt.timedelta = 90 * DAY
    primary_overlap: float = 0.5
    test_deletion_ratio: float = 0.5
    test_deletion_min_lines: int = 10
    skip_marker_delta_warn: int = 3
    required_gates: tuple[tuple[str, int], ...] = (
        ("rlean", 2),
        ("vis", 1),
        ("cov", 80),
        ("runson", 1),
        ("protected", 1),
        ("secrets", 1),
        ("socket", 1),
    )
    gate_period_days: int = 14
    gate_relaxed_tar_jump: float = 0.15
    gate_soften_drop: float = 0.10
    gate_min_n: int = 3


# --------------------------------------------------------------------------- git runner
def validate_repo_slug(slug: str) -> tuple[str, str]:
    """Return ``(owner, repo)`` or raise ``ValueError`` for anything not a GitHub slug."""
    owner, sep, repo = slug.partition("/") if isinstance(slug, str) else ("", "", "")
    if (
        not sep
        or len(owner) > 39
        or not _OWNER_RE.fullmatch(owner)
        or not _REPO_RE.fullmatch(repo)
        or repo.endswith(".git")
    ):
        raise ValueError(f"invalid repository slug: {str(slug)[:80]!r}")
    return owner, repo


def scrub_git_text(text: str, token: str = "") -> str:
    """Remove the token (raw, header-encoded) and any URL credentials from git output."""
    if token:
        text = scrub_secret(text, token)
        text = scrub_secret(text, base64.b64encode(f"x-access-token:{token}".encode()).decode())
    text = _USERINFO_RE.sub(r"\1***@", text)
    text = _AUTH_RE.sub(r"\1[REDACTED]", text)
    return _TOKEN_PREFIX_RE.sub("[REDACTED]", text)


def _subcommand(args: Sequence[str]) -> str:
    """The git subcommand, skipping global ``-c key=value`` pairs."""
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg == "-c":
            skip = True
        elif not arg.startswith("-"):
            return arg
    return "git"


class _GitRunner:
    """Run git with an allow-listed environment, a timeout, and scrubbed errors."""

    def __init__(
        self,
        *,
        token: str = "",
        base_url: str = "",
        allowed_protocols: str = "https",
        timeout_s: float = 60.0,
    ) -> None:
        self.token = token
        self.timeout_s = timeout_s
        env = {key: os.environ[key] for key in _ENV_PASSTHROUGH if key in os.environ}
        env.update(
            {
                "HOME": os.devnull,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_ASKPASS": "true",
                "GIT_ALLOW_PROTOCOL": allowed_protocols,
                "GIT_PAGER": "cat",
                "GIT_OPTIONAL_LOCKS": "0",
                "LC_ALL": "C",
            }
        )
        if token and urlsplit(base_url).scheme == "https":
            # Scope the credential to the configured origin and keep it off argv and disk.
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            origin = base_url.rstrip("/")
            env.update(
                {
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": f"http.{origin}/.extraheader",
                    "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
                }
            )
        self.env = env

    def run(self, *args: str, git_dir: Path | None = None, timeout_s: float | None = None) -> str:
        command = ["git", "-c", "core.quotePath=false", "-c", "gc.autoDetach=false"]
        if git_dir is not None:
            command.append(f"--git-dir={git_dir}")
        command.extend(args)
        name = _subcommand(args)
        try:
            done = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                env=self.env,
                timeout=timeout_s or self.timeout_s,
                check=False,
                shell=False,
            )
        except subprocess.TimeoutExpired:
            raise GitAuditError(f"git {name} timed out") from None
        except OSError as exc:
            raise GitAuditError(f"git {name} could not run ({type(exc).__name__})") from None
        if done.returncode != 0:
            detail = scrub_git_text(done.stderr.decode("utf-8", "replace"), self.token)
            raise GitAuditError(f"git {name} failed ({done.returncode}): {detail.strip()[:400]}")
        if len(done.stdout) > _MAX_OUTPUT_BYTES:
            raise GitAuditError(f"git {name} output exceeded {_MAX_OUTPUT_BYTES} bytes")
        return done.stdout.decode("utf-8", "replace")


# --------------------------------------------------------------------------- mirrors
class GitMirrorManager:
    """Clone and fetch bare mirrors; never push, never rewrite an existing remote."""

    def __init__(
        self,
        state_dir: Path,
        *,
        token: str = "",
        base_url: str = "https://github.com",
        allowed_protocols: str = "https",
        git_timeout_s: float = 60.0,
        clone_timeout_s: float = 600.0,
        fetch_timeout_s: float = 300.0,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in ("https", "file") or "@" in parts.netloc or parts.query:
            raise ValueError("mirror base URL must be an https or file URL without credentials")
        self.state_dir = Path(state_dir).absolute()
        self.base_url = base_url.rstrip("/")
        self.clone_timeout_s = clone_timeout_s
        self.fetch_timeout_s = fetch_timeout_s
        self.runner = _GitRunner(
            token=token,
            base_url=self.base_url,
            allowed_protocols=allowed_protocols,
            timeout_s=git_timeout_s,
        )
        self._lock = threading.Lock()

    @property
    def mirrors_dir(self) -> Path:
        return self.state_dir / "mirrors"

    def mirror_path(self, slug: str) -> Path:
        owner, repo = validate_repo_slug(slug)
        return self.mirrors_dir / f"{owner}--{repo}.git"

    def remote_url(self, slug: str) -> str:
        owner, repo = validate_repo_slug(slug)
        return f"{self.base_url}/{owner}/{repo}.git"

    def _check_mirrors_dir(self, *, create: bool) -> Path:
        mirrors = self.mirrors_dir
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        if ".." in mirrors.parts:
            raise GitAuditError("unsafe mirror directory: parent traversal")
        try:
            fd = os.open(mirrors.anchor, flags)
            try:
                for part in mirrors.parts[1:]:
                    try:
                        child = os.open(part, flags, dir_fd=fd)
                    except FileNotFoundError:
                        if not create:
                            raise
                        with suppress(FileExistsError):
                            os.mkdir(part, mode=0o700, dir_fd=fd)
                        child = os.open(part, flags, dir_fd=fd)
                    os.close(fd)
                    fd = child
                if os.fstat(fd).st_uid != os.geteuid():
                    raise GitAuditError("mirror directory is owned by another user")
                if create:
                    os.fchmod(fd, 0o700)
            finally:
                os.close(fd)
        except OSError as exc:
            raise GitAuditError(f"unsafe mirror directory ({type(exc).__name__})") from None
        return mirrors

    def _check_mirror(self, path: Path, slug: str) -> None:
        try:
            info = path.lstat()
        except OSError as exc:
            detail = f"cannot access mirror {path.name} ({type(exc).__name__})"
            raise GitAuditError(detail) from None
        if not stat.S_ISDIR(info.st_mode):
            raise GitAuditError(f"unsafe mirror path: {path.name}")
        if info.st_uid != os.geteuid():
            raise GitAuditError(f"mirror path is owned by another user: {path.name}")
        if self.runner.run("rev-parse", "--is-bare-repository", git_dir=path).strip() != "true":
            raise GitAuditError(f"mirror is not a bare repository: {path.name}")
        origin = self.runner.run("config", "--get", "remote.origin.url", git_dir=path).strip()
        if origin != self.remote_url(slug):
            # Never repoint an existing mirror at a different remote.
            raise GitAuditError(f"mirror origin does not match {slug}")

    def existing(self, slug: str) -> Path:
        """Return the validated local mirror without modifying it or contacting its origin."""
        path = self.mirror_path(slug)
        with self._lock:
            self._check_mirrors_dir(create=False)
            self._check_mirror(path, slug)
        return path

    def sync(self, slug: str) -> Path:
        """Clone on first use, otherwise fetch and refresh the mirror's default branch."""
        path = self.mirror_path(slug)
        with self._lock:
            mirrors = self._check_mirrors_dir(create=True)
            if path.is_symlink():
                raise GitAuditError(f"unsafe mirror path: {path.name}")
            if path.exists():
                self._check_mirror(path, slug)
                self.runner.run(
                    "fetch", "--prune", "--quiet", "--no-tags", "origin",
                    git_dir=path, timeout_s=self.fetch_timeout_s,
                )  # fmt: skip
                self._refresh_head(path)
                return path
            staging = Path(tempfile.mkdtemp(prefix=f".{path.name}.", dir=mirrors))
            try:
                self._clone(slug, staging)
                os.rename(staging, path)
            except BaseException:
                shutil.rmtree(staging, ignore_errors=True)
                raise
            return path

    def _refresh_head(self, path: Path) -> None:
        run = self.runner.run
        advertised = run("ls-remote", "--symref", "origin", "HEAD", git_dir=path)
        for line in advertised.splitlines():
            target, _, name = line.partition("\t")
            if name == "HEAD" and target.startswith("ref: refs/heads/"):
                ref = target.removeprefix("ref: ")
                # The advertised branch may have changed since the fetch.
                run("show-ref", "--verify", "--", ref, git_dir=path)
                run("symbolic-ref", "HEAD", ref, git_dir=path)
                break

    def _clone(self, slug: str, staging: Path) -> None:
        run = self.runner.run
        run(
            "clone", "--bare", "--no-tags", "--template=", "--quiet", "--",
            self.remote_url(slug), str(staging),
            timeout_s=self.clone_timeout_s,
        )  # fmt: skip
        # Track branches only, and make accidental pushes fail locally.
        run("config", "remote.origin.fetch", "+refs/heads/*:refs/heads/*", git_dir=staging)
        run("config", "remote.origin.pushurl", _NO_PUSH_URL, git_dir=staging)
        run("config", "gc.auto", "0", git_dir=staging)


# --------------------------------------------------------------------------- git reading
@dataclass(frozen=True)
class Commit:
    sha: str
    parents: tuple[str, ...]
    ts: dt.datetime
    subject: str
    body: str

    @property
    def title(self) -> str:
        """The PR title: GitHub merge commits carry it on the first body line."""
        if _MERGE_SUBJECT_RE.match(self.subject):
            return next((ln.strip() for ln in self.body.splitlines() if ln.strip()), self.subject)
        return self.subject


@dataclass
class Hunk:
    old_start: int
    old_count: int
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)


@dataclass
class FileDiff:
    old_path: str | None = None
    new_path: str | None = None
    hunks: list[Hunk] = field(default_factory=list)


def _unquote(path: str) -> str:
    path = path.rstrip("\t")
    if len(path) >= 2 and path[0] == path[-1] == '"':
        simple = {"t": "\t", "n": "\n", '"': '"', "\\": "\\"}

        def decode(match: re.Match[str]) -> str:
            code = match.group(1)
            return (
                chr(int(code, 8)) if len(code) == 3 and code.isdigit() else simple.get(code, code)
            )

        return _C_ESCAPE_RE.sub(decode, path[1:-1])
    return path


def _side(path: str, prefix: str) -> str | None:
    path = _unquote(path)
    if path == "/dev/null":
        return None
    return path[2:] if path.startswith(prefix) else path


def parse_patch(text: str) -> list[FileDiff]:
    """Parse ``git diff -U0`` output, trusting hunk counts over line prefixes."""
    files: list[FileDiff] = []
    current: FileDiff | None = None
    hunk: Hunk | None = None
    remaining_old = remaining_new = 0
    for line in text.split("\n"):
        if hunk is not None and (remaining_old > 0 or remaining_new > 0):
            if line.startswith("-") and remaining_old > 0:
                hunk.removed.append(line[1:])
                remaining_old -= 1
                continue
            if line.startswith("+") and remaining_new > 0:
                hunk.added.append(line[1:])
                remaining_new -= 1
                continue
            if line.startswith("\\"):
                continue
            remaining_old = remaining_new = 0  # malformed counts: resynchronise
        if line.startswith("\\"):
            continue
        if line.startswith("diff --git "):
            current = FileDiff()
            files.append(current)
            hunk = None
        elif current is None:
            continue
        elif _GITLINK_MODE_RE.fullmatch(line):
            files.pop()
            current = None
        elif line.startswith("rename from "):
            current.old_path = _unquote(line[12:])
        elif line.startswith("rename to "):
            current.new_path = _unquote(line[10:])
        elif line.startswith("--- ") and hunk is None:
            current.old_path = _side(line[4:], "a/")
        elif line.startswith("+++ ") and hunk is None:
            current.new_path = _side(line[4:], "b/")
        elif match := _HUNK_RE.match(line):
            old_count = 1 if match.group(2) is None else int(match.group(2))
            new_count = 1 if match.group(4) is None else int(match.group(4))
            hunk = Hunk(int(match.group(1)), old_count)
            current.hunks.append(hunk)
            remaining_old, remaining_new = old_count, new_count
    return files


type BlamedLine = tuple[str, str, int]  # introducing commit, original path, original line number


class GitReader:
    """Read history from one bare mirror."""

    def __init__(self, runner: _GitRunner, git_dir: Path) -> None:
        self.runner = runner
        self.git_dir = git_dir

    def log(self, limit: int) -> list[Commit]:
        text = self.runner.run(
            "log", "--first-parent", f"--max-count={int(limit)}",
            "--format=%H%x1f%P%x1f%ct%x1f%s%x1f%b%x1e", "HEAD", "--",
            git_dir=self.git_dir,
        )  # fmt: skip
        commits = []
        for record in text.split("\x1e"):
            fields = record.lstrip("\n").split("\x1f")
            if len(fields) != 5 or not _FULL_SHA_RE.fullmatch(fields[0]):
                continue
            try:
                ts = dt.datetime.fromtimestamp(int(fields[2]), dt.UTC)
            except (ValueError, OverflowError, OSError):
                continue
            parents = tuple(p for p in fields[1].split() if _FULL_SHA_RE.fullmatch(p))
            commits.append(Commit(fields[0], parents, ts, fields[3], fields[4]))
        return commits

    def commit_set(self, commit: Commit) -> frozenset[str]:
        """Commits a merge brought in (``M ^M^1``); squash and rebase merges are just ``M``."""
        if len(commit.parents) < 2:
            return frozenset({commit.sha})
        text = self.runner.run(
            "rev-list", commit.sha, f"^{commit.parents[0]}", "--", git_dir=self.git_dir
        )
        return frozenset(sha for sha in text.split() if _FULL_SHA_RE.fullmatch(sha)) | {commit.sha}

    def messages(self, shas: Iterable[str]) -> Iterable[str]:
        for chunk in batched(shas, 100):
            yield self.runner.run(
                "log", "--no-walk", "--format=%B", *chunk, "--", git_dir=self.git_dir
            )

    def patch(self, commit: Commit, *, ignore_whitespace: bool = False) -> list[FileDiff]:
        """Diff a landed change against its base, or the empty tree for a root."""
        if commit.parents:
            before = commit.parents[0]
        else:
            before = self.runner.run("hash-object", "-t", "tree", "--stdin", git_dir=self.git_dir)
            before = before.strip()
        whitespace = ("-w",) if ignore_whitespace else ()
        args = ("diff", *whitespace, "-U0", "--no-color", "--no-ext-diff", "--no-textconv", "-M",
                "--submodule=short", before, commit.sha, "--")  # fmt: skip
        return parse_patch(self.runner.run(*args, git_dir=self.git_dir))

    def blame(
        self, rev: str, path: str, ranges: Sequence[tuple[int, int]]
    ) -> list[BlamedLine] | None:
        """Identify each non-blank line by its original commit, path and position."""
        lines: list[BlamedLine] = []
        for chunk in batched(ranges, 100):
            args = ["blame", "--porcelain", "-w"]
            for start, end in chunk:
                args += ["-L", f"{start},{end}"]
            try:
                text = self.runner.run(*args, rev, "--", path, git_dir=self.git_dir)
            except GitAuditError as exc:
                logger.debug("git blame skipped for one file: %s", exc)
                return None
            paths: dict[str, str] = {}
            sha, original = "", 0
            for line in text.split("\n"):
                if line.startswith("\t") and line.strip():
                    lines.append((sha, paths[sha], original))
                elif line.startswith("filename "):
                    paths[sha] = _unquote(line[9:])
                elif match := _BLAME_HEADER_RE.fullmatch(line):
                    sha = match.group(1)
                    original = int(match.group(2))
        return lines


# --------------------------------------------------------------------------- inputs
@dataclass(frozen=True)
class BeadRecord:
    """The Beads fields attribution needs (``bd list --all --json`` shape)."""

    bead_id: str
    issue_type: str = ""
    labels: frozenset[str] = frozenset()
    created: dt.datetime | None = None
    parents: frozenset[str] = frozenset()
    links: tuple[tuple[str, str], ...] = ()
    text: str = ""

    @property
    def is_bug(self) -> bool:
        return self.issue_type == "bug" or bool(self.labels & _BUG_LABELS)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> BeadRecord | None:
        bead_id = raw.get("id") or raw.get("bead_id")
        if not isinstance(bead_id, str) or not bead_id:
            return None
        labels = raw.get("labels")
        links: list[tuple[str, str]] = []
        parents: set[str] = set()
        for key in ("parent", "parent_id"):
            if isinstance(parent := raw.get(key), str) and parent:
                parents.add(parent)
        for key in ("dependencies", "dependents"):
            entries = raw.get(key)
            for entry in entries if isinstance(entries, list) else ():
                if not isinstance(entry, Mapping):
                    continue
                other = entry.get("depends_on_id") or entry.get("id") or entry.get("target")
                if key == "dependents":
                    other = entry.get("issue_id") or other
                kind = entry.get("type") or entry.get("dependency_type")
                if not isinstance(other, str) or not isinstance(kind, str) or other == bead_id:
                    continue
                if kind == "tracks" and key == "dependents":
                    parents.add(other)
                    continue
                if kind in _PARENT_LINKS and key == "dependencies":
                    parents.add(other)
                links.append((kind, other))
        text = "\n".join(
            raw[key][:20000]
            for key in ("title", "description", "notes", "close_reason")
            if isinstance(raw.get(key), str)
        )
        return cls(
            bead_id=bead_id,
            issue_type=str(raw.get("issue_type") or ""),
            labels=frozenset(x for x in labels if isinstance(x, str))
            if isinstance(labels, list)
            else frozenset(),
            created=_instant(raw.get("created_at") or raw.get("created_ts")),
            parents=frozenset(parents),
            links=tuple(links),
            text=text,
        )


@dataclass(frozen=True)
class _Outcome:
    outcome_id: str
    bead_id: str | None
    pr_number: int | None
    convoy_id: str | None
    cohort: str | None
    work_line: str | None
    merged: dt.datetime
    merge_sha: str | None
    level: str | None
    gates: dict[str, int] | None
    gate_override: bool

    @classmethod
    def from_row(cls, row: Row) -> _Outcome | None:
        def text(key: str) -> str | None:
            value = row.get(key)
            return value if isinstance(value, str) and value else None

        outcome_id, sha = text("outcome_id"), text("merge_sha")
        merged = _instant(row.get("merged_ts"))
        if outcome_id is None or merged is None:
            return None
        pr = row.get("pr_number")
        flags = row.get("gate_flags")
        if isinstance(flags, str):
            try:
                flags = json.loads(flags)
            except ValueError:
                pass
        return cls(
            outcome_id=outcome_id,
            bead_id=text("bead_id"),
            pr_number=pr if type(pr) is int else None,
            convoy_id=text("convoy_id"),
            cohort=text("cohort"),
            work_line=text("work_line"),
            merged=merged,
            merge_sha=sha.lower() if sha and _HEX_RE.fullmatch(sha) else None,
            level=text("autonomy_level"),
            gates=_gate_evidence(row.get("gate_flags")),
            gate_override=(
                text("l3_subtype") == "L3-gate"
                or row.get("gate_override") is True
                or any(_GATE_OVERRIDE.search(flag) for flag in gate_flags(flags))
            ),
        )

    @property
    def factory_shipped(self) -> bool:
        if self.work_line is not None:
            return self.work_line in _FACTORY_LINES
        # Older warehouse rows may have a cohort but no work-line label.
        return bool(self.cohort and self.cohort.startswith("agent"))


def parse_gate_flags(value: Any) -> dict[str, int]:
    """Parse ``rlean2,vis1,cov80`` (CSV, JSON list, or sequence) into ``{gate: level}``."""
    return _gate_evidence(value) or {}


def _gate_evidence(value: Any) -> dict[str, int] | None:
    if isinstance(value, str):
        if not value.strip():
            return None
        try:
            value = json.loads(value)
        except ValueError:
            value = re.split(r"[,\s]+", value)
    if not isinstance(value, (list, tuple)):
        return None
    gates: dict[str, int] = {}
    for token in value:
        if isinstance(token, str) and (match := _GATE_TOKEN_RE.fullmatch(token.strip())):
            gates[match.group(1).lower()] = int(match.group(2)) if match.group(2) else 1
    return gates


def _pr_evidence(
    source: Mapping[int, Mapping[str, Any]],
) -> dict[int, dict[str, Any]]:
    """Keep the PR metadata fields that the Git audit uses."""
    evidence = {}
    for pr, meta in source.items():
        title = meta.get("title")
        labels = (item.get("name") if isinstance(item, Mapping) else item
                  for item in meta.get("labels") or ())  # fmt: skip
        evidence[pr] = {
            "title": title if isinstance(title, str) else None,
            "labels": [label for label in labels if isinstance(label, str)],
            "commits": [sha for sha in meta.get("commits") or () if isinstance(sha, str)],
        }
    return evidence


# --------------------------------------------------------------------------- results
@dataclass(frozen=True)
class FailureAttribution:
    id: str
    repo_slug: str
    failure_type: str
    failure_ref: str | None
    originating_outcome_id: str
    weight: float | None
    attribution_tier: str | None
    detected: dt.datetime

    def as_row(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "repo_slug": self.repo_slug,
            "failure_type": self.failure_type,
            "failure_ref": self.failure_ref,
            "originating_outcome_id": self.originating_outcome_id,
            "weight": self.weight,
            "attribution_tier": self.attribution_tier,
            "detected_ts": self.detected,
        }


@dataclass(frozen=True)
class TestAudit:
    __test__ = False  # not a pytest class

    outcome_id: str
    test_lines_added: int
    test_lines_deleted: int
    test_lines_deleted_ratio: float | None
    skip_marker_added: int
    skip_marker_removed: int
    warning: bool

    @property
    def skip_marker_delta(self) -> int:
        return self.skip_marker_added - self.skip_marker_removed


@dataclass(frozen=True)
class OutcomeAudit:
    outcome_id: str
    merged: dt.datetime
    cohort: str | None
    added_lines: int
    survived: Mapping[int, bool]
    line_survival: Mapping[int, float | None]
    unplanned_line_survival: Mapping[int, float | None]
    unplanned_eligible_lines: Mapping[int, int]
    unplanned_surviving_lines: Mapping[int, int]
    failed: Mapping[int, bool]
    escaped: Mapping[int, bool]
    reworked: Mapping[int, bool]
    unplanned_reworked: Mapping[int, bool]
    test: TestAudit | None


@dataclass(frozen=True)
class Rate:
    n: int
    hits: int
    rate: float | None


@dataclass(frozen=True)
class LineSurvival:
    n: int
    raw: float | None
    unplanned: float | None
    eligible_lines: int = field(default=0, compare=False)
    surviving_lines: int = field(default=0, compare=False)


@dataclass(frozen=True)
class GateRelaxed:
    alert: bool
    tar_current: float | None
    tar_previous: float | None
    tar_delta_pp: float | None
    softened_gates: tuple[str, ...]
    n_current: int
    n_previous: int


@dataclass(frozen=True)
class RepoAuditReport:
    repo_slug: str
    generated: dt.datetime
    audited: int
    unresolved: int
    skipped_commits: int
    incomplete_outcome_ids: tuple[str, ...]
    beads_available: bool
    pr_meta_available: bool
    attributions: tuple[FailureAttribution, ...]
    outcomes: tuple[OutcomeAudit, ...]
    cfr: Mapping[tuple[int, str], Rate]
    pr_survival: Mapping[tuple[int, str], Rate]
    line_survival: Mapping[tuple[int, str], LineSurvival]
    rework: Mapping[tuple[int, str], Rate]
    unplanned_rework: Mapping[tuple[int, str], Rate]
    qar: Mapping[int, Rate]
    qar_pending: Mapping[int, int]
    gate_relaxed: GateRelaxed
    test_flags: tuple[TestAudit, ...]


def _rate(hits: int, n: int) -> Rate:
    return Rate(n, hits, hits / n if n else None)


def _segments(cohort: str | None) -> tuple[str, ...]:
    if cohort and cohort.startswith("agent"):
        return ("all", "agent")
    return ("all", "human") if cohort == "human" else ("all",)


def _is_test_path(path: str) -> bool:
    parts = path.lower().split("/")
    name = parts[-1]
    return (
        any(part in _TEST_DIRS for part in parts[:-1])
        or name.startswith("test_")
        or name == "conftest.py"
        or name.endswith(_TEST_SUFFIXES)
    )


def scan_patch(outcome_id: str, files: Iterable[FileDiff], cfg: AuditConfig) -> TestAudit:
    """Count test-line churn and net-new skip/type-ignore/noqa markers in one patch."""
    added = deleted = marker_added = marker_removed = 0
    for diff in files:
        old_is_test = _is_test_path(diff.old_path or "")
        new_is_test = _is_test_path(diff.new_path or "")
        for hunk in diff.hunks:
            if new_is_test:
                added += sum(1 for line in hunk.added if line.strip())
            if old_is_test:
                deleted += sum(1 for line in hunk.removed if line.strip())
            marker_added += sum(len(_SKIP_MARKER_RE.findall(line)) for line in hunk.added)
            marker_removed += sum(len(_SKIP_MARKER_RE.findall(line)) for line in hunk.removed)
    churn = added + deleted
    ratio = deleted / churn if churn else None
    warning = (
        ratio is not None
        and deleted >= cfg.test_deletion_min_lines
        and ratio >= cfg.test_deletion_ratio
    ) or marker_added - marker_removed >= cfg.skip_marker_delta_warn
    return TestAudit(outcome_id, added, deleted, ratio, marker_added, marker_removed, warning)


@dataclass(frozen=True)
class _Loss:
    """Lines of one origin PR that a later first-parent commit deleted or replaced."""

    commit: Commit
    ts: dt.datetime
    modifier: _Outcome | None
    is_fix: bool
    lines: frozenset[BlamedLine]
    total_blamed: int


# --------------------------------------------------------------------------- analysis
class _Audit:
    def __init__(
        self,
        repo_slug: str,
        reader: GitReader,
        rows: Sequence[Row],
        beads: Iterable[Mapping[str, Any] | BeadRecord] | None,
        pr_meta: Mapping[int, Mapping[str, Any]] | None,
        cfg: AuditConfig,
        now: dt.datetime,
    ) -> None:
        self.repo = repo_slug
        self.reader = reader
        self.rows = rows
        self.cfg = cfg
        self.now = now
        self.pr_meta_available = pr_meta is not None
        self.pr_meta = _pr_evidence(pr_meta or {})
        self.started = time.monotonic()
        self.beads: dict[str, BeadRecord] = {}
        self.beads_available = beads is not None
        for raw in beads or ():
            if isinstance(raw, BeadRecord):
                bead = raw
            else:
                bead = BeadRecord.from_mapping(raw) if isinstance(raw, Mapping) else None
            if bead is not None:
                self.beads[bead.bead_id] = bead
        self.bead_parents: dict[str, set[str]] = defaultdict(set)
        self.blocks: dict[str, set[str]] = defaultdict(set)
        self.cached_bead_ids: set[str] = set()
        for bead in self.beads.values():
            self.bead_parents[bead.bead_id].update(bead.parents)
            self.blocks[bead.bead_id].update(
                target for kind, target in bead.links if kind == "blocks"
            )
            if bead.issue_type in EPIC_TYPES:
                for kind, child in bead.links:
                    if kind == "tracks":
                        self.bead_parents[child].add(bead.bead_id)
        self.skipped_commits = 0
        self.incomplete: set[str] = set()
        self.unresolved = 0
        self.outcomes: dict[str, _Outcome] = {}  # representative row for each landed change
        self.linked: dict[str, list[_Outcome]] = {}
        self.by_merge_sha: dict[str, _Outcome] = {}
        self.full_sha: dict[str, str] = {}
        self.by_pr: dict[int, _Outcome] = {}
        self.by_title: dict[str, list[_Outcome]] = defaultdict(list)
        self.owner: dict[str, str] = {}  # commit sha -> originating outcome id
        self.branch_members: dict[str, frozenset[str]] = {}
        self.patches: dict[str, TestAudit] = {}
        self.added: dict[str, int] = {}
        self.losses: dict[str, list[_Loss]] = defaultdict(list)
        self.losses_by_commit: dict[str, list[tuple[str, _Loss]]] = defaultdict(list)
        self.attributions: dict[str, FailureAttribution] = {}

    def restore_planning(self, snapshot: str) -> None:
        parents, blocks, *coverage = json.loads(snapshot)
        self.bead_parents.update({bead: set(ids) for bead, ids in parents.items()})
        self.blocks.update({bead: set(ids) for bead, ids in blocks.items()})
        # Older snapshots recorded edges but did not enumerate the beads they covered.
        if coverage:
            self.cached_bead_ids.update(coverage[0])

    def planning_snapshot(self) -> str:
        return json.dumps(
            [
                {bead: sorted(ids) for bead, ids in self.bead_parents.items() if ids},
                {bead: sorted(ids) for bead, ids in self.blocks.items() if ids},
                sorted(self.beads),
            ],
            sort_keys=True,
        )

    # -- plumbing
    def _check_deadline(self) -> None:
        if time.monotonic() - self.started > self.cfg.deadline_s:
            raise GitAuditError("audit time budget exceeded")

    def _resolve(self, sha: str, by_sha: Mapping[str, Any]) -> str | None:
        sha = sha.lower()
        if sha in by_sha:
            return sha
        if len(sha) >= 40:
            return None
        matches = [full for full in by_sha if full.startswith(sha)]
        return matches[0] if len(matches) == 1 else None

    def _meta(self, outcome: _Outcome | None) -> Mapping[str, Any]:
        if outcome is None or outcome.pr_number is None:
            return {}
        return self.pr_meta.get(outcome.pr_number, {})

    def _title(self, commit: Commit, outcome: _Outcome | None) -> str:
        title = self._meta(outcome).get("title")
        return title.strip() if isinstance(title, str) and title.strip() else commit.title.strip()

    def _is_fix(self, commit: Commit, modifier: _Outcome | None) -> bool:
        labels = self._meta(modifier).get("labels", ())
        return bool(_FIX_RE.match(self._title(commit, modifier))) or any(
            label.lower() in _HOTFIX_LABELS for label in labels
        )

    def _parents_of(self, outcome: _Outcome) -> set[str]:
        parents = set(self.bead_parents.get(outcome.bead_id or "", ()))
        if outcome.convoy_id:
            parents.add(outcome.convoy_id)
        return parents

    def _related(self, origin: _Outcome, other: _Outcome) -> bool:
        """Shared parent convoy/epic or a direct ``blocks`` edge between the beads."""
        if self._parents_of(origin) & self._parents_of(other):
            return True
        a, b = origin.bead_id, other.bead_id
        if not a or not b:
            return False
        return b in self.blocks.get(a, ()) or a in self.blocks.get(b, ())

    def _links(self, bead_id: str) -> tuple[tuple[str, str], ...]:
        return self.beads[bead_id].links if bead_id in self.beads else ()

    def _planned(self, origin: _Outcome, loss: _Loss) -> bool:
        """A non-``fix:`` edit by a related PR is planned evolution, not rework."""
        modifier = loss.modifier
        if modifier is None or loss.is_fix or modifier.outcome_id == origin.outcome_id:
            return False
        return any(
            self._related(first, second)
            for first in self.linked[origin.outcome_id]
            for second in self.linked[modifier.outcome_id]
        )

    def hold_uncertain_planning(self) -> None:
        """Hold changes whose rework classification could depend on uncovered beads."""

        def uncovered(outcome: _Outcome) -> bool:
            bead_id = outcome.bead_id
            return (
                bead_id is not None
                and bead_id not in self.beads
                and bead_id not in self.cached_bead_ids
            )

        for oid, events in self.losses.items():
            origin = self.outcomes[oid]
            for loss in events:
                modifier = loss.modifier
                if modifier is None or loss.is_fix or self._planned(origin, loss):
                    continue
                if any(
                    (uncovered(a) and (b.bead_id or b.convoy_id))
                    or (uncovered(b) and (a.bead_id or a.convoy_id))
                    for a in self.linked[oid]
                    for b in self.linked[modifier.outcome_id]
                ):
                    self.incomplete.update(o.outcome_id for o in self.linked[oid])
                    break

    def hold_unverified_hotfixes(self, db: sqlite3.Connection) -> None:
        """Keep pre-snapshot findings when Git confirms the edit but can't verify its PR label."""
        stored = {
            (row["originating_outcome_id"], row["failure_ref"])
            for row in db.execute(
                "SELECT originating_outcome_id, failure_ref FROM failure_attributions "
                "WHERE repo_slug = ? AND failure_type = 'hotfix'",
                (self.repo,),
            )
        }
        for sha, events in self.losses_by_commit.items():
            loss = events[0][1]
            if loss.is_fix or loss.modifier is None or loss.modifier.pr_number is None:
                continue
            for oid, _ in events:
                if any((o.outcome_id, sha) in stored for o in self.linked[oid]):
                    self.incomplete.update(o.outcome_id for o in self.linked[oid])

    # -- history pass
    def scan(self) -> None:
        self._check_deadline()
        history = self.reader.log(self.cfg.max_commits)
        by_sha = {c.sha: c for c in history}
        position = {c.sha: i for i, c in enumerate(history)}
        horizon = self.now - self.cfg.horizon_days * DAY
        self.shipments: dict[str, _Outcome] = {}
        landed: dict[str, str] = {}
        pr_tips: dict[int, str] = {}
        for row in self.rows:
            outcome = _Outcome.from_row(row)
            if outcome is None or not horizon <= outcome.merged <= self.now:
                continue
            if outcome.outcome_id in self.shipments:
                self.unresolved += 1
                continue
            self.shipments[outcome.outcome_id] = outcome
            if outcome.merge_sha is None:
                continue
            full = self._resolve(outcome.merge_sha, by_sha)
            if full is None:
                continue
            landed[outcome.outcome_id] = full
            pr = outcome.pr_number
            if pr is not None and (pr not in pr_tips or position[full] < position[pr_tips[pr]]):
                pr_tips[pr] = full
        by_tip: dict[str, list[_Outcome]] = defaultdict(list)
        for outcome in self.shipments.values():
            full = landed.get(outcome.outcome_id)
            tip = pr_tips.get(outcome.pr_number, full) if outcome.pr_number is not None else full
            if tip is not None:
                by_tip[tip].append(outcome)
            elif outcome.merge_sha is not None:
                self.unresolved += 1

        audited: list[tuple[_Outcome, Commit]] = []
        for full, linked in by_tip.items():
            outcome = min(
                linked,
                key=lambda o: (
                    o.pr_number is None,
                    landed.get(o.outcome_id) != full,
                    o.outcome_id,
                ),  # fmt: skip
            )
            self.outcomes[outcome.outcome_id] = outcome
            self.linked[outcome.outcome_id] = linked
            self.full_sha[outcome.outcome_id] = full
            self.by_merge_sha[full] = outcome
            for member in linked:
                if member.pr_number is not None:
                    self.by_pr[member.pr_number] = outcome
            commit = by_sha[full]
            title = self._title(commit, outcome)
            self.by_title[title].append(outcome)
            suffix = _SQUASH_SUFFIX_RE.search(title)
            if suffix and int(suffix.group(1)) == outcome.pr_number:
                self.by_title[title[: suffix.start()]].append(outcome)
            audited.append((outcome, commit))
        grouped: dict[str, Commit] = {}
        absorbed: set[str] = set()
        unreadable: set[str] = set()
        for outcome, commit in audited:
            if len(commit.parents) > 1:
                try:
                    self._check_deadline()
                    members = self.reader.commit_set(commit)
                except GitAuditError:
                    unreadable.add(commit.sha)
                    members = frozenset({commit.sha})
                self.branch_members[commit.sha] = members - {commit.sha}
            else:
                base, members = self._rebase_range(outcome, commit, by_sha)
                if base != commit:
                    grouped[commit.sha] = replace(commit, parents=base.parents)
                    self.branch_members[commit.sha] = members - {commit.sha}
                    absorbed.update(self.branch_members[commit.sha])
            for sha in members:
                self.owner.setdefault(sha, outcome.outcome_id)
        oldest = max((position[c.sha] for _, c in audited), default=-1)
        commits = [grouped.get(c.sha, c) for c in history[: oldest + 1] if c.sha not in absorbed]
        first_incomplete = oldest + 1
        explicit: set[tuple[str, str]] = set()
        for index, commit in enumerate(commits):
            pos = position[commit.sha]
            try:
                self._check_deadline()
            except GitAuditError:
                self.skipped_commits += len(commits) - index
                first_incomplete = min(first_incomplete, pos)
                break
            try:
                if commit.sha in unreadable:
                    raise GitAuditError("merge branch commits unavailable")
                files = self.reader.patch(commit, ignore_whitespace=True)
                outcome = self.by_merge_sha.get(commit.sha)
                if outcome is not None:
                    test_files = self.reader.patch(commit)
                    self.patches[outcome.outcome_id] = scan_patch(
                        outcome.outcome_id, test_files, self.cfg
                    )
            except GitAuditError:
                self.skipped_commits += 1
                first_incomplete = min(first_incomplete, pos)
                continue
            if outcome is not None:
                self.added[outcome.outcome_id] = sum(
                    1 for f in files for h in f.hunks for line in h.added if line.strip()
                )
            if index < len(commits) - 1:
                try:
                    explicit.update(self._attribute_explicit_reverts(commit))
                    if any(h.old_count for f in files for h in f.hunks):
                        self._scan_losses(commit, files)
                except GitAuditError:
                    self.skipped_commits += 1
                    first_incomplete = min(first_incomplete, pos + 1)
        # A missing follow-up edit can only affect its predecessors. A missing
        # origin patch also invalidates the outcome landed by that patch.
        self.incomplete = {
            member.outcome_id for outcome, commit in audited
            if position[commit.sha] >= first_incomplete
            for member in self.linked[outcome.outcome_id]
        }  # fmt: skip
        self._attribute(explicit)

    def _rebase_range(
        self, outcome: _Outcome, tip: Commit, by_sha: Mapping[str, Commit]
    ) -> tuple[Commit, frozenset[str]]:
        """Find the contiguous landed commits of a rebase-merged PR."""
        metadata = self._meta(outcome).get("commits") or ()
        supplied = {
            sha for value in metadata
            if isinstance(value, str) and _HEX_RE.fullmatch(value)
            and (sha := self._resolve(value, by_sha)) is not None
        }  # fmt: skip
        base = tip
        members = {tip.sha}
        while len(base.parents) == 1:
            parent = base.parents[0]
            if parent not in supplied or parent in self.by_merge_sha:
                break
            candidate = by_sha[parent]
            if len(candidate.parents) > 1:
                break
            members.add(parent)
            base = candidate
        return base, frozenset(members)

    def _scan_losses(self, commit: Commit, files: list[FileDiff]) -> None:
        if not commit.parents:
            return
        targets = [
            (
                f.old_path,
                [(h.old_start, h.old_start + h.old_count - 1) for h in f.hunks if h.old_count],
            )
            for f in files
            if f.old_path and any(h.old_count for h in f.hunks)
        ]
        by_origin: dict[str, set[BlamedLine]] = defaultdict(set)
        total = 0
        for batch in batched(targets, max(1, self.cfg.max_files_per_commit)):
            for path, ranges in batch:
                self._check_deadline()
                lines = self.reader.blame(commit.parents[0], path, ranges)
                if lines is None:
                    raise GitAuditError("blame unavailable")
                total += len(lines)
                for line in lines:
                    if origin := self.owner.get(line[0]):
                        by_origin[origin].add(line)
        if not total:
            return
        modifier = self.by_merge_sha.get(commit.sha)
        ts = modifier.merged if modifier else commit.ts
        is_fix = self._is_fix(commit, modifier)
        for origin, lines in by_origin.items():
            if modifier is not None and origin == modifier.outcome_id:
                continue
            loss = _Loss(commit, ts, modifier, is_fix, frozenset(lines), total)
            self.losses[origin].append(loss)
            self.losses_by_commit[commit.sha].append((origin, loss))

    # -- attribution
    def _add(
        self, kind: str, ref: str, origin: _Outcome, weight: float, tier: str, detected: dt.datetime
    ) -> None:
        for member in self.linked[origin.outcome_id]:
            key = f"{self.repo}|{kind}|{ref}|{member.outcome_id}|{tier}"
            digest = hashlib.sha256(key.encode()).hexdigest()[:24]
            known = self.attributions.get(digest)
            if known is None or weight > (known.weight or 0):
                self.attributions[digest] = FailureAttribution(
                    digest,
                    self.repo,
                    kind,
                    ref,
                    member.outcome_id,
                    round(weight, 6),
                    tier,
                    detected,
                )

    def _revert_targets(
        self, commit: Commit, modifier: _Outcome | None, at: dt.datetime
    ) -> list[_Outcome]:
        found: dict[str, _Outcome] = {}
        members = self.branch_members.get(commit.sha)
        if members is None and len(commit.parents) > 1:
            members = self.reader.commit_set(commit) - {commit.sha}

        def collect(message: str) -> None:
            for match in _REVERTS_COMMIT_RE.finditer(message):
                full = self._resolve(match.group(1), self.owner)
                if full is not None:
                    found[self.owner[full]] = self.outcomes[self.owner[full]]

        collect(f"{commit.subject}\n{commit.body}")
        if members:
            for message in self.reader.messages(members):
                self._check_deadline()
                collect(message)
        if found:
            return list(found.values())

        for title in (commit.title, self._title(commit, modifier)):
            if not (quoted := _REVERT_SUBJECT_RE.match(title)):
                continue
            original = quoted.group(1)
            matches = [o for o in self.by_title.get(original, ()) if o.merged < at]
            if len(matches) == 1:
                return matches
            if not matches:
                for number in _PR_REF_RE.findall(original):
                    if (outcome := self.by_pr.get(int(number))) is not None:
                        found[outcome.outcome_id] = outcome
                if found:
                    break
        return list(found.values())

    def _attribute_explicit_reverts(self, commit: Commit) -> Iterable[tuple[str, str]]:
        modifier = self.by_merge_sha.get(commit.sha)
        at = modifier.merged if modifier else commit.ts
        for origin in self._revert_targets(commit, modifier, at):
            if origin == modifier or self.owner.get(commit.sha) == origin.outcome_id:
                continue
            if dt.timedelta(0) < at - origin.merged <= self.cfg.explicit_revert_window:
                self._add("revert", commit.sha, origin, 1.0, "A", at)
                yield origin.outcome_id, commit.sha

    def _attribute(self, explicit: set[tuple[str, str]]) -> None:
        cfg = self.cfg
        # Tier A: a single unplanned commit deleting most of a PR's added lines
        for oid, events in self.losses.items():
            origin, added = self.outcomes[oid], self.added.get(oid, 0)
            if not added:
                continue
            for loss in events:
                if (oid, loss.commit.sha) in explicit or self._planned(origin, loss):
                    continue
                gap = loss.ts - origin.merged
                if dt.timedelta(0) < gap <= cfg.revert_window and (
                    len(loss.lines) / added >= cfg.revert_line_ratio
                ):
                    self._add("revert", loss.commit.sha, origin, 1.0, "A", loss.ts)
                    explicit.add((oid, loss.commit.sha))
        # A recent origin qualifies the hotfix. Older origins it touched can also get blame.
        for events in self.losses_by_commit.values():
            if not events[0][1].is_fix:
                continue
            origins = [(self.outcomes[oid], loss, loss.ts - self.outcomes[oid].merged)
                       for oid, loss in events]  # fmt: skip
            if not any(dt.timedelta(0) < gap <= cfg.hotfix_window for _, _, gap in origins):
                continue
            for origin, loss, gap in origins:
                if (origin.outcome_id, loss.commit.sha) in explicit:
                    continue
                if dt.timedelta(0) < gap <= cfg.hotfix_origin_lookback:
                    self._add_shared("hotfix", loss.commit.sha, origin, loss, "B", loss.ts)
        self._attribute_bugs()

    def _add_shared(
        self,
        kind: str,
        ref: str,
        origin: _Outcome,
        loss: _Loss,
        tier: str,
        detected: dt.datetime,
    ) -> None:
        share = len(loss.lines) / loss.total_blamed
        weight = 1.0 if share >= self.cfg.primary_overlap else share
        self._add(kind, ref, origin, weight, tier, detected)

    def _explicit_bug_links(
        self, bug: BeadRecord, origin: _Outcome, words: set[str], prs: set[int]
    ) -> bool:
        if origin.bead_id:
            mine = {t for k, t in bug.links if k in _ESCAPE_LINKS}
            theirs = {t for k, t in self._links(origin.bead_id) if k in _ESCAPE_LINKS}
            if origin.bead_id in mine or bug.bead_id in theirs:
                return True
        if origin.bead_id and origin.bead_id in words:
            return True
        return origin.pr_number in prs

    def _attribute_bugs(self) -> None:
        cfg = self.cfg
        for bug in self.beads.values():
            if not bug.is_bug or bug.created is None:
                continue
            repo = self.repo.lower()
            prs = {int(n) for slug, n in _BUG_PR_REF_RE.findall(bug.text)
                   if not slug or slug.lower() == repo}  # fmt: skip
            prs.update(int(n) for slug, n in _PR_URL.findall(bug.text)
                       if slug.lower() == repo and len(n) <= 12)  # fmt: skip
            text = _BUG_PR_REF_RE.sub(" ", _PR_URL.sub(" ", bug.text))
            words = {w.strip(".-") for w in _WORD_RE.findall(text)}
            blamed_prs = {
                self.owner[full] for word in words
                if _HEX_RE.fullmatch(word) and (full := self._resolve(word, self.owner)) is not None
            }  # fmt: skip
            origins = [
                o
                for o in self.outcomes.values()
                if all(member.bead_id != bug.bead_id for member in self.linked[o.outcome_id])
                and dt.timedelta(0) < bug.created - o.merged <= cfg.bug_link_window
            ]
            linked = [
                o for o in origins
                if o.outcome_id in blamed_prs or any(
                    self._explicit_bug_links(bug, member, words, prs)
                    for member in self.linked[o.outcome_id]
                )
            ]  # fmt: skip
            for origin in linked:
                self._add("escaped_bug", bug.bead_id, origin, 1.0, "C_explicit", bug.created)
            if linked:
                continue
            # SZZ-lite: blame what the bug's own fix PR deleted or replaced.
            for fix in self.outcomes.values():
                if all(member.bead_id != bug.bead_id for member in self.linked[fix.outcome_id]):
                    continue
                for oid, loss in self.losses_by_commit.get(self.full_sha[fix.outcome_id], ()):
                    origin = self.outcomes[oid]
                    if origin in origins and fix.merged - origin.merged <= cfg.szz_lookback:
                        self._add_shared(
                            "escaped_bug", bug.bead_id, origin, loss, "C_szz", bug.created
                        )

    # -- metrics
    def _audit_outcome(
        self, outcome: _Outcome, attributions: Sequence[FailureAttribution]
    ) -> OutcomeAudit:
        added = self.added.get(outcome.outcome_id, 0)
        events = [(e, self._planned(outcome, e)) for e in self.losses.get(outcome.outcome_id, ())]
        survived: dict[int, bool] = {}
        raw: dict[int, float | None] = {}
        unplanned: dict[int, float | None] = {}
        eligible_lines: dict[int, int] = {}
        surviving_lines: dict[int, int] = {}
        failed: dict[int, bool] = {}
        escaped: dict[int, bool] = {}
        reworked: dict[int, bool] = {}
        unplanned_reworked: dict[int, bool] = {}
        for days in MATURITY_WINDOWS:
            limit = days * DAY
            raw_losses: set[BlamedLine] = set()
            unplanned_losses: set[BlamedLine] = set()
            for event, planned in events:
                if dt.timedelta(0) <= event.ts - outcome.merged <= limit:
                    raw_losses.update(event.lines)
                    if not planned:
                        unplanned_losses.update(event.lines)
            lost = len(raw_losses)
            lost_unplanned = len(unplanned_losses)
            lost_planned = lost - lost_unplanned
            reworked[days] = bool(lost)
            unplanned_reworked[days] = bool(lost_unplanned)
            raw[days] = max(0.0, 1 - lost / added) if added else None
            eligible = eligible_lines[days] = max(0, added - lost_planned)
            remaining = surviving_lines[days] = max(0, eligible - lost_unplanned)
            unplanned[days] = remaining / eligible if eligible else None
            heavy = bool(added and lost_unplanned / added >= self.cfg.revert_line_ratio)
            failures = {
                a.failure_type for a in attributions
                if outcome.merged <= a.detected <= min(outcome.merged + limit, self.now)
            }  # fmt: skip
            escaped[days] = "escaped_bug" in failures
            survived[days] = not ("revert" in failures or heavy)
            failed[days] = bool(failures)
        return OutcomeAudit(
            outcome.outcome_id, outcome.merged, outcome.cohort, added, survived, raw, unplanned,
            eligible_lines, surviving_lines, failed, escaped, reworked, unplanned_reworked,
            self.patches.get(outcome.outcome_id),
        )  # fmt: skip

    def _gate_ok(self, outcome: _Outcome) -> bool:
        return not outcome.gate_override and all(
            (outcome.gates or {}).get(name, 0) >= minimum
            for name, minimum in self.cfg.required_gates
        )

    def report(self, retained: Iterable[FailureAttribution] = ()) -> RepoAuditReport:
        now = self.now
        complete = {oid: o for oid, o in self.outcomes.items() if oid not in self.incomplete}
        members = {oid: self.linked[oid] for oid in complete}
        complete_ids = {o.outcome_id for group in members.values() for o in group}
        attributions: dict[str, list[FailureAttribution]] = defaultdict(list)
        for attribution in chain(self.attributions.values(), retained):
            if attribution.originating_outcome_id in complete_ids:
                attributions[attribution.originating_outcome_id].append(attribution)
        audits = {
            oid: self._audit_outcome(
                o, [a for member in members[oid] for a in attributions[member.outcome_id]]
            )
            for oid, o in complete.items()
        }
        outcomes: dict[str, OutcomeAudit] = {}
        for oid, group in members.items():
            audit = audits[oid]
            for member in group:
                outcomes[member.outcome_id] = replace(
                    audit,
                    outcome_id=member.outcome_id,
                    cohort=member.cohort,
                    test=replace(audit.test, outcome_id=member.outcome_id) if audit.test else None,
                )

        segments = {
            oid: {segment for o in group for segment in _segments(o.cohort)}
            for oid, group in members.items()
        }

        def matured(days: int) -> list[_Outcome]:
            return [o for o in complete.values() if o.merged <= now - days * DAY]

        cfr: dict[tuple[int, str], Rate] = {}
        for days in CFR_WINDOWS:
            cohort: dict[str, list[bool]] = defaultdict(list)
            for o in matured(days):
                flag = audits[o.outcome_id].failed[days]
                group = members[o.outcome_id]
                for segment in segments[o.outcome_id]:
                    cohort[segment].append(flag)
                if any(member.gate_override for member in group):
                    cohort["override"].append(flag)
                elif any(
                    member.level in _LEVELS_CLEAN or self._gate_ok(member) for member in group
                ):
                    cohort["clean"].append(flag)
            for segment in ("all", "agent", "human", "override", "clean"):
                flags = cohort.get(segment, [])
                cfr[(days, segment)] = _rate(sum(flags), len(flags))
        pr_survival: dict[tuple[int, str], Rate] = {}
        line_survival: dict[tuple[int, str], LineSurvival] = {}
        rework: dict[tuple[int, str], Rate] = {}
        unplanned_rework: dict[tuple[int, str], Rate] = {}
        for days in SURVIVAL_WINDOWS:
            mature_outcomes = matured(days)
            for segment in ("all", "agent", "human"):
                sample = [
                    audits[o.outcome_id]
                    for o in mature_outcomes
                    if segment in segments[o.outcome_id]
                ]
                key = (days, segment)
                pr_survival[key] = _rate(sum(a.survived[days] for a in sample), len(sample))
                line_survival[key] = self._line_survival(sample, days)
                if days in REWORK_WINDOWS:
                    rework[key] = _rate(sum(a.reworked[days] for a in sample), len(sample))
                    unplanned_rework[key] = _rate(
                        sum(a.unplanned_reworked[days] for a in sample), len(sample)
                    )
        qar: dict[int, Rate] = {}
        qar_pending: dict[int, int] = {}
        for days in QAR_WINDOWS:
            qar[days], qar_pending[days] = self._qar(outcomes, days)
        return RepoAuditReport(
            repo_slug=self.repo,
            generated=now,
            audited=len(outcomes),
            unresolved=self.unresolved,
            skipped_commits=self.skipped_commits,
            incomplete_outcome_ids=tuple(sorted(self.incomplete)),
            beads_available=self.beads_available,
            pr_meta_available=self.pr_meta_available,
            attributions=tuple(
                sorted((a for group in attributions.values() for a in group), key=lambda a: a.id)
            ),  # fmt: skip
            outcomes=tuple(sorted(outcomes.values(), key=lambda a: (a.merged, a.outcome_id))),
            cfr=cfr,
            pr_survival=pr_survival,
            line_survival=line_survival,
            rework=rework,
            unplanned_rework=unplanned_rework,
            qar=qar,
            qar_pending=qar_pending,
            gate_relaxed=self._gate_relaxed(),
            test_flags=tuple(o.test for o in outcomes.values() if o.test and o.test.warning),
        )

    @staticmethod
    def _line_survival(members: Sequence[OutcomeAudit], days: int) -> LineSurvival:
        counted = [a for a in members if a.added_lines]
        total = sum(a.added_lines for a in counted)
        if not total:
            return LineSurvival(len(members), None, None)
        raw = sum(a.added_lines * (a.line_survival[days] or 0.0) for a in counted) / total
        eligible = sum(a.unplanned_eligible_lines[days] for a in counted)
        unplanned = (
            sum(a.unplanned_surviving_lines[days] for a in counted) / eligible if eligible else None
        )
        return LineSurvival(
            len(members),
            raw,
            unplanned,
            eligible,
            sum(a.unplanned_surviving_lines[days] for a in counted),
        )

    def _qar(self, audits: Mapping[str, OutcomeAudit], days: int) -> tuple[Rate, int]:
        """Qualified autonomy over matured factory shipments, with a pending count."""
        matured, qualified, pending = 0, 0, 0
        cutoff = self.now - days * DAY
        for outcome in self.shipments.values():
            if not outcome.factory_shipped or outcome.merged > cutoff:
                continue
            matured += 1
            if outcome.level in _LEVELS_AUTONOMOUS:
                audit = audits.get(outcome.outcome_id)
                if audit is None:
                    pending += 1
                elif audit.survived[days] and not audit.escaped[days] and self._gate_ok(outcome):
                    qualified += 1
        return _rate(qualified, matured - pending), pending

    def _gate_relaxed(self) -> GateRelaxed:
        cfg, now = self.cfg, self.now
        span = cfg.gate_period_days * DAY
        shipped = [o for o in self.shipments.values() if o.factory_shipped]
        current = [o for o in shipped if now - span < o.merged <= now]
        previous = [o for o in shipped if now - 2 * span < o.merged <= now - span]

        def tar(group: Sequence[_Outcome]) -> float | None:
            return sum(o.level in _LEVELS_AUTONOMOUS for o in group) / len(group) if group else None

        def share(group: Sequence[_Outcome], gate: str, minimum: int) -> float | None:
            gated = [o.gates for o in group if o.gates is not None]
            if len(gated) < cfg.gate_min_n:
                return None
            return sum(gates.get(gate, 0) >= minimum for gates in gated) / len(gated)

        softened = []
        for gate, minimum in cfg.required_gates:
            now_share, before_share = share(current, gate, minimum), share(previous, gate, minimum)
            if (
                now_share is not None
                and before_share is not None
                and before_share - now_share >= cfg.gate_soften_drop
            ):
                softened.append(gate)
        tar_now, tar_before = tar(current), tar(previous)
        enough = len(current) >= cfg.gate_min_n and len(previous) >= cfg.gate_min_n
        delta = tar_now - tar_before if tar_now is not None and tar_before is not None else None
        alert = bool(
            enough and softened and delta is not None and delta >= cfg.gate_relaxed_tar_jump - 1e-9
        )
        return GateRelaxed(
            alert, tar_now, tar_before, None if delta is None else delta * 100,
            tuple(softened), len(current), len(previous),
        )  # fmt: skip


def analyze_history(
    repo_slug: str,
    reader: GitReader,
    rows: Sequence[Row],
    *,
    beads: Iterable[Mapping[str, Any] | BeadRecord] | None = None,
    pr_meta: Mapping[int, Mapping[str, Any]] | None = None,
    config: AuditConfig | None = None,
    now: dt.datetime | None = None,
) -> RepoAuditReport:
    """Run the full attribution/survival analysis for ``rows`` (store outcome rows)."""
    instant = _instant(now) if now is not None else dt.datetime.now(dt.UTC)
    if instant is None:
        raise ValueError("invalid audit timestamp")
    audit = _Audit(repo_slug, reader, rows, beads, pr_meta, config or AuditConfig(), instant)
    audit.scan()
    return audit.report()


# --------------------------------------------------------------------------- persistence
def _outcome_updates(report: RepoAuditReport) -> list[dict[str, Any]]:
    """Per-outcome columns; a window is written only once the outcome has matured."""
    rows = []
    for audit in report.outcomes:
        age = report.generated - audit.merged
        mature = age >= 30 * DAY
        if audit.test is None and age < 7 * DAY:
            continue
        rows.append(
            {
                "outcome_id": audit.outcome_id,
                "repo_slug": report.repo_slug,
                "test_del_warning": int(audit.test.warning) if audit.test is not None else None,
                "survived_7d": int(audit.survived[7]) if age >= 7 * DAY else None,
                "survived_30d": int(audit.survived[30]) if mature else None,
                "survived_90d": int(audit.survived[90]) if age >= 90 * DAY else None,
                "unplanned_line_survival_90d": audit.unplanned_line_survival[90]
                if age >= 90 * DAY
                else None,
                "skip_marker_delta": audit.test.skip_marker_delta if audit.test else None,
                "cfr_flag_30d": int(audit.failed[30]) if mature else None,
                "unplanned_line_survival_30d": audit.unplanned_line_survival[30]
                if mature
                else None,
            }
        )
    return rows


def persist_report(
    store: FleetOutcomeStore, report: RepoAuditReport, *, audited_ids: Sequence[str] = ()
) -> None:
    """Write a prepared report to the warehouse."""
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        _persist_report(db, report, audited_ids)


def _retained_attributions(
    db: sqlite3.Connection, repo_slug: str, *, beads_available: bool
) -> Iterable[FailureAttribution]:
    """Read independent CI findings and Tier C findings without a fresh snapshot."""
    rows = db.execute(
        """
        SELECT * FROM failure_attributions WHERE repo_slug = ?
          AND (failure_type = 'main_ci_break' OR (? AND failure_type = 'escaped_bug'))
        """,
        (repo_slug, not beads_available),
    )
    for row in rows:
        origin = row["originating_outcome_id"]
        detected = _instant(row["detected_ts"])
        if origin and detected is not None:
            yield FailureAttribution(
                row["id"], repo_slug, row["failure_type"], row["failure_ref"], origin,
                row["weight"], row["attribution_tier"], detected,
            )  # fmt: skip


def _persist_report(
    db: sqlite3.Connection, report: RepoAuditReport, audited_ids: Sequence[str] = ()
) -> None:
    if not report.outcomes and (
        report.unresolved or report.skipped_commits or report.incomplete_outcome_ids
    ):
        return
    generated = _utc(report.generated)
    previous = db.execute(
        "SELECT generated_utc FROM quality_reports WHERE repo_slug = ?", (report.repo_slug,)
    ).fetchone()
    if previous and previous["generated_utc"] > generated:
        return
    summary = {
        "repo_slug": report.repo_slug,
        "generated_utc": generated,
        "cfr": _group_windows(report.cfr),
        "pr_survival": _group_windows(report.pr_survival),
        "line_survival": _group_windows(report.line_survival),
        "qar": {days: asdict(rate) for days, rate in report.qar.items()},
        "qar_pending": report.qar_pending,
        "gate_relaxed": asdict(report.gate_relaxed),
        "unresolved": report.unresolved,
        "skipped_commits": report.skipped_commits,
    }
    db.execute(
        """
        INSERT INTO quality_reports VALUES (?, ?, ?)
        ON CONFLICT (repo_slug) DO UPDATE SET generated_utc = excluded.generated_utc,
            summary = excluded.summary
        WHERE excluded.generated_utc >= quality_reports.generated_utc
        """,
        (report.repo_slug, summary["generated_utc"], json.dumps(summary)),
    )
    if not report.outcomes:
        return
    hour = report.generated.astimezone(dt.UTC).replace(minute=0, second=0, microsecond=0)
    governance = {
        "repo_slug": report.repo_slug,
        "ts_utc": _utc(hour),
        "override_cfr": report.cfr[(30, "override")].rate,
        "clean_cfr": report.cfr[(30, "clean")].rate,
    }
    ids = set(audited_ids or (o.outcome_id for o in report.outcomes))
    ids.difference_update(report.incomplete_outcome_ids)
    for chunk in batched(ids, 500):
        db.execute(
            "DELETE FROM failure_attributions WHERE repo_slug = ? "
            "AND (failure_type IN ('revert', 'hotfix') OR (? AND failure_type = 'escaped_bug')) "
            f"AND originating_outcome_id IN ({', '.join('?' for _ in chunk)})",
            (report.repo_slug, report.beads_available, *chunk),
        )
    managed_types = {"revert", "hotfix"}
    if report.beads_available:
        managed_types.add("escaped_bug")
    _upsert(
        db, "failure_attributions",
        (a.as_row() for a in report.attributions if a.failure_type in managed_types),
    )  # fmt: skip
    db.execute(
        """
        INSERT INTO governance_audits (repo_slug, ts_utc, override_cfr, clean_cfr)
        SELECT :repo_slug, :ts_utc, :override_cfr, :clean_cfr
        WHERE :override_cfr IS NOT NULL OR :clean_cfr IS NOT NULL
            OR EXISTS (
                SELECT 1 FROM governance_audits
                WHERE repo_slug = :repo_slug AND ts_utc = :ts_utc
            )
        ON CONFLICT (repo_slug, ts_utc) DO UPDATE
        SET override_cfr = excluded.override_cfr, clean_cfr = excluded.clean_cfr
        """,
        governance,
    )
    db.executemany(
        """
        UPDATE outcomes
        SET test_del_warning = COALESCE(:test_del_warning, test_del_warning),
            survived_7d = COALESCE(:survived_7d, survived_7d),
            survived_30d = COALESCE(:survived_30d, survived_30d),
            survived_90d = COALESCE(:survived_90d, survived_90d),
            unplanned_line_survival_90d = CASE
                WHEN :survived_90d IS NOT NULL THEN :unplanned_line_survival_90d
                ELSE unplanned_line_survival_90d END,
            skip_marker_delta = COALESCE(:skip_marker_delta, skip_marker_delta),
            cfr_flag_30d = COALESCE(:cfr_flag_30d, cfr_flag_30d),
            unplanned_line_survival_30d = CASE
                WHEN :survived_30d IS NOT NULL THEN :unplanned_line_survival_30d
                ELSE unplanned_line_survival_30d END
        WHERE outcome_id = :outcome_id AND repo_slug = :repo_slug
        """,
        _outcome_updates(report),
    )


def _group_windows(metrics: Mapping[tuple[int, str], Rate | LineSurvival]) -> dict:
    windows: dict[int, dict[str, Any]] = defaultdict(dict)
    for (days, segment), metric in metrics.items():
        windows[days][segment] = asdict(metric)
    return windows


def _write_report(path: Path, report: RepoAuditReport) -> None:
    """Publish the report as JSON beside its mirror."""
    data = asdict(report)
    for name in ("cfr", "pr_survival", "line_survival", "rework", "unplanned_rework"):
        windows: dict[int, dict[str, Any]] = defaultdict(dict)
        for (days, segment), metric in data[name].items():
            windows[days][segment] = metric
        data[name] = windows
    for item in data["outcomes"]:
        if item["test"] is not None:
            test = item["test"]
            test["skip_marker_delta"] = test["skip_marker_added"] - test["skip_marker_removed"]
    for test in data["test_flags"]:
        test["skip_marker_delta"] = test["skip_marker_added"] - test["skip_marker_removed"]
    staging = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as output:
            staging = Path(output.name)
            json.dump(data, output, default=dt.datetime.isoformat)
            output.write("\n")
        os.replace(staging, path)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


# --------------------------------------------------------------------------- orchestration
class FleetGitAuditor:
    """Fetch a repository's mirror, analyse it, and write the findings to the store."""

    def __init__(
        self,
        store: FleetOutcomeStore,
        mirrors: GitMirrorManager,
        *,
        config: AuditConfig | None = None,
    ) -> None:
        self.store = store
        self.mirrors = mirrors
        self.config = config or AuditConfig()
        with self.store._connect() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS git_audit_inputs (
                    repo_slug TEXT PRIMARY KEY, bead_plan TEXT, pr_meta TEXT
                )
                """
            )

    @staticmethod
    def _previous_inputs(db: sqlite3.Connection, repo_slug: str) -> tuple[str | None, str | None]:
        row = db.execute(
            "SELECT bead_plan, pr_meta FROM git_audit_inputs WHERE repo_slug = ?", (repo_slug,)
        ).fetchone()
        return (row["bead_plan"], row["pr_meta"]) if row else (None, None)

    def audit_repo(
        self,
        repo_slug: str,
        *,
        beads: Iterable[Mapping[str, Any] | BeadRecord] | None = None,
        pr_meta: Mapping[int, Mapping[str, Any]] | None = None,
        now: dt.datetime | None = None,
        fetch: bool = True,
    ) -> RepoAuditReport:
        instant = _instant(now) if now is not None else dt.datetime.now(dt.UTC)
        if instant is None:
            raise ValueError("invalid audit timestamp")
        path = self.mirrors.sync(repo_slug) if fetch else self.mirrors.existing(repo_slug)
        rows = self.store.matured_cohort(0, now=instant, repo_slug=repo_slug)
        reader = GitReader(self.mirrors.runner, path)
        with self.store._connect() as db:
            prior_plan, prior_meta = self._previous_inputs(db, repo_slug)
        audit = _Audit(repo_slug, reader, rows, beads, pr_meta, self.config, instant)
        if beads is None and prior_plan is not None:
            audit.restore_planning(prior_plan)
        if pr_meta is None and prior_meta is not None:
            audit.pr_meta = {int(pr): meta for pr, meta in json.loads(prior_meta).items()}
        new_plan = audit.planning_snapshot() if audit.beads_available else None
        new_meta = json.dumps(audit.pr_meta, sort_keys=True) if audit.pr_meta_available else None
        audit.scan()
        audit.hold_uncertain_planning()
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current_plan, current_meta = self._previous_inputs(db, repo_slug)
            if (beads is None and current_plan != prior_plan) or (
                pr_meta is None and current_meta != prior_meta
            ):
                raise GitAuditError("git audit inputs changed during this pass")
            if pr_meta is None and prior_meta is None:
                audit.hold_unverified_hotfixes(db)
            retained = _retained_attributions(db, repo_slug, beads_available=audit.beads_available)
            report = audit.report(retained)
            _persist_report(db, report)
            if new_plan is not None or new_meta is not None:
                db.execute(
                    """
                    INSERT INTO git_audit_inputs (repo_slug, bead_plan, pr_meta) VALUES (?, ?, ?)
                    ON CONFLICT (repo_slug) DO UPDATE SET
                        bead_plan = COALESCE(excluded.bead_plan, git_audit_inputs.bead_plan),
                        pr_meta = COALESCE(excluded.pr_meta, git_audit_inputs.pr_meta)
                    """,
                    (repo_slug, new_plan, new_meta),
                )
        _write_report(path.with_suffix(".audit.json"), report)
        return report


class _RepoAuditor(Protocol):
    def audit_repo(
        self,
        repo_slug: str,
        /,
        *,
        beads: Iterable[Mapping[str, Any]] | None,
        pr_meta: Mapping[int, Mapping[str, Any]] | None,
    ) -> object: ...


class GitAuditWorker(threading.Thread):
    """Audit every tracked repository immediately, then hourly, independent of HTTP."""

    def __init__(
        self,
        auditor: _RepoAuditor,
        repos: Callable[[], Iterable[str]],
        shutdown_event: threading.Event,
        *,
        beads: Callable[[str], Iterable[Mapping[str, Any]] | None] | None = None,
        pr_meta: Callable[[str], Mapping[int, Mapping[str, Any]] | None] | None = None,
        interval_s: float = AUDIT_INTERVAL_S,
    ) -> None:
        super().__init__(name="fleet-git-audit", daemon=True)
        self.auditor = auditor
        self.repos = repos
        self.shutdown_event = shutdown_event
        self.beads = beads
        self.pr_meta = pr_meta
        self.interval_s = interval_s

    def run(self) -> None:
        while not self.shutdown_event.is_set():
            started = time.monotonic()
            self.run_once()
            self.shutdown_event.wait(max(0.0, self.interval_s - (time.monotonic() - started)))

    def run_once(self) -> bool:
        try:
            slugs = list(self.repos())
        except Exception as exc:
            logger.warning("Fleet git audit repo discovery failed (%s)", type(exc).__name__)
            return False
        complete = True
        for slug in slugs:
            if self.shutdown_event.is_set():
                return False
            try:
                report = self.auditor.audit_repo(
                    slug,
                    beads=self.beads(slug) if self.beads else None,
                    pr_meta=self.pr_meta(slug) if self.pr_meta else None,
                )
            except Exception as exc:
                logger.warning("Fleet git audit failed (%s)", type(exc).__name__)
                complete = False
            else:
                if isinstance(report, RepoAuditReport) and report.skipped_commits:
                    logger.warning(
                        "Fleet git audit for %s skipped %d commits",
                        report.repo_slug,
                        report.skipped_commits,
                    )
                    complete = False
        return complete


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Fleet git audits hourly and publish *.audit.json beside the mirrors."
    )
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--outcomes-db", type=Path, required=True)
    parser.add_argument("--repo", action="append", required=True, metavar="OWNER/REPO")
    parser.add_argument("--base-url", default="https://github.com")
    parser.add_argument(
        "--github-token-file",
        type=Path,
        default=os.environ.get("FACTORY_DASHBOARD_GITHUB_TOKEN_FILE"),
    )
    parser.add_argument(
        "--inputs",
        type=Path,
        help=(
            'JSON keyed by repo slug with optional "beads" lists and "pr_meta" maps '
            "keyed by PR number. Reloaded before each pass. Omitted sources keep prior "
            "evidence. Empty lists or maps are authoritative snapshots."
        ),
    )
    parser.add_argument("--once", action="store_true", help="Run one pass and exit.")
    args = parser.parse_args(argv)
    try:
        for slug in args.repo:
            validate_repo_slug(slug)
        token = load_github_token(args.github_token_file) if args.github_token_file else ""
        mirrors = GitMirrorManager(
            args.state_dir,
            token=token,
            base_url=args.base_url,
            allowed_protocols=urlsplit(args.base_url).scheme,
        )
        auditor = FleetGitAuditor(FleetOutcomeStore(args.outcomes_db), mirrors)
    except (GitHubCollectionError, ValueError) as exc:
        parser.error(scrub_git_text(str(exc)))

    inputs: dict[str, Any] = {}

    def repos() -> Iterable[str]:
        if args.inputs is not None:
            try:
                snapshot = json.loads(args.inputs.read_text(encoding="utf-8"))
            except FileNotFoundError:
                snapshot = {}
            if not isinstance(snapshot, dict):
                raise ValueError("invalid git audit inputs")
            inputs.clear()
            inputs.update(snapshot)
        return dict.fromkeys(args.repo)

    def beads(slug: str) -> Iterable[Mapping[str, Any]] | None:
        records = inputs.get(slug, {}).get("beads")
        if records is None:
            return None
        if not isinstance(records, list):
            raise ValueError("invalid git audit Beads input")
        return records

    def pr_meta(slug: str) -> Mapping[int, Mapping[str, Any]] | None:
        records = inputs.get(slug, {}).get("pr_meta")
        if records is None:
            return None
        if not isinstance(records, dict) or any(
            not isinstance(meta, dict) for meta in records.values()
        ):
            raise ValueError("invalid git audit PR metadata")
        return {int(pr): meta for pr, meta in records.items()}

    shutdown = threading.Event()
    worker = GitAuditWorker(auditor, repos, shutdown, beads=beads, pr_meta=pr_meta)
    if args.once:
        return 0 if worker.run_once() else 1
    signal.signal(signal.SIGTERM, lambda *_: shutdown.set())
    try:
        worker.run()
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
