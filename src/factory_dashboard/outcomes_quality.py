"""Phase 1 outcome metrics derived from workspace artifacts and a Beads snapshot."""

from __future__ import annotations

import datetime as dt
import os
import re
import shlex
import subprocess
import tomllib
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from pathlib import Path
from statistics import quantiles
from typing import Any, Literal

from factory_dashboard.analytics import EPIC_TYPES, _dep_edges
from factory_dashboard.drain_reader import (
    JsonObject,
    _decode_object,
    _draft_polish,
    _integer,
    _object_entries,
    _open_directory,
    _open_file,
    _read_optional_object,
    _run_entries,
    _run_entry_rows,
    _strings,
    _text,
    _timestamp,
)
from factory_dashboard.fleet_github import (
    GitHubPullRequest,
    GitHubRepoSnapshot,
    _comment,
    _record,
)
from factory_dashboard.models import ConfigCompliance, DraftPolishEntry, _Serializable
from factory_dashboard.outcomes_econ import HumanEvent
from factory_dashboard.outcomes_flow import duration, timeline
from factory_dashboard.pr_reviews import _parse_review, validate_bead_id

type AutonomyLevel = Literal["L0", "L1", "L2", "L3", "L4"]

_FACTORY_LINES = frozenset({"factory-ready", "pursuits-code", "amco-followup"})
_MANUAL_LINES = frozenset({"ops-manual", "pursuits-manual"})
_LADDER: tuple[AutonomyLevel, ...] = ("L0", "L1", "L2", "L3", "L4")
_SPEC = re.compile(r"(?im)^\s*/clarify\b|\bowner contract clarification\s*:|\bPRODUCTIVE_SPEC\b")
_BARE_RETRY = re.compile(r"(?m)^\s*/retry\b")
_ACKNOWLEDGEMENT = re.compile(r"(?:lgtm|thanks|thank you|ack|\+1)[.! ]*", re.I)
_GATE_OVERRIDE = re.compile(r"\b(?:gate[ _-](?:override|waived)|override[ _-]gate)\b", re.I)
_PROTECTED_PREFIXES = (
    ".github/",
    ".gc/",
    "automation/",
    "infra/",
    "scripts/db_baseline/",
    ".rulesync/",
    "ui/e2e/fixtures/",
    ".beads/",
)
_CONFIG_PATTERNS = (
    "scripts/check_migrations.py",
    "scripts/gate_guard.py",
    "scripts/migrations_apply.py",
    ".bb-env-setup.sh",
    ".pre-commit-config.yaml",
    "rulesync.jsonc",
    "scripts/squawk.toml",
    "supabase/config.toml",
    "ui/eslint.config.*",
    "ui/tsconfig*.json",
    "ui/vitest.config.*",
    "ui/playwright.config.*",
    ".mergify.yml",
    "pyproject.toml",
)
_DRAFT_OUTCOMES = {"draft", "drafted"}
_EXTERNAL = {"external", "merged_external", "promoted_external"}
_TAKEOVER = re.compile(
    r"\b(?:direct(?:ly| push| commit)? to (?:origin/)?main"
    r"|(?:manual|human|operator) (?:code edit|takeover)"
    r"|human (?:branch )?commit|(?:abandoned|rewritten) (?:factory )?pr.{0,50}\b(?:shipped|landed)"
    r"|(?:pushed|committed) (?:straight )?to (?:origin/)?main)\b"
)
_OVERRIDE = re.compile(
    r"\b(?:(?:operator |human |manual )?(?:gate )?override"
    r"|(?:manual|external|operator|human) (?:pr )?(?:merge|promotion|close|closure)"
    r"|manually (?:merged|promoted|closed)"
    r"|(?:merged|promoted|closed)(?: (?:pr #\s*\d+|https?://\S+))?"
    r" (?:manually|externally|by (?:a |the )?(?:human|operator)))\b"
)
_NUDGE = re.compile(r"(?<!\w)/retry\b|\b(?:owner contract clarification|retry nudged)\b")
_SHIPPED = re.compile(r"^(?:(?:pr (?:#\d+ )?)?merged|shipped|landed)\b")
_MANUAL_SHIPPED = re.compile(
    r"\b(?:released|tagged|deployed|published)\b"
    r"|\b(?:promoted\b[^;]*\btemplate|template\b[^;]*\bpromoted)\b"
)
_CLOSED_WITH_OVERRIDE = re.compile(
    r"\b(?:(?:gate|operator|manual|human) override"
    r"|(?:manual|external|operator|human) (?:pr )?(?:merge|promotion)"
    r"|(?:manually|externally) (?:merged|promoted)|(?:merged|promoted) (?:manually|externally))\b"
)
_PENDING_SHIPMENT = re.compile(r"\b(?:required|needed|requested|pending|without merg(?:e|ing))\b")
_ON_MAIN = re.compile(
    r"\b(?:fixed|implemented|landed|shipped)\b[^;]*?\b(?:on|in) (?:origin/)?main\b"
)
_ABANDONED_PR = re.compile(r"\babandoned (?:the )?(?:(?:factory|draft) )*(?:pr|pull request)\b")
_PR_URL = re.compile(r"/([^/\s]+/[^/\s]+)/pull/([1-9][0-9]*)(?=[/?#\s)\],;.>]|$)")
_PR_NUMBER = re.compile(r"\b(?:pr|pull request)\s*#\s*([1-9][0-9]*)\b", re.IGNORECASE)
_PR_PRIOR_CONTEXT = re.compile(
    r"[\s,(;](?:replac(?:ed|es|ing)|supersed(?:ed|es|ing)"
    r"|instead of|abandoned|previously)\s",
    re.IGNORECASE,
)
_PR_AFTER = re.compile(r"(?:^|[\s,(;])after\s", re.IGNORECASE)
_PR_TITLE_SEPARATOR = re.compile(r":(?=\s|$)")
_HARNESS_EXCEPTION = re.compile(
    r"^(?:builder|shepherd|draft polish|harness) exception\b", re.IGNORECASE
)
_CHAIR_FILE = re.compile(r"round-([1-9][0-9]{0,8})-(chair[A-Za-z0-9_.-]*)\.md")
_REVIEW_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_CHAIR_FINDING = re.compile(
    r"^[ \t]*(?:(?:#{1,6}|[-+*]|[0-9]{1,9}[.)])[ \t]+)?"
    r"[*_`]*\[(P[012])\][*_`]*(?:[ \t]+|:[ \t]*|$)"
    r"(?![ \t]*(?:findings? only\b|notes \((?:non-)?blocking\)))",
    re.IGNORECASE,
)
_VISUAL_FILE = re.compile(r"visual-round-([1-9][0-9]{0,8})\.json")

