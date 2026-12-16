"""Panel 3 telemetry: Beads backlog, read-only LiteLLM budget, cgroup v2 sampler."""

from __future__ import annotations

import dataclasses
import functools
import json
import math
import os
import re
import socket
import subprocess
import threading
import time
import urllib.request
from collections import deque
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TypedDict, Unpack

from factory_dashboard.models import (
    BeadsBacklog,
    BudgetSnapshot,
    DiskMountMetrics,
    HostTelemetrySnapshot,
    SystemTelemetry,
    TelemetrySample,
    utc_now,
)

REDACTED = "[REDACTED]"
_FACTORY_ALLOW = frozenset({"factory-ready", "pursuits-code", "amco-followup"})
_FACTORY_DENY = frozenset(
    {
        "pursuits-manual",
        "pursuits-pilot",
        "ops-manual",
        "factory-control",
        "bead-factory",
        "factory-parked",
    }
)
_MB = 1024.0 * 1024.0
_GB = 1024.0**3
DEFAULT_DISK_PATHS: tuple[str, ...] = ("/", "/home")


class WorkerSnapshotCounts(TypedDict, total=False):
    workers_busy: int | None
    workers_throttled: int | None
    workers_idle: int | None
    shepherd_active: int | None
    ready_backlog: int | None
    draft_hold_count: int | None


@functools.lru_cache(maxsize=64)
def _secret_pattern(secret: str) -> re.Pattern[str]:
    escaped = {repr(secret)[1:-1], repr(secret.encode("utf-8", "surrogatepass"))[2:-1]}
    if all(ord(char) <= 0xFF for char in secret):
        escaped.add(repr(secret.encode("latin-1"))[2:-1])
    escaped.discard(secret)

    parts = []
    for char in secret:
        encoded = "".join(f"%{byte:02x}" for byte in char.encode("utf-8", "surrogatepass"))
        # http.client encodes header values as Latin-1.
        if 0x80 <= ord(char) <= 0xFF:
            encoded += f"|%{ord(char):02x}"
        # Form encoding also represents a space with a literal plus.
        literal = "[ +]" if char == " " else re.escape(char)
        parts.append(f"(?:(?i:{encoded})|{literal})")

    patterns = [re.escape(value) for value in sorted(escaped, key=len, reverse=True)]
    patterns.append("".join(parts))
    return re.compile("|".join(patterns))


def scrub_secret(text: str, secret: str) -> str:
    """Redact raw, URL-encoded, and Python-escaped occurrences of ``secret``."""
    if not secret or not text:
        return text
    return _secret_pattern(secret).sub(REDACTED, text)


# --------------------------------------------------------------------------- Beads
def _parse_issue_list(stdout: str) -> list[dict[str, Any]]:
    if not stdout or not stdout.strip():
        raise ValueError("empty JSON output from bd")
    data = json.loads(stdout)
    if isinstance(data, dict):
        data = data.get("issues")
    if not isinstance(data, list):
        raise ValueError("expected JSON list from bd")
    return [i for i in data if isinstance(i, dict)]


def _labels(issue: dict[str, Any]) -> set[str]:
    raw = issue.get("labels")
    if not isinstance(raw, list):
        return set()
    return {x for x in raw if isinstance(x, str)}


def _is_factory_work(issue: dict[str, Any]) -> bool:
    issue_type = issue.get("issue_type")
    if not isinstance(issue_type, str) or issue_type not in {"task", "bug"}:
        return False
    labels = _labels(issue)
    return bool(labels & _FACTORY_ALLOW) and not (labels & _FACTORY_DENY)


def _is_factory_ready(issue: dict[str, Any]) -> bool:
    return issue.get("status") == "open" and not issue.get("assignee") and _is_factory_work(issue)


def _beads_unavailable(error: str) -> BeadsBacklog:
    return BeadsBacklog(source="unavailable", checked_utc=utc_now(), error=error)


