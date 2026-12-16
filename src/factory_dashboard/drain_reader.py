"""Read Panel 1 telemetry written by gc-factory-drain v4."""

from __future__ import annotations

import datetime as dt
import errno
import json
import math
import os
import re
import stat
from collections import Counter, deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from statistics import median
from typing import BinaryIO

from factory_dashboard.models import (
    AttemptedBead,
    DraftPolishEntry,
    DrainMetrics,
    DrainSnapshot,
    RunRecord,
    ShepherdPR,
    WaveBabysittingStats,
    WorkerSlot,
)

type JsonObject = dict[str, object]

DRAIN_STALE_AFTER_S = 120.0
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_LOG_TIMESTAMP = re.compile(rb"^\[([0-9T:.+Z-]+)\]\s*")
_WAVE_STOP = re.compile(rb"^STOP \((paused|budget_stop|circuit_breaker_stop)(?=[\s)])")
_WAVE_EVENT = re.compile(rb"^(drain\.pause|budget_stop|circuit_breaker_stop)(?=[\s:(]|$)")


def infer_worker_model(lane: str, state: str) -> str:
    """Infer the A4_GC_Optimal model for a worker's current stage."""
    thorough = lane in {"thorough", "critical"}
    if state == "docs_sync":
        return "gpt-6.2-sol:medium"
    if state.startswith("review_"):
        return "chair1-astra+chair2-opus" if thorough else "chair1-astra"
    if state in {"building", "full_sweep"} or state.startswith(("fast_verify_", "draft_polish_")):
        return "gpt-6.2-sol:xhigh" if thorough else "claude-sonnet-5-5:medium"
    return ""


@contextmanager
def _open_directory(path: Path) -> Iterator[int]:
    """Open every component without following symlinks."""
    root, *parts = path.absolute().parts
    fd = os.open(root, _DIRECTORY_FLAGS)
    try:
        for part in parts:
            child = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _open_file(directory_fd: int, name: str) -> Iterator[BinaryIO]:
    # Resolve relative to the opened directory even if its path is replaced.
    # Nonblocking open lets us reject FIFOs without waiting for a writer.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags, dir_fd=directory_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream
    finally:
        os.close(fd)


def _decode_object(raw: bytes) -> JsonObject | None:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _read_object(directory_fd: int, name: str) -> JsonObject | None:
    with _open_file(directory_fd, name) as stream:
        return _decode_object(stream.read())


def _read_optional_object(directory_fd: int, name: str) -> JsonObject:
    try:
        return _read_object(directory_fd, name) or {}
    except OSError:
        return {}


def _object_entries(value: object) -> Iterator[tuple[str, JsonObject]]:
    if isinstance(value, dict):
        for key, entry in value.items():
            if isinstance(entry, dict):
                yield key, entry


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _integer(value: object) -> int | None:
    return value if type(value) is int else None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, str))


def _timestamp(value: str) -> dt.datetime | None:
    try:
        timestamp = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return timestamp if timestamp.tzinfo is not None else timestamp.replace(tzinfo=dt.UTC)


def _elapsed_s(value: str, now: dt.datetime) -> float | None:
    timestamp = _timestamp(value)
    return None if timestamp is None else max(0.0, (now - timestamp).total_seconds())


def _workers(value: object, now: dt.datetime) -> tuple[WorkerSlot, ...]:
    workers = []
    for worker_id, entry in sorted(_object_entries(value), key=lambda item: item[0]):
        state = _text(entry.get("state"))
        lane = _text(entry.get("lane"))
        model = entry.get("model")
        timestamp = _text(entry.get("ts_utc"))
        workers.append(
            WorkerSlot(
                worker_id=worker_id,
                state=state,
                bead_id=_text(entry.get("bead_id")),
                lane=lane,
                model=model if isinstance(model, str) else infer_worker_model(lane, state),
                ts_utc=timestamp,
                elapsed_s=_elapsed_s(timestamp, now),
                pr_number=_integer(entry.get("pr_number")),
                avail_mem_mb=_number(entry.get("avail_mem_mb")),
            )
        )
    return tuple(workers)


def _shepherd_prs(value: object, now: dt.datetime) -> tuple[ShepherdPR, ...]:
    shepherd_prs = []
    for bead_id, entry in sorted(_object_entries(value), key=lambda item: item[0]):
        pr_number = _integer(entry.get("pr_number"))
        if pr_number is None or pr_number <= 0:
            continue
        timestamp = _text(entry.get("ts_utc"))
        shepherd_prs.append(
            ShepherdPR(
                bead_id=bead_id,
                state=_text(entry.get("state")),
                pr_number=pr_number,
                pr_url=_text(entry.get("pr_url")),
                head_sha=_text(entry.get("head_sha")),
                lane=_text(entry.get("lane")),
                adopted=entry.get("adopted") is True,
                ts_utc=timestamp,
                elapsed_s=_elapsed_s(timestamp, now),
            )
        )
    return tuple(shepherd_prs)