# Workspace provider aliases for quick build, thorough build, docs, and the two chairs.
_A4_MODELS = {
    "claude": "claude-sonnet-5-5",
    "codex": "gpt-6.2-sol",
    "codex-docs": "gpt-6.2-sol",
    "codex-astra": "gpt-6.2-astra",
    "claude-opus": "claude-opus-5-5",
}
_RETIRED_MODEL = re.compile(
    r"(?<![\w.-])(?:claude-haiku-5-5|gpt-6\.1-sol|gpt-6\.3-astra|claude-fable-5-2)(?![\w.-])",
    re.IGNORECASE,
)
_ISOLATION = {"HINDSIGHT_DISABLED": "1", "HTA_JEV_GATES_ENABLED": "off"}
_ENV_FILE_PATH = re.compile(r"""-?/[^\s%*?\[\\'"]+""")
_ENV_FILE_ASSIGNMENT = re.compile(
    r"""([A-Za-z_][A-Za-z_0-9]*)[ \t]*=[ \t]*("[^"\\]*"|'[^']*'|[^'"\\]*)"""
)


@dataclass(frozen=True)
class AutonomyStats(_Serializable):
    factory_shipped: int
    all_shipped: int
    manual_shipped: int
    unattributed_shipped: int
    ladder: dict[AutonomyLevel, int]
    levels_by_bead: dict[str, AutonomyLevel]
    tar_pct: float | None
    ftar_pct: float | None
    dprr_pct: float | None
    convoy_autonomy_pct: dict[str, float]
    manual_line_share_pct: float | None
    manual_line_share_alert: bool
    attempted: int
    bounced: int
    draft_bounce_pct: float | None
    polish_passes_p50: float | None
    polish_passes_p90: float | None


@dataclass(frozen=True)
class ChairStats(_Serializable):
    paired_rounds: int
    disagreed_rounds: int
    chair_disagreement_pct: float | None
    chair_skew: float | None
    directional_rejections: dict[str, int]
    findings_by_chair: dict[str, dict[str, int]]
    rubber_stamp_warning: bool
    harness_exception_count: int
    drain_run_count: int
    harness_exception_pct: float | None
    disagreements: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class VisualStats(_Serializable):
    rounds: int
    deterministic_pass_pct: float | None
    vlm_pass_pct: float | None
    self_heal_pct: float | None
    axe_blocking_count: int


@dataclass(frozen=True)
class A4ConfigAudit(ConfigCompliance):
    retired_model_entries: int | None = None
    retired_model_calls: int | None = None
    runtime_check_requested: bool = False
    retired_model_call_observed: bool = False

    @property
    def runtime_compliant(self) -> bool | None:
        if self.retired_model_call_observed:
            return False
        return self.retired_model_calls == 0 if self.retired_model_calls is not None else None

    @property
    def compliant(self) -> bool:
        return (
            self.a4_gc_optimal is True
            and self.hindsight_disabled is True
            and self.jev_gates_off is True
            and self.retired_model_entries == 0
            and (
                self.runtime_compliant is True
                or (not self.runtime_check_requested and self.runtime_compliant is None)
            )
        )


def _pct(count: int, total: int) -> float | None:
    return 100 * count / total if total else None


def _normalize_reason(value: object) -> str:
    return " ".join(_text(value).lower().replace("-", " ").replace("_", " ").split())


def _promotion_signals(
    records: Sequence[Mapping[str, Any]], reason: str
) -> tuple[bool, bool, bool]:
    takeover = bool(_TAKEOVER.search(reason))
    override = bool(_OVERRIDE.search(reason))
    nudge = bool(_NUDGE.search(reason))
    for record in records:
        detail = _normalize_reason(record.get("failure_reason") or record.get("detail"))
        takeover |= record.get("human_code_edit") is True or bool(_TAKEOVER.search(detail))
        override |= (
            record.get("human_override") is True
            or _text(record.get("promotion_source")) in _EXTERNAL
            or _text(record.get("draft_status")) in _EXTERNAL
            or _text(record.get("outcome")) in _EXTERNAL
            or record.get("docs_sync") == "reconciled"
            or bool(_OVERRIDE.search(detail))
        )
        nudge |= bool(_NUDGE.search(detail)) or record.get("has_fresh_retry") is True
    return takeover, override, nudge


def _pr_links(texts: Iterable[str]) -> set[tuple[str, str]]:
    return {(match[1].lower(), match[2]) for text in texts for match in _PR_URL.finditer(text)}


def _relevant_polish(
    polish: Iterable[DraftPolishEntry], links: set[tuple[str, str]], pr_number: str
) -> list[DraftPolishEntry]:
    return [
        entry
        for entry in polish
        if (not pr_number or entry.key.rsplit("#", 1)[-1] == pr_number)
        and (
            not links
            or any(entry.key.lower() in (number, f"{repo}#{number}") for repo, number in links)
        )
    ]