def read_beads_backlog(
    repo_dir: Path,
    beads_dir: Path | None = None,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    timeout_s: float = 15.0,
) -> BeadsBacklog:
    """Summarise the Beads backlog; never raises."""
    try:
        run = runner or subprocess.run
        env = os.environ.copy()
        env.pop("LITELLM_API_KEY", None)
        env.pop("BEADS_DIR", None)
        if beads_dir is not None:
            env["BEADS_DIR"] = str(beads_dir)
        source = "prod_beads_dir" if beads_dir else "local"
        outputs: list[list[dict[str, Any]]] = []
        for cmd in (
            ["bd", "list", "--all", "--limit", "0", "--json"],
            ["bd", "ready", "--limit", "200", "--json"],
        ):
            command = " ".join(cmd[:2])
            proc = run(
                cmd,
                cwd=str(repo_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            if proc.returncode != 0:
                # Never echo stderr: it may contain credentials.
                return _beads_unavailable(f"{command} failed with exit status {proc.returncode}")
            try:
                outputs.append(_parse_issue_list(proc.stdout))
            except (ValueError, TypeError):
                return _beads_unavailable(f"{command} returned invalid output")
        issues, ready = outputs
        return BeadsBacklog(
            available=True,
            source=source,
            ready=len(ready),
            factory_ready=sum(1 for i in ready if _is_factory_ready(i)),
            in_progress=sum(1 for i in issues if i.get("status") == "in_progress"),
            blocked=sum(1 for i in issues if i.get("status") == "blocked" or i.get("is_blocked")),
            closed=sum(1 for i in issues if i.get("status") == "closed"),
            total=len(issues),
            checked_utc=utc_now(),
        )
    except Exception:  # noqa: BLE001 - contract: never raise
        return _beads_unavailable("Beads backlog collection failed")


# --------------------------------------------------------------------------- LiteLLM
def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError("numeric field out of range") from exc
    if not math.isfinite(result):
        raise ValueError("numeric field not finite")
    return result


def read_litellm_budget(
    base_url: str,
    api_key: str,
    *,
    opener: Callable[..., Any] | None = None,
    timeout_s: float = 5.0,
) -> BudgetSnapshot:
    """Read key budget from LiteLLM ``/key/info`` (read-only, secret-safe)."""
    if not base_url or not api_key:
        return BudgetSnapshot(
            available=False, checked_utc=utc_now(), error="LiteLLM not configured"
        )
    if any(not 0x20 <= ord(char) <= 0xFF or char == "\x7f" for char in api_key):
        return BudgetSnapshot(
            available=False, checked_utc=utc_now(), error="Invalid LiteLLM API key"
        )
    open_fn = opener or urllib.request.urlopen
    try:
        req = urllib.request.Request(
            base_url.rstrip("/") + "/key/info",
            headers={"Accept": "application/json"},
            method="GET",
        )
        # Unredirected: never forwarded to another origin on a redirect.
        req.add_unredirected_header("Authorization", f"Bearer {api_key}")
        resp = open_fn(req, timeout=timeout_s)
        try:
            body = resp.read()
        finally:
            close = getattr(resp, "close", None)
            if callable(close):
                close()
        if isinstance(body, bytes):
            body = body.decode("utf-8")
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError("unexpected LiteLLM payload")
        info = payload.get("info", payload)
        if not isinstance(info, dict):
            raise ValueError("unexpected LiteLLM info payload")
        spend = _num(info.get("spend"))
        max_budget = _num(info.get("max_budget"))
        remaining = None
        util = None
        if spend is not None and max_budget is not None and max_budget > 0:
            remaining = max(0.0, max_budget - spend)
            util = round(spend / max_budget * 100.0, 2)
        alias = info.get("key_alias")
        reset = info.get("budget_reset_at")
        return BudgetSnapshot(
            available=True,
            key_alias=scrub_secret(alias, api_key) if isinstance(alias, str) else "",
            spend_usd=spend,
            max_budget_usd=max_budget,
            remaining_usd=remaining,
            utilization_pct=util,
            budget_reset_at=scrub_secret(reset, api_key) if isinstance(reset, str) else "",
            checked_utc=utc_now(),
        )
    except Exception as exc:  # noqa: BLE001 - contract: never raise
        msg = scrub_secret(f"{type(exc).__name__}: {exc}", api_key)[:300]
        return BudgetSnapshot(available=False, checked_utc=utc_now(), error=msg)


# --------------------------------------------------------------------------- cgroup
def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None


def _read_int(path: Path) -> int | None:
    text = _read_text(path)
    if text is None:
        return None
    try:
        return int(text)
    except ValueError:
        return None  # includes "max"


def _read_kv(path: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    text = _read_text(path)
    if not text:
        return out
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2:
            try:
                out[parts[0]] = int(parts[1])
            except ValueError:
                continue
    return out


def _read_meminfo(path: Path) -> dict[str, int]:
    """Return meminfo values in bytes."""
    out: dict[str, int] = {}
    text = _read_text(path)
    if not text:
        return out
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if not parts:
            continue
        try:
            val = int(parts[0])
        except ValueError:
            continue
        out[key.strip()] = val * 1024 if len(parts) > 1 and parts[1].lower() == "kb" else val
    return out


def _pct(used: float | None, limit: float | None) -> float | None:
    if used is None or not limit or limit <= 0:
        return None
    return round(used / limit * 100.0, 2)


def _mb(value: float | None) -> float | None:
    return None if value is None else round(value / _MB, 2)


class CgroupTelemetrySampler:
    """Sample cgroup v2 CPU / memory / swap with /proc/meminfo fallback."""

    def __init__(
        self,
        cgroup_root: Path = Path("/sys/fs/cgroup"),
        meminfo_path: Path = Path("/proc/meminfo"),
        clock: Callable[[], float] | None = None,
        *,
        disk_paths: Sequence[str] = DEFAULT_DISK_PATHS,
        workspace_disk_path: str = "",
        statvfs: Callable[[str], Any] | None = None,
        stat: Callable[[str], Any] | None = None,
        disk_warn_pct: float = 85.0,
        disk_warn_free_gb: float = 5.0,
        history_maxlen: int = 360,
        history_min_interval_s: float = 10.0,
    ) -> None:
        self._root = cgroup_root
        self._meminfo = meminfo_path
        self._clock = clock or time.monotonic
        self._workspace_disk_path = workspace_disk_path
        # Sample the workspace first so it keeps its path when devices are deduplicated.
        self._disk_paths = (
            (workspace_disk_path, *disk_paths) if workspace_disk_path else tuple(disk_paths)
        )
        self._statvfs = statvfs
        self._stat = stat
        self._warn_pct = disk_warn_pct
        self._warn_free = disk_warn_free_gb
        self._history = TelemetryHistory(history_maxlen, history_min_interval_s, self._clock)
        self._prev: tuple[float, int] | None = None
        self._warm_snapshot: SystemTelemetry | None = None
        self._last_cpu_pct: float | None = None
        self._warm_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._warm_lock = threading.Lock()

    def prime(self) -> None:
        """Record one baseline CPU sample; never raises."""
        try:
            with self._lock:
                self._cpu(record_baseline=True)
        except Exception:  # noqa: BLE001 - contract: never raise
            pass

    def warm_prime(
        self,
        *,
        delay_s: float = 0.25,
        stop_event: threading.Event | None = None,
    ) -> threading.Thread | None:
        """Prime synchronously, then warm ``_prev`` with one delayed sample; never raises."""
        try:
            with self._warm_lock:
                if self._warm_thread is not None:
                    return self._warm_thread
                self.prime()

                def _run() -> None:
                    try:
                        if stop_event is not None:
                            if stop_event.wait(delay_s):
                                return
                        else:
                            time.sleep(max(0.0, delay_s))
                        self.sample()
                    except Exception:  # noqa: BLE001
                        pass

                thread = threading.Thread(target=_run, name="telemetry-warm-prime", daemon=True)
                thread.start()
                self._warm_thread = thread
                return thread
        except Exception:  # noqa: BLE001 - contract: never raise
            return None

    def _cpu(
        self, *, record_baseline: bool = False
    ) -> tuple[float | None, float | None, int | None, int | None, bool]:
        quota_cores: float | None = None
        cpu_pct: float | None = None
        nr_throttled: int | None = None
        throttled_usec: int | None = None
        cpu_max = _read_text(self._root / "cpu.max")
        if cpu_max:
            parts = cpu_max.split()
            if len(parts) == 2 and parts[0] != "max":
                try:
                    period = int(parts[1])
                    if period > 0:
                        quota_cores = int(parts[0]) / period
                except ValueError:
                    pass
        stat = _read_kv(self._root / "cpu.stat")
        usage = stat.get("usage_usec")
        nr_throttled = stat.get("nr_throttled")
        throttled_usec = stat.get("throttled_usec")
        if usage is not None:
            now = self._clock()
            if self._prev is not None:
                dt_s = now - self._prev[0]
                if dt_s > 0 and usage >= self._prev[1]:
                    cores = (usage - self._prev[1]) / (dt_s * 1_000_000)
                    if quota_cores and quota_cores > 0:
                        cores /= quota_cores
                    cpu_pct = round(cores * 100.0, 2)
                elif dt_s == 0 and self._last_cpu_pct is not None and not record_baseline:
                    # Rapid back-to-back call: reuse the last finite sample.
                    cpu_pct = self._last_cpu_pct
                    return quota_cores, cpu_pct, nr_throttled, throttled_usec, True
            self._prev = (now, usage)
            if cpu_pct is not None and math.isfinite(cpu_pct):
                self._last_cpu_pct = cpu_pct
        else:
            self._prev = None
            self._last_cpu_pct = None
        return quota_cores, cpu_pct, nr_throttled, throttled_usec, usage is not None

    def _memory(self) -> dict[str, int | None]:
        meminfo = _read_meminfo(self._meminfo)
        current = _read_int(self._root / "memory.current")
        limit = _read_int(self._root / "memory.max")
        host_total = meminfo.get("MemTotal")
        host_avail = meminfo.get("MemAvailable")
        used = None
        avail = None
        # Choose host metrics together whenever the cgroup pair is incomplete.
        if (current is None or limit is None) and host_total is not None and host_avail is not None:
            limit = host_total
            avail = host_avail
            used = host_total - host_avail
        elif current is not None:
            inactive = _read_kv(self._root / "memory.stat").get("inactive_file", 0)
            used = max(0, current - inactive)
            if limit is not None:
                avail = max(0, limit - used)
        elif limit is None:
            limit = host_total

        swap_cur = _read_int(self._root / "memory.swap.current")
        swap_lim = _read_int(self._root / "memory.swap.max")
        if swap_cur is None or swap_lim is None:
            host_swap_total = meminfo.get("SwapTotal")
            host_swap_free = meminfo.get("SwapFree")
            if host_swap_total is not None and host_swap_free is not None:
                swap_lim = host_swap_total
                swap_cur = max(0, host_swap_total - host_swap_free)
            elif swap_cur is None and swap_lim is None:
                swap_lim = host_swap_total
        return {
            "limit": limit,
            "used": used,
            "avail": avail,
            "swap_limit": swap_lim,
            "swap_used": swap_cur,
        }

    def sample(self, **worker_counts: Unpack[WorkerSnapshotCounts]) -> SystemTelemetry:
        try:
            with self._lock:
                quota, cpu_pct, nr_thr, thr_us, has_usage = self._cpu()
            mem = self._memory()
            have_mem = mem["used"] is not None or mem["limit"] is not None
            have_cpu = has_usage or any(v is not None for v in (quota, nr_thr, thr_us))
            shared_mounts: dict[str, str] = {}
            disks = sample_disks(
                self._disk_paths,
                statvfs=self._statvfs,
                stat=self._stat,
                disk_warn_pct=self._warn_pct,
                disk_warn_free_gb=self._warn_free,
                shared_mounts=shared_mounts,
            )
            if not (
                have_mem or have_cpu or disks or any(v is not None for v in worker_counts.values())
            ):
                return SystemTelemetry(
                    available=False, checked_utc=utc_now(), error="no cgroup or meminfo metrics"
                )
            result = SystemTelemetry(
                available=True,
                cpu_quota_cores=quota,
                cpu_pct=cpu_pct,
                cpu_nr_throttled=nr_thr,
                cpu_throttled_usec=thr_us,
                mem_limit_mb=_mb(mem["limit"]),
                mem_used_mb=_mb(mem["used"]),
                mem_avail_mb=_mb(mem["avail"]),
                mem_pct=_pct(mem["used"], mem["limit"]),
                swap_limit_mb=_mb(mem["swap_limit"]),
                swap_used_mb=_mb(mem["swap_used"]),
                swap_pct=_pct(mem["swap_used"], mem["swap_limit"]),
                checked_utc=utc_now(),
            )
            history = self._history.record(
                cpu_pct, result.mem_pct, result.swap_pct, _max_disk_pct(disks), **worker_counts
            )
            result = dataclasses.replace(
                result,
                disks=disks,
                disk_pressure=any(d.low_disk for d in disks),
                history=history,
                shared_disk_mounts=shared_mounts,
                workspace_disk_path=self._workspace_disk_path,
            )
            if cpu_pct is not None:
                with self._lock:
                    self._warm_snapshot = result
            return result
        except Exception:  # noqa: BLE001 - contract: never raise
            return SystemTelemetry(
                available=False, checked_utc=utc_now(), error="system telemetry sampling failed"
            )


# --------------------------------------------------------------------------- disk / history


def sample_disks(
    paths: Sequence[str] = DEFAULT_DISK_PATHS,
    *,
    statvfs: Callable[[str], Any] | None = None,
    stat: Callable[[str], Any] | None = None,
    disk_warn_pct: float = 85.0,
    disk_warn_free_gb: float = 5.0,
    shared_mounts: dict[str, str] | None = None,
) -> tuple[DiskMountMetrics, ...]:
    """Sample disk usage per mount, deduplicating mounts sharing one ``st_dev``.

    Record aliases of sampled mounts in ``shared_mounts`` when supplied.
    Unreadable paths are skipped; never raises.
    """
    statvfs_fn = statvfs or os.statvfs
    stat_fn = stat or os.stat
    seen: dict[int, str] = {}
    out: list[DiskMountMetrics] = []
    for path in paths:
        try:
            dev = stat_fn(path).st_dev
            if dev in seen:
                if shared_mounts is not None and path != seen[dev]:
                    shared_mounts[path] = seen[dev]
                continue
            vfs = statvfs_fn(path)
            frsize = vfs.f_frsize or vfs.f_bsize
            total = vfs.f_blocks * frsize
            if total <= 0:
                continue
            used = (vfs.f_blocks - vfs.f_bfree) * frsize
            free = vfs.f_bavail * frsize
        except (OSError, AttributeError, TypeError, ValueError):
            continue
        seen[dev] = path
        raw_used_pct = used / total * 100.0
        raw_free_gb = free / _GB
        out.append(
            DiskMountMetrics(
                mount=path,
                used_gb=round(used / _GB, 2),
                free_gb=round(raw_free_gb, 2),
                total_gb=round(total / _GB, 2),
                used_pct=round(raw_used_pct, 2),
                low_disk=raw_used_pct >= disk_warn_pct or raw_free_gb < disk_warn_free_gb,
            )
        )
    return tuple(out)


class TelemetryHistory:
    """Bounded, thread-safe rolling ring buffer of :class:`TelemetrySample`."""

    def __init__(
        self,
        maxlen: int = 360,
        min_interval_s: float = 10.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._buf: deque[TelemetrySample] = deque(maxlen=max(1, int(maxlen)))
        self._min_interval = max(0.0, float(min_interval_s))
        self._clock = clock or time.monotonic
        self._last: float | None = None
        self._lock = threading.Lock()

    def record(
        self,
        cpu_pct: float | None,
        mem_pct: float | None,
        swap_pct: float | None,
        disk_used_pct: float | None,
        **worker_counts: Unpack[WorkerSnapshotCounts],
    ) -> tuple[TelemetrySample, ...]:
        """Append a sample unless the minimum interval has not elapsed; return history."""
        with self._lock:
            now = self._clock()
            if self._last is None or now - self._last >= self._min_interval:
                self._last = now
                self._buf.append(
                    TelemetrySample(
                        ts_utc=utc_now(),
                        cpu_pct=cpu_pct,
                        mem_pct=mem_pct,
                        swap_pct=swap_pct,
                        disk_used_pct=disk_used_pct,
                        **worker_counts,
                    )
                )
            return tuple(self._buf)


def _max_disk_pct(disks: Sequence[DiskMountMetrics]) -> float | None:
    vals = [d.used_pct for d in disks if d.used_pct is not None]
    return max(vals) if vals else None


# --------------------------------------------------------------------------- host
class HostTelemetrySampler:
    """Sample the fleet host VM via /proc/stat, /proc/meminfo and statvfs."""

    def __init__(
        self,
        proc_stat_path: Path = Path("/proc/stat"),
        meminfo_path: Path = Path("/proc/meminfo"),
        *,
        disk_paths: Sequence[str] = DEFAULT_DISK_PATHS,
        statvfs: Callable[[str], Any] | None = None,
        stat: Callable[[str], Any] | None = None,
        hostname: Callable[[], str] | None = None,
        disk_warn_pct: float = 85.0,
        disk_warn_free_gb: float = 5.0,
        history_maxlen: int = 360,
        history_min_interval_s: float = 10.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._stat_path = proc_stat_path
        self._meminfo = meminfo_path
        self._disk_paths = tuple(disk_paths)
        self._statvfs = statvfs
        self._stat = stat
        self._hostname = hostname or socket.gethostname
        self._warn_pct = disk_warn_pct
        self._warn_free = disk_warn_free_gb
        self._history = TelemetryHistory(history_maxlen, history_min_interval_s, clock)
        self._prev: tuple[int, int] | None = None
        self._lock = threading.Lock()

    def _cpu_totals(self) -> tuple[int, int] | None:
        text = _read_text(self._stat_path)
        if not text:
            return None
        for line in text.splitlines():
            parts = line.split()
            if parts and parts[0] == "cpu":
                try:
                    vals = [int(p) for p in parts[1:]]
                except ValueError:
                    return None
                if len(vals) < 4:
                    return None
                idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
                return sum(vals[:8]), idle
        return None

    def _cpu_pct(self) -> float | None:
        with self._lock:
            cur = self._cpu_totals()
            prev = self._prev
            if cur is not None:
                self._prev = cur
        if cur is None or prev is None:
            return None
        dt = cur[0] - prev[0]
        if dt <= 0:
            return None
        busy = dt - (cur[1] - prev[1])
        return round(min(100.0, max(0.0, busy / dt * 100.0)), 2)

    def sample(self) -> HostTelemetrySnapshot:
        try:
            try:
                host = self._hostname()
            except Exception:  # noqa: BLE001
                host = ""
            cpu = self._cpu_pct()
            mem = _read_meminfo(self._meminfo)
            total = mem.get("MemTotal")
            avail = mem.get("MemAvailable")
            used = total - avail if total is not None and avail is not None else None
            mem_pct = _pct(used, total)
            swap_total = mem.get("SwapTotal")
            swap_free = mem.get("SwapFree")
            swap_pct = (
                _pct(max(0, swap_total - swap_free), swap_total)
                if swap_total is not None and swap_free is not None
                else None
            )
            disks = sample_disks(
                self._disk_paths,
                statvfs=self._statvfs,
                stat=self._stat,
                disk_warn_pct=self._warn_pct,
                disk_warn_free_gb=self._warn_free,
            )
            if cpu is None and total is None and swap_pct is None and not disks:
                return HostTelemetrySnapshot(
                    available=False,
                    hostname=host,
                    checked_utc=utc_now(),
                    error="no host metrics readable",
                )
            history = self._history.record(cpu, mem_pct, swap_pct, _max_disk_pct(disks))
            return HostTelemetrySnapshot(
                available=True,
                hostname=host,
                cpu_pct=cpu,
                mem_used_mb=_mb(used),
                mem_limit_mb=_mb(total),
                mem_pct=mem_pct,
                swap_pct=swap_pct,
                disks=disks,
                disk_pressure=any(d.low_disk for d in disks),
                history=history,
                checked_utc=utc_now(),
            )
        except Exception:  # noqa: BLE001 - contract: never raise
            return HostTelemetrySnapshot(
                available=False, checked_utc=utc_now(), error="host telemetry sampling failed"
            )


# --------------------------------------------------------------------------- service
class TelemetryService:
    """TTL-cached facade over the Panel 3 collectors."""

    def __init__(
        self,
        repo_dir: Path,
        *,
        beads_dir: Path | None = None,
        litellm_base_url: str = "",
        litellm_api_key: str = "",
        beads_cache_ttl_s: float = 20.0,
        budget_cache_ttl_s: float = 30.0,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        opener: Callable[..., Any] | None = None,
        sampler: CgroupTelemetrySampler | None = None,
        clock: Callable[[], float] | None = None,
        worker_counts: Callable[[], WorkerSnapshotCounts] | None = None,
    ) -> None:
        self._repo_dir = repo_dir
        self._beads_dir = beads_dir
        self._base_url = litellm_base_url
        self._api_key = litellm_api_key
        self._beads_ttl = beads_cache_ttl_s
        self._budget_ttl = budget_cache_ttl_s
        self._runner = runner
        self._opener = opener
        self._clock = clock or time.monotonic
        self._worker_counts = worker_counts
        self._sampler = sampler or CgroupTelemetrySampler(
            clock=self._clock, workspace_disk_path=str(repo_dir.absolute())
        )
        self._beads: tuple[float, BeadsBacklog] | None = None
        self._budget: tuple[float, BudgetSnapshot] | None = None

    def get_beads_backlog(self) -> BeadsBacklog:
        now = self._clock()
        if self._beads is not None and now - self._beads[0] < self._beads_ttl:
            return self._beads[1]
        value = read_beads_backlog(self._repo_dir, self._beads_dir, runner=self._runner)
        self._beads = (now, value)
        return value

    def get_budget(self) -> BudgetSnapshot:
        now = self._clock()
        if self._budget is not None and now - self._budget[0] < self._budget_ttl:
            return self._budget[1]
        value = read_litellm_budget(self._base_url, self._api_key, opener=self._opener)
        self._budget = (now, value)
        return value

    def get_system_telemetry(self) -> SystemTelemetry:
        """Sample workspace resources with the latest counts when a provider is configured."""
        if self._worker_counts is None:
            return self._sampler.sample()
        return self._sampler.sample(**self._worker_counts())

    def warm_prime(
        self,
        *,
        delay_s: float = 0.25,
        stop_event: threading.Event | None = None,
    ) -> threading.Thread | None:
        return self._sampler.warm_prime(delay_s=delay_s, stop_event=stop_event)
