"""Offline tests for Panel 3 telemetry."""

from __future__ import annotations

import json
import subprocess
import threading
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from factory_dashboard.models import to_plain
from factory_dashboard.telemetry import (
    CgroupTelemetrySampler,
    TelemetryService,
    read_beads_backlog,
    read_litellm_budget,
    scrub_secret,
)

KEY = "sk-a/b+c=secret"


def _cp(stdout: str = "", rc: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, stdout, stderr)


def _issue(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "status": "open",
        "assignee": "",
        "issue_type": "task",
        "labels": ["factory-ready"],
    }
    base.update(kw)
    return base


def _runner(listing: list[dict[str, Any]], ready: list[dict[str, Any]], calls: list[Any]):
    def run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, kw))
        return _cp(json.dumps(listing if cmd[1] == "list" else ready))

    return run


def test_scrub_secret() -> None:
    text = f"x {KEY} y %s z" % "sk-a%2Fb%2Bc%3Dsecret"
    out = scrub_secret(text, KEY)
    assert "secret" not in out
    assert out.count("[REDACTED]") == 2
    assert scrub_secret("abc", "") == "abc"


def test_beads_counts_and_filtering(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BEADS_DIR", str(tmp_path / "inherited"))
    listing = [
        {"status": "in_progress"},
        {"status": "blocked"},
        {"status": "open", "is_blocked": True},
        {"status": "closed"},
        {"status": "open"},
    ]
    ready = [
        _issue(),
        _issue(labels=["pursuits-code"], issue_type="bug"),
        _issue(labels=["factory-ready", "factory-parked"]),
        _issue(assignee="bob"),
        _issue(issue_type="epic"),
        _issue(status="in_progress"),
        _issue(labels=["other"]),
        _issue(labels=None),
    ]
    calls: list[Any] = []
    res = read_beads_backlog(tmp_path, tmp_path / "b", runner=_runner(listing, ready, calls))
    assert (res.available, res.source) == (True, "prod_beads_dir")
    assert (res.total, res.in_progress, res.blocked, res.closed) == (5, 1, 2, 1)
    assert (res.ready, res.factory_ready) == (8, 2)
    assert calls[0][0] == ["bd", "list", "--all", "--limit", "0", "--json"]
    assert calls[1][0] == ["bd", "ready", "--limit", "200", "--json"]
    assert all(kw["env"]["BEADS_DIR"] == str(tmp_path / "b") for _, kw in calls)


def test_beads_local_source_and_dict_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BEADS_DIR", str(tmp_path / "inherited"))

    def run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        assert "BEADS_DIR" not in kw["env"]
        assert kw["cwd"] == str(tmp_path)
        return _cp(json.dumps({"issues": [_issue()]}))

    res = read_beads_backlog(tmp_path, runner=run)
    assert res.source == "local" and res.total == 1 and res.factory_ready == 1


def test_beads_failures(tmp_path: Path) -> None:
    def missing(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("bd")

    def bad_rc(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return _cp(rc=2, stderr="boom")

    def bad_json(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return _cp("not json")

    def bad_shape(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return _cp('"str"')

    for r in (missing, bad_rc, bad_json, bad_shape):
        res = read_beads_backlog(tmp_path, runner=r)
        assert not res.available and res.source == "unavailable" and res.error


def test_budget_not_configured() -> None:
    assert read_litellm_budget("", KEY).error == "LiteLLM not configured"
    assert not read_litellm_budget("http://x", "").available


@pytest.mark.parametrize("character", ["\n", "\r", "\x00", "\x7f", "\udcff", "\u0100"])
def test_budget_rejects_invalid_header_keys(character: str) -> None:
    def op(req: Any, timeout: float) -> None:
        pytest.fail("invalid API key reached the opener")

    key = f"sk-invalid-left{character}invalid-right"
    res = read_litellm_budget("http://llm", key, opener=op)
    assert not res.available and res.error == "Invalid LiteLLM API key"
    dumped = json.dumps(res.to_dict())
    assert "sk-invalid-left" not in dumped and "invalid-right" not in dumped


class _Resp:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        pass


def test_budget_parsing() -> None:
    seen: list[Any] = []
    payload = {
        "info": {
            "key_alias": "factory",
            "spend": 25.0,
            "max_budget": 100.0,
            "budget_reset_at": "2026-12-31T00:00:00Z",
            "token": KEY,
        }
    }

    def opener(req: Any, timeout: float) -> _Resp:
        seen.append(req)
        return _Resp(json.dumps(payload).encode())

    res = read_litellm_budget("http://llm/", KEY, opener=opener)
    assert seen[0].full_url == "http://llm/key/info"
    assert seen[0].get_header("Authorization") == f"Bearer {KEY}"
    assert res.available and res.key_alias == "factory"
    assert (res.spend_usd, res.max_budget_usd) == (25.0, 100.0)
    assert (res.remaining_usd, res.utilization_pct) == (75.0, 25.0)
    assert res.budget_reset_at == "2026-12-31T00:00:00Z"
    assert KEY not in json.dumps(res.to_dict())


def test_budget_overspent_and_no_max() -> None:
    def over(req: Any, timeout: float) -> _Resp:
        return _Resp(b'{"spend": 12, "max_budget": 10}')

    res = read_litellm_budget("http://llm", KEY, opener=over)
    assert res.remaining_usd == 0.0 and res.utilization_pct == 120.0

    def nomax(req: Any, timeout: float) -> _Resp:
        return _Resp(b'{"info": {"spend": 3, "max_budget": null}}')

    res = read_litellm_budget("http://llm", KEY, opener=nomax)
    assert res.available and res.remaining_usd is None and res.utilization_pct is None


def test_budget_errors_never_leak_secret() -> None:
    encoded = "sk-a%2Fb%2Bc%3Dsecret"
    mixed = "sk-a%2fb+c%3D%73ecret"

    def raw_err(req: Any, timeout: float) -> _Resp:
        raise urllib.error.URLError(f"fail {KEY}")

    def enc_err(req: Any, timeout: float) -> _Resp:
        raise RuntimeError(f"GET /?k={encoded}")

    def mixed_err(req: Any, timeout: float) -> _Resp:
        raise RuntimeError(f"GET /?k={mixed}")

    def bad_json(req: Any, timeout: float) -> _Resp:
        return _Resp(b"{" + KEY.encode())

    def not_dict(req: Any, timeout: float) -> _Resp:
        return _Resp(b"[]")

    def bad_info(req: Any, timeout: float) -> _Resp:
        return _Resp(b'{"info": 3}')

    for op in (raw_err, enc_err, mixed_err, bad_json, not_dict, bad_info):
        res = read_litellm_budget("http://llm", KEY, opener=op)
        assert not res.available and res.error
        dumped = json.dumps(res.to_dict())
        assert (
            KEY not in dumped
            and encoded not in dumped
            and mixed not in dumped
            and "secret" not in dumped.replace("[REDACTED]", "")
        )


def _write(root: Path, name: str, text: str) -> None:
    (root / name).write_text(text)


def _cgroup(tmp_path: Path, usage: int, throttled: int = 0) -> Path:
    root = tmp_path / "cg"
    root.mkdir(exist_ok=True)
    _write(root, "cpu.max", "200000 100000\n")
    _write(
        root,
        "cpu.stat",
        f"usage_usec {usage}\nnr_throttled {throttled}\nthrottled_usec {throttled * 1000}\n",
    )
    _write(root, "memory.current", str(600 * 1024 * 1024))
    _write(root, "memory.max", str(1024 * 1024 * 1024))
    _write(root, "memory.stat", f"anon 1\ninactive_file {100 * 1024 * 1024}\n")
    _write(root, "memory.swap.current", str(64 * 1024 * 1024))
    _write(root, "memory.swap.max", str(256 * 1024 * 1024))
    return root


def test_cgroup_cpu_delta_and_memory(tmp_path: Path) -> None:
    root = _cgroup(tmp_path, 1_000_000)
    t = [100.0]
    s = CgroupTelemetrySampler(root, tmp_path / "none", clock=lambda: t[0])
    first = s.sample()
    assert first.available and first.cpu_pct is None
    assert first.cpu_quota_cores == 2.0
    assert first.mem_limit_mb == 1024.0 and first.mem_used_mb == 500.0
    assert first.mem_avail_mb == 524.0 and first.mem_pct == 48.83
    assert (first.swap_limit_mb, first.swap_used_mb, first.swap_pct) == (256.0, 64.0, 25.0)
    _cgroup(tmp_path, 3_000_000, throttled=4)
    t[0] = 102.0  # 2s wall, 2s cpu => 1 core of 2 => 50%
    second = s.sample()
    assert second.cpu_pct == 50.0
    assert second.cpu_nr_throttled == 4 and second.cpu_throttled_usec == 4000


def test_cgroup_unlimited_cpu_raw_cores(tmp_path: Path) -> None:
    root = _cgroup(tmp_path, 0)
    _write(root, "cpu.max", "max 100000\n")
    t = [0.0]
    s = CgroupTelemetrySampler(root, tmp_path / "none", clock=lambda: t[0])
    s.sample()
    _write(root, "cpu.stat", "usage_usec 1000000\n")
    t[0] = 2.0
    res = s.sample()
    assert res.cpu_quota_cores is None and res.cpu_pct == 50.0


def test_meminfo_fallback(tmp_path: Path) -> None:
    root = tmp_path / "cg"
    root.mkdir()
    _write(root, "memory.max", "max\n")
    _write(root, "memory.swap.max", "max\n")
    info = tmp_path / "meminfo"
    info.write_text(
        "MemTotal: 2097152 kB\nMemAvailable: 1048576 kB\nSwapTotal: 1024 kB\n"
        "SwapFree: 512 kB\nJunk: x\nBad: abc kB\n"
    )
    res = CgroupTelemetrySampler(root, info).sample()
    assert res.available
    assert (res.mem_limit_mb, res.mem_avail_mb, res.mem_used_mb) == (2048.0, 1024.0, 1024.0)
    assert res.mem_pct == 50.0
    assert res.swap_pct == 50.0


def test_cgroup_memory_with_max_limits_and_incomplete_meminfo(tmp_path: Path) -> None:
    root = _cgroup(tmp_path, 0)
    _write(root, "memory.max", "max\n")
    _write(root, "memory.swap.max", "max\n")
    info = tmp_path / "meminfo"
    info.write_text("MemTotal: 2097152 kB\nSwapTotal: 524288 kB\n")
    res = CgroupTelemetrySampler(root, info).sample()
    assert res.available and res.mem_used_mb == 500.0 and res.swap_used_mb == 64.0
    assert (res.mem_limit_mb, res.mem_avail_mb, res.mem_pct) == (None, None, None)
    assert (res.swap_limit_mb, res.swap_pct) == (None, None)


def _no_disk(_p: str) -> Any:
    raise OSError


def test_sampler_unavailable(tmp_path: Path) -> None:
    res = CgroupTelemetrySampler(
        tmp_path / "nope", tmp_path / "nada", statvfs=_no_disk, stat=_no_disk
    ).sample()
    assert not res.available and res.error
    assert "secret" not in json.dumps(to_plain(res))


def test_sampler_never_raises_or_leaks_exception_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", KEY)

    def clock() -> float:
        raise OSError(f"unexpected clock failure: {KEY}")

    s = CgroupTelemetrySampler(tmp_path, tmp_path / "x", clock=clock)
    _write(tmp_path, "cpu.stat", "usage_usec 5\n")
    res = s.sample()
    assert not res.available and res.error == "system telemetry sampling failed"
    assert KEY not in json.dumps(res.to_dict())


def test_service_ttl_caching(tmp_path: Path) -> None:
    t = [0.0]
    calls: list[Any] = []
    hits: list[Any] = []

    def opener(req: Any, timeout: float) -> _Resp:
        hits.append(req)
        return _Resp(b'{"spend": 1, "max_budget": 4}')

    root = _cgroup(tmp_path, 0)
    svc = TelemetryService(
        tmp_path,
        litellm_base_url="http://llm",
        litellm_api_key=KEY,
        runner=_runner([_issue()], [_issue()], calls),
        opener=opener,
        sampler=CgroupTelemetrySampler(root, tmp_path / "none"),
        clock=lambda: t[0],
    )
    a = svc.get_beads_backlog()
    assert svc.get_beads_backlog() is a and len(calls) == 2
    b = svc.get_budget()
    assert svc.get_budget() is b and len(hits) == 1 and b.utilization_pct == 25.0
    t[0] = 25.0
    assert svc.get_beads_backlog() is not a and len(calls) == 4
    assert svc.get_budget() is b and len(hits) == 1
    t[0] = 31.0
    svc.get_budget()
    assert len(hits) == 2
    assert svc.get_system_telemetry().available


def test_service_default_sampler(tmp_path: Path) -> None:
    svc = TelemetryService(tmp_path)
    assert svc.get_budget().error == "LiteLLM not configured"
    assert isinstance(svc.get_system_telemetry().available, bool)


def test_scrub_mixed_url_encodings() -> None:
    for enc in ("sk-a%2fb%2bc%3dsecret", "sk-a%2Fb%2bc%3Dsecret"):
        out = scrub_secret(f"x {enc} y", KEY)
        assert out == "x [REDACTED] y"

    assert scrub_secret("%73k-a%2fb+c=secret", KEY) == "[REDACTED]"
    assert scrub_secret("a+%c3%A9%2fZ", "a é/Z") == "[REDACTED]"
    assert scrub_secret("a%2fb+c=z", "A/b+c=z") == "a%2fb+c=z"


def test_budget_fields_redact_mixed_url_encodings() -> None:
    def op(req: Any, timeout: float) -> _Resp:
        body = {
            "key_alias": "alias sk-a%2fb+c=secret",
            "budget_reset_at": "reset sk-a/b%2Bc%3dsecret",
        }
        return _Resp(json.dumps(body).encode())

    res = read_litellm_budget("http://llm", KEY, opener=op)
    assert res.available
    assert res.key_alias == "alias [REDACTED]"
    assert res.budget_reset_at == "reset [REDACTED]"


@pytest.mark.parametrize("encoded", ["sk-a%2fb+c-%E9", "sk-a%2Fb+c-%c3%A9"])
def test_budget_redacts_encoded_non_ascii_keys(encoded: str) -> None:
    key = "sk-a/b+c-é"

    def error(req: Any, timeout: float) -> _Resp:
        raise ValueError(f"request failed: {encoded}")

    def success(req: Any, timeout: float) -> _Resp:
        return _Resp(json.dumps({"key_alias": encoded, "budget_reset_at": encoded}).encode())

    failed = read_litellm_budget("http://llm", key, opener=error)
    assert not failed.available and failed.error == "ValueError: request failed: [REDACTED]"
    assert encoded not in json.dumps(failed.to_dict())

    budget = read_litellm_budget("http://llm", key, opener=success)
    assert budget.available
    assert budget.key_alias == budget.budget_reset_at == "[REDACTED]"
    assert encoded not in json.dumps(budget.to_dict())


def test_budget_errors_redact_escaped_header_keys() -> None:
    key = "sk-a'b\\é"

    def op(req: Any, timeout: float) -> _Resp:
        header = req.get_header("Authorization")
        raise ValueError(f"{header!r} {header.encode('latin-1')!r} {header.encode('utf-8')!r}")

    res = read_litellm_budget("http://llm", key, opener=op)
    assert not res.available and res.error.count("[REDACTED]") == 3
    assert "sk-a" not in json.dumps(res.to_dict())


def test_authorization_not_redirectable() -> None:
    seen: list[Any] = []

    def op(req: Any, timeout: float) -> _Resp:
        seen.append(req)
        return _Resp(b"{}")

    read_litellm_budget("http://llm", KEY, opener=op)
    assert "Authorization" not in seen[0].headers
    assert seen[0].unredirected_hdrs["Authorization"] == f"Bearer {KEY}"


def test_beads_env_and_error_do_not_leak_key(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", KEY)
    envs: list[Any] = []

    def run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        envs.append(kw["env"])
        return _cp(rc=3, stderr=f"token {KEY}")

    res = read_beads_backlog(tmp_path, runner=run)
    assert "LITELLM_API_KEY" not in envs[0]
    assert not res.available and "rc=" not in res.error and "3" in res.error
    assert "secret" not in json.dumps(res.to_dict())


def test_beads_unexpected_exception_does_not_leak_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", KEY)

    def run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        raise OSError(f"unexpected runner failure: {KEY}")

    res = read_beads_backlog(tmp_path, runner=run)
    assert not res.available and res.source == "unavailable"
    assert res.error == "Beads backlog collection failed"
    assert KEY not in json.dumps(res.to_dict())


def test_beads_malformed_payloads(tmp_path: Path) -> None:
    for out in ("", "{}", '{"issues": 3}'):
        res = read_beads_backlog(tmp_path, runner=lambda c, out=out, **k: _cp(out))
        assert not res.available

    bad = json.dumps([_issue(issue_type=["task"])])
    res = read_beads_backlog(tmp_path, runner=lambda c, **k: _cp(bad))
    assert res.available and res.factory_ready == 0


def test_budget_partial_and_overflow() -> None:
    res = read_litellm_budget(
        "http://llm", KEY, opener=lambda r, timeout: _Resp(b'{"max_budget": 10}')
    )
    assert res.available and res.remaining_usd is None and res.utilization_pct is None

    big = ('{"spend": 1, "max_budget": ' + "9" * 400 + "}").encode()
    res = read_litellm_budget("http://llm", KEY, opener=lambda r, timeout: _Resp(big))
    assert not res.available and res.error


def test_sampler_availability_tracks_current_reading(tmp_path: Path) -> None:
    root = tmp_path / "cg2"
    root.mkdir()
    meminfo = tmp_path / "missing_meminfo"
    s = CgroupTelemetrySampler(root, meminfo, statvfs=_no_disk, stat=_no_disk)
    _write(root, "cpu.stat", "throttled_usec 5\n")
    assert s.sample().available

    (root / "cpu.stat").unlink()
    _write(root, "cpu.stat", "usage_usec 100\n")
    assert s.sample().available
    (root / "cpu.stat").unlink()
    assert not s.sample().available
    assert s._prev is None


@pytest.mark.parametrize("missing", ["current", "max"])
def test_partial_cgroup_memory_uses_consistent_host_readings(tmp_path: Path, missing: str) -> None:
    root = _cgroup(tmp_path, 0)
    (root / f"memory.{missing}").unlink()
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n"
        "SwapTotal: 2097152 kB\nSwapFree: 1048576 kB\n"
    )
    sampler = CgroupTelemetrySampler(root, meminfo)
    res = sampler.sample()
    assert res.available
    assert (res.mem_limit_mb, res.mem_avail_mb, res.mem_used_mb) == (8192.0, 4096.0, 4096.0)
    assert res.mem_pct == 50.0
    assert (res.swap_limit_mb, res.swap_used_mb, res.swap_pct) == (256.0, 64.0, 25.0)

    (root / f"memory.swap.{missing}").unlink()
    res = sampler.sample()
    assert (res.swap_limit_mb, res.swap_used_mb, res.swap_pct) == (2048.0, 1024.0, 50.0)


def test_standalone_first_sample_cpu_none(tmp_path: Path) -> None:
    root = _cgroup(tmp_path, 1_000_000)
    s = CgroupTelemetrySampler(root, tmp_path / "none", clock=lambda: 1.0)
    assert s.sample().cpu_pct is None


def test_prime_then_sample_numeric(tmp_path: Path) -> None:
    root = _cgroup(tmp_path, 1_000_000)
    t = [100.0]
    s = CgroupTelemetrySampler(root, tmp_path / "none", clock=lambda: t[0])
    s.prime()
    _cgroup(tmp_path, 3_000_000)
    t[0] = 102.0
    assert s.sample().cpu_pct == 50.0
    # rapid back-to-back (dt == 0) reuses the last finite value
    assert s.sample().cpu_pct == 50.0


def test_prime_records_baseline_at_same_timestamp(tmp_path: Path) -> None:
    root = _cgroup(tmp_path, 0)
    _write(root, "cpu.max", "max 100000\n")
    t = [0.0]
    sampler = CgroupTelemetrySampler(root, tmp_path / "none", clock=lambda: t[0])
    assert sampler.sample().cpu_pct is None

    t[0] = 1.0
    _write(root, "cpu.stat", "usage_usec 500000\n")
    assert sampler.sample().cpu_pct == 50.0

    _write(root, "cpu.stat", "usage_usec 750000\n")
    sampler.prime()
    _write(root, "cpu.stat", "usage_usec 875000\n")
    assert sampler.sample().cpu_pct == 50.0

    t[0] = 2.0
    _write(root, "cpu.stat", "usage_usec 1000000\n")
    assert sampler.sample().cpu_pct == 25.0


def test_prime_never_raises(tmp_path: Path) -> None:
    CgroupTelemetrySampler(tmp_path / "nope", tmp_path / "x").prime()


def test_warm_prime_idempotent_and_warms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _cgroup(tmp_path, 1_000_000)
    t = [100.0]
    s = CgroupTelemetrySampler(root, tmp_path / "none", clock=lambda: t[0])
    prime = s.prime
    prime_threads: list[threading.Thread] = []

    def record_prime() -> None:
        prime_threads.append(threading.current_thread())
        prime()

    monkeypatch.setattr(s, "prime", record_prime)
    release_worker = threading.Event()
    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", lambda delay: not release_worker.wait(delay))

    first = s.warm_prime(delay_s=5.0, stop_event=stop)
    assert first is not None
    _cgroup(tmp_path, 1_500_000)
    t[0] = 101.0
    second = s.warm_prime(delay_s=5.0, stop_event=stop)
    _cgroup(tmp_path, 3_000_000)
    t[0] = 102.0
    release_worker.set()
    first.join(5)

    assert prime_threads == [threading.current_thread()]
    assert first is second and first.daemon
    assert not first.is_alive()
    assert s._warm_thread is first
    assert s._warm_snapshot is not None and s._warm_snapshot.cpu_pct == 50.0
    assert s.sample().cpu_pct == 50.0


def test_warm_prime_start_failure_allows_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _cgroup(tmp_path, 1_000_000)
    s = CgroupTelemetrySampler(root, tmp_path / "none", clock=lambda: 1.0)
    real_start = threading.Thread.start

    def boom(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", boom)
    assert s.warm_prime(delay_s=0.0) is None
    assert s._warm_thread is None
    monkeypatch.setattr(threading.Thread, "start", real_start)
    retry = s.warm_prime(delay_s=0.0)
    assert retry is not None
    retry.join(2)
    assert not retry.is_alive()


def test_warm_prime_stop_event_cancels(tmp_path: Path) -> None:
    root = _cgroup(tmp_path, 1_000_000)
    s = CgroupTelemetrySampler(root, tmp_path / "none", clock=lambda: 1.0)
    stop = threading.Event()
    thread = s.warm_prime(delay_s=60.0, stop_event=stop)
    assert thread is not None and thread.is_alive()
    stop.set()
    thread.join(2)
    assert not thread.is_alive()
    assert s._warm_snapshot is None


def test_service_warm_prime_delegates(tmp_path: Path) -> None:
    root = _cgroup(tmp_path, 1_000_000)
    svc = TelemetryService(
        tmp_path, sampler=CgroupTelemetrySampler(root, tmp_path / "none", clock=lambda: 1.0)
    )
    thread = svc.warm_prime(delay_s=0.0)
    assert thread is not None
    thread.join(2)


def test_service_samples_the_repository_filesystem(tmp_path: Path) -> None:
    sample = TelemetryService(tmp_path).get_system_telemetry()

    assert sample.workspace_disk_path == str(tmp_path)
    assert sample.disks[0].mount == sample.workspace_disk_path
    assert sample.disks[0].used_pct is not None


def test_concurrent_sample_thread_safety(tmp_path: Path) -> None:
    root = _cgroup(tmp_path, 1_000_000)
    s = CgroupTelemetrySampler(root, tmp_path / "none")
    results: list[Any] = []
    errors: list[BaseException] = []

    def work() -> None:
        try:
            for _ in range(50):
                results.append(s.sample())
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(10)
    assert not errors
    assert len(results) == 400 and all(r.available for r in results)


# ----------------------------------------------------------------- V03-1 disk/history/host
from types import SimpleNamespace as _NS  # noqa: E402

from factory_dashboard import telemetry as _tel  # noqa: E402

_GIB = 1024**3


def _vfs(total_gb: float, free_gb: float) -> _NS:
    return _NS(
        f_frsize=1024,
        f_bsize=1024,
        f_blocks=int(total_gb * _GIB / 1024),
        f_bfree=int(free_gb * _GIB / 1024),
        f_bavail=int(free_gb * _GIB / 1024),
    )


def test_sample_disks_dedup_and_thresholds() -> None:
    disks = _tel.sample_disks(
        ("/", "/home"),
        statvfs=lambda p: _vfs(100, 50),
        stat=lambda p: _NS(st_dev=1),
    )
    assert len(disks) == 1
    assert disks[0].mount == "/"
    assert disks[0].used_pct == 50.0
    assert disks[0].low_disk is False


def test_sample_disks_low_by_pct_and_free() -> None:
    vfs = {"/": _vfs(100, 10), "/home": _vfs(10, 4)}
    disks = _tel.sample_disks(
        ("/", "/home"),
        statvfs=lambda p: vfs[p],
        stat=lambda p: _NS(st_dev=1 if p == "/" else 2),
    )
    assert [d.low_disk for d in disks] == [True, True]


def test_sample_disks_skips_unreadable_and_empty() -> None:
    def bad(_p: str) -> _NS:
        raise OSError("nope")

    assert _tel.sample_disks(("/",), statvfs=bad, stat=lambda p: _NS(st_dev=1)) == ()
    assert (
        _tel.sample_disks(("/",), statvfs=lambda p: _vfs(0, 0), stat=lambda p: _NS(st_dev=1)) == ()
    )


def test_history_bounded_and_interval() -> None:
    now = [0.0]
    hist = _tel.TelemetryHistory(maxlen=3, min_interval_s=10.0, clock=lambda: now[0])
    assert len(hist.record(1, 1, 1, 1)) == 1
    now[0] = 5.0
    assert len(hist.record(2, 2, 2, 2)) == 1
    out = hist.record(0, 0, 0, 0)
    for i in range(10):
        now[0] += 10.0
        out = hist.record(i, 0, 0, 0)
    assert len(out) == 3
    assert out[-1].cpu_pct == 9


def test_cgroup_sampler_includes_disks_and_history(tmp_path: Path) -> None:
    sampler = _tel.CgroupTelemetrySampler(
        tmp_path,
        tmp_path / "meminfo",
        statvfs=lambda p: _vfs(100, 5),
        stat=lambda p: _NS(st_dev=1),
    )
    (tmp_path / "memory.current").write_text("100\n")
    (tmp_path / "memory.max").write_text("1000\n")
    snap = sampler.sample()
    assert snap.disk_pressure is True
    assert [disk.mount for disk in snap.disks] == ["/"]
    assert snap.to_dict()["shared_disk_mounts"] == {"/home": "/"}
    assert snap.history[0].disk_used_pct == 95.0


def test_history_worker_snapshots_preserve_rate_limit_and_360_sample_bound() -> None:
    now = [0.0]
    hist = _tel.TelemetryHistory(clock=lambda: now[0])
    legacy = hist.record(2.0, 3.0, 4.0, 5.0)[0]
    assert [legacy.workers_busy, legacy.workers_throttled, legacy.workers_idle] == [None] * 3
    assert [legacy.shepherd_active, legacy.ready_backlog, legacy.draft_hold_count] == [None] * 3
    now[0] = 5.0
    samples = hist.record(2.0, 3.0, 4.0, 5.0, workers_busy=0)
    assert samples == (legacy,)
    for i in range(361):
        now[0] = 10.0 * (i + 1)
        samples = hist.record(
            None,
            None,
            None,
            None,
            workers_busy=2,
            workers_throttled=0,
            workers_idle=1,
            shepherd_active=3,
            ready_backlog=i,
            draft_hold_count=4,
        )
    assert len(samples) == 360
    assert samples[0].ready_backlog == 1
    assert samples[-1].to_dict() == {
        "ts_utc": samples[-1].ts_utc,
        "cpu_pct": None,
        "mem_pct": None,
        "swap_pct": None,
        "disk_used_pct": None,
        "workers_busy": 2,
        "workers_throttled": 0,
        "workers_idle": 1,
        "shepherd_active": 3,
        "ready_backlog": 360,
        "draft_hold_count": 4,
    }


def test_telemetry_service_records_optional_workspace_counts(tmp_path: Path) -> None:
    sampler = CgroupTelemetrySampler(
        tmp_path,
        tmp_path / "meminfo",
        disk_paths=(),
        history_min_interval_s=0,
    )
    counts: _tel.WorkerSnapshotCounts = {}
    service = TelemetryService(tmp_path, sampler=sampler, worker_counts=lambda: counts)
    assert service.get_system_telemetry().available is False
    counts = _tel.WorkerSnapshotCounts(
        workers_busy=0,
        workers_idle=2,
        workers_throttled=1,
        shepherd_active=3,
        ready_backlog=0,
        draft_hold_count=4,
    )
    with_counts = service.get_system_telemetry()
    assert with_counts.available is True
    recorded = with_counts.history[0]
    assert (recorded.workers_busy, recorded.workers_idle, recorded.ready_backlog) == (0, 2, 0)
    assert (recorded.workers_throttled, recorded.shepherd_active, recorded.draft_hold_count) == (
        1,
        3,
        4,
    )

    (tmp_path / "memory.current").write_text("500\n")
    (tmp_path / "memory.max").write_text("1000\n")
    service = TelemetryService(tmp_path, sampler=sampler)
    legacy = service.get_system_telemetry()
    assert legacy.history[0] == recorded
    assert legacy.history[1].mem_pct == 50
    assert legacy.history[1].ready_backlog is None


def test_cgroup_sampler_distinguishes_missing_home_from_shared_mount(tmp_path: Path) -> None:
    def stat(path: str) -> _NS:
        if path == "/home":
            raise FileNotFoundError(path)
        return _NS(st_dev=1)

    sampler = _tel.CgroupTelemetrySampler(
        tmp_path, tmp_path / "meminfo", statvfs=lambda p: _vfs(100, 25), stat=stat
    )
    snap = sampler.sample()
    assert [disk.mount for disk in snap.disks] == ["/"]
    assert snap.shared_disk_mounts == {}


def test_host_sampler_full(tmp_path: Path) -> None:
    stat = tmp_path / "stat"
    mem = tmp_path / "meminfo"
    mem.write_text("MemTotal: 1000 kB\nMemAvailable: 250 kB\nSwapTotal: 100 kB\nSwapFree: 50 kB\n")
    stat.write_text("cpu  100 0 100 800 0 0 0 0\n")
    s = _tel.HostTelemetrySampler(
        stat,
        mem,
        hostname=lambda: "vm1",
        statvfs=lambda p: _vfs(100, 50),
        stat=lambda p: _NS(st_dev=1),
    )
    first = s.sample()
    assert first.available and first.hostname == "vm1"
    assert first.cpu_pct is None
    assert first.mem_pct == 75.0 and first.swap_pct == 50.0
    stat.write_text("cpu  200 0 200 1000 0 0 0 0\n")
    second = s.sample()
    assert second.cpu_pct == 50.0
    assert len(second.disks) == 1 and second.disk_pressure is False
    assert len(second.history) >= 1


def test_host_sampler_degrades(tmp_path: Path) -> None:
    def bad(_p: str) -> _NS:
        raise OSError

    s = _tel.HostTelemetrySampler(
        tmp_path / "x", tmp_path / "y", statvfs=bad, stat=bad, hostname=lambda: "h"
    )
    snap = s.sample()
    assert snap.available is False and snap.error

    (tmp_path / "stat").write_text("garbage\n")

    def bad_hostname() -> str:
        raise ZeroDivisionError

    s2 = _tel.HostTelemetrySampler(
        tmp_path / "stat", tmp_path / "y", statvfs=bad, stat=bad, hostname=bad_hostname
    )
    assert s2.sample().available is False
    (tmp_path / "stat").write_text("cpu a b\n")
    assert s2._cpu_totals() is None
    (tmp_path / "stat").write_text("cpu 1 2\n")
    assert s2._cpu_totals() is None


def test_cgroup_disk_only_snapshot(tmp_path: Path) -> None:
    sampler = _tel.CgroupTelemetrySampler(
        tmp_path / "nope",
        tmp_path / "nada",
        statvfs=lambda p: _vfs(100, 2),
        stat=lambda p: _NS(st_dev=1),
    )
    snap = sampler.sample()
    assert snap.available is True
    assert snap.disks and snap.disk_pressure is True
    assert snap.history and snap.history[0].disk_used_pct == 98.0


def test_sample_disks_threshold_uses_unrounded_values() -> None:
    vfs = _NS(
        f_frsize=1,
        f_bsize=1,
        f_blocks=10 * _GIB,
        f_bfree=int(4.999 * _GIB),
        f_bavail=int(4.999 * _GIB),
    )
    disks = _tel.sample_disks(
        ("/",),
        statvfs=lambda p: vfs,
        stat=lambda p: _NS(st_dev=1),
        disk_warn_pct=99.0,
    )
    assert disks[0].free_gb == 5.0
    assert disks[0].low_disk is True


def test_host_swap_only_is_available(tmp_path: Path) -> None:
    mem = tmp_path / "meminfo"
    mem.write_text("SwapTotal: 100 kB\nSwapFree: 40 kB\n")

    def bad(_p: str) -> _NS:
        raise OSError

    s = _tel.HostTelemetrySampler(tmp_path / "x", mem, statvfs=bad, stat=bad, hostname=lambda: "h")
    snap = s.sample()
    assert snap.available is True
    assert snap.swap_pct == 60.0
    assert snap.history and snap.history[0].swap_pct == 60.0


def test_host_cpu_baseline_not_overwritten_by_stale_read(tmp_path: Path) -> None:
    stat = tmp_path / "stat"
    stat.write_text("cpu  100 0 100 800 0 0 0 0\n")
    s = _tel.HostTelemetrySampler(stat, tmp_path / "m", hostname=lambda: "h")
    orig = s._cpu_totals
    entered = threading.Event()
    release = threading.Event()

    def slow() -> tuple[int, int] | None:
        out = orig()
        entered.set()
        release.wait(2)
        return out

    s._cpu_totals = slow  # type: ignore[method-assign]
    t = threading.Thread(target=s._cpu_pct)
    t.start()
    assert entered.wait(2)
    s._cpu_totals = orig  # type: ignore[method-assign]
    stat.write_text("cpu  100 0 100 1800 0 0 0 0\n")
    done: list[float | None] = []
    t2 = threading.Thread(target=lambda: done.append(s._cpu_pct()))
    t2.start()
    release.set()
    t.join()
    t2.join()
    assert s._prev == (2000, 1800)
    stat.write_text("cpu  100 0 100 2800 0 0 0 0\n")
    assert s._cpu_pct() == 0.0