def _classify(
    issue: JsonObject,
    runs: list[JsonObject],
    attempted: JsonObject,
    polish: list[DraftPolishEntry],
    *,
    manual: bool,
) -> tuple[bool, AutonomyLevel | None, JsonObject]:
    close_reason = _text(issue.get("close_reason")).strip()
    if _SHIPPED.match(_normalize_reason(close_reason)):
        headline = _PR_TITLE_SEPARATOR.split(close_reason, maxsplit=1)[0]
        if _PR_URL.search(headline) or _PR_NUMBER.search(headline):
            close_reason = headline
    # Keep temporal context when it describes the shipment, such as "after /retry".
    current, *earlier = _PR_PRIOR_CONTEXT.split(close_reason, maxsplit=1)
    shipment, *after = _PR_AFTER.split(current, maxsplit=1)
    shipment_links = _pr_links([shipment])
    close_numbers = set(_PR_NUMBER.findall(shipment)) | {number for _, number in shipment_links}
    after_links = _pr_links(after)
    after_numbers = set(_PR_NUMBER.findall("".join(after))) | {number for _, number in after_links}
    conflicting_pr = (
        len(shipment_links) > 1
        or len(close_numbers) > 1
        or (
            not close_numbers
            and (after_numbers or any(_PR_URL.search(s) or _PR_NUMBER.search(s) for s in earlier))
        )
    )
    pr_number = next(iter(close_numbers)) if len(close_numbers) == 1 else ""
    merged = [
        run
        for run in runs
        if run.get("outcome") == "merged" and _text(run.get("merge_sha")).strip()
    ]
    if not close_numbers:
        merged_links = _pr_links(_text(run.get("pr_url")) for run in merged)
        if len(merged_links) == 1:
            shipment_links = merged_links
            pr_number = next(iter(merged_links))[1]

    pr_runs, pr_attempt = runs, attempted
    if pr_number:

        def matches_pr(record: JsonObject) -> bool:
            link = _PR_URL.search(_text(record.get("pr_url")))
            return bool(
                link
                and link[2] == pr_number
                and (not shipment_links or (link[1].lower(), link[2]) in shipment_links)
            )

        pr_runs = [run for run in runs if matches_pr(run)]
        pr_attempt = attempted if matches_pr(attempted) else {}
        merged = [run for run in merged if matches_pr(run)]
    pr_records = [*pr_runs, pr_attempt] if pr_attempt else pr_runs
    matching_links = _pr_links(_text(record.get("pr_url")) for record in pr_records)
    merged_links = _pr_links(_text(run.get("pr_url")) for run in merged)
    if len(merged_links) > 1 or (pr_number and len(matching_links) > 1):
        conflicting_pr = True
    attributed_links = shipment_links or merged_links or matching_links
    after_other_pr = after_numbers - close_numbers or after_links - attributed_links
    reason = _normalize_reason(shipment if after_other_pr else current)
    takeover, override, nudge = _promotion_signals(pr_records, reason)
    polish = _relevant_polish(polish, attributed_links, pr_number)
    override |= any(entry.last_status in _EXTERNAL for entry in polish)
    on_main = _ON_MAIN.search(reason)
    abandoned_pr = bool(
        on_main and not close_numbers and _ABANDONED_PR.search(_normalize_reason(close_reason))
    )
    external_ref = _text(issue.get("external_ref"))
    takeover |= bool(
        on_main
        and (
            abandoned_pr
            or (
                not runs
                and not attempted
                and not polish
                and not pr_number
                and not (_PR_URL.search(external_ref) or _PR_NUMBER.search(external_ref))
            )
        )
    )
    closed_as_shipped = (
        _SHIPPED.match(reason)
        or on_main
        or (
            not _PENDING_SHIPMENT.search(reason)
            and (
                _TAKEOVER.search(reason)
                or _CLOSED_WITH_OVERRIDE.search(reason)
                or (manual and _MANUAL_SHIPPED.search(reason))
            )
        )
    )
    shipped = bool(
        closed_as_shipped
        or pr_attempt.get("outcome") == "merged"
        or any(entry.last_status == "merged_external" for entry in polish)
        or any(
            _text(run.get("merge_sha")).strip()
            or run.get("outcome") == "merged_external"
            or run.get("draft_status") == "merged_external"
            for run in pr_records
        )
    )
    if not shipped:
        return False, None, {}
    if conflicting_pr and not abandoned_pr:
        return True, None, {}

    shipments = [
        run
        for run in pr_runs
        if run.get("outcome") in ("merged", "merged_external")
        or run.get("draft_status") == "merged_external"
        or _text(run.get("merge_sha")).strip()
    ]
    shipment_merge = {}
    if not abandoned_pr and len(_pr_links(_text(run.get("pr_url")) for run in shipments)) <= 1:
        shipment_merge = max(
            shipments,
            key=lambda run: (
                _timestamp(_text(run.get("ts_utc"))) or dt.datetime.min.replace(tzinfo=dt.UTC)
            ),
            default={},
        )
    if takeover:
        return True, "L4", shipment_merge
    polished = any(entry.last_status == "promoted" for entry in polish)
    if override or (
        closed_as_shipped
        and not merged
        and pr_attempt.get("outcome") != "merged"
        and not polished
        and any(_text(record.get("outcome")) in _DRAFT_OUTCOMES for record in pr_records)
    ):
        return True, "L3", shipment_merge

    merged_times = [_timestamp(_text(run.get("ts_utc"))) for run in merged]
    cutoff = max(
        (timestamp for timestamp in merged_times if timestamp is not None),
        default=_timestamp(_text(issue.get("closed_at"))),
    )
    if nudge or any(
        (entry.last_retry_id or entry.last_retry_ts_utc)
        and (
            cutoff is None
            or (retry_at := _timestamp(entry.last_retry_ts_utc)) is None
            or retry_at <= cutoff
        )
        for entry in polish
    ):
        return True, "L2", shipment_merge
    if polished or any(run.get("promotion_source") == "polisher" for run in merged):
        return True, "L1", shipment_merge
    if (
        len(runs) == len(merged) == 1
        and merged[0].get("is_resume") is not True
        and _text(attempted.get("outcome")) not in _DRAFT_OUTCOMES
        and not any(entry.passes > 0 for entry in polish)
    ):
        return True, "L0", shipment_merge
    return True, None, shipment_merge


def _convoy_parents(rows: Mapping[str, JsonObject]) -> dict[str, set[str]]:
    containers = {
        bead for bead, issue in rows.items() if _text(issue.get("issue_type")) in EPIC_TYPES
    }
    parents: dict[str, set[str]] = defaultdict(set)
    for bead, issue in rows.items():
        for key in ("parent", "parent_id"):
            parent = _text(issue.get(key))
            if parent in containers:
                parents[bead].add(parent)
        for kind, other in _dep_edges(issue):
            if kind == "tracks" and bead in containers:
                parents[other].add(bead)
            elif kind in ("parent", "parent-child", "parent_child") and other in containers:
                parents[bead].add(other)
    return parents


