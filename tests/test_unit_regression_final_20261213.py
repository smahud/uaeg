"""Final production-readiness round regression tests (audit 2026-12-13, V3).

Every finding fixed in the final remediation round carries a regression
test here (finding ids N1..N10, F1..F4 and the containment N6):

- N1  run_command: request cancellation kills the detached process group
      (previously the root command outlived the request with no timeout).
- N2  PTY idle sweep: metric is CLIENT interaction in the monotonic clock
      domain; child output no longer refreshes it (and the previous
      time.time()/time.monotonic() domain mismatch made the sweep dead).
- N3  PTY open: fork failure closes BOTH descriptors and raises
      SessionError instead of leaking fds as a raw OSError.
- N4  revocation containment terminates in-flight synchronous shell_execs.
- N5  jobs.spawn: a failure of the second output-file open is a clean
      JobError with no fd leak.
- N6  CLI containment never overwrites a concurrently-finalized job and
      prefers the shim's own exit record.
- N7  PTY termination signals only identity-proven pids.
- N8  jobs.spawn unwinds when the key was revoked mid-request.
- N9  JobManager.shutdown awaits cancelled watchers.
- N10 the systemd scope capability is probed eagerly and cached.
- F1  non-loopback dashboard binds require a password (explicit legacy
      opt-out) at serve time.
- F2  login throttle aggregates IPv6 sources to /64.
- F3  Config.save restricts permissions before publishing the file.
- F4  CIDR-allowlist 403 responses carry the security headers.
"""

from __future__ import annotations

import asyncio
import errno
import os
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest

from tests.conftest import write_test_config  # noqa: F401  (fixture helper)

from uaeg.config import Config, ConfigError
from uaeg.db import Store
from uaeg.executor.jobs import JobError, JobManager, JobRuntime
from uaeg.executor.pty import SessionError, SessionManager
from uaeg.executor.runner import run_command
from uaeg.runtime import Runtime
from uaeg.server import _check_dashboard_public_guard


def _mk_store(env) -> Store:
    return Store(env["data"] / "uaeg.db")