def _attempted(value: JsonObject) -> tuple[AttemptedBead, ...]:
    attempted = [
        AttemptedBead(
            bead_id=bead_id,
            outcome=_text(entry.get("outcome")),
            ts_utc=_text(entry.get("ts_utc")),
            detail=_text(entry.get("detail")),
            pr_url=_text(entry.get("pr_url")),
        )
        for bead_id, entry in _object_entries(value)
    ]
    earliest = dt.datetime.min.replace(tzinfo=dt.UTC)
    attempted.sort(key=lambda entry: entry.bead_id)
    attempted.sort(key=lambda entry: _timestamp(entry.ts_utc) or earliest, reverse=True)
    return tuple(attempted)


def _positive_decimal(value: str) -> int | None:
    if not value.isascii() or not value.isdecimal():
        return None
    try:
        return int(value) or None
    except ValueError:
        return None


def _draft_polish(value: JsonObject) -> tuple[DraftPolishEntry, ...]:
    entries = []
    for key, entry in sorted(_object_entries(value), key=lambda item: item[0]):
        repo, separator, suffix = key.rpartition("#")
        if separator and (not repo or "#" in repo):
            continue
        pr_number = _positive_decimal(suffix)
        if pr_number is None:
            continue
        entries.append(
            DraftPolishEntry(
                key=key,
                pr_number=pr_number,
                bead_id=_text(entry.get("bead_id")),
                passes=_integer(entry.get("passes")) or 0,
                last_status=_text(entry.get("last_status")),
                last_polish_utc=_text(entry.get("last_polish_utc")),
                last_retry_ts_utc=_text(entry.get("last_retry_ts_utc")),
                last_retry_id=_text(entry.get("last_retry_id")),
                last_gh_ts_utc=_text(entry.get("last_gh_ts_utc")),
                head_sha=_text(entry.get("head_sha")),
                updated_utc=_text(entry.get("updated_utc")),
            )
        )
    return tuple(entries)


def _run_entry_rows(directory_fd: int) -> Iterator[JsonObject | None]:
    """Yield decoded records and mark malformed nonblank rows as gaps."""
    with _open_file(directory_fd, "drain-runs.jsonl") as stream:
        for line in stream:
            entry = _decode_object(line)
            if entry and _text(entry.get("bead_id")) and _text(entry.get("outcome")):
                yield entry
            elif line.strip():
                yield None


def _run_entries(directory_fd: int) -> Iterator[JsonObject]:
    try:
        for entry in _run_entry_rows(directory_fd):
            if entry is not None:
                yield entry
    except OSError:
        return


def _run_records(directory_fd: int) -> Iterator[RunRecord]:
    for entry in _run_entries(directory_fd):
        yield RunRecord(
            ts_utc=_text(entry.get("ts_utc")),
            bead_id=_text(entry.get("bead_id")),
            title=_text(entry.get("title")),
            status=_text(entry.get("status")),
            outcome=_text(entry.get("outcome")),
            lane=_text(entry.get("lane")),
            cost_usd=_number(entry.get("cost_usd")) or 0.0,
            wall_s=_number(entry.get("wall_s")) or 0.0,
            pr_url=_text(entry.get("pr_url")),
            merge_sha=_text(entry.get("merge_sha")),
            docs_sync=_text(entry.get("docs_sync")),
            is_resume=entry.get("is_resume") is True,
            failure_reason=_text(entry.get("failure_reason")),
        )


def read_wave_babysitting(
    state_dir: Path,
    *,
    start_utc: dt.datetime | None = None,
    end_utc: dt.datetime | None = None,
) -> WaveBabysittingStats:
    """Count drain log events, optionally within a half-open wave time window."""
    if start_utc is not None and start_utc.tzinfo is None:
        start_utc = start_utc.replace(tzinfo=dt.UTC)
    if end_utc is not None and end_utc.tzinfo is None:
        end_utc = end_utc.replace(tzinfo=dt.UTC)
    counts: Counter[bytes] = Counter()
    pending_stops: set[bytes] = set()
    try:
        with _open_directory(state_dir) as directory_fd:
            with _open_file(directory_fd, "drain.log") as stream:
                for line in stream:
                    header = _LOG_TIMESTAMP.match(line)
                    message = line[header.end() :] if header else line
                    if start_utc is not None or end_utc is not None:
                        timestamp = _timestamp(header[1].decode("ascii")) if header else None
                        if (
                            timestamp is None
                            or (start_utc and timestamp < start_utc)
                            or (end_utc and timestamp >= end_utc)
                        ):
                            continue
                    if stop := _WAVE_STOP.match(message):
                        event = b"drain.pause" if stop[1] == b"paused" else stop[1]
                        if event not in pending_stops:
                            counts[event] += 1
                    elif event_match := _WAVE_EVENT.match(message):
                        event = event_match[1]
                        counts[event] += 1
                        pending_stops.add(event)
                    if message.startswith((b"START ", b"STOP ")):
                        pending_stops.clear()
    except OSError:
        return WaveBabysittingStats()
    return WaveBabysittingStats(
        pauses=counts[b"drain.pause"],
        budget_stops=counts[b"budget_stop"],
        circuit_breakers=counts[b"circuit_breaker_stop"],
    )


