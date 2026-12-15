from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from factory_dashboard import log_stream
from factory_dashboard.log_stream import (
    SSE_KEEPALIVE,
    format_sse_event,
    parse_log_line,
    read_log_delta,
    read_log_tail,
)

TS = "2026-01-02T03:04:05Z"


def _write(d: Path, text: str) -> Path:
    p = d / "drain.log"
    p.write_bytes(text.encode())
    return p


def test_parse_structured() -> None:
    e = parse_log_line(f"[{TS}] builder-1 [fd-01] started\r\n")
    assert (e.ts_utc, e.bead_id, e.level) == (TS, "fd-01", "INFO")
    assert e.message == "builder-1 [fd-01] started"
    assert e.raw == f"[{TS}] builder-1 [fd-01] started"


def test_parse_levels() -> None:
    assert parse_log_line(f"[{TS}] [a1] build failed").level == "ERROR"
    assert parse_log_line(f"[{TS}] merge refused").level == "ERROR"
    assert parse_log_line(f"[{TS}] WARN stale").level == "WARN"
    assert parse_log_line(f"[{TS}] on hold").level == "WARN"
    assert parse_log_line(f"[{TS}] ok").level == "INFO"


def test_parse_unstructured_and_no_bead() -> None:
    e = parse_log_line("  hello world \n")
    assert e.ts_utc == "" and e.level == "INFO" and e.bead_id == ""
    assert e.message == "hello world" and e.raw == "  hello world "
    assert parse_log_line(f"[{TS}] nothing here").bead_id == ""


def test_tail_missing_and_symlink(tmp_path: Path) -> None:
    t = read_log_tail(tmp_path)
    assert not t.available and t.error == "drain.log not found"
    real = tmp_path / "real"
    real.mkdir()
    _write(real, "x\n")
    (tmp_path / "drain.log").symlink_to(real / "drain.log")
    assert read_log_tail(tmp_path).error == "symlink refused"
    assert read_log_delta(tmp_path, 0).error == "symlink refused"
    link = tmp_path / "link"
    link.symlink_to(real)
    assert read_log_tail(link).error == "symlink refused"
    assert read_log_delta(link, 0).error == "symlink refused"


def test_tail_limit_and_filters(tmp_path: Path) -> None:
    body = "".join(f"[{TS}] [fd-{i:02d}] msg{' error' if i % 2 else ''}\n" for i in range(10))
    p = _write(tmp_path, body)
    t = read_log_tail(tmp_path, lines=3)
    assert [e.bead_id for e in t.entries] == ["fd-07", "fd-08", "fd-09"]
    assert t.next_offset == p.stat().st_size and not t.truncated
    assert len(read_log_tail(tmp_path, lines=0).entries) == 1
    assert len(read_log_tail(tmp_path, level="ERROR").entries) == 5
    assert len(read_log_tail(tmp_path, level="WARN").entries) == 0
    assert [e.bead_id for e in read_log_tail(tmp_path, bead="FD-03").entries] == ["fd-03"]


def test_tail_max_bytes_truncates(tmp_path: Path) -> None:
    body = "".join(f"[{TS}] line{i}\n" for i in range(50))
    _write(tmp_path, body)
    t = read_log_tail(tmp_path, lines=2000, max_bytes=100)
    assert t.truncated
    assert t.entries and t.entries[-1].message == "line49"
    assert all(e.ts_utc for e in t.entries)
    t2 = read_log_tail(tmp_path, max_bytes=5)
    assert t2.truncated and t2.entries == ()


def test_delta_incremental_and_partial(tmp_path: Path) -> None:
    p = _write(tmp_path, f"[{TS}] [fd-01] a\n[{TS}] [fd-02] b")
    d = read_log_delta(tmp_path, 0)
    assert [e.bead_id for e in d.entries] == ["fd-01"]
    first = len(f"[{TS}] [fd-01] a\n")
    assert d.next_offset == first
    d2 = read_log_delta(tmp_path, d.next_offset)
    assert d2.entries == () and d2.next_offset == first
    assert d2.error == ""
    with p.open("ab") as fh:
        fh.write(b" done\n")
    d3 = read_log_delta(tmp_path, d2.next_offset, bead="fd-02", level="ALL")
    assert d3.entries[0].message == "[fd-02] b done"
    assert d3.next_offset == p.stat().st_size
    assert read_log_delta(tmp_path, d3.next_offset, level="ERROR").entries == ()