def _pid_gone(pid: int, timeout_s: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False  # exists, owned by another user
        time.sleep(0.05)
    return False


# ======================================================================
# N1 — cancellation kills the detached process group
# ======================================================================
async def test_n1_cancellation_kills_process_group():
    seen: dict[str, int] = {}

    def on_spawn(pid: int) -> None:
        seen["pid"] = pid

    task = asyncio.create_task(
        run_command("sleep 30", timeout_s=120, on_spawn=on_spawn)
    )
    await asyncio.sleep(0.7)  # let the child spawn
    assert "pid" in seen
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # the detached root command must NOT outlive the cancelled request
    assert _pid_gone(seen["pid"]), "cancelled shell_exec child survived"


# ======================================================================
# N2 — idle sweep metric: client activity, monotonic domain
# ======================================================================
async def test_n2_clock_domains_are_coherent(env):
    store = _mk_store(env)
    try:
        mgr = SessionManager(store)
        info = mgr.open(command="sleep 30", key_id="key-a", key_name="A")
        session = mgr.sessions[info["session_id"]]
        # sweep metric in the monotonic domain (the old epoch/monotonic
        # mismatch made close_idle_sessions dead on real sessions)
        assert 0 <= time.monotonic() - session.last_client_activity < 60
        # display clock stays epoch-based
        assert abs(time.time() - session.last_activity) < 60
        await mgr.close(info["session_id"])
    finally:
        store.close()


async def test_n2_child_output_does_not_refresh_idle_clock(env):
    store = _mk_store(env)
    try:
        mgr = SessionManager(store)
        info = mgr.open(command="sleep 30", key_id="key-a", key_name="A")
        session = mgr.sessions[info["session_id"]]
        # abandoned session whose CHILD keeps producing output (top/tail -f)
        for _ in range(3):
            session.feed(b"spam output line\n" * 64)
        session.last_client_activity = time.monotonic() - 10_000
        closed = mgr.close_idle_sessions(max_idle_s=3600)
        # wait for the scheduled close to complete (robust under load)
        deadline = time.monotonic() + 8.0
        while not session.closed and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert closed == 1
        assert session.closed is True
    finally:
        store.close()


# ======================================================================
# N3 — fork failure: no fd leak, clean SessionError
# ======================================================================
async def test_n3_fork_failure_closes_fds_and_raises(env, monkeypatch):
    store = _mk_store(env)
    try:
        mgr = SessionManager(store)
        fds_before = len(os.listdir("/proc/self/fd"))

        def boom():
            raise OSError(errno.EAGAIN, "resource temporarily unavailable")

        monkeypatch.setattr(os, "fork", boom)
        with pytest.raises(SessionError, match="fork failed"):
            mgr.open(command="sleep 5")
        assert len(os.listdir("/proc/self/fd")) == fds_before
    finally:
        store.close()


# ======================================================================
# N4 — revocation containment reaches in-flight sync execs
# ======================================================================
async def test_n4_sync_exec_containment_kills_registered_process(env):
    store = _mk_store(env)
    runtime = Runtime(Config(), store)
    try:
        proc = subprocess.Popen(
            ["sleep", "30"], start_new_session=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        reg = runtime.register_sync_exec("key-x")
        reg.attach(proc.pid)
        killed = runtime._kill_sync_execs_for("key-x")
        assert killed == 1
        proc.wait(timeout=5)
        assert proc.returncode == -signal.SIGKILL
        reg.release()
        assert runtime._sync_execs == set()
        # a second sweep must not resurrect a released registration
        assert runtime._kill_sync_execs_for("key-x") == 0
    finally:
        store.close()


async def test_n4_unproven_identity_is_not_signalled(env):
    store = _mk_store(env)
    runtime = Runtime(Config(), store)
    try:
        proc = subprocess.Popen(
            ["sleep", "30"], start_new_session=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        reg = runtime.register_sync_exec("key-y")
        reg.attach(proc.pid)
        reg.pid_start = (reg.pid_start or 0) + 12345  # identity mismatch
        assert runtime._kill_sync_execs_for("key-y") == 0
        proc.kill()
        proc.wait(timeout=5)
        reg.release()
    finally:
        store.close()


# ======================================================================
# N5 — second output-file open failure is a clean JobError
# ======================================================================
async def test_n5_second_open_failure_is_clean_job_error(env, monkeypatch):
    store = _mk_store(env)
    try:
        mgr = JobManager(store)
        real_open = open

        def flaky_open(file, *args, **kwargs):
            if str(file).endswith("/stderr"):
                raise OSError(errno.EMFILE, "too many open files")
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr("builtins.open", flaky_open)
        with pytest.raises(JobError, match="failed to spawn background job"):
            mgr.spawn(command="true", key_id=None)
    finally:
        store.close()


# ======================================================================
# N6 — CLI containment does not clobber final job states
# ======================================================================
def test_n6_containment_skips_finalized_jobs(env):
    from uaeg.containment import terminate_key_processes

    store = _mk_store(env)
    try:
        store.insert_job(
            job_id="job-fin", command="true", cwd=None, pid=999_999,
            key_id="key-c", key_name="C",
        )
        # the server watcher finalized it while containment was reading
        store.update_job("job-fin", "completed", exit_code=0, finished=True)
        res = terminate_key_processes(store, "key-c")
        job = store.get_job("job-fin")
        assert job["status"] == "completed"
        assert job["exit_code"] == 0
        assert res["terminated_jobs"] == 0
    finally:
        store.close()


# ======================================================================
# N7 — PTY termination signals only identity-proven pids
# ======================================================================
async def test_n7_unproven_identity_not_signalled(env):
    store = _mk_store(env)
    try:
        mgr = SessionManager(store)
        info = mgr.open(command="sleep 30", key_id="key-a", key_name="A")
        session = mgr.sessions[info["session_id"]]
        assert session.pid_start is not None
        assert mgr._signal_if_proven(session, signal.SIGHUP) is True
        # identity no longer provable (child exited + reaped, pid recycled)
        session.pid_start += 424_242
        assert mgr._signal_if_proven(session, signal.SIGHUP) is False
        assert mgr._signal_if_proven(session, signal.SIGKILL) is False
        # stamps: None => unprovable => never signalled
        session.pid_start = None
        assert mgr._signal_if_proven(session, signal.SIGKILL) is False
        await mgr.close(info["session_id"])
    finally:
        store.close()


# ======================================================================
# N8 — spawn unwinds for a key revoked mid-request
# ======================================================================
async def test_n8_revoked_key_spawn_unwinds(env):
    store = _mk_store(env)
    try:
        store.create_key(
            key_id="key-r", name="R", prefix="uaeg_xx",
            verifier_hex="00" * 32,
        )
        store.revoke_key("key-r")
        mgr = JobManager(store)
        with pytest.raises(JobError, match="revoked"):
            mgr.spawn(command="sleep 30", key_id="key-r", key_name="R")
        job = store.get_job(
            store.list_jobs(limit=1)[0]["job_id"]
        )
        assert job["status"] == "cancelled"
        assert job["pid"] is not None
        assert _pid_gone(job["pid"]), "unwound spawn left a live process"
    finally:
        store.close()


async def test_n8_synthetic_key_id_still_spawns(env):
    """Unknown key ids are NOT treated as revoked (no key rows are ever
    deleted; revocation sets status) - the historical behavior for
    operator-level/synthetic ids is preserved."""
    store = _mk_store(env)
    try:
        mgr = JobManager(store)
        job = mgr.spawn(command="true", key_id="key-ghost", key_name="G")
        assert job["status"] in ("running", "completed")
    finally:
        store.close()


# ======================================================================
# N9 — JobManager.shutdown awaits cancelled watchers
# ======================================================================
async def test_n9_shutdown_awaits_cancelled_watchers(env):
    store = _mk_store(env)
    try:
        mgr = JobManager(store)
        cleanup_done = asyncio.Event()

        async def slow_watcher():
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                await asyncio.sleep(0.1)  # deterministic cleanup work
                cleanup_done.set()
                raise

        rt = JobRuntime(job_id="job-w", shim_pid=None, pid_start=None)
        rt.task = asyncio.create_task(slow_watcher())
        mgr._runtime["job-w"] = rt
        await asyncio.sleep(0.05)  # the watcher must actually be RUNNING
        await asyncio.wait_for(mgr.shutdown(), timeout=5)
        assert cleanup_done.is_set()
        assert rt.task.done()
    finally:
        store.close()


# ======================================================================
# N10 — the scope capability is probed once and cached
# ======================================================================
async def test_n10_ensure_scope_probe_resolves_once(env, monkeypatch):
    store = _mk_store(env)
    try:
        mgr = JobManager(store)
        calls: list[int] = []

        def fake_probe() -> bool:
            calls.append(1)
            return True

        monkeypatch.setattr(mgr, "_probe_scope_support", fake_probe)
        mgr.ensure_scope_probe()
        mgr.ensure_scope_probe()
        assert len(calls) == 1
    finally:
        store.close()


# ======================================================================
# F1 — non-loopback dashboard binds require a password
# ======================================================================
def test_f1_lan_bind_without_password_refuses():
    cfg = Config()
    cfg.dashboard.bind = "192.168.1.10"
    with pytest.raises(ConfigError, match="allow_lan_no_password"):
        _check_dashboard_public_guard(cfg)


def test_f1_ipv6_lan_bind_without_password_refuses():
    cfg = Config()
    cfg.dashboard.bind = "fd00::5"
    with pytest.raises(ConfigError):
        _check_dashboard_public_guard(cfg)


def test_f1_loopback_bind_exempt():
    for bind in ("127.0.0.1", "::1", "localhost"):
        cfg = Config()
        cfg.dashboard.bind = bind
        _check_dashboard_public_guard(cfg)  # must not raise


def test_f1_lan_bind_opt_in_allowed():
    cfg = Config()
    cfg.dashboard.bind = "192.168.1.10"
    cfg.dashboard.allow_lan_no_password = True
    _check_dashboard_public_guard(cfg)  # must not raise


def test_f1_lan_bind_with_password_allowed(env):
    from uaeg.dashauth import PASSWORD_FILENAME

    (env["data"] / PASSWORD_FILENAME).write_text(
        '{"kdf": "scrypt"}', encoding="utf-8"
    )
    cfg = Config()
    cfg.dashboard.bind = "192.168.1.10"
    _check_dashboard_public_guard(cfg)  # must not raise


def test_f1_config_warning_for_lan_bind():
    cfg = Config()
    cfg.dashboard.bind = "192.168.1.10"
    warnings = cfg.validate()
    assert any("password is REQUIRED" in w for w in warnings)
    cfg.dashboard.allow_lan_no_password = True
    warnings = cfg.validate()
    assert any("LEGACY" in w for w in warnings)


# ======================================================================
# F2 — IPv6 /64 throttle aggregation
# ======================================================================
def test_f2_ipv6_rotation_still_locks_out():
    from uaeg.dashauth import LoginThrottle

    throttle = LoginThrottle(max_failures=5, window_s=300, lockout_s=300)
    # five DIFFERENT addresses inside one /64
    for i in range(4):
        assert throttle.record_failure(f"2001:db8:1:2::{i}") is False
    assert throttle.record_failure("2001:db8:1:2::99") is True  # lockout
    # every other address in the same /64 is locked out too ...
    assert throttle.locked_for("2001:db8:1:2::1234") > 0
    # ... a different /64 is not
    assert throttle.locked_for("2001:db8:1:3::1") == 0
    assert throttle.locked_for("8.8.8.8") == 0


def test_f2_ipv4_still_exact_ip():
    from uaeg.dashauth import LoginThrottle

    throttle = LoginThrottle(max_failures=3, window_s=300, lockout_s=300)
    for _ in range(2):
        throttle.record_failure("10.0.0.9")
    assert throttle.record_failure("10.0.0.9") is True
    assert throttle.locked_for("10.0.0.10") == 0


# ======================================================================
# F3 — Config.save publishes 0600 only
# ======================================================================
def test_f3_save_restricts_permissions_before_publish(env):
    cfg = Config()
    cfg.public_host = "test.local"
    cfg.save(env["config"])
    mode = stat.S_IMODE(os.stat(env["config"]).st_mode)
    assert mode == 0o600
    # no temp file left behind
    leftovers = list(Path(env["config"]).parent.glob("*.tmp"))
    assert leftovers == []


# ======================================================================
# F4 — CIDR 403 responses carry the security headers
# ======================================================================
async def _asgi_call_capture(app, path: str, client_ip: str) -> dict:
    scope = {
        "type": "http", "method": "GET", "path": path,
        "headers": [], "query_string": b"",
        "client": (client_ip, 51234), "server": ("127.0.0.1", 80),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    captured: dict = {}

    async def send(message):
        if message["type"] == "http.response.start":
            captured["status"] = message["status"]
            captured["headers"] = list(message.get("headers") or [])

    await app(scope, receive, send)
    return captured


async def test_f4_cidr_403_carries_security_headers(tmp_path):
    from uaeg.dashboard import build_dashboard_asgi_app

    cfg = Config()
    cfg.network.allowed_dashboard_cidrs = ["127.0.0.0/8"]
    store = Store(tmp_path / "uaeg.db")
    try:
        runtime = Runtime(cfg, store)
        app = build_dashboard_asgi_app(runtime)
        cap = await _asgi_call_capture(app, "/api/overview", "8.8.8.8")
        assert cap["status"] == 403
        names = {n.decode().lower() for n, _ in cap["headers"]}
        for expected in (
            "x-content-type-options",
            "x-frame-options",
            "content-security-policy",
            "referrer-policy",
            "cache-control",
        ):
            assert expected in names, f"403 response missing {expected}"
    finally:
        store.close()
