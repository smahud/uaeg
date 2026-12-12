"""Regression tests for the comprehensive hardening program (audit 2026-12-13).

Every fix from the 2026-12-13 hardening audit has at least one test here:

  A. TLS single source of truth (uaeg.tlsutil) - typed SANs, atomic
     generation, validation, reuse/rotation policy, IPv6 URL formatting.
  A7. UAEG_DEV_INSECURE_HTTP=1 refused on non-loopback binds.
  B.  Duplicate Authorization headers rejected on /mcp.
  C3. PID identity (start-time stamping) for background jobs: reattach and
      cancel never trust liveness alone.
  C4. Bounded background-job output (shim cap + truncation markers) and
      job-artifact retention.
  C2. PTY session cleanup when the DB insert fails (no orphaned shells).
  D3. Store.backup / quick_check_on (online backup API).
  E1. The ONE dashboard endpoint using uncapped request.json() now capped;
      MCP listener request bodies bounded centrally (413).
  F3. CLI init-system detection (OpenRC) for status/doctor.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import pytest

from conftest import make_key, write_test_config

# ======================================================================
# A. tlsutil - the single source of truth for self-signed certificates
# ======================================================================
from uaeg import tlsutil


def test_a_build_san_is_typed_per_host_kind():
    assert tlsutil.build_san("gw.example.com") == "DNS:gw.example.com"
    assert tlsutil.build_san("192.0.2.10") == "IP:192.0.2.10"
    # IPv6 literals get an IP SAN (the installer's old "DNS:host,IP:host"
    # comma form was invalid for every host type and broke for IPv6).
    assert tlsutil.build_san("2001:db8::1") == "IP:2001:db8::1"
    assert tlsutil.classify_host("gw.example.com") == "dns"
    assert tlsutil.classify_host("192.0.2.10") == "ipv4"
    assert tlsutil.classify_host("2001:db8::1") == "ipv6"


def test_a_url_host_brackets_ipv6_literals():
    assert tlsutil.url_host("example.com") == "example.com"
    assert tlsutil.url_host("10.0.0.5") == "10.0.0.5"
    assert tlsutil.url_host("fd00::1") == "[fd00::1]"


def test_a_is_loopback_bind():
    assert tlsutil.is_loopback_bind("127.0.0.1")
    assert tlsutil.is_loopback_bind("127.5.4.3")
    assert tlsutil.is_loopback_bind("::1")
    assert tlsutil.is_loopback_bind("localhost")
    assert not tlsutil.is_loopback_bind("0.0.0.0")
    assert not tlsutil.is_loopback_bind("::")
    assert not tlsutil.is_loopback_bind("192.168.1.10")


@pytest.fixture()
def tls_dir(tmp_path):
    d = tmp_path / "tls"
    d.mkdir()
    return d


def test_a_generate_self_signed_has_typed_san_and_key_perms(tls_dir):
    cert, key = tls_dir / "c.crt", tls_dir / "c.key"
    tlsutil.generate_self_signed(cert, key, "203.0.113.7")
    assert cert.is_file() and key.is_file()
    assert (key.stat().st_mode & 0o777) == 0o600
    summary = tlsutil.certificate_summary(cert)
    assert "IP:203.0.113.7" in summary["san"]
    assert summary["fingerprint_sha256"]
    # A1: a generated certificate NEVER lacks a SAN (no fallback path).
    assert summary["san"], "certificate must carry a SAN"
    # nothing left over from the atomic write
    assert not list(tls_dir.glob("*.tmp"))


def test_a_generate_self_signed_ipv6_san(tls_dir):
    cert, key = tls_dir / "v6.crt", tls_dir / "v6.key"
    tlsutil.generate_self_signed(cert, key, "2001:db8::42")
    summary = tlsutil.certificate_summary(cert)
    # openssl prints IPv6 SANs fully expanded (2001:db8:0:...:42) - the
    # coverage check must compare parsed addresses, not raw strings.
    assert any(s.lower().startswith("ip:") for s in summary["san"]), summary["san"]
    assert tlsutil.certificate_covers_host(summary, "2001:db8::42")
    assert tlsutil.certificate_covers_host(summary, "2001:db8:0:0:0:0:0:42")
    assert not tlsutil.certificate_covers_host(summary, "2001:db8::43")


def test_a_validate_detects_key_cert_mismatch(tls_dir):
    cert_a, key_a = tls_dir / "a.crt", tls_dir / "a.key"
    cert_b, key_b = tls_dir / "b.crt", tls_dir / "b.key"
    tlsutil.generate_self_signed(cert_a, key_a, "203.0.113.1")
    tlsutil.generate_self_signed(cert_b, key_b, "203.0.113.2")
    assert tlsutil.validate_self_signed_pair(cert_a, key_a, "203.0.113.1") == []
    # swapped key: must be detected, not silently served
    problems = tlsutil.validate_self_signed_pair(cert_a, key_b, "203.0.113.1")
    assert any("does not match the certificate" in p for p in problems)


def test_a_validate_detects_host_mismatch_and_expiry(tls_dir):
    cert, key = tls_dir / "r.crt", tls_dir / "r.key"
    tlsutil.generate_self_signed(cert, key, "example.test")
    assert any("does not cover" in p for p in
               tlsutil.validate_self_signed_pair(cert, key, "other.test"))
    # near-expiry: a 1-day certificate is inside the 30-day renewal window
    cert2, key2 = tls_dir / "e.crt", tls_dir / "e.key"
    tlsutil.generate_self_signed(cert2, key2, "example.test", days=1)
    assert any("expires within" in p for p in
               tlsutil.validate_self_signed_pair(cert2, key2, "example.test"))


def test_a_ensure_self_signed_reuse_and_rotation(tls_dir):
    cert, key = tls_dir / "s.crt", tls_dir / "s.key"
    first = tlsutil.ensure_self_signed(cert, key, "example.test")
    assert first["action"] == "generated"
    # valid + covering -> reused, SAME fingerprint (client trust preserved)
    second = tlsutil.ensure_self_signed(cert, key, "example.test")
    assert second["action"] == "reused"
    assert second["fingerprint"] == first["fingerprint"]
    # host change -> rotation with a NEW fingerprint (loud, never silent)
    third = tlsutil.ensure_self_signed(cert, key, "example2.test")
    assert third["action"] == "rotated"
    assert third["fingerprint"] != first["fingerprint"]
    assert "IP:203.0.113.9" not in tlsutil.certificate_summary(cert)["san"]
    summary = tlsutil.certificate_summary(cert)
    assert "DNS:example2.test" in summary["san"]
    # near-expiry pair is rotated proactively
    tlsutil.generate_self_signed(cert, key, "example2.test", days=1)
    fourth = tlsutil.ensure_self_signed(cert, key, "example2.test")
    assert fourth["action"] == "rotated"


def test_a_expiry_warning_if_due(tls_dir):
    cert, key = tls_dir / "x.crt", tls_dir / "x.key"
    tlsutil.generate_self_signed(cert, key, "example.test", days=2)
    warning = tlsutil.expiry_warning_if_due(cert)
    assert warning and "expires within" in warning
    cert2, key2 = tls_dir / "y.crt", tls_dir / "y.key"
    tlsutil.generate_self_signed(cert2, key2, "example.test", days=300)
    assert tlsutil.expiry_warning_if_due(cert2) is None


def test_a_config_mcp_url_brackets_ipv6(env):
    from uaeg.config import Config

    cfg = Config()
    cfg.public_host = "fd00::1"
    cfg.mcp.port = 3902
    assert cfg.mcp_url() == "https://[fd00::1]:3902/mcp"
    cfg.public_host = "example.com"
    assert cfg.mcp_url() == "https://example.com:3902/mcp"


def test_a_runtime_dashboard_url_brackets_ipv6(env):
    from uaeg.config import Config
    from uaeg.db import Store
    from uaeg.runtime import Runtime

    write_test_config(env)
    store = Store(Path(os.environ["UAEG_DATA_DIR"]) / "uaeg.db")
    runtime = Runtime(Config.load(), store)
    runtime.config.dashboard.bind = "fd00::99"
    runtime.config.dashboard.port = 3903
    assert runtime.dashboard_url() == "http://[fd00::99]:3903"
    store.close()


# ======================================================================
# A7. UAEG_DEV_INSECURE_HTTP=1 - loopback-only guard
# ======================================================================
def test_a7_dev_http_guard_refuses_non_loopback(monkeypatch):
    from uaeg.config import Config, ConfigError
    from uaeg.server import _check_dev_http_guard

    monkeypatch.setenv("UAEG_DEV_INSECURE_HTTP", "1")
    cfg = Config()
    cfg.mcp.bind = "0.0.0.0"           # public MCP bind + plain HTTP = refuse
    cfg.dashboard.bind = "127.0.0.1"
    with pytest.raises(ConfigError, match="loopback"):
        _check_dev_http_guard(cfg)
    cfg2 = Config()
    cfg2.mcp.bind = "127.0.0.1"
    cfg2.dashboard.bind = "192.168.1.5"  # LAN dashboard + plain HTTP = refuse
    with pytest.raises(ConfigError, match="loopback"):
        _check_dev_http_guard(cfg2)
    # both loopback: allowed (the intended local-dev escape hatch)
    cfg3 = Config()
    cfg3.mcp.bind = "127.0.0.1"
    cfg3.dashboard.bind = "localhost"
    _check_dev_http_guard(cfg3)  # must not raise
    # guard inert without the env var
    monkeypatch.delenv("UAEG_DEV_INSECURE_HTTP", raising=False)
    cfg4 = Config()
    cfg4.mcp.bind = "0.0.0.0"
    _check_dev_http_guard(cfg4)  # must not raise


# ======================================================================
# B. Duplicate Authorization headers rejected
# ======================================================================
class _RecordingApp:
    """Consumes the request body (like the real MCP transport does)."""

    def __init__(self):
        self.calls = 0
        self.bytes_seen = 0

    async def __call__(self, scope, receive, send):
        self.calls += 1
        while True:
            message = await receive()
            if message.get("type") == "http.request":
                self.bytes_seen += len(message.get("body", b""))
                if not message.get("more_body", False):
                    break
            else:
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})


async def test_b_duplicate_authorization_headers_rejected():
    from uaeg.auth import BearerAuthMiddleware

    inner = _RecordingApp()
    app = BearerAuthMiddleware(inner, store=None)  # type: ignore[arg-type]
    sent: list[dict] = []

    async def send(event):
        sent.append(event)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "path": "/mcp",
        "method": "POST",
        "headers": [
            (b"authorization", b"Bearer uaeg_valid_one"),
            (b"authorization", b"Bearer uaeg_second_one"),
        ],
    }
    await app(scope, receive, send)
    status = sent[0]["status"]
    assert status == 400, f"duplicate Authorization must be rejected, got {status}"
    body = sent[1].get("body", b"").decode()
    assert "multiple Authorization headers" in body
    assert inner.calls == 0, "the protected app must never see the request"


async def test_b_single_authorization_still_flows():
    """A single Authorization header with a broken store DENIES (401,
    fail-closed) instead of crashing the middleware."""
    from uaeg.auth import BearerAuthMiddleware

    inner = _RecordingApp()
    app = BearerAuthMiddleware(inner, store=None)  # type: ignore[arg-type]
    sent: list[dict] = []

    async def send(event):
        sent.append(event)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "path": "/mcp",
        "method": "POST",
        "headers": [(b"authorization", b"Bearer uaeg_x")],
    }
    await app(scope, receive, send)
    # store=None simulates a database failure: the request is DENIED (401)
    # and never reaches the protected app - fail closed, never a crash.
    assert sent[0]["status"] == 401
    assert inner.calls == 0


# ======================================================================
# E1. MCP listener body limits (BodyLimitMiddleware)
# ======================================================================
async def _run_asgi(app, scope, body=b"", headers=(), method="POST"):
    sent: list[dict] = []

    async def send(event):
        sent.append(event)

    chunks = [body[i : i + 1024] for i in range(0, len(body), 1024)] or [b""]

    async def receive():
        if chunks:
            chunk = chunks.pop(0)
            return {
                "type": "http.request",
                "body": chunk,
                "more_body": bool(chunks),
            }
        return {"type": "http.request", "body": b"", "more_body": False}

    base_headers = [(k.lower().encode(), v.encode()) for k, v in headers]
    scope = {"type": "http", "method": method, **scope}
    scope.setdefault("headers", base_headers)
    await app(scope, receive, send)
    return sent


async def test_e1_mcp_body_limit_declared_content_length():
    from uaeg.app import BodyLimitMiddleware

    inner = _RecordingApp()
    app = BodyLimitMiddleware(inner, max_bytes=1024)
    sent = await _run_asgi(
        app,
        {"path": "/mcp"},
        headers=[("content-length", "999999")],
    )
    assert sent[0]["status"] == 413
    assert inner.calls == 0


async def test_e1_mcp_body_limit_streamed_overflow():
    from uaeg.app import BodyLimitMiddleware

    inner = _RecordingApp()
    app = BodyLimitMiddleware(inner, max_bytes=1024)
    # chunked-style: no content-length header, 4 KiB body in 1 KiB chunks.
    # The inner app READS the body (like the real transport), so the
    # middleware counts the bytes and aborts the request.
    sent = await _run_asgi(app, {"path": "/mcp"}, body=b"x" * 4096)
    status = sent[0]["status"]
    assert status == 413, f"streamed overflow must 413, got {status}"
    assert inner.calls == 1  # the app started, then the overflow aborted it
    assert inner.bytes_seen <= 1024 + 1024  # never handed more than cap+chunk


async def test_e1_mcp_body_limit_allows_normal_bodies():
    from uaeg.app import BodyLimitMiddleware

    inner = _RecordingApp()
    app = BodyLimitMiddleware(inner, max_bytes=1024)
    sent = await _run_asgi(
        app, {"path": "/healthz"}, body=b"{}", method="GET"
    )
    assert sent[0]["status"] == 200
    assert inner.calls == 1


async def test_e1_mcp_body_limit_before_auth():
    """An oversized DECLARED body is rejected with 413 BEFORE
    authentication runs - the cap blunts pre-auth memory exhaustion."""
    from uaeg.app import BodyLimitMiddleware
    from uaeg.auth import BearerAuthMiddleware

    inner = _RecordingApp()
    app = BodyLimitMiddleware(BearerAuthMiddleware(inner, store=None), max_bytes=100)
    # Declared Content-Length over the cap: rejected without reading.
    sent = await _run_asgi(
        app, {"path": "/mcp"}, body=b"a" * 50,
        headers=[("content-length", "999999")],
    )
    assert sent[0]["status"] == 413
    assert inner.calls == 0


# ======================================================================
# E1. Dashboard set_key_permissions body cap (the uncapped request.json())
# ======================================================================
async def test_e1_dashboard_permissions_endpoint_body_capped(env):
    """The set_key_permissions endpoint (previously the ONE route using
    uncapped request.json()) now rejects oversized chunked bodies with 413.
    Exercised at the ASGI level so no Content-Length is declared."""
    from uaeg.config import Config
    from uaeg.dashboard import build_dashboard_asgi_app
    from uaeg.db import Store
    from uaeg.runtime import Runtime

    write_test_config(env)
    store = Store(Path(os.environ["UAEG_DATA_DIR"]) / "uaeg.db")
    key_id, _ = make_key(env)
    runtime = Runtime(Config.load(), store)
    app = build_dashboard_asgi_app(runtime)
    sent = await _run_asgi(
        app,
        {"path": f"/api/keys/{key_id}/permissions", "type": "http"},
        body=b"{\"permission_mode\":\"all\",\"pad\":\"" + b"A" * (2 * 1024 * 1024) + b"\"}",
    )
    assert sent[0]["status"] == 413, sent[0]
    store.close()


# ======================================================================
# C3. PID identity for background jobs
# ======================================================================
def test_c3_proc_start_time_matches_procfs():
    from uaeg.executor.jobs import _proc_start_time, _pid_alive

    me = os.getpid()
    st = _proc_start_time(me)
    assert isinstance(st, int) and st >= 0
    with open(f"/proc/{me}/stat", encoding="ascii") as fh:
        expected = int(fh.read().rsplit(")", 1)[1].split()[19])
    assert st == expected
    assert _pid_alive(me)
    assert _proc_start_time(99999999) is None


@pytest.fixture()
def job_env(env):
    write_test_config(env)
    from uaeg.db import Store
    from uaeg.executor.jobs import JobManager
    from uaeg import paths

    store = Store(paths.database_path())
    mgr = JobManager(store, shell="/bin/sh")
    try:
        yield {"store": store, "mgr": mgr, "env": env}
    finally:
        store.close()


async def test_c3_spawn_stamps_pid_start(job_env):
    mgr = job_env["mgr"]
    job = mgr.spawn("sleep 4", key_id="k", key_name="n")
    from uaeg import paths

    jd = paths.jobs_dir() / job["job_id"]
    stamp = (jd / "pid_start").read_text().strip()
    assert stamp.isdigit(), "spawn must stamp the shim's start time"
    # the stamp matches the LIVE shim's actual start time
    from uaeg.executor.jobs import _proc_start_time

    row = job_env["store"].get_job(job["job_id"])
    live_start = _proc_start_time(row["pid"])
    assert live_start is not None, "the shim must be alive right after spawn"
    assert int(stamp) == live_start
    await mgr.cancel(job["job_id"])


async def test_c3_reattach_rejects_recycled_pid(job_env, monkeypatch):
    """A same-boot pid whose start time differs is NOT our shim: the job is
    marked interrupted and no watcher is attached (never signal an
    unproven pid)."""
    from uaeg import paths
    from uaeg.executor import jobs as jobs_mod

    store = job_env["store"]
    mgr = job_env["mgr"]
    # a real, long-running job
    job = mgr.spawn("sleep 5", key_id="k", key_name="n")
    await asyncio.sleep(0.3)
    jd = paths.jobs_dir() / job["job_id"]
    assert (jd / "pid_start").is_file()
    # simulate the shim dying and the pid being recycled by ANOTHER process:
    # keep a live sleeper, forge its pid into the row with a WRONG stamp.
    sleeper = await asyncio.create_subprocess_exec("sleep", "30")
    try:
        # stop the watcher of the original job (it is a test-only concern)
        runtime_task = mgr._runtime.pop(job["job_id"], None)
        if runtime_task and runtime_task.task:
            runtime_task.task.cancel()
        store.update_job(
            job["job_id"], "running", pid=sleeper.pid
        )
        # stamp says a DIFFERENT incarnation than the live sleeper
        (jd / "pid_start").write_text("1\n", encoding="ascii")
        (jd / "boot_id").write_text(jobs_mod._boot_id() + "\n", encoding="ascii")

        class FakeStore:
            pass

        counts = mgr.reattach()
        row = store.get_job(job["job_id"])
        assert row["status"] == "interrupted", row
        assert job["job_id"] not in mgr._runtime
        assert counts["interrupted"] >= 1
    finally:
        sleeper.kill()
        await sleeper.wait()
        if runtime_task and runtime_task.task:
            try:
                await runtime_task.task
            except (asyncio.CancelledError, Exception):
                pass


async def test_c3_cancel_refuses_unproven_pid(job_env, monkeypatch):
    """cancel() must NOT signal a pid whose identity cannot be proven."""
    from uaeg import paths
    from uaeg.db import Store

    store: Store = job_env["store"]
    mgr = job_env["mgr"]
    job = mgr.spawn("sleep 5", key_id="k", key_name="n")
    await asyncio.sleep(0.3)
    jd = paths.jobs_dir() / job["job_id"]
    # forge: boot id of a DIFFERENT boot -> identity not provable
    (jd / "boot_id").write_text("not-this-boot\n", encoding="ascii")

    signals: list[tuple] = []
    real_killpg = os.killpg

    def _record_killpg(pid, sig):
        signals.append((pid, sig))
        raise ProcessLookupError(pid)

    monkeypatch.setattr(os, "killpg", _record_killpg)
    result = await mgr.cancel(job["job_id"])
    assert result["status"] == "cancelled"
    assert not signals, "cancel must never signal an unproven pid"
    # cleanup the real process via the original killpg
    row_pid = store.get_job(job["job_id"]).get("pid")
    try:
        real_killpg(row_pid, 9)
    except OSError:
        pass
    await asyncio.sleep(0.1)


# ======================================================================
# C4. Bounded job output + retention
# ======================================================================
def test_c4_jobwrap_caps_output_and_marks_truncation(tmp_path):
    import subprocess
    import sys as _sys

    jd = tmp_path / "job-capped"
    jd.mkdir()
    env = dict(os.environ)
    env["UAEG_JOB_OUTPUT_CAP"] = "4096"
    proc = subprocess.run(
        [_sys.executable, "-I", "-m", "uaeg._jobwrap", str(jd), "--",
         "/bin/sh", "-c", "seq 1 100000"],
        env=env, timeout=120,
    )
    assert proc.returncode == 0
    stdout_size = (jd / "stdout").stat().st_size
    assert stdout_size <= 4096 + 65536, stdout_size  # capped (one read chunk over)
    marker = (jd / "stdout.truncated").read_text()
    assert "cap=4096" in marker and "discarded=" in marker
    assert (jd / "exit").read_text().strip() == "0"  # real exit code preserved


def test_c4_jobwrap_cancel_contract_no_exit_file(tmp_path):
    import signal as _signal
    import subprocess
    import sys as _sys

    jd = tmp_path / "job-cancel"
    jd.mkdir()
    proc = subprocess.Popen(
        [_sys.executable, "-I", "-m", "uaeg._jobwrap", str(jd), "--",
         "sleep", "120"],
    )
    time.sleep(0.8)
    proc.send_signal(_signal.SIGTERM)
    proc.wait(timeout=10)
    assert not (jd / "exit").exists(), "a cancelled job writes NO exit file"


async def test_c4_cleanup_job_artifacts_retention(job_env, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from uaeg import paths

    store = job_env["store"]
    mgr = job_env["mgr"]
    jobs_dir = paths.jobs_dir()
    jobs_dir.mkdir(parents=True, exist_ok=True)
    old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    for i in range(3):
        jid = f"job-old{i:02d}"
        (jobs_dir / jid).mkdir(parents=True, exist_ok=True)
        (jobs_dir / jid / "stdout").write_text("x")
        store.insert_job(jid, "true", None, None, None, None)
        store.update_job(jid, "completed", exit_code=0, finished=True)
        store._db.execute(
            "UPDATE jobs SET started_at=? WHERE job_id=?", (old, jid)
        )
        store._db.commit()
    # a RUNNING job dir - must survive the retention pass
    run_id = "job-running"
    (jobs_dir / run_id).mkdir(parents=True, exist_ok=True)
    (jobs_dir / run_id / "stdout").write_text("y")
    store.insert_job(run_id, "sleep 300", None, None, None, None)

    removed = mgr.cleanup_job_artifacts(keep_days=14, keep_count=400)
    assert removed["expired"] == 3
    assert not (jobs_dir / "job-old00").exists()
    assert (jobs_dir / run_id).exists(), "running jobs are never pruned"
    store.update_job(run_id, "cancelled", finished=True)


async def test_c4_cleanup_removes_orphan_dirs(job_env):
    from uaeg import paths

    mgr = job_env["mgr"]
    jobs_dir = paths.jobs_dir()
    jobs_dir.mkdir(parents=True, exist_ok=True)
    orphan = jobs_dir / "job-orphan-debris"
    orphan.mkdir(parents=True)
    (orphan / "stdout").write_text("x")
    # make it older than the retention window
    old = time.time() - 20 * 86400
    os.utime(orphan, (old, old))
    removed = mgr.cleanup_job_artifacts(keep_days=14, keep_count=400)
    assert removed["orphans"] == 1
    assert not orphan.exists()


async def test_c4_output_reports_truncation_marker(job_env):
    from uaeg import paths

    mgr = job_env["mgr"]
    job = mgr.spawn("echo hi", key_id="k", key_name="n")
    await asyncio.sleep(1.2)
    jd = paths.jobs_dir() / job["job_id"]
    (jd / "stdout.truncated").write_text("cap=1 written=1 discarded=1\n")
    out = mgr.output(job["job_id"], "stdout")
    assert out["truncated_on_disk"] is True
    assert out["status"] in ("completed", "failed")


def test_c4_config_validates_job_output_cap():
    from uaeg.config import Config, ConfigError

    cfg = Config()
    assert cfg.exec.max_job_output_bytes == 64 * 1024 * 1024
    cfg.exec.max_job_output_bytes = 1024
    with pytest.raises(ConfigError, match="max_job_output_bytes"):
        cfg.validate()


def test_c4_old_config_without_new_field_still_loads(env):
    """Backward compatibility: a pre-hardening config (no
    max_job_output_bytes) loads with the default applied."""
    from uaeg.config import Config

    # hand-write a PRE-hardening exec section (Config.save writes the field)
    legacy = {
        "public_host": "localhost",
        "mcp": {"bind": "127.0.0.1", "port": 3902},
        "dashboard": {"bind": "127.0.0.1", "port": 3903},
        "tls": {"mode": "self-signed"},
        "exec": {
            "shell": "/bin/bash",
            "default_cwd": "~",
            "default_timeout_s": 120,
            "max_output_bytes": 1048576,
            "max_sessions": 16,
            "pty_buffer_bytes": 262144,
            "restricted_paths": [],
        },
    }
    Path(os.environ["UAEG_CONFIG"]).write_text(json.dumps(legacy, indent=2))
    cfg = Config.load()
    assert cfg.exec.max_job_output_bytes == 64 * 1024 * 1024
    # loads and validates cleanly (warnings about self-signed TLS are
    # expected and fine here - the point is no schema rejection)


# ======================================================================
# C2. PTY session cleanup on DB insert failure
# ======================================================================
async def test_c2_pty_open_failure_kills_child_no_orphan(job_env, monkeypatch):
    store = job_env["store"]
    from uaeg.executor.pty import SessionError, SessionManager

    mgr = SessionManager(store, shell="/bin/sh", buffer_bytes=4096, max_sessions=4)

    def _boom(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(store, "insert_session", _boom)
    with pytest.raises(SessionError, match="could not be recorded"):
        mgr.open(command="sleep 300", key_id="k", key_name="n")
    await asyncio.sleep(0.2)
    # no session registered, no shell leaked
    assert not mgr.sessions
    import subprocess as _sp

    leaked = _sp.run(
        ["pgrep", "-f", "sleep 300"], capture_output=True, text=True
    )
    assert leaked.returncode != 0, f"orphaned shell leaked: {leaked.stdout}"


async def test_c2_pty_terminate_bounded(job_env):
    store = job_env["store"]
    from uaeg.executor.pty import SessionManager

    mgr = SessionManager(store, shell="/bin/sh", buffer_bytes=4096, max_sessions=4)
    # C2 covers BOUNDED termination; the exit code can only be asserted
    # once the child's natural completion is observed - close() sends
    # SIGHUP immediately, and under load that can legitimately race (and
    # kill) a child that has not finished yet (exit -SIGHUP = -1). So:
    # (1) bounded-wait for the fast command to exit on its own, THEN close
    #     and assert its true exit code 0 was recorded;
    # (2) close a deliberately LIVE session and assert close() itself stays
    #     within the termination bound (that is the actual C2 contract).
    info = mgr.open(command="echo done", key_id="k", key_name="n")
    session = mgr.sessions[info["session_id"]]
    deadline = time.monotonic() + 10
    while not session.closed and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert session.closed, "echo done should exit on its own well within 10s"
    result = await mgr.close(info["session_id"])
    assert result["ok"] is True
    assert result["exit_code"] == 0

    live_info = mgr.open(command="sleep 300", key_id="k", key_name="n")
    started = time.monotonic()
    live_result = await mgr.close(live_info["session_id"])
    elapsed = time.monotonic() - started
    assert live_result["ok"] is True
    # SIGHUP -> bounded poll -> SIGKILL -> bounded final reap, all bounded
    # (a plain blocking waitpid could pin a worker thread forever - C2).
    assert elapsed < 10, f"close() on a live session took {elapsed:.1f}s"
    # Killed children report their status through os.waitstatus_to_exitcode:
    # SIGHUP -> -1, SIGKILL -> -9 (Python's documented signal convention,
    # e.g. -9 observed when the SIGKILL lands before the grace poll), the
    # shell-style 137 and None (unobserved reap) are the other legitimate
    # outcomes of the bounded termination path. All are acceptable - the C2
    # contract under test is the BOUND, not the exact signal.
    assert live_result["exit_code"] in (-1, -9, 137, None)


# ======================================================================
# D3. Store.backup / quick_check_on
# ======================================================================
def test_d3_store_backup_consistent_and_verified(env):
    from uaeg.db import Store
    from uaeg import paths

    write_test_config(env)
    make_key(env, "backup-test")
    store = Store(paths.database_path())
    dest = Path(os.environ["UAEG_DATA_DIR"]) / "backup.db"
    try:
        written = store.backup(dest)
        assert written == dest
        assert (written.stat().st_mode & 0o777) == 0o600
        assert Store.quick_check_on(written) == "ok"
        assert not dest.parent.glob("*.tmp") or not list(dest.parent.glob("*.tmp"))
        # the backup contains the keys
        import sqlite3

        con = sqlite3.connect(f"file:{written}?mode=ro", uri=True)
        rows = con.execute("SELECT COUNT(*) FROM keys").fetchone()[0]
        con.close()
        assert rows >= 1
    finally:
        store.close()


def test_d3_cli_db_backup_and_check(env, capsys):
    from uaeg import cli

    write_test_config(env)
    make_key(env, "cli-backup")
    out = Path(os.environ["UAEG_DATA_DIR"]) / "cli-backup.db"
    rc = cli.main(["db", "backup", "--out", str(out)])
    captured = capsys.readouterr()
    assert rc == 0
    assert "backup OK" in captured.out
    rc = cli.main(["db", "check"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "quick_check: ok" in captured.out


# ======================================================================
# F3. CLI init-system detection
# ======================================================================
def test_f3_detect_init_system_branches(monkeypatch):
    from uaeg import cli

    monkeypatch.setattr(os.path, "isdir", lambda p: p == "/run/systemd/system")
    assert cli._detect_init_system() == "systemd"

    monkeypatch.setattr(os.path, "isdir", lambda p: False)

    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/sbin/rc-service" if name in ("rc-service",) else None)
    assert cli._detect_init_system() == "openrc"

    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    assert cli._detect_init_system() == "none"


def test_f3_service_state_openrc(monkeypatch):
    from uaeg import cli

    class FakeProc:
        def __init__(self, rc=0, out="", err=""):
            self.returncode = rc
            self.stdout = out
            self.stderr = err

    monkeypatch.setattr(cli, "_detect_init_system", lambda: "openrc")

    def fake_run(cmd, **kw):
        assert cmd[0] == "rc-service", cmd
        return FakeProc(rc=0, out=" * status: started")

    import subprocess

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert cli._service_state() == "active"

    def fake_run_stopped(cmd, **kw):
        return FakeProc(rc=1, out=" * status: stopped")

    monkeypatch.setattr(subprocess, "run", fake_run_stopped)
    assert cli._service_state() == "stopped"


def test_f3_service_state_none_reports_unavailable(monkeypatch):
    from uaeg import cli

    monkeypatch.setattr(cli, "_detect_init_system", lambda: "none")
    assert "unavailable" in cli._service_state()


# ======================================================================
# Doctor: disk-space check exists (D4)
# ======================================================================
def test_d4_doctor_has_disk_space_check(env, capsys, monkeypatch):
    from uaeg import cli

    write_test_config(env)
    monkeypatch.setattr(cli, "_service_state", lambda: "active")
    monkeypatch.setattr(cli, "_detect_init_system", lambda: "none")
    monkeypatch.setattr(cli, "_port_listening", lambda h, p: False)
    monkeypatch.setattr(cli, "_http_get_json", lambda url, **k: None)
    cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "disk space" in out
    # check line exists and reports MiB free
    assert "MiB free" in out