def test_delta_oversized_record_preserves_cursor_for_retry(tmp_path: Path) -> None:
    p = _write(tmp_path, "abcde\nnext\n")
    oversized = read_log_delta(tmp_path, 0, max_bytes=4)
    assert oversized.available and not oversized.truncated
    assert oversized.entries == () and oversized.next_offset == 0
    assert oversized.error == "log record exceeds max_bytes"

    retried = read_log_delta(tmp_path, oversized.next_offset, max_bytes=6)
    assert [entry.raw for entry in retried.entries] == ["abcde"]
    assert retried.next_offset == 6 and retried.error == ""

    following = read_log_delta(tmp_path, retried.next_offset, max_bytes=5)
    assert [entry.raw for entry in following.entries] == ["next"]
    assert following.next_offset == p.stat().st_size


def test_delta_rotation(tmp_path: Path) -> None:
    _write(tmp_path, f"[{TS}] new\n")
    for off in (9999, -1):
        d = read_log_delta(tmp_path, off)
        assert d.truncated and len(d.entries) == 1
    assert not read_log_delta(tmp_path, 0).truncated


def test_tail_discards_unverified_first_record(tmp_path: Path) -> None:
    _write(tmp_path, "a\nb\n")
    t = read_log_tail(tmp_path, max_bytes=2)
    assert t.entries == ()
    assert t.truncated and t.next_offset == 4
    t1 = read_log_tail(tmp_path, max_bytes=3)  # includes the newline before "b"
    assert [e.raw for e in t1.entries] == ["b"]
    t2 = read_log_tail(tmp_path, max_bytes=1)  # only the trailing newline
    assert t2.entries == ()


def test_tail_caps_bytes_requested(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    read_sizes: list[int] = []

    class RecordingLog(io.BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            assert size is not None and size >= 0
            read_sizes.append(size)
            return super().read(size)

    log = RecordingLog(b"a\nb\n")
    monkeypatch.setattr(log_stream, "_open_log", lambda _: (log, None))
    assert read_log_tail(tmp_path, max_bytes=2).available
    assert sum(read_sizes) == 2


def test_bead_extraction_worker_vs_other_tags() -> None:
    assert parse_log_line(f"[{TS}] [builder-1] [fd-01] x").bead_id == "fd-01"
    assert parse_log_line(f"[{TS}] [fd-01] [CI] started").bead_id == "fd-01"


def test_zero_byte_budget(tmp_path: Path) -> None:
    _write(tmp_path, "\n")
    d = read_log_delta(tmp_path, 0, max_bytes=0)
    assert d.available and d.entries == () and d.next_offset == 0
    t = read_log_tail(tmp_path, max_bytes=0)
    assert t.available and t.entries == ()


def test_whitespace_only_records_preserved(tmp_path: Path) -> None:
    _write(tmp_path, "  \nx\n")
    d = read_log_delta(tmp_path, 0)
    assert [e.raw for e in d.entries] == ["  ", "x"]
    assert d.next_offset == 5
    assert [e.raw for e in read_log_tail(tmp_path).entries] == ["  ", "x"]


def test_directory_is_not_a_log(tmp_path: Path) -> None:
    (tmp_path / "drain.log").mkdir()
    assert read_log_tail(tmp_path).error == "drain.log not found"


def test_log_readers_reject_fifo_without_writer(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "drain.log")
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path\n"
            "import sys\n"
            "from factory_dashboard.log_stream import read_log_tail, read_log_delta\n"
            "state_dir = Path(sys.argv[1])\n"
            "assert not read_log_tail(state_dir).available\n"
            "assert not read_log_delta(state_dir, 0).available\n",
            str(tmp_path),
        ],
        cwd=Path(__file__).resolve().parents[2] / "src",
        check=True,
        timeout=5,
    )


def test_delta_missing(tmp_path: Path) -> None:
    assert not read_log_delta(tmp_path, 0).available


def test_sse() -> None:
    assert SSE_KEEPALIVE == b": keepalive\n\n"
    out = format_sse_event("log\nx", "a\nb\r\nc", event_id="1\n2", retry_ms=500)
    assert out == b"id: 1 2\nretry: 500\nevent: log x\ndata: a\ndata: b\ndata: c\n\n"
    j = format_sse_event("e", {"k": "é"}, event_id=3)
    assert j.startswith(b"id: 3\nevent: e\ndata: ")
    assert json.loads(j.decode().split("data: ")[1]) == {"k": "é"}