def _runs_and_metrics(
    directory_fd: int, max_recent_runs: int
) -> tuple[tuple[RunRecord, ...], DrainMetrics]:
    recent: deque[RunRecord] = deque(maxlen=max(0, max_recent_runs))
    outcomes: Counter[str] = Counter()
    lanes: Counter[str] = Counter()
    walls: list[float] = []
    total_cost = 0.0
    for run in _run_records(directory_fd):
        recent.append(run)
        outcomes[run.outcome] += 1
        if run.lane:
            lanes[run.lane] += 1
        walls.append(run.wall_s)
        total_cost += run.cost_usd

    total = len(walls)
    merged = outcomes["merged"]
    return tuple(recent), DrainMetrics(
        total_runs=total,
        merged_count=merged,
        draft_count=outcomes["draft"] + outcomes["drafted"],
        failed_count=outcomes["fail"] + outcomes["failed"],
        abstained_count=outcomes["abstained"] + outcomes["closed"] + outcomes["external_blocker"],
        merge_rate=merged / total if total else None,
        total_cost_usd=total_cost,
        median_wall_s=median(walls) if walls else None,
        by_lane=dict(lanes),
    )


def _paused(directory_fd: int) -> bool:
    try:
        marker = os.stat("drain.pause", dir_fd=directory_fd, follow_symlinks=False)
    except OSError:
        return False
    return not stat.S_ISLNK(marker.st_mode)


def _lock_pid(directory_fd: int) -> int | None:
    try:
        with _open_file(directory_fd, "drain.lock") as stream:
            raw = stream.read(64)
        if len(raw) == 64:
            return None
        pid = _positive_decimal(raw.decode("ascii").strip())
    except (OSError, UnicodeError):
        return None
    return pid if pid is not None and pid <= 2**31 - 1 else None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def read_drain_snapshot(
    state_dir: Path,
    *,
    now_utc: dt.datetime | None = None,
    pid_alive_fn: Callable[[int], bool] | None = None,
    stale_after_s: float = DRAIN_STALE_AFTER_S,
    max_recent_runs: int = 50,
) -> DrainSnapshot:
    """Read the current drain state and summarize its complete run history."""
    try:
        directory_fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return DrainSnapshot()
    except OSError as exc:
        symlink = exc.errno == errno.ELOOP or (
            isinstance(exc, NotADirectoryError) and state_dir.is_symlink()
        )
        error = "symlink state_dir refused" if symlink else "cannot open state_dir"
        return DrainSnapshot(state="error", error=error)

    try:
        try:
            status = _read_object(directory_fd, "drain-status.json")
        except FileNotFoundError:
            return DrainSnapshot()
        except OSError as exc:
            error = (
                "symlink drain-status.json refused"
                if exc.errno == errno.ELOOP
                else "cannot read drain-status.json"
            )
            return DrainSnapshot(state="error", error=error)

        state = _text(status.get("state")) if status is not None else ""
        if status is None or not state:
            return DrainSnapshot(state="error", error="invalid drain-status.json")

        now = now_utc if now_utc is not None else dt.datetime.now(dt.UTC)
        if now.tzinfo is None:
            now = now.replace(tzinfo=dt.UTC)
        updated = _text(status.get("updated_utc"))
        age = _elapsed_s(updated, now)
        pid = _lock_pid(directory_fd)
        alive = pid is not None and (pid_alive_fn or _pid_alive)(pid)
        stale = state == "running" and (
            (age is not None and age > stale_after_s) or (pid is not None and not alive)
        )
        recent_runs, metrics = _runs_and_metrics(directory_fd, max_recent_runs)
        return DrainSnapshot(
            available=True,
            state=state,
            stop_reason=_text(status.get("stop_reason")),
            updated_utc=updated,
            stale=stale,
            paused=_paused(directory_fd),
            lock_pid=pid,
            lock_alive=alive,
            repo_slug=_text(status.get("repo_slug")),
            workers_configured=_integer(status.get("workers_configured")) or 0,
            shepherd_workers=_integer(status.get("shepherd_workers")) or 0,
            min_avail_mem_mb=_integer(status.get("min_avail_mem_mb")) or 0,
            beads_claimed=_integer(status.get("beads_claimed")) or 0,
            beads_merged=_integer(status.get("beads_merged")) or 0,
            beads_drafted=_integer(status.get("beads_drafted")) or 0,
            beads_abstained=_integer(status.get("beads_abstained")) or 0,
            beads_failed=_integer(status.get("beads_failed")) or 0,
            consecutive_failures=_integer(status.get("consecutive_failures")) or 0,
            active_beads=_strings(status.get("active_beads")),
            active_migrations=_strings(status.get("active_migrations")),
            active_workers=_workers(status.get("active_workers"), now),
            active_shepherd_prs=_shepherd_prs(status.get("active_shepherd_prs"), now),
            attempted=_attempted(_read_optional_object(directory_fd, "drain-attempted.json")),
            draft_polish=_draft_polish(
                _read_optional_object(directory_fd, "draft-polish-state.json")
            ),
            recent_runs=recent_runs,
            metrics=metrics,
        )
    finally:
        os.close(directory_fd)