def read_autonomy_metrics(
    state_dir: Path,
    issues: Iterable[object],
    *,
    previous_manual_line_share_pct: float | None = None,
) -> AutonomyStats:
    """Join complete local drain history to rows from ``bd list --all --json``."""
    runs: dict[str, list[JsonObject]] = defaultdict(list)
    attempts: JsonObject = {}
    polish: dict[str, list[DraftPolishEntry]] = defaultdict(list)
    try:
        with _open_directory(state_dir) as fd:
            for run in _run_entries(fd):
                if run["outcome"] != "skip":
                    runs[_text(run["bead_id"])].append(run)
            attempts = _read_optional_object(fd, "drain-attempted.json")
            for entry in _draft_polish(_read_optional_object(fd, "draft-polish-state.json")):
                polish[entry.bead_id].append(entry)
    except OSError:
        pass

    rows: dict[str, JsonObject] = {
        _text(issue["id"]): issue
        for issue in issues
        if isinstance(issue, dict) and _text(issue.get("id"))
    }
    parents = _convoy_parents(rows)
    levels: dict[str, AutonomyLevel] = {}
    ladder = dict.fromkeys(_LADDER, 0)
    convoy_shipped: Counter[str] = Counter()
    convoy_autonomous: Counter[str] = Counter()
    all_shipped = factory_shipped = manual_shipped = 0
    for bead_id, issue in rows.items():
        if issue.get("status") != "closed" or issue.get("issue_type") not in ("task", "bug"):
            continue
        labels = set(_strings(issue.get("labels")))
        manual = bool(labels & _MANUAL_LINES)
        attempt = attempts.get(bead_id)
        shipped, level, _ = _classify(
            issue,
            runs.get(bead_id, []),
            attempt if isinstance(attempt, dict) else {},
            polish.get(bead_id, []),
            manual=manual,
        )
        if not shipped:
            continue
        all_shipped += 1
        manual_shipped += manual
        if not labels & _FACTORY_LINES:
            continue
        factory_shipped += 1
        if level is not None:
            ladder[level] += 1
            levels[bead_id] = level

        seen: set[str] = set()
        pending = set(parents.get(bead_id, ()))
        while pending:
            parent = pending.pop()
            convoy_shipped[parent] += 1
            convoy_autonomous[parent] += level in ("L0", "L1")
            seen.add(parent)
            pending.update(parents.get(parent, set()) - seen)

    attempted_ids = set(runs)
    bounced_ids = {
        bead_id
        for bead_id, group in runs.items()
        if any(run["outcome"] in _DRAFT_OUTCOMES for run in group)
    }
    for bead_id, attempt in _object_entries(attempts):
        outcome = _text(attempt.get("outcome"))
        if outcome and outcome != "skip":
            attempted_ids.add(bead_id)
        if outcome in _DRAFT_OUTCOMES:
            bounced_ids.add(bead_id)
    passes = [max(entry.passes for entry in polish[bid]) for bid in bounced_ids if bid in polish]
    if len(passes) == 1:
        # Python 3.12 quantiles requires at least two values.
        passes *= 2
    deciles = quantiles(passes, n=10, method="inclusive") if passes else []

    manual_share = _pct(manual_shipped, all_shipped)
    return AutonomyStats(
        factory_shipped=factory_shipped,
        all_shipped=all_shipped,
        manual_shipped=manual_shipped,
        unattributed_shipped=factory_shipped - len(levels),
        ladder=ladder,
        levels_by_bead=levels,
        tar_pct=_pct(ladder["L0"] + ladder["L1"], factory_shipped),
        ftar_pct=_pct(ladder["L0"], factory_shipped),
        dprr_pct=_pct(ladder["L1"], factory_shipped - ladder["L0"]),
        convoy_autonomy_pct={
            parent: 100 * convoy_autonomous[parent] / total
            for parent, total in sorted(convoy_shipped.items())
        },
        manual_line_share_pct=manual_share,
        manual_line_share_alert=(
            manual_share is not None
            and previous_manual_line_share_pct is not None
            and manual_share >= previous_manual_line_share_pct + 10
        ),
        attempted=len(attempted_ids),
        bounced=len(bounced_ids),
        draft_bounce_pct=_pct(len(bounced_ids), len(attempted_ids)),
        polish_passes_p50=deciles[4] if deciles else None,
        polish_passes_p90=deciles[8] if deciles else None,
    )


def _review_artifacts(
    state_dir: Path, pattern: re.Pattern[str], bead_ids: Iterable[str] | None
) -> Iterator[tuple[str, re.Match[str], bytes]]:
    try:
        with _open_directory(state_dir / "reviews") as reviews_fd:
            children = os.listdir(reviews_fd) if bead_ids is None else set(bead_ids)
            for bead_id in sorted(children):
                try:
                    validate_bead_id(bead_id)
                    bead_fd = os.open(
                        bead_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=reviews_fd
                    )
                except (OSError, ValueError):
                    continue
                try:
                    for name in sorted(os.listdir(bead_fd)):
                        if (match := pattern.fullmatch(name)) is None:
                            continue
                        try:
                            with _open_file(bead_fd, name) as stream:
                                raw = stream.read()
                        except OSError:
                            continue
                        yield bead_id, match, raw
                except OSError:
                    continue
                finally:
                    os.close(bead_fd)
    except OSError:
        return


def _finding_severities(body: str) -> Iterator[str]:
    fence = ""
    for line in body.splitlines():
        if match := _REVIEW_FENCE.match(line):
            delimiter, info = match.groups()
            if not fence:
                fence = delimiter
            elif delimiter.startswith(fence) and not info.strip():
                fence = ""
        elif not fence and (match := _CHAIR_FINDING.match(line)):
            yield match[1].upper()


def _in_chair_window(timestamp: str, start: dt.datetime | None, end: dt.datetime | None) -> bool:
    if start is None and end is None:
        return True
    ts = _timestamp(timestamp)
    return ts is not None and (start is None or ts >= start) and (end is None or ts <= end)


def read_chair_metrics(
    state_dir: Path,
    *,
    bead_ids: Iterable[str] | None = None,
    start_utc: dt.datetime | None = None,
    end_utc: dt.datetime | None = None,
) -> ChairStats:
    """Compare decisive chair verdicts in the same bead and review round."""
    scope = set(bead_ids) if bead_ids is not None else None
    reviews: dict[tuple[str, int], dict[str, str]] = defaultdict(dict)
    timestamps: dict[tuple[str, int], str] = {}
    findings: dict[str, Counter[str]] = defaultdict(Counter)
    chair_one_first_round: Counter[str] = Counter()
    for bead_id, match, raw in _review_artifacts(state_dir, _CHAIR_FILE, scope):
        round_num, chair = int(match[1]), match[2].lower()
        review = _parse_review(
            bead_id, match[0], raw.decode("utf-8", errors="replace"), round_num, chair
        )
        ts = review.summary.ts_utc
        if ts and not _in_chair_window(ts, start_utc, end_utc):
            continue
        verdict = review.summary.verdict
        if verdict:
            reviews[bead_id, round_num][chair] = verdict
            if ts:
                key = bead_id, round_num
                timestamps[key] = max(timestamps.get(key, ""), ts)
            if round_num == 1 and (
                chair == "chair1" or chair.startswith(("chair1-", "chair1_", "chair1."))
            ):
                chair_one_first_round[verdict] += 1
        findings[chair].update(_finding_severities(review.body_md))

    paired = disagreements = 0
    rejecting_chairs: Counter[str] = Counter()
    disagreement_events = []
    for (bead, number), verdicts in reviews.items():
        if len(verdicts) != 2:
            continue
        paired += 1
        if set(verdicts.values()) == {"APPROVE", "REQUEST_CHANGES"}:
            disagreements += 1
            rejecting = next(
                chair for chair, verdict in verdicts.items() if verdict == "REQUEST_CHANGES"
            )
            rejecting_chairs[rejecting] += 1
            if timestamp := timestamps.get((bead, number)):
                disagreement_events.append(
                    {
                        "bead_id": bead,
                        "round_num": number,
                        "ts_utc": timestamp,
                        "chair_verdicts": verdicts,
                    }
                )
    skew = max(rejecting_chairs.values()) / disagreements if disagreements else None
    first_round_approval_pct = _pct(chair_one_first_round["APPROVE"], chair_one_first_round.total())

    run_count = exceptions = 0
    try:
        with _open_directory(state_dir) as fd:
            for run in _run_entries(fd):
                if (scope is not None and run["bead_id"] not in scope) or run["outcome"] == "skip":
                    continue
                if not _in_chair_window(_text(run.get("ts_utc")), start_utc, end_utc):
                    continue
                run_count += 1
                exceptions += (
                    run.get("harness_exception") is True
                    or run["outcome"] == "harness_exception"
                    or _HARNESS_EXCEPTION.match(_text(run.get("failure_reason"))) is not None
                )
    except OSError:
        pass

    return ChairStats(
        paired_rounds=paired,
        disagreed_rounds=disagreements,
        chair_disagreement_pct=_pct(disagreements, paired),
        chair_skew=skew,
        directional_rejections=dict(rejecting_chairs),
        findings_by_chair={
            chair: {severity: counts[severity] for severity in ("P0", "P1", "P2")}
            for chair, counts in findings.items()
        },
        rubber_stamp_warning=first_round_approval_pct is not None and first_round_approval_pct > 92,
        harness_exception_count=exceptions,
        drain_run_count=run_count,
        harness_exception_pct=_pct(exceptions, run_count),
        disagreements=tuple(sorted(disagreement_events, key=lambda event: event["ts_utc"])[-300:]),
    )


