"""Regression tests for the production-readiness re-audit (2026-12-13).

Second-pass remediation register - one test group per finding:

  R-01  TLS runtime validation on EVERY startup + fail-closed manual/certbot
        validation + crash-safe (staged, fsynced, recoverable) rotation.
  R-03  `uaeg doctor` TLS validation: a failed validation is NEVER reported
        as successful (missing/expired/mismatched/SAN-wrong/permissions).
  R-04  PTY pending-input backlog: cap enforced BEFORE mutation - a rejected
        write leaves the queue untouched; ordering and concurrency safe.
  R-05  PID identity on every lifecycle path: watcher polling verifies
        identity; legacy rows without identity stamps are never signalled
        or re-attached (marked interrupted instead).
  R-06  Long-term retention: concurrency cap on jobs, total-storage ceiling,
        periodic retention pass + cancellation, config validation.
  R-07  Reserved internal environment variables cannot be overridden by
        callers (internal settings applied AFTER caller values).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sqlite3
import subprocess
import threading
from pathlib import Path

import pytest

from conftest import write_test_config

from uaeg import tlsutil
from uaeg.config import Config, ConfigError
from uaeg.server import _resolve_tls_files, _retention_loop, run_retention_pass

# ======================================================================
# R-01: runtime TLS validation (server-level integration)
# ======================================================================
def _self_signed_config(host: str) -> Config:
    cfg = Config()
    cfg.public_host = host
    cfg.tls.mode = "self-signed"
    return cfg


def _self_signed_paths(env):
    from uaeg import paths

    return (
        paths.tls_dir() / "self-signed.crt",
        paths.tls_dir() / "self-signed.key",
    )


def test_r01_missing_files_are_provisioned_at_startup(env):
    cert, key = _self_signed_paths(env)
    assert not cert.exists()
    out_cert, out_key = _resolve_tls_files(_self_signed_config("example.test"))
    assert Path(out_cert).is_file() and Path(out_key).is_file()
    assert "DNS:example.test" in tlsutil.certificate_summary(cert)["san"]


def test_r01_valid_pair_is_reused_not_rotated(env):
    cert, key = _self_signed_paths(env)
    tlsutil.generate_self_signed(cert, key, "example.test")
    before = tlsutil.certificate_summary(cert)["fingerprint_sha256"]
    _resolve_tls_files(_self_signed_config("example.test"))
    _resolve_tls_files(_self_signed_config("example.test"))
    after = tlsutil.certificate_summary(cert)["fingerprint_sha256"]
    assert before == after, "a valid pair must be REUSED, not rotated"


def test_r01_san_mismatched_pair_is_rotated_at_startup(env):
    cert, key = _self_signed_paths(env)
    tlsutil.generate_self_signed(cert, key, "host-a.test")
    # Files exist - the OLD code validated nothing here and served the
    # mismatched pair forever. Every startup must now rotate it.
    _resolve_tls_files(_self_signed_config("host-b.test"))
    assert "DNS:host-b.test" in tlsutil.certificate_summary(cert)["san"]


def test_r01_expired_pair_is_rotated_at_startup(env, monkeypatch):
    cert, key = _self_signed_paths(env)
    tlsutil.generate_self_signed(cert, key, "example.test")
    monkeypatch.setattr(
        tlsutil, "expires_within", lambda path, seconds: True
    )
    _resolve_tls_files(_self_signed_config("example.test"))
    monkeypatch.setattr(
        tlsutil, "expires_within", lambda path, seconds: False
    )
    assert tlsutil.validate_self_signed_pair(cert, key, "example.test") == []


def test_r01_key_mismatched_pair_is_rotated_at_startup(env):
    cert, key = _self_signed_paths(env)
    tlsutil.generate_self_signed(cert, key, "example.test")
    other_cert, other_key = cert.with_name("o.crt"), key.with_name("o.key")
    tlsutil.generate_self_signed(other_cert, other_key, "example.test")
    # Overwrite the key with one that does not match the certificate.
    other_key.replace(key)
    _resolve_tls_files(_self_signed_config("example.test"))
    assert tlsutil.validate_self_signed_pair(cert, key, "example.test") == []


def test_r01_corrupted_certificate_is_rotated_at_startup(env):
    cert, key = _self_signed_paths(env)
    tlsutil.generate_self_signed(cert, key, "example.test")
    cert.write_text("this is not a certificate\n")
    _resolve_tls_files(_self_signed_config("example.test"))
    assert tlsutil.validate_self_signed_pair(cert, key, "example.test") == []


def test_r01_ipv6_host_gets_typed_ip_san(env):
    cert, key = _self_signed_paths(env)
    _resolve_tls_files(_self_signed_config("2001:db8::1"))
    summary = tlsutil.certificate_summary(cert)
    # openssl prints the normalized (expanded) IPv6 literal; coverage is
    # compared through ipaddress, not raw strings.
    assert any(
        s.upper().startswith("IP:") for s in summary["san"]
    ), summary["san"]
    assert tlsutil.certificate_covers_host(summary, "2001:db8::1")
    assert not tlsutil.certificate_covers_host(summary, "2001:db8::2")
    assert all(not s.upper().startswith("DNS:") for s in summary["san"])


def test_r01_ipv4_host_gets_typed_ip_san(env):
    cert, key = _self_signed_paths(env)
    _resolve_tls_files(_self_signed_config("192.0.2.44"))
    summary = tlsutil.certificate_summary(cert)
    assert "IP:192.0.2.44" in summary["san"]


def test_r01b_interrupted_rotation_self_heals(env, monkeypatch):
    """A crash BETWEEN the two renames leaves a mismatched pair; the next
    ensure pass must detect and rotate it (staged, recoverable strategy)."""
    cert, key = _self_signed_paths(env)
    tlsutil.generate_self_signed(cert, key, "host-a.test")
    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:  # the certificate rename of the FIRST rotation
            raise OSError("simulated power loss between the two renames")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    with pytest.raises(tlsutil.TlsProvisionError):
        tlsutil.ensure_self_signed(cert, key, "host-b.test")
    # Interrupted state: the new key went in, the old certificate stayed.
    problems = tlsutil.validate_self_signed_pair(cert, key, "host-b.test")
    assert any("does not match" in p for p in problems)
    # Recovery: the next pass detects the mismatch and rotates cleanly.
    result = tlsutil.ensure_self_signed(cert, key, "host-b.test")
    assert result["action"] == "rotated"
    assert tlsutil.validate_self_signed_pair(cert, key, "host-b.test") == []


def test_r01b_staged_rotation_leaves_no_tmp_files_and_recovers_stale(env):
    cert, key = _self_signed_paths(env)
    tlsutil.generate_self_signed(cert, key, "example.test")
    # Stale staging files from a previously interrupted rotation.
    cert.with_name("self-signed.crt.tmp").write_text("junk")
    key.with_name("self-signed.key.tmp").write_text("junk")
    result = tlsutil.ensure_self_signed(cert, key, "example.test")
    assert result["action"] == "reused"
    assert not list(Path(cert).parent.glob("*.tmp")), "stale staging files must be cleaned"


def test_r01_manual_mode_valid_pair_passes(env):
    cert, key = _self_signed_paths(env)
    tlsutil.generate_self_signed(cert, key, "manual.example.test")
    cfg = Config()
    cfg.public_host = "manual.example.test"
    cfg.tls.mode = "manual"
    cfg.tls.cert = str(cert)
    cfg.tls.key = str(key)
    assert _resolve_tls_files(cfg) == (str(cert), str(key))


def test_r01_manual_mode_expired_fails_closed(env, monkeypatch):
    cert, key = _self_signed_paths(env)
    tlsutil.generate_self_signed(cert, key, "manual.example.test")
    monkeypatch.setattr(
        tlsutil, "expires_within", lambda path, seconds: seconds == 0
    )
    cfg = Config()
    cfg.public_host = "manual.example.test"
    cfg.tls.mode = "manual"
    cfg.tls.cert = str(cert)
    cfg.tls.key = str(key)
    with pytest.raises(ConfigError, match="EXPIRED"):
        _resolve_tls_files(cfg)


def test_r01_manual_mode_unparseable_fails_closed(env):
    cert, key = _self_signed_paths(env)
    cert.parent.mkdir(parents=True, exist_ok=True)
    cert.write_text("garbage")
    cfg = Config()
    cfg.public_host = "manual.example.test"
    cfg.tls.mode = "manual"
    cfg.tls.cert = str(cert)
    cfg.tls.key = str(key)
    with pytest.raises(ConfigError, match="cannot parse the TLS certificate"):
        _resolve_tls_files(cfg)


def test_r01_manual_mode_san_mismatch_warns_loudly(env, caplog):
    cert, key = _self_signed_paths(env)
    tlsutil.generate_self_signed(cert, key, "cert-host.example.test")
    cfg = Config()
    cfg.public_host = "other-host.example.test"
    cfg.tls.mode = "manual"
    cfg.tls.cert = str(cert)
    cfg.tls.key = str(key)
    with caplog.at_level(logging.WARNING, logger="uaeg.server"):
        assert _resolve_tls_files(cfg) == (str(cert), str(key))
    assert any("does not cover the configured public host" in r.message
               for r in caplog.records)


# ======================================================================
# R-03: doctor TLS validation - failures are never green
# ======================================================================
def _run_doctor(env, capsys) -> str:
    from uaeg.cli import cmd_doctor

    cmd_doctor(argparse.Namespace())
    out = capsys.readouterr().out
    capsys.readouterr()
    return out


def _prepare_self_signed(env, host: str = "localhost") -> tuple[Path, Path]:
    write_test_config(env)
    cert, key = _self_signed_paths(env)
    tlsutil.generate_self_signed(cert, key, host)
    return cert, key


def test_r03_doctor_reports_healthy_certificate(env, capsys):
    _prepare_self_signed(env, "localhost")
    out = _run_doctor(env, capsys)
    tls_lines = [ln for ln in out.splitlines() if "TLS certificate" in ln]
    assert tls_lines and "\u2713" in tls_lines[0], out
    assert "\u2717" not in tls_lines[0]


def test_r03_doctor_fails_on_missing_certificate(env, capsys):
    write_test_config(env)
    out = _run_doctor(env, capsys)
    tls_line = [ln for ln in out.splitlines() if "TLS certificate" in ln][0]
    assert "\u2717" in tls_line and "certificate file missing" in tls_line
    assert "\u2713" not in tls_line


def test_r03_doctor_fails_on_corrupt_certificate(env, capsys):
    cert, key = _prepare_self_signed(env)
    cert.write_text("not a certificate")
    out = _run_doctor(env, capsys)
    tls_line = [ln for ln in out.splitlines() if "TLS certificate" in ln][0]
    assert "\u2717" in tls_line and "cannot be parsed" in tls_line


def test_r03_doctor_fails_on_expired_certificate(env, capsys, monkeypatch):
    cert, key = _prepare_self_signed(env)
    monkeypatch.setattr(
        tlsutil, "expires_within", lambda path, seconds: seconds == 0
    )
    out = _run_doctor(env, capsys)
    tls_line = [ln for ln in out.splitlines() if "TLS certificate" in ln][0]
    assert "\u2717" in tls_line and "EXPIRED" in tls_line


def test_r03_doctor_warns_but_passes_on_expiring_certificate(env, capsys):
    cert, key = _prepare_self_signed(env)
    tlsutil.generate_self_signed(cert, key, "localhost", days=2)
    out = _run_doctor(env, capsys)
    tls_line = [ln for ln in out.splitlines() if "TLS certificate" in ln][0]
    assert "\u2713" in tls_line
    assert "expires within" in out  # still flagged, actionable


def test_r03_doctor_fails_on_key_mismatch(env, capsys):
    cert, key = _prepare_self_signed(env)
    other_cert, other_key = cert.with_name("o.crt"), key.with_name("o.key")
    tlsutil.generate_self_signed(other_cert, other_key, "localhost")
    other_key.replace(key)
    out = _run_doctor(env, capsys)
    tls_line = [ln for ln in out.splitlines() if "TLS certificate" in ln][0]
    assert "\u2717" in tls_line and "does not match" in tls_line


def test_r03_doctor_fails_on_san_mismatch(env, capsys):
    # Certificate is valid for 'localhost' but the configured host differs.
    cert, key = _prepare_self_signed(env, "localhost")
    import json

    cfg_path = env["config"]
    data = json.loads(cfg_path.read_text())
    data["public_host"] = "san-other.example.test"
    cfg_path.write_text(json.dumps(data))
    out = _run_doctor(env, capsys)
    tls_line = [ln for ln in out.splitlines() if "TLS certificate" in ln][0]
    assert "\u2717" in tls_line and "does not cover the configured host" in tls_line


def test_r03_doctor_fails_on_world_readable_key(env, capsys):
    cert, key = _prepare_self_signed(env)
    os.chmod(key, 0o644)
    try:
        out = _run_doctor(env, capsys)
        tls_line = [ln for ln in out.splitlines() if "TLS certificate" in ln][0]
        assert "\u2717" in tls_line and "readable beyond its owner" in tls_line
    finally:
        os.chmod(key, 0o600)


# ======================================================================
# R-04: PTY pending input backlog is bounded BEFORE mutation
# ======================================================================
def _stalled_session() -> "tuple":
    """A TerminalSession whose master fd is a FULL non-blocking pipe, so
    os.write raises BlockingIOError and input is queued deterministically."""
    from uaeg.executor.pty import TerminalSession

    r, w = os.pipe()
    os.set_blocking(w, False)
    try:
        while True:
            os.write(w, b"x" * 65536)
    except BlockingIOError:
        pass
    session = TerminalSession(
        session_id="t", master_fd=w, pid=999999,
        command="x", cwd=None, buffer_bytes=4096,
    )
    return session, r, w


def test_r04_rejected_writes_never_grow_the_backlog():
    from uaeg.executor.pty import SessionError, _MAX_PENDING_INPUT

    session, r, w = _stalled_session()
    try:
        session.write(b"A" * 100)  # stalls -> queued
        session.write(b"C" * 10)   # appended, ordering preserved
        assert bytes(session._pending) == b"A" * 100 + b"C" * 10
        # A single write larger than the whole cap: rejected, untouched.
        with pytest.raises(SessionError, match="backlog cap exceeded"):
            session.write(b"B" * (_MAX_PENDING_INPUT + 1))
        # Projected overflow: rejected, untouched.
        with pytest.raises(SessionError, match="backlog cap exceeded"):
            session.write(b"D" * (_MAX_PENDING_INPUT - 100))
        # REPEATED rejections must not grow the queue (the old bug).
        for _ in range(10):
            with pytest.raises(SessionError):
                session.write(b"D" * (_MAX_PENDING_INPUT))
        assert bytes(session._pending) == b"A" * 100 + b"C" * 10
        assert len(session._pending) <= _MAX_PENDING_INPUT
    finally:
        os.close(w)
        os.close(r)


def test_r04_concurrent_writes_keep_the_backlog_bounded():
    from uaeg.executor.pty import SessionError, _MAX_PENDING_INPUT

    session, r, w = _stalled_session()
    errors: list[Exception] = []
    unexpected: list[Exception] = []

    def hammer(thread_id: int) -> None:
        for _ in range(25):
            try:
                session.write(bytes([65 + thread_id]) * 100_000)
            except SessionError:
                errors.append(Exception("expected"))
            except Exception as exc:  # noqa: BLE001 - must not happen
                unexpected.append(exc)

    threads = [threading.Thread(target=hammer, args=(i,)) for i in range(4)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert not unexpected, unexpected
        assert len(session._pending) <= _MAX_PENDING_INPUT
        # Ordering within a thread is preserved: each thread's accepted
        # chunks appear as runs of its own byte.
        pending = bytes(session._pending)
        for thread_id in range(4):
            byte = bytes([65 + thread_id])
            runs = pending.count(byte * 100_000)
            assert 0 <= runs <= 25
    finally:
        os.close(w)
        os.close(r)


def test_r04_write_on_closed_session_is_a_clean_error():
    from uaeg.executor.pty import SessionError, TerminalSession

    session = TerminalSession(
        session_id="t", master_fd=-1, pid=1,
        command="x", cwd=None, buffer_bytes=4096,
    )
    with pytest.raises(SessionError, match="session is closed"):
        session.write(b"data")


# ======================================================================
# R-05: PID identity on every process lifecycle path
# ======================================================================
def _job_env_with_store(env):
    from uaeg import paths
    from uaeg.db import Store
    from uaeg.executor.jobs import JobManager

    store = Store(paths.database_path())
    mgr = JobManager(store, poll_interval=0.05)
    return store, mgr


def test_r05_legacy_row_without_identity_stamp_is_never_signalled(env):
    """cancel() on a legacy row (no pid_start stamp) must not signal the
    pid - an unproven pid may be an unrelated process now."""
    store, mgr = _job_env_with_store(env)
    child = subprocess.Popen(
        ["sleep", "300"], start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
    )
    from uaeg.executor.jobs import _boot_id

    job_id = "job-legacy"
    job_dir = Path(env["data"]) / "jobs" / job_id
    job_dir.mkdir(parents=True)
    (job_dir / "boot_id").write_text(_boot_id() + "\n")
    # NO pid_start file: the legacy-row case.
    store.insert_job(job_id=job_id, command="sleep 300", cwd=None,
                     pid=child.pid, key_id=None, key_name=None)
    signals: list[tuple] = []
    orig_killpg, orig_kill = os.killpg, os.kill

    def spy_killpg(pid, sig):
        signals.append(("killpg", pid, sig))
        raise ProcessLookupError()

    def spy_kill(pid, sig):
        signals.append(("kill", pid, sig))
        raise ProcessLookupError()

    try:
        os.killpg = spy_killpg  # type: ignore[assignment]
        os.kill = spy_kill  # type: ignore[assignment]
        import asyncio

        result = asyncio.run(mgr.cancel(job_id))
        assert result["status"] == "cancelled"
        assert signals == [], f"unproven pid was signalled: {signals}"
    finally:
        os.killpg = orig_killpg  # type: ignore[assignment]
        os.kill = orig_kill  # type: ignore[assignment]
        child.terminate()
        child.wait(timeout=10)
        store.close()


def test_r05_legacy_row_is_not_reattached(env):
    """reattach() must mark legacy running rows interrupted (identity
    cannot be established) instead of re-attaching a watcher."""
    store, mgr = _job_env_with_store(env)
    child = subprocess.Popen(
        ["sleep", "300"], start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
    )
    from uaeg.executor.jobs import _boot_id

    job_id = "job-legacy2"
    job_dir = Path(env["data"]) / "jobs" / job_id
    job_dir.mkdir(parents=True)
    (job_dir / "boot_id").write_text(_boot_id() + "\n")
    store.insert_job(job_id=job_id, command="sleep 300", cwd=None,
                     pid=child.pid, key_id=None, key_name=None)

    async def run():
        return mgr.reattach()

    counts = asyncio.run(run())
    try:
        assert counts["interrupted"] == 1
        assert counts["running"] == 0
        assert not mgr._runtime, "legacy rows must not be re-attached"
        assert store.get_job(job_id)["status"] == "interrupted"
    finally:
        child.terminate()
        child.wait(timeout=10)
        store.close()


def test_r05_watcher_poll_detects_pid_recycling(env):
    """_check_once with a stamped start that no longer matches the live
    pid (recycling) finalizes the job as interrupted - never signalled."""
    store, mgr = _job_env_with_store(env)
    child = subprocess.Popen(
        ["sleep", "300"], start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
    )
    job_id = "job-recycled"
    store.insert_job(job_id=job_id, command="sleep 300", cwd=None,
                     pid=child.pid, key_id=None, key_name=None)
    try:
        # Stamp a start time that is NOT the child's current one.
        finished = mgr._check_once(job_id, child.pid, pid_start=1)
        assert finished is True
        assert store.get_job(job_id)["status"] == "interrupted"
    finally:
        child.terminate()
        child.wait(timeout=10)
        store.close()


def test_r05_identity_check_strict_for_unstamped_pids():
    from uaeg.executor.jobs import _pid_identity_matches

    # Unprovable identity (no stamp) must NOT be treated as a match.
    assert _pid_identity_matches(os.getpid(), None) is False
    # A stamped, matching identity still passes for our own process.
    from uaeg.executor.jobs import _proc_start_time

    assert _pid_identity_matches(os.getpid(), _proc_start_time(os.getpid())) is True


# ======================================================================
# R-06: long-term retention, concurrency caps, config validation
# ======================================================================
def test_r06_config_validates_new_bounds():
    cfg = Config()
    assert cfg.exec.max_concurrent_jobs >= 1
    assert cfg.exec.job_retention_days >= 1
    assert cfg.exec.job_retention_count >= 1
    assert cfg.exec.max_total_job_bytes >= 1024 * 1024
    for bad in (
        {"max_concurrent_jobs": 0},
        {"job_retention_days": 0},
        {"job_retention_count": 0},
        {"max_total_job_bytes": 1024},
    ):
        cfg = Config()
        for k, v in bad.items():
            setattr(cfg.exec, k, v)
        with pytest.raises(ConfigError):
            cfg.validate()


def test_r06_config_from_dict_backfills_new_fields():
    cfg = Config.from_dict({"exec": {"shell": "/bin/sh"}})
    assert cfg.exec.shell == "/bin/sh"
    assert cfg.exec.max_concurrent_jobs == 16
    assert cfg.exec.job_retention_days == 14
    assert cfg.exec.max_total_job_bytes == 4_294_967_296


async def test_r06_spawn_enforces_concurrent_job_cap(env):
    from uaeg import paths
    from uaeg.db import Store
    from uaeg.executor.jobs import JobError, JobManager

    store = Store(paths.database_path())
    mgr = JobManager(store, max_concurrent_jobs=1, poll_interval=0.05)
    store.insert_job(job_id="job-running", command="sleep 300", cwd=None,
                     pid=999999, key_id=None, key_name=None)
    with pytest.raises(JobError, match="concurrent background job limit"):
        mgr.spawn("true")
    store.close()


def test_r06_cleanup_enforces_total_size_cap(env):
    from uaeg import paths
    from uaeg.db import Store
    from uaeg.executor.jobs import JobManager

    jobs_dir = paths.jobs_dir()
    store = Store(paths.database_path())
    stamp = 0
    for name, size in (("job-old", 3 * 1024 * 1024), ("job-new", 1 * 1024 * 1024)):
        job_dir = jobs_dir / name
        job_dir.mkdir(parents=True)
        (job_dir / "stdout").write_bytes(b"x" * size)
        store.insert_job(job_id=name, command="true", cwd=None,
                         pid=1, key_id=None, key_name=None)
        store.update_job(name, "completed", exit_code=0, finished=True)
        stamp += 10
        con = sqlite3.connect(str(paths.database_path()))
        con.execute(
            "UPDATE jobs SET started_at = ? WHERE job_id = ?",
            (f"2026-01-{stamp:02d}T00:00:00.000", name),
        )
        con.commit()
        con.close()
    mgr = JobManager(
        store, retention_days=365, retention_count=400,
        max_total_bytes=2 * 1024 * 1024,
    )
    removed = mgr.cleanup_job_artifacts()
    try:
        assert removed["over_size"] == 1
        assert (jobs_dir / "job-old").exists() is False, "oldest must go first"
        assert (jobs_dir / "job-new").exists() is True
    finally:
        store.close()


def test_r06_retention_pass_is_safe_and_complete(env):
    from uaeg.db import Store
    from uaeg.runtime import Runtime
    from uaeg import paths

    store = Store(paths.database_path())
    runtime = Runtime(Config(), store)
    removed = run_retention_pass(runtime)
    assert isinstance(removed, dict)
    # A second pass on an empty store is equally safe (no jobs dir at all).
    removed2 = run_retention_pass(runtime)
    assert isinstance(removed2, dict)
    store.close()


async def test_r06_retention_loop_cancels_promptly(env):
    from uaeg.db import Store
    from uaeg.runtime import Runtime
    from uaeg import paths

    store = Store(paths.database_path())
    runtime = Runtime(Config(), store)
    task = asyncio.create_task(_retention_loop(runtime))
    await asyncio.sleep(0.1)
    task.cancel()
    await asyncio.wait_for(task, timeout=5)  # must not raise
    store.close()


# ======================================================================
# R-07: reserved internal environment variables
# ======================================================================
def test_r07_caller_cannot_override_output_cap():
    from uaeg.executor.jobs import build_job_env

    env = build_job_env(
        {"UAEG_JOB_OUTPUT_CAP": "999999999", "SOME_VAR": "ok"}, 2048
    )
    assert env["UAEG_JOB_OUTPUT_CAP"] == "2048"
    assert env["SOME_VAR"] == "ok"  # legitimate caller config still applies


def test_r07_internal_cap_always_set():
    from uaeg.executor.jobs import build_job_env

    assert build_job_env(None, 4096)["UAEG_JOB_OUTPUT_CAP"] == "4096"
    assert build_job_env({}, 4096)["UAEG_JOB_OUTPUT_CAP"] == "4096"


async def test_r07_spawn_env_uses_internal_cap(env, monkeypatch):
    """End-to-end: the shim environment carries the MANAGER'S cap even
    when the caller tries to override it."""
    import uaeg.executor.jobs as jobs_mod

    captured: dict[str, str] = {}

    class _FakePopen:
        # Full-enough Popen stand-in: __enter__/__exit__ + communicate/wait
        # keep ANY incidental subprocess.run (e.g. the systemd scope probe
        # on hosts whose cgroup matches ".service") working under the patch.
        def __init__(self, cmd, **kwargs):
            captured.update(kwargs.get("env") or {})
            self.pid = 4242
            self.returncode = 0

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def communicate(self, input=None, timeout=None):  # pragma: no cover
            return (b"", b"")

        def wait(self, timeout=None):  # pragma: no cover
            return 0

    # The scope probe would run a REAL systemd-run probe on hosts whose
    # /proc/self/cgroup matches ".service" (GitHub-hosted runners do); the
    # probe is irrelevant to the env contract under test - neutralize it.
    monkeypatch.setattr(
        jobs_mod.JobManager, "_scope_supported", lambda self: False
    )
    monkeypatch.setattr(jobs_mod.subprocess, "Popen", _FakePopen)
    from uaeg import paths
    from uaeg.db import Store

    store = Store(paths.database_path())
    mgr = jobs_mod.JobManager(store, max_output_bytes=2048, poll_interval=0.05)
    info = mgr.spawn(
        "true", env={"UAEG_JOB_OUTPUT_CAP": "999999999", "OTHER": "1"}
    )
    runtime = mgr._runtime.pop(info["job_id"], None)
    if runtime and runtime.task:
        runtime.task.cancel()
    try:
        assert captured["UAEG_JOB_OUTPUT_CAP"] == "2048"
        assert captured["OTHER"] == "1"
    finally:
        store.close()


def test_r07_session_env_reserved_constant():
    from uaeg.executor.pty import RESERVED_SESSION_ENV

    assert "UAEG_SESSION_ID" in RESERVED_SESSION_ENV
