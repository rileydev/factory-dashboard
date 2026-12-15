"""Panel 4: drain.log parsing, tail/delta reading, and SSE formatting."""

from __future__ import annotations

import errno
import json
import os
import re
import stat
from pathlib import Path
from typing import Any, BinaryIO

from factory_dashboard.models import LogEntry, LogTail

SSE_KEEPALIVE: bytes = b": keepalive\n\n"

_LINE_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\]\s?(.*)$", re.DOTALL)
_TOKEN_RE = re.compile(r"\[([A-Za-z0-9][A-Za-z0-9._-]{0,63})\]")
_WORKER_RE = re.compile(r"^(?:builder|worker|shepherd|reviewer|agent)-\d+$", re.IGNORECASE)
_ERROR_RE = re.compile(r"error|fail|fatal|refused|exception|traceback", re.IGNORECASE)
_WARN_RE = re.compile(r"warn|skip|hold|retry", re.IGNORECASE)
_LEVELS = {"INFO", "WARN", "ERROR"}
_LOG_NAME = "drain.log"


def _extract_bead(message: str) -> str:
    for m in _TOKEN_RE.finditer(message):
        rest = message[m.end() :].lstrip()
        if _WORKER_RE.match(m.group(1)) and rest.startswith("[") and _TOKEN_RE.match(rest):
            continue  # worker tag followed by [bead_id]
        return m.group(1)
    return ""


def _infer_level(message: str) -> str:
    if _ERROR_RE.search(message):
        return "ERROR"
    if _WARN_RE.search(message):
        return "WARN"
    return "INFO"


def parse_log_line(raw: str) -> LogEntry:
    """Parse one drain.log line into a LogEntry."""
    stripped = raw.rstrip("\r\n")
    m = _LINE_RE.match(stripped)
    if not m:
        message = raw.strip()
        return LogEntry(
            ts_utc="",
            level="INFO",
            bead_id="",
            message=message,
            raw=stripped,
        )
    ts, message = m.group(1), m.group(2).strip()
    return LogEntry(
        ts_utc=ts,
        level=_infer_level(message),
        bead_id=_extract_bead(message),
        message=message,
        raw=stripped,
    )


_NOT_FOUND = LogTail(
    available=False,
    entries=(),
    next_offset=0,
    truncated=False,
    error="drain.log not found",
)
_SYMLINK = LogTail(available=False, error="symlink refused")


def _open_log(state_dir: Path) -> tuple[BinaryIO | None, LogTail | None]:
    """Open drain.log without following symlinks (race-free, dir-fd relative)."""
    dir_fd = -1
    try:
        try:
            dir_fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            if exc.errno == errno.ELOOP or (exc.errno == errno.ENOTDIR and state_dir.is_symlink()):
                return None, _SYMLINK
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                return None, _NOT_FOUND
            return None, LogTail(available=False, error=str(exc))
        try:
            # A FIFO with no writer would otherwise block before fstat can reject it.
            fd = os.open(_LOG_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return None, _SYMLINK
            if exc.errno == errno.ENOENT:
                return None, _NOT_FOUND
            return None, LogTail(available=False, error=str(exc))
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                os.close(fd)
                return None, _NOT_FOUND
            # Keep the underlying reads within the caller's byte budget.
            return os.fdopen(fd, "rb", buffering=0), None
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
    finally:
        if dir_fd >= 0:
            os.close(dir_fd)


def _matches(entry: LogEntry, bead: str, level: str) -> bool:
    if level and level.upper() != "ALL" and entry.level != level.upper():
        return False
    if bead:
        needle = bead.lower()
        if needle not in entry.bead_id.lower() and needle not in entry.raw.lower():
            return False
    return True


def _parse_filtered(data: bytes, bead: str, level: str) -> list[LogEntry]:
    out: list[LogEntry] = []
    lines = data.decode("utf-8", errors="replace").split("\n")
    if lines and lines[-1] == "":
        lines.pop()  # fragment after terminal newline
    for line in lines:
        entry = parse_log_line(line)
        if _matches(entry, bead, level):
            out.append(entry)
    return out


def read_log_tail(
    state_dir: Path,
    *,
    lines: int = 200,
    bead: str = "",
    level: str = "ALL",
    max_bytes: int = 512 * 1024,
) -> LogTail:
    """Read the last ``lines`` filtered entries within ``max_bytes``.

    When the window starts after byte zero, discard through its first newline
    because the preceding byte is outside the read budget.
    """
    fh, err = _open_log(state_dir)
    if err is not None or fh is None:
        return err or _NOT_FOUND
    limit = max(1, min(lines, 2000))
    max_bytes = max(0, max_bytes)
    try:
        with fh:
            size = fh.seek(0, 2)
            start = max(0, size - max_bytes)
            fh.seek(start)
            data = fh.read(size - start)
    except OSError as exc:
        return LogTail(available=False, error=str(exc))
    truncated = start > 0
    if truncated and data:
        nl = data.find(b"\n")
        data = b"" if nl < 0 else data[nl + 1 :]
    entries = _parse_filtered(data, bead, level)[-limit:]
    return LogTail(
        available=True,
        entries=tuple(entries),
        next_offset=size,
        truncated=truncated,
    )


def read_log_delta(
    state_dir: Path,
    offset: int,
    *,
    bead: str = "",
    level: str = "ALL",
    max_bytes: int = 256 * 1024,
) -> LogTail:
    """Read complete new lines from ``offset``, resetting it after rotation.

    If the read window fills without a newline and more data remains, return
    an error at the current read offset so the caller can retry with a larger budget.
    """
    fh, err = _open_log(state_dir)
    if err is not None or fh is None:
        return err or _NOT_FOUND
    try:
        with fh:
            size = fh.seek(0, 2)
            truncated = False
            read_offset = offset
            if offset < 0 or size < offset:
                read_offset = 0
                truncated = True
            fh.seek(read_offset)
            data = fh.read(max(0, max_bytes))
    except OSError as exc:
        return LogTail(available=False, error=str(exc))
    last_nl = data.rfind(b"\n")
    if last_nl < 0:
        error = ""
        if data and len(data) == max_bytes and read_offset + len(data) < size:
            error = "log record exceeds max_bytes"
        return LogTail(available=True, next_offset=read_offset, truncated=truncated, error=error)
    complete = data[: last_nl + 1]
    return LogTail(
        available=True,
        entries=tuple(_parse_filtered(complete, bead, level)),
        next_offset=read_offset + len(complete),
        truncated=truncated,
    )


def _one_line(value: str | int) -> str:
    return re.sub(r"[\r\n]+", " ", str(value))


def format_sse_event(
    event: str,
    data: str | dict[str, Any],
    *,
    event_id: str | int | None = None,
    retry_ms: int | None = None,
) -> bytes:
    """Encode a Server-Sent Events frame."""
    parts: list[str] = []
    if event_id is not None:
        parts.append(f"id: {_one_line(event_id)}\n")
    if retry_ms is not None:
        parts.append(f"retry: {int(retry_ms)}\n")
    parts.append(f"event: {_one_line(event)}\n")
    text = json.dumps(data, separators=(",", ":")) if isinstance(data, dict) else data
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        parts.append(f"data: {line}\n")
    parts.append("\n")
    return "".join(parts).encode("utf-8")