def read_visual_metrics(state_dir: Path, *, bead_ids: Iterable[str] | None = None) -> VisualStats:
    """Use observed checks for each pass rate and initial failures for self-heal."""
    deterministic_count = deterministic_pass = vlm_count = vlm_pass = axe_blocking = rounds = 0
    by_bead: dict[str, dict[int, JsonObject]] = defaultdict(dict)
    for bead_id, match, raw in _review_artifacts(state_dir, _VISUAL_FILE, bead_ids):
        verdict = _decode_object(raw)
        if not verdict or _text(verdict.get("bead_id")) not in ("", bead_id):
            continue
        if verdict.get("verdict") not in ("PASS", "FAIL"):
            continue
        by_bead[bead_id][int(match[1])] = verdict
        rounds += 1
        if isinstance(deterministic := verdict.get("deterministic_ok"), bool):
            deterministic_count += 1
            deterministic_pass += deterministic
        vlm = verdict.get("vlm_verdict")
        if vlm in ("PASS", "FAIL"):
            vlm_count += 1
            vlm_pass += vlm == "PASS"
        totals = verdict.get("totals")
        if isinstance(totals, dict):
            axe_blocking += max(0, _integer(totals.get("axe_blocking")) or 0)

    initial_failures = healed = 0
    for checks in by_bead.values():
        first = checks.get(1)
        if first is None or first["verdict"] != "FAIL":
            continue
        initial_failures += 1
        last_at = _timestamp(_text(first.get("ts_utc")))
        for number, (round_num, verdict) in enumerate(sorted(checks.items())[1:], start=2):
            if round_num != number:
                break
            checked_at = _timestamp(_text(verdict.get("ts_utc")))
            # A previous run may leave later-round files after round 1 was overwritten.
            if last_at and checked_at and checked_at < last_at:
                break
            if verdict["verdict"] == "PASS":
                healed += 1
                break
            last_at = checked_at or last_at

    return VisualStats(
        rounds=rounds,
        deterministic_pass_pct=_pct(deterministic_pass, deterministic_count),
        vlm_pass_pct=_pct(vlm_pass, vlm_count),
        self_heal_pct=_pct(healed, initial_failures),
        axe_blocking_count=axe_blocking,
    )


def _table(value: object) -> Mapping[str, object]:
    return value if isinstance(value, dict) else {}


def _retired_models(value: object) -> int:
    if isinstance(value, str):
        return len(_RETIRED_MODEL.findall(value))
    if isinstance(value, list):
        return sum(_retired_models(item) for item in value)
    if isinstance(value, dict):
        return sum(_retired_models(key) + _retired_models(item) for key, item in value.items())
    return 0


def _read_config_file(path: Path) -> str:
    with _open_directory(path.expanduser().parent) as fd:
        with _open_file(fd, path.name) as stream:
            return stream.read().decode("utf-8")


