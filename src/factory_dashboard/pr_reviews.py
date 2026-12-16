"""Panel 2: open factory PR feed and R_lean review transcript reader."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from factory_dashboard.models import (
    CheckStatus,
    DraftPolishEntry,
    DrainSnapshot,
    FactoryPR,
    PRFeedSnapshot,
    ReviewArtifact,
    ReviewSummary,
    utc_now,
)

BEAD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_REVIEW_FILE_RE = re.compile(r"^round-(\d+)-([A-Za-z0-9][A-Za-z0-9_.-]*)\.md$")
_TIMESTAMP_RE = re.compile(r"^-\s*Timestamp:\s*(\S.*?)\s*$", re.IGNORECASE)
_VERDICT_RE = re.compile(r"^-\s*Verdict:\s*(APPROVE|REQUEST_CHANGES)\b", re.IGNORECASE)
_REVIEW_HEADER_RE = re.compile(
    r"#\s+R_lean\s+\S+\s+r[0-9]+\s+\S+\s+\((\S+)\)\s+(APPROVE|REQUEST_CHANGES)\s*",
    re.IGNORECASE,
)
_P_RES = {level: re.compile(rf"\[{level}\]", re.IGNORECASE) for level in ("P0", "P1", "P2")}

_FAILED = frozenset({"failed", "failure", "timed_out", "cancelled", "error", "action_required"})
_PENDING = frozenset({"queued", "in_progress", "pending", "expected", "waiting", "requested"})
_PASSED = frozenset({"passed", "success", "neutral", "skipped"})

_GH_FIELDS = (
    "number,title,url,headRefName,headRefOid,isDraft,labels,"
    "statusCheckRollup,mergeStateStatus,updatedAt,createdAt"
)

Runner = Callable[..., subprocess.CompletedProcess[str]]


def validate_bead_id(bead_id: str) -> str:
    """Return bead_id if safe as a single path component, else raise ValueError."""
    if (
        not isinstance(bead_id, str)  # pyright: ignore[reportUnnecessaryIsInstance]
        or not bead_id
        or ".." in bead_id
        or "/" in bead_id
        or "\\" in bead_id
        or not BEAD_ID_RE.fullmatch(bead_id)
    ):
        raise ValueError(f"invalid bead id: {bead_id!r}")
    return bead_id


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)


def _open_dir(name: str | Path, dir_fd: int | None = None) -> int | None:
    """Open a directory without following a symlink; None on any failure."""
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
    except OSError:
        return None


def _open_reviews_fd(state_dir: Path, bead_id: str | None = None) -> int | None:
    """Open reviews/ (or reviews/<bead_id>) via descriptor-relative no-follow opens."""
    chain: list[str] = ["reviews"] + ([bead_id] if bead_id is not None else [])
    fd = _open_dir(state_dir)
    for name in chain:
        if fd is None:
            return None
        child = _open_dir(name, fd)
        os.close(fd)
        fd = child
    return fd


def _read_regular(dir_fd: int, name: str) -> str | None:
    """Read a regular file relative to dir_fd without following symlinks."""
    try:
        fd = os.open(name, _FILE_FLAGS, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as fh:
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    finally:
        os.close(fd)


def _parse_review(
    bead_id: str, filename: str, text: str, round_num: int, chair: str
) -> ReviewArtifact:
    lines = text.splitlines()
    if lines and (m := _REVIEW_HEADER_RE.fullmatch(lines[0])):
        ts, verdict = m.groups()
        body_start = 2 if len(lines) > 1 and not lines[1].strip() else 1
    else:
        ts = ""
        verdict = ""
        body_start = len(lines)
        for i, line in enumerate(lines):
            if not line.strip():
                body_start = i + 1
                break
            if m := _TIMESTAMP_RE.match(line):
                ts = m.group(1)
            elif m := _VERDICT_RE.match(line):
                verdict = m.group(1)
    body = "\n".join(lines[body_start:])
    counts = {k: len(rx.findall(body)) for k, rx in _P_RES.items()}
    summary = ReviewSummary(
        bead_id=bead_id,
        round_num=round_num,
        chair=chair,
        verdict=verdict.upper(),
        ts_utc=ts,
        p0_count=counts["P0"],
        p1_count=counts["P1"],
        p2_count=counts["P2"],
        filename=filename,
    )
    return ReviewArtifact(summary=summary, body_md=body)


def read_bead_reviews(state_dir: Path, bead_id: str) -> tuple[ReviewArtifact, ...]:
    """Read all round-<N>-<chair>.md transcripts for a bead."""
    validate_bead_id(bead_id)
    dir_fd = _open_reviews_fd(state_dir, bead_id)
    if dir_fd is None:
        return ()
    out: list[ReviewArtifact] = []
    try:
        try:
            names = sorted(os.listdir(dir_fd))
        except OSError:
            return ()
        for name in names:
            m = _REVIEW_FILE_RE.fullmatch(name)
            if not m:
                continue
            text = _read_regular(dir_fd, name)
            if text is None:
                continue
            out.append(_parse_review(bead_id, name, text, int(m.group(1)), m.group(2)))
    finally:
        os.close(dir_fd)
    out.sort(key=lambda a: (a.summary.round_num, a.summary.chair))
    return tuple(out)


def list_review_summaries(state_dir: Path) -> dict[str, tuple[ReviewSummary, ...]]:
    """Summaries for every bead that has review artifacts."""
    reviews_fd = _open_reviews_fd(state_dir)
    if reviews_fd is None:
        return {}
    try:
        children = sorted(os.listdir(reviews_fd))
    except OSError:
        return {}
    finally:
        os.close(reviews_fd)
    result: dict[str, tuple[ReviewSummary, ...]] = {}
    for child in children:
        try:
            bead_id = validate_bead_id(child)
        except ValueError:
            continue
        artifacts = read_bead_reviews(state_dir, bead_id)
        if artifacts:
            result[bead_id] = tuple(a.summary for a in artifacts)
    return result


def _parse_checks(rollup: Any, advisory: tuple[str, ...]) -> tuple[CheckStatus, ...]:
    if not isinstance(rollup, list):
        return ()
    needles = tuple(a.lower() for a in advisory if a)
    checks: list[CheckStatus] = []
    for item in rollup:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(item, dict):
            continue
        d: dict[str, Any] = item  # pyright: ignore[reportUnknownVariableType]
        if "context" in d and "name" not in d:
            name = str(d.get("context") or "")
            state = str(d.get("state") or "").lower()
            status = "completed" if state not in ("pending", "expected") else state
            conclusion = "" if status != "completed" else state
        else:
            name = str(d.get("name") or "")
            status = str(d.get("status") or "").lower()
            conclusion = str(d.get("conclusion") or "").lower()
        is_adv = any(n in name.lower() for n in needles)
        checks.append(CheckStatus(name, status, conclusion, is_adv))
    return tuple(checks)


def _ci_state(checks: tuple[CheckStatus, ...]) -> str:
    relevant = [c for c in checks if not c.advisory]
    if not relevant:
        return "none"
    # Effective value: conclusion when completed, else status.
    vals = [(c.conclusion or c.status).lower() for c in relevant]
    if any(v in _FAILED for v in vals):
        return "failed"
    if any(v in _PENDING or v == "" for v in vals):
        return "pending"
    if all(v in _PASSED for v in vals):
        return "passed"
    return "none"


def _mergify_state(labels: tuple[str, ...]) -> str:
    s = set(labels)
    if "merge-queue-checking" in s:
        return "checking"
    if "merge-queue-queued" in s:
        return "queued"
    if "merge-queue-dequeued" in s:
        return "dequeued"
    if "merge-queue" in s:
        return "eligible"
    return "none"


def fetch_open_factory_prs(
    repo_slug: str,
    branch_prefix: str = "hta/gc",
    *,
    advisory_status_contexts: tuple[str, ...] = ("vercel",),
    runner: Runner | None = None,
    timeout_s: float = 15.0,
) -> tuple[FactoryPR, ...]:
    """List open PRs on factory branches. Raises RuntimeError on gh failure."""
    run = runner or subprocess.run
    cmd = [
        "gh", "pr", "list", "--repo", repo_slug, "--state", "open",
        "--limit", "100", "--json", _GH_FIELDS,
    ]  # fmt: skip
    try:
        proc = run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"gh invocation failed: {exc}") from exc
    if proc.returncode != 0:
        msg = (proc.stderr or "").strip()[:300] or f"exit {proc.returncode}"
        raise RuntimeError(f"gh pr list failed: {msg}")
    try:
        data = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh returned invalid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise RuntimeError("gh returned unexpected JSON shape")

    prefix = f"{branch_prefix.rstrip('/')}/"
    prs: list[FactoryPR] = []
    for item in data:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(item, dict):
            continue
        d: dict[str, Any] = item  # pyright: ignore[reportUnknownVariableType]
        branch = str(d.get("headRefName") or "")
        if not branch.startswith(prefix) or len(branch) == len(prefix):
            continue
        raw_labels = d.get("labels") or []
        labels = tuple(
            str(lb.get("name", "")) if isinstance(lb, dict) else str(lb)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
            for lb in raw_labels  # pyright: ignore[reportUnknownVariableType]
        )
        checks = _parse_checks(d.get("statusCheckRollup"), advisory_status_contexts)
        prs.append(
            FactoryPR(
                number=int(d.get("number") or 0),
                bead_id=branch[len(prefix) :],
                title=str(d.get("title") or ""),
                url=str(d.get("url") or ""),
                branch=branch,
                head_sha=str(d.get("headRefOid") or ""),
                is_draft=bool(d.get("isDraft")),
                labels=labels,
                ci_state=_ci_state(checks),
                checks=checks,
                mergify_state=_mergify_state(labels),
                merge_state_status=str(d.get("mergeStateStatus") or ""),
                has_external_blocker="external-blocker" in labels,
                has_needs_owner="needs-owner" in labels,
                updated_at=str(d.get("updatedAt") or ""),
                created_at=str(d.get("createdAt") or ""),
            )
        )
    prs.sort(key=lambda p: p.number)
    return tuple(prs)


class PRReviewsService:
    """Cached PR feed joined with drain state and review artifacts."""

    def __init__(
        self,
        state_dir: Path,
        repo_slug: str,
        *,
        branch_prefix: str = "hta/gc",
        advisory_status_contexts: tuple[str, ...] = ("vercel",),
        cache_ttl_s: float = 15.0,
        slug_provider: Callable[[], str | None] | None = None,
        runner: Runner | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._state_dir = state_dir
        self._repo_slug = repo_slug
        self._slug_provider = slug_provider
        self._branch_prefix = branch_prefix
        self._advisory = advisory_status_contexts
        self._ttl = cache_ttl_s
        self._runner = runner
        self._clock = clock or time.monotonic
        self._cache: tuple[float, str, tuple[FactoryPR, ...]] | None = None

    def list_reviews(self) -> dict[str, tuple[ReviewSummary, ...]]:
        return list_review_summaries(self._state_dir)

    def get_bead_reviews(self, bead_id: str) -> tuple[ReviewArtifact, ...]:
        return read_bead_reviews(self._state_dir, bead_id)

    def _prs(self, slug: str) -> tuple[FactoryPR, ...]:
        cache = self._cache
        if cache is not None and cache[1] == slug and self._clock() - cache[0] < self._ttl:
            return cache[2]
        prs = fetch_open_factory_prs(
            slug,
            self._branch_prefix,
            advisory_status_contexts=self._advisory,
            runner=self._runner,
        )
        self._cache = (self._clock(), slug, prs)
        return prs

    def get_snapshot(self, drain: DrainSnapshot | None = None) -> PRFeedSnapshot:
        index: dict[str, tuple[ReviewSummary, ...]] = {}
        try:
            index = list_review_summaries(self._state_dir)
        except Exception:  # noqa: BLE001
            index = {}
        slug = self._repo_slug
        if not slug and self._slug_provider is not None:
            slug = self._slug_provider() or ""
        if not slug:
            return PRFeedSnapshot(
                available=False,
                repo_slug="",
                review_index=index,
                checked_utc=utc_now(),
                error="repo_slug not configured",
            )
        try:
            prs = self._prs(slug)
        except Exception as exc:  # noqa: BLE001
            return PRFeedSnapshot(
                available=False,
                repo_slug=slug,
                review_index=index,
                checked_utc=utc_now(),
                error=str(exc),
            )
        shepherd_by_pr = {}
        shepherd_by_bead = {}
        polish_by_key: dict[str, DraftPolishEntry] = {}
        if drain is not None:
            if drain.repo_slug in ("", slug):
                shepherd_by_pr = {s.pr_number: s for s in drain.active_shepherd_prs}
                shepherd_by_bead = {s.bead_id: s for s in drain.active_shepherd_prs}
            polish_by_key = {p.key: p for p in drain.draft_polish}
        joined: list[FactoryPR] = []
        for pr in prs:
            sh = shepherd_by_pr.get(pr.number) or shepherd_by_bead.get(pr.bead_id)
            pol = polish_by_key.get(f"{slug}#{pr.number}")
            if pol is None and drain is not None and drain.repo_slug == slug:
                legacy = polish_by_key.get(str(pr.number))
                if legacy is not None and legacy.bead_id == pr.bead_id:
                    pol = legacy
            joined.append(
                FactoryPR(
                    **{
                        **pr.__dict__,
                        "shepherd_state": sh.state if sh else "",
                        "draft_polish_passes": pol.passes if pol else 0,
                        "draft_polish_status": pol.last_status if pol else "",
                        "reviews": index.get(pr.bead_id, ()),
                    }
                )
            )
        return PRFeedSnapshot(
            available=True,
            repo_slug=slug,
            prs=tuple(joined),
            review_index=index,
            checked_utc=utc_now(),
        )