def _user_unit_paths() -> tuple[Path, ...]:
    # This reports the configured load path without contacting the service manager.
    result = subprocess.run(
        ["systemd-analyze", "--user", "unit-paths"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        encoding="utf-8",
        check=True,
        timeout=2,
    )
    paths = tuple(Path(line) for line in result.stdout.splitlines())
    if not paths or any(not path.is_absolute() for path in paths):
        raise ValueError("invalid systemd unit load path")
    return paths


def _read_service_units(name: str, roots: tuple[Path, ...]) -> tuple[str, ...]:
    for root in roots:
        try:
            base = _read_config_file(root / name)
        except FileNotFoundError:
            continue
        break
    else:
        return ()

    stem = name.removesuffix(".service")
    if not base or stem == name or "@" in stem:
        raise ValueError("service unit configuration cannot be established")
    prefixes = [f"{stem[: i + 1]}.service.d" for i in range(1, len(stem)) if stem[i] == "-"]
    directories = [root / folder for root in roots for folder in (f"{name}.d", *reversed(prefixes))]
    directories.extend(root / "service.d" for root in roots)

    # Select one candidate per filename by lookup priority, then apply by filename.
    drop_ins: dict[str, Path] = {}
    for directory in directories:
        try:
            with _open_directory(directory) as fd:
                files = os.listdir(fd)
        except FileNotFoundError:
            continue
        for filename in files:
            if filename.endswith(".conf") and not filename.startswith("."):
                drop_ins.setdefault(filename, directory / filename)
    ordered = (_read_config_file(drop_ins[file]) for file in sorted(drop_ins, key=os.fsencode))
    return (base, *ordered)


def _service_directives(unit: str) -> Iterator[tuple[str, str]]:
    in_service = False
    lines = [line for line in unit.split("\n") if not line.lstrip(" \t\r").startswith(("#", ";"))]
    for line in re.sub(r"\\\r?\n", " ", "\n".join(lines)).split("\n"):
        line = line.strip(" \t\r")
        if line.startswith("[") and line.endswith("]"):
            in_service = line == "[Service]"
        if not in_service:
            continue
        directive, sep, argument = line.partition("=")
        if sep:
            yield directive.rstrip(" \t"), argument


def _unit_environment(units: Iterable[str]) -> tuple[dict[str, str], list[str], set[str]]:
    values: dict[str, str] = {}
    environment_files: list[str] = []
    unsets: set[str] = set()
    for directive, argument in (item for unit in units for item in _service_directives(unit)):
        match directive:
            case "Environment":
                assignments = shlex.split(argument)
                if not assignments:
                    values.clear()
                for assignment in assignments:
                    name, sep, value = assignment.partition("=")
                    if sep:
                        values[name] = value
            case "EnvironmentFile":
                if filename := argument.strip(" \t\r"):
                    environment_files.append(filename)
                else:
                    environment_files.clear()
            case "UnsetEnvironment":
                entries = shlex.split(argument)
                if entries:
                    unsets.update(entries)
                else:
                    unsets.clear()
    return values, environment_files, unsets


def _unit_environment_files(files: Iterable[str]) -> tuple[dict[str, str], int] | None:
    values: dict[str, str] = {}
    retired = 0
    for filename in files:
        # Systemd resolves globs and specifiers at runtime. Only read literal absolute paths.
        if not _ENV_FILE_PATH.fullmatch(filename):
            return None
        try:
            contents = _read_config_file(Path(filename.removeprefix("-")))
        except FileNotFoundError:
            if filename.startswith("-"):
                continue
            return None
        except (OSError, ValueError):
            return None
        if "\0" in contents or "\ufeff" in contents:
            return None
        for line in contents.split("\n"):
            line = line.strip(" \t\r")
            if not line or line.startswith(("#", ";")):
                continue
            assignment = _ENV_FILE_ASSIGNMENT.fullmatch(line)
            if assignment is None:
                # Escaped or multiline values require systemd's full file parser.
                return None
            key, value = assignment.groups()
            if key in _ISOLATION:
                values[key] = value[1:-1] if value.startswith(('"', "'")) else value
            elif key == "MODEL" or key.endswith("_MODEL"):
                retired += _retired_models(value)
    return values, retired


def _valid_model_usage(value: object) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return all(_valid_model_usage(item) for item in value)
    if isinstance(value, dict):
        return all(
            key.strip() and (_valid_model_usage(item) or (type(item) is int and item >= 0))
            for key, item in value.items()
        )
    return False


def _retired_runtime_models(state_dir: Path) -> tuple[int | None, bool]:
    """Return the exact count when covered and whether any retired call was observed."""
    count: int | None = None
    complete = True
    try:
        with _open_directory(state_dir) as fd:
            for run in _run_entry_rows(fd):
                models = run.get("models_used") if run is not None else None
                if not isinstance(models, (list, dict)):
                    complete = False
                    continue
                try:
                    count = (count or 0) + _retired_models(models)
                    complete = _valid_model_usage(models) and complete
                except RecursionError:
                    complete = False
    except OSError:
        complete = False
    return count if complete else None, count is not None and count > 0


def audit_a4_gc_optimal(
    city_path: Path | None = None,
    *,
    unit_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
    state_dir: Path | None = None,
) -> A4ConfigAudit:
    """Audit configuration and, when given a state directory, recorded model usage.

    A supplied service file uses its directory as the unit load path. The default
    service uses the local systemd user unit load path.
    """
    calls, observed = _retired_runtime_models(state_dir) if state_dir is not None else (None, False)
    runtime_audit = A4ConfigAudit(
        retired_model_calls=calls,
        runtime_check_requested=state_dir is not None,
        retired_model_call_observed=observed,
    )
    default_unit = city_path is None and unit_path is None
    if city_path is None:
        city_path = Path.home() / "gc-city/city.toml"
    try:
        city = tomllib.loads(_read_config_file(city_path))
    except (OSError, ValueError, RecursionError):
        return runtime_audit

    units: tuple[str, ...] = ()
    try:
        if default_unit:
            units = _read_service_units("gc-factory-drain.service", _user_unit_paths())
        elif unit_path is not None:
            units = _read_service_units(unit_path.name, (unit_path.expanduser().parent,))
        unit_env, unit_files, unit_unsets = _unit_environment(units)
    except (OSError, ValueError, subprocess.SubprocessError):
        return runtime_audit

    providers = _table(city.get("providers"))
    roster_ok = all(
        _table(_table(providers.get(alias)).get("option_defaults")).get("model") == expected
        for alias, expected in _A4_MODELS.items()
    )
    provider_envs = [_table(_table(providers.get(alias)).get("env")) for alias in _A4_MODELS]
    process_env = environ if environ is not None else os.environ
    file_audit = _unit_environment_files(unit_files)
    shared_envs = [
        _table(city.get("env")),
        _table(_table(city.get("workspace")).get("env")),
        process_env,
    ]
    if file_audit is not None:
        shared_envs.append(unit_env | file_audit[0])
    markers: dict[str, bool | None] = {}
    for key, expected in _ISOLATION.items():
        shared = [env[key] for env in shared_envs if key in env]
        # Shared settings cover inherited markers. Provider settings cover only their own alias.
        inherited = expected if shared else None
        effective = [env.get(key, inherited) for env in provider_envs]
        if (
            key in unit_unsets
            or f"{key}={expected}" in unit_unsets
            or any(value != expected for value in shared)
            or any(value is not None and value != expected for value in effective)
        ):
            markers[key] = False
        elif file_audit is None or None in effective:
            markers[key] = None
        else:
            markers[key] = True

    retired_unit = sum(
        _retired_models(line)
        for unit in units
        for line in unit.splitlines()
        if not line.lstrip().startswith(("#", ";"))
    )
    retired_env = sum(
        _retired_models(value)
        for key, value in process_env.items()
        if key.startswith("GC_") and key.endswith("_MODEL")
    )
    return replace(
        runtime_audit,
        a4_gc_optimal=roster_ok,
        hindsight_disabled=markers["HINDSIGHT_DISABLED"],
        jev_gates_off=markers["HTA_JEV_GATES_ENABLED"],
        retired_model_entries=(
            _retired_models(city) + retired_unit + retired_env + file_audit[1]
            if file_audit is not None
            else None
        ),
    )


@dataclass(frozen=True)
class SteeringAction:
    event: HumanEvent
    at: dt.datetime
    category: str


def github_cohort(pr: GitHubPullRequest) -> str:
    if pr.head_ref_name.startswith("bb/"):
        return "agent_bb"
    if pr.head_ref_name.startswith("hta/gc/") or any(commit.is_factory for commit in pr.commits):
        return "agent_gc"
    return "human"


def _human_actor(actor: Mapping[str, Any]) -> bool:
    login = _text(actor.get("login")).lower()
    return bool(login) and login != "web-flow" and not _comment({"user": actor}).is_bot


def github_steering(
    repo: str, pr: GitHubPullRequest, start: dt.datetime, end: dt.datetime
) -> tuple[SteeringAction, ...]:
    actions: dict[str, SteeringAction] = {}

    def add(
        kind: Literal["retry", "label_nudge", "comment", "review", "manual_merge", "override"],
        category: str,
        at: dt.datetime,
        key: object,
        body: str = "",
    ) -> None:
        if start <= at <= end:
            event_id = f"{repo}:{pr.number}:{key}"
            actions.setdefault(
                event_id, SteeringAction(HumanEvent(event_id, kind, body=body), at, category)
            )

    for comment in pr.human_comments:
        body = _text(comment.data.get("body")).strip()
        at = _timestamp(_text(comment.data.get("created_at")))
        if not at or not body or _ACKNOWLEDGEMENT.fullmatch(body):
            continue
        key = ("comment", comment.data.get("id") or (at, body))
        retry = bool(_BARE_RETRY.search(body))
        if _SPEC.search(body):
            add("retry" if retry else "comment", "PRODUCTIVE_SPEC", at, key, body)
        elif retry:
            add("retry", "FRICTION_RETRY", at, key, body)
        elif _GATE_OVERRIDE.search(body):
            add("override", "GATE_OVERRIDE", at, key, body)
        else:
            add("comment", "FRICTION_STEERING", at, key, body)
    merge_actor = _record(pr.data.get("merged_by"))
    if not merge_actor and pr.merged_by:
        merge_actor = {"login": pr.merged_by}
    for at, row in timeline(pr):
        event = row.get("event")
        actor = _record(row.get("actor") or row.get("user"))
        if event == "merged" and not merge_actor:
            merge_actor = actor
        if not _human_actor(actor):
            continue
        key = (event, row.get("id") or at)
        if event in ("labeled", "unlabeled"):
            label = _text(_record(row.get("label")).get("name")).lower()
            if event == "unlabeled" and label == "needs-owner":
                add("label_nudge", "PRODUCTIVE_SPEC", at, key)
            elif label in ("gate-override", "gate-relaxed", "waiver") and event == "labeled":
                add("label_nudge", "GATE_OVERRIDE", at, key)
            elif event == "labeled" and label in ("retry", "retry_infra_crash"):
                add("label_nudge", "FRICTION_RETRY", at, key)
            elif label in ("needs-retry", "external-blocker"):
                add("label_nudge", "FRICTION_STEERING", at, key)
        elif event == "reviewed":
            body = _text(row.get("body"))
            if _comment(row).is_bot or _comment({"body": body}).is_bot:
                continue
            state = _text(row.get("state")).lower()
            if state in ("approved", "changes_requested") or (
                body and not _ACKNOWLEDGEMENT.fullmatch(body.strip())
            ):
                add(
                    "review",
                    "PRODUCTIVE_SPEC" if _SPEC.search(body) else "FRICTION_STEERING",
                    at,
                    key,
                    body,
                )
    if (merged := _timestamp(pr.merged_at or "")) and _human_actor(merge_actor):
        add("manual_merge", "FRICTION_STEERING", merged, "merge")
    return tuple(actions.values())


def gate_flags(value: object) -> list[str]:
    if isinstance(value, str):
        value = value.split(",")
    return (
        [flag.strip() for flag in value if isinstance(flag, str) and flag.strip()]
        if isinstance(value, (tuple, list))
        else []
    )


def _automation_commit(data: Mapping[str, Any], pr: GitHubPullRequest) -> bool:
    author = _record(data.get("author"))
    if _comment({"user": author}).is_bot:
        return True
    parents = data.get("parents")
    committer = _record(data.get("committer"))
    message = _text(_record(data.get("commit")).get("message"))
    base = _text(_record(pr.data.get("base")).get("ref"))
    # A web-flow commit alone may be a human's edit from the GitHub UI.
    return (
        _text(committer.get("login")).lower() == "web-flow"
        and isinstance(parents, list)
        and len(parents) == 2
        and bool(base and pr.head_ref_name)
        and message.strip() == f"Merge branch '{base}' into {pr.head_ref_name}"
    )


def exact_autonomy(
    provisional: str,
    pr: GitHubPullRequest,
    attempts: Sequence[Mapping[str, Any]],
    actions: Sequence[SteeringAction],
    *,
    attempts_complete: bool = True,
) -> tuple[str, str, str]:
    """Apply proven interventions and keep earlier classifications where evidence ends."""
    pushed = {
        sha.lower()
        for run in attempts
        if isinstance(shas := run.get("pushed_shas"), list)
        for sha in shas
        if isinstance(sha, str) and sha
    }
    provenance_complete = (
        attempts_complete
        and bool(attempts)
        and all(isinstance(run.get("pushed_shas"), list) for run in attempts)
    )
    known_commits = [commit for commit in pr.commits if _text(commit.data.get("sha"))]
    complete_commits = bool(known_commits) and "commits" not in pr.incomplete_sections
    if (
        github_cohort(pr) == "agent_gc"
        and provenance_complete
        and any(
            not _automation_commit(commit.data, pr)
            and (not commit.is_factory or _text(commit.data.get("sha")).lower() not in pushed)
            for commit in known_commits
        )
    ):
        return "L4", "", "exact"
    takeover, override, _ = _promotion_signals(attempts, "")
    if provisional == "L4" or takeover:
        return "L4", "", "coarse"

    overridden = any(
        run.get("gate_override") is True
        or _GATE_OVERRIDE.search(_text(run.get("failure_reason")))
        or any(_GATE_OVERRIDE.search(flag) for flag in gate_flags(run.get("gate_flags")))
        for run in attempts
    )
    if overridden or any(action.category == "GATE_OVERRIDE" for action in actions):
        return "L3", "L3-gate", "exact"
    if any(action.event.kind == "manual_merge" for action in actions):
        return "L3", "L3-merge", "exact"
    if provisional == "L3" or override:
        return "L3", "", "coarse"
    if any(action.category == "FRICTION_RETRY" for action in actions):
        return "L2", "L2-retry", "exact"
    if any(action.category == "PRODUCTIVE_SPEC" for action in actions):
        return "L2", "L2-spec", "exact"
    if actions:
        return "L2", "", "exact"
    if provisional == "L2" or not (provenance_complete and complete_commits and pr.merged_by):
        return provisional, "", "coarse"
    promotions = {
        run.get("promotion_source")
        for run in attempts
        if isinstance(run.get("promotion_source"), str)
    }
    if "polisher" in promotions or any(run.get("is_resume") is True for run in attempts):
        return "L1", "", "exact"
    if "builder" in promotions and pr.merged_by.lower().endswith("[bot]") and len(attempts) == 1:
        return "L0", "", "exact"
    return provisional, "", "coarse"


def protected_touches(pr: GitHubPullRequest) -> tuple[str, ...]:
    paths = {
        _text(file.get(key)).strip().removeprefix("./")
        for file in pr.files
        for key in ("filename", "previous_filename")
    }
    return tuple(
        sorted(
            path
            for path in paths
            if path.startswith(_PROTECTED_PREFIXES)
            or any(fnmatchcase(path, pat) for pat in _CONFIG_PATTERNS)
        )
    )


def socket_verdict(pr: GitHubPullRequest, snapshot: GitHubRepoSnapshot) -> bool | None:
    checks = snapshot.socket_security_checks
    # Prefer the merge commit checks when present. Distinct check names can
    # report independent verdicts, while reruns replace their earlier verdict.
    for sha in (pr.merge_commit_sha, pr.head_sha):
        latest: dict[str, Any] = {}
        for entry in checks.get(sha.lower(), ()):
            name = _text(entry.get("name"))
            rank = (
                _text(entry.get("completed_at") or entry.get("started_at")),
                _integer(entry.get("id")) or 0,
            )
            if name not in latest or rank > latest[name][0]:
                latest[name] = rank, entry.get("conclusion")
        verdicts = [verdict for _, verdict in latest.values()]
        if any(verdict in ("failure", "action_required", "timed_out") for verdict in verdicts):
            return False
        if verdicts and all(verdict == "success" for verdict in verdicts):
            return True
        if verdicts:
            return None
    return None


@dataclass(frozen=True)
class RuntimeJob:
    label: str
    runson: bool
    duration_s: float | None
    head_sha: str
    pull_requests: tuple[int, ...]
    at: dt.datetime


def runtime_jobs(
    snapshot: GitHubRepoSnapshot, start: dt.datetime, end: dt.datetime
) -> Iterator[RuntimeJob]:
    seen = set()
    for run in snapshot.action_runs:
        for job in run.jobs:
            if job.get("status") != "completed" or job.get("conclusion") == "skipped":
                continue
            name = _text(job.get("runner_name"))
            opened = _timestamp(_text(job.get("started_at")))
            completed = _timestamp(_text(job.get("completed_at")))
            if not name and (opened is None or job.get("conclusion") == "cancelled"):
                continue
            at = completed or _timestamp(_text(run.data.get("updated_at")))
            if at is None or not start <= at <= end:
                continue
            labels = job.get("labels")
            label = (
                next((value for value in labels if _text(value).startswith("runs-on=")), "")
                if isinstance(labels, list)
                else ""
            )
            seconds = (
                duration((completed - opened).total_seconds()) if completed and opened else None
            )
            numbers = run.data.get("pull_requests", [])
            pr_numbers = (
                tuple(
                    number
                    for row in numbers
                    if (number := _integer(_record(row).get("number"))) is not None
                )
                if isinstance(numbers, list)
                else ()
            )
            job_id = _integer(job.get("id"))
            if job_id is not None:
                if job_id in seen:
                    continue
                seen.add(job_id)
            yield RuntimeJob(
                label,
                bool(label) and name.startswith("runs-on--"),
                seconds,
                _text(job.get("head_sha") or run.data.get("head_sha")),
                pr_numbers,
                at,
            )


def flaky_trees(observations: Iterable[tuple[str, str, str]]) -> tuple[int, int]:
    checks: dict[tuple[str, str], list[bool]] = defaultdict(list)
    for tree, check, result in observations:
        verdict = result.lower()
        if tree and verdict in ("pass", "success", "fail", "failure"):
            checks[tree, check].append(verdict in ("pass", "success"))
    repeats = [results for results in checks.values() if len(results) > 1]
    return sum(any(results) and not all(results) for results in repeats), len(repeats)


def ci_tree_observations(
    snapshot: GitHubRepoSnapshot, start: dt.datetime, end: dt.datetime
) -> Iterator[tuple[str, str, str]]:
    trees = {}
    for pr in snapshot.pull_requests:
        for commit in pr.commits:
            inner = _record(commit.data.get("commit"))
            if (tree := _text(_record(inner.get("tree")).get("sha"))) and (
                sha := _text(commit.data.get("sha"))
            ):
                trees[sha] = tree
    for run in snapshot.action_runs:
        sha = _text(run.data.get("head_sha"))
        tree = _text(
            run.data.get("tree_sha") or _record(run.data.get("head_commit")).get("tree_id")
        ) or trees.get(sha, "")
        workflow = _text(
            run.data.get("path") or run.data.get("name") or str(run.data.get("workflow_id", ""))
        )
        if not tree or not workflow:
            continue
        attempt_jobs = set()
        for job in run.jobs:
            at = _timestamp(_text(job.get("completed_at")))
            name = _text(job.get("name"))
            if at and start <= at <= end and name:
                identity = _integer(job.get("id"))
                if identity is not None and identity in attempt_jobs:
                    continue
                attempt_jobs.add(identity)
                yield tree, f"{workflow}/{name}", _text(job.get("conclusion"))
        if (
            not attempt_jobs
            and (at := _timestamp(_text(run.data.get("updated_at"))))
            and start <= at <= end
        ):
            yield tree, workflow, _text(run.data.get("conclusion"))


def retired_invocations(models: object) -> int | None:
    if not isinstance(models, (list, dict)) or not _valid_model_usage(models):
        return None
    if isinstance(models, list):
        return sum(
            retired_invocations(model) or 0
            if isinstance(model, (list, dict))
            else _retired_models(model)
            for model in models
        )
    if all(type(count) is int for count in models.values()):
        return sum(count for model, count in models.items() if _retired_models(model))
    return _retired_models(models)


def read_outcome_history(
    state_dir: Path, filename: str, start: dt.datetime, end: dt.datetime, bead_ids: Iterable[str]
) -> Iterator[JsonObject]:
    # Accept both repo-wide history streams and streams in reviews/<bead>.
    directories = [(state_dir, "")]
    for bead in set(bead_ids):
        try:
            directories.append((state_dir / "reviews" / validate_bead_id(bead), bead))
        except ValueError:
            continue
    for directory, bead in directories:
        try:
            with _open_directory(directory) as fd, _open_file(fd, filename) as stream:
                for raw in stream:
                    row = _decode_object(raw)
                    if row is None:
                        continue
                    key = _text(row.get("bead_id")) or bead
                    at = _timestamp(
                        _text(row.get("ts_utc") or row.get("created_at") or row.get("end_ts"))
                    )
                    if key and (not bead or key == bead) and at and start <= at <= end:
                        yield {**row, "bead_id": key, "ts_utc": at.isoformat()}
        except OSError:
            continue
