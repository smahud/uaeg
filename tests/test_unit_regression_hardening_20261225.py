"""Regression tests for the 2026-12-25 production-hardening audit.

Every test reproduces a defect that existed in v1.1.6; each one fails
against that release.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sqlite3
import threading
import time

import httpx
import pytest

from conftest import make_key, write_test_config
from uaeg import auth, containment, dashauth, netinfo, paths, security, tlsutil
from uaeg.config import Config, ConfigError
from uaeg.dashboard import build_dashboard_asgi_app
from uaeg.db import MAX_STORED_COMMAND_CHARS, Store
from uaeg.executor import pty as pty_mod
from uaeg.executor.jobs import JobError, JobManager
from uaeg.executor.pty import SessionError, SessionManager
from uaeg.executor.runner import run_command
from uaeg.executor.textpage import decode_page
from uaeg.runtime import Runtime


@pytest.fixture()
def store(env):
    s = Store(paths.database_path())
    yield s
    s.close()


@pytest.fixture()
def runtime(env, store):
    write_test_config(env)
    return Runtime(Config.load(), store)


def _client(runtime, base_url="http://localhost"):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_dashboard_asgi_app(runtime)),
        base_url=base_url,
    )


# ----------------------------------------------------------------------
# redaction
# ----------------------------------------------------------------------
def test_redaction_masks_private_key_without_end_line():
    """Previews are cut to 2 KiB, so the END line is usually missing."""
    body = "MIIEsecretkeymaterial\n" * 200
    text = f"ls ok\n-----BEGIN RSA PRIVATE KEY-----\n{body}"
    out = security.redact_secrets(text[:2048])
    assert "MIIE" not in out and out.startswith("ls ok")


def test_redaction_is_linear_on_long_hyphenated_text():
    started = time.monotonic()
    security.redact_secrets("ab-" * 60_000)
    assert time.monotonic() - started < 3  # was minutes


def test_redaction_still_masks_url_passwords():
    out = security.redact_secrets("git clone https://bob:hunter22@example.com/x")
    assert "hunter22" not in out and "https://bob:" in out


# ----------------------------------------------------------------------
# TLS / auth / config
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("host", "covered"),
    [
        ("gw.example.com", True),
        ("GW.Example.com", True),
        ("example.com", False),
        ("a.b.example.com", False),
        ("gw.example.org", False),
    ],
)
def test_wildcard_san(host, covered):
    summary = {"san": ["DNS:*.example.com"]}
    assert tlsutil.certificate_covers_host(summary, host) is covered


def test_wildcard_san_never_covers_a_whole_tld():
    assert not tlsutil.certificate_covers_host({"san": ["DNS:*.com"]}, "example.com")


def test_candidate_tokens_are_bounded():
    query = "&".join(f"key=k{i}" for i in range(5000))
    tokens = auth.candidate_tokens({"authorization": "Bearer real"}, query)
    assert tokens[0] == "real"
    assert len(tokens) == auth.MAX_CANDIDATE_TOKENS


@pytest.mark.parametrize("bind", ["0.0.0.0", "", "::0", "0", "0:0:0:0:0:0:0:0"])
def test_every_wildcard_spelling_needs_the_public_opt_in(bind):
    cfg = Config()
    cfg.dashboard.bind = bind
    with pytest.raises(ConfigError, match="explicit opt-in"):
        cfg.validate()


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("dashboard", "allow_public", "false"),
        ("dashboard", "bind", None),
        ("exec", "max_sessions", "16"),
        ("exec", "pty_buffer_bytes", 262144.5),
        ("exec", "restricted_paths", "/etc"),
        ("exec", "default_timeout_s", True),
        ("tls", "cert", 5),
    ],
)
def test_mistyped_config_values_are_config_errors(section, field, value):
    cfg = Config()
    setattr(getattr(cfg, section), field, value)
    with pytest.raises(ConfigError, match=f"{section}.{field}"):
        cfg.validate()


def test_unreadable_config_is_a_config_error(env):
    env["config"].write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ConfigError, match="cannot be read"):
        Config.load()


# ----------------------------------------------------------------------
# database
# ----------------------------------------------------------------------
def test_failed_write_is_rolled_back(store):
    """A failed commit must not be persisted by the next successful one."""

    class FailingCommit:
        def __init__(self, db):
            self._db = db

        def __getattr__(self, name):
            return getattr(self._db, name)

        def commit(self):
            raise sqlite3.OperationalError("disk I/O error")

    real = store._db
    store._db = FailingCommit(real)
    try:
        with pytest.raises(sqlite3.OperationalError):
            store.insert_job("ghost", "true", None, 1, None, None)
    finally:
        store._db = real
    assert not real.in_transaction
    store.add_log(None, None, "t", "ok")
    assert store.get_job("ghost") is None


def test_stored_commands_are_bounded_after_redaction(store):
    secret = "https://u:supersecret@h/"
    command = "x " * ((MAX_STORED_COMMAND_CHARS - 20) // 2) + secret + "y " * 50_000
    store.insert_job("j", command, None, 1, None, None)
    saved = store.get_job("j")["command"]
    assert len(saved) < MAX_STORED_COMMAND_CHARS + 100
    assert "supersec" not in saved and "truncated by UAEG" in saved


def test_job_list_filters_by_owner_before_the_limit(store):
    store.insert_job("mine", "true", None, 1, "A", "a")
    time.sleep(0.005)
    for i in range(5):
        store.insert_job(f"other{i}", "true", None, 1, "B", "b")
    jobs = JobManager(store).list(limit=3, owner_key_id="A")
    assert [j["job_id"] for j in jobs] == ["mine"]


# ----------------------------------------------------------------------
# output paging
# ----------------------------------------------------------------------
@pytest.mark.parametrize("limit", [1, 2, 3, 4, 5, 7])
def test_paging_never_corrupts_multibyte_text(limit):
    raw = "aé€😀z".encode()
    text, offset = "", 0
    while offset < len(raw):
        page = raw[offset : offset + limit]
        chunk, used = decode_page(page, limit, offset + len(page) < len(raw))
        assert used > 0, "the cursor must always advance"
        text, offset = text + chunk, offset + used
    if limit >= 4:
        assert text == "aé€😀z"


def test_paging_holds_partial_char_only_while_more_can_arrive():
    assert decode_page(b"ab\xe2\x82", 100, True) == ("ab", 2)
    assert decode_page(b"ab\xe2\x82", 100, False) == ("ab\ufffd", 4)
    assert decode_page(b"\x80\x80\x80\x80", 100, True)[1] == 4  # binary data


async def test_pty_output_split_inside_a_character(store):
    session = pty_mod.TerminalSession("s", -1, 0, "c", None, 4096)
    session.feed("é".encode()[:1])
    data, seq, _ = session.read_since(0)
    assert (data, seq) == ("", 0)
    session.feed("é".encode()[1:])
    assert session.read_since(seq)[0] == "é"


# ----------------------------------------------------------------------
# execution
# ----------------------------------------------------------------------
async def test_sigpipe_is_default_in_jobs_and_sessions(store):
    probe = "grep SigIgn /proc/self/status"
    jobs, sessions = JobManager(store), SessionManager(store)
    job = jobs.spawn(probe)
    await jobs.wait(job["job_id"], 10)
    assert jobs.output(job["job_id"])["data"].split()[1] == "0" * 16
    sid = sessions.open(probe)["session_id"]
    for _ in range(50):
        out = sessions.output(sid)
        if not out["alive"]:
            break
        await asyncio.sleep(0.1)
    assert out["data"].split()[1] == "0" * 16
    await sessions.shutdown()
    await jobs.shutdown()


async def test_nul_byte_is_a_clean_error_without_debris(store):
    jobs = JobManager(store)
    with pytest.raises(JobError):
        jobs.spawn("a\0b")
    assert not list(paths.jobs_dir().iterdir())
    result = await run_command("a\0b")
    assert result.exit_code is None and "failed to start" in result.error


async def test_daemonized_child_keeps_running_and_releases_descriptors(tmp_path):
    """`cmd &` holding the pipes used to stall for good once they filled."""
    done = tmp_path / "done"
    before = len(os.listdir("/proc/self/fd"))
    result = await run_command(
        f"(sleep 5.5; head -c 1000000 /dev/zero; touch {done}) & echo started",
        timeout_s=30,
    )
    assert not result.timed_out and result.exit_code == 0
    assert result.duration_ms < 6500, "must not wait for the daemon itself"
    assert result.stdout == "started\n" and not result.stdout_truncated
    for _ in range(50):
        if done.exists():
            break
        await asyncio.sleep(0.1)
    assert done.exists(), "the daemon blocked on a pipe nobody reads"
    await asyncio.sleep(0.3)
    assert len(os.listdir("/proc/self/fd")) <= before


async def test_final_drain_is_bounded(store, monkeypatch):
    """A surviving writer must not trap the drain loop on the event loop."""
    manager = SessionManager(store)
    session = pty_mod.TerminalSession("s", 99, 0, "c", None, 4096)
    monkeypatch.setattr(manager, "_mark_exited", lambda s: None)
    monkeypatch.setattr(pty_mod.os, "read", lambda fd, n: b"x" * n)
    worker = threading.Thread(
        target=manager._drain_and_close, args=(session,), daemon=True
    )
    worker.start()
    worker.join(5)
    stuck = worker.is_alive()
    monkeypatch.undo()
    assert not stuck


async def test_close_arms_expiry_timer_on_the_loop_thread(store, monkeypatch):
    manager = SessionManager(store)
    sid = manager.open("sleep 30")["session_id"]
    loop, threads = asyncio.get_running_loop(), []
    original = loop.call_later

    def spy(delay, callback, *args, **kw):
        if delay == pty_mod._EXITED_GRACE_S:
            threads.append(threading.current_thread())
        return original(delay, callback, *args, **kw)

    monkeypatch.setattr(loop, "call_later", spy)
    await manager.close(sid)
    await asyncio.sleep(0.05)
    assert threads == [threading.main_thread()]


async def test_input_delivered_despite_database_error(store, monkeypatch):
    """Reporting failure for delivered input makes agents run it twice."""
    manager = SessionManager(store)
    sid = manager.open()["session_id"]

    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as m:
        m.setattr(store, "update_session", boom)
        assert manager.input(sid, "true", add_newline=True)["ok"] is True
    await manager.shutdown()


async def test_session_open_refused_for_key_revoked_meanwhile(env, store):
    key_id, _ = make_key(env)
    store.revoke_key(key_id)
    manager = SessionManager(store)
    with pytest.raises(SessionError, match="revoked"):
        manager.open("sleep 30", key_id=key_id)
    assert store.open_sessions() == []
    await manager.shutdown()


async def test_retention_spares_a_job_spawned_during_the_pass(store):
    jobs = JobManager(store, max_total_bytes=1)
    fresh = paths.jobs_dir() / "job-just-spawned"
    fresh.mkdir(parents=True)
    (fresh / "stdout").write_bytes(b"x" * 1000)
    jobs.cleanup_job_artifacts()
    assert (fresh / "stdout").exists()


# ----------------------------------------------------------------------
# revocation from the CLI process
# ----------------------------------------------------------------------
async def test_cli_revocation_kills_in_flight_sync_command(env, runtime):
    key_id, _ = make_key(env)
    reg = runtime.register_sync_exec(key_id)
    task = asyncio.create_task(run_command("sleep 60", on_spawn=reg.attach))
    for _ in range(100):
        if reg.marker is not None:
            break
        await asyncio.sleep(0.02)
    # A separate Store is all the CLI process shares with the server.
    cli_store = Store(paths.database_path())
    try:
        result = containment.terminate_key_processes(cli_store, key_id)
    finally:
        cli_store.close()
    assert result["terminated_sync_execs"] == 1
    assert (await asyncio.wait_for(task, 10)).exit_code == -signal.SIGKILL
    reg.release()
    assert not reg.marker.exists()


def test_stale_exec_marker_is_never_signalled(env, monkeypatch):
    marker = containment.exec_marker("k-1", os.getpid(), 1)  # wrong start time
    marker.parent.mkdir(parents=True)
    marker.touch()
    monkeypatch.setattr(containment.os, "killpg", lambda *a: pytest.fail("signalled"))
    assert containment._kill_sync_execs("k-1") == 0


# ----------------------------------------------------------------------
# dashboard
# ----------------------------------------------------------------------
async def test_passwordless_dashboard_rejects_dns_rebinding(runtime):
    async with _client(runtime, "http://evil.example:3903") as c:
        resp = await c.post(
            "/api/keys", json={"name": "x"},
            headers={"Origin": "http://evil.example:3903"},
        )
        assert resp.status_code == 403
        assert (await c.get("/api/keys")).status_code == 403
    for host in ("127.0.0.1:3903", "localhost:3903", "[::1]:3903", "192.168.1.9"):
        async with _client(runtime, f"http://{host}") as c:
            assert (await c.get("/api/keys")).status_code == 200, host
    assert runtime.store.list_keys() == []


async def test_saving_permissions_keeps_config_changes_made_on_disk(env, runtime):
    on_disk = Config.load()
    on_disk.exec.max_sessions = 7
    on_disk.save()
    async with _client(runtime) as c:
        resp = await c.post("/api/permissions", json={"restricted_paths": ["/etc"]})
    assert resp.status_code == 200
    saved = Config.load()
    assert saved.exec.max_sessions == 7 and saved.exec.restricted_paths == ["/etc"]


async def test_session_cookie_outlives_the_idle_window(runtime):
    dashauth.save_password(dashauth.hash_password("correct horse battery"))
    async with _client(runtime) as c:
        resp = await c.post("/login", json={"password": "correct horse battery"})
    limit = runtime.config.dashboard.session_absolute_timeout_s
    assert f"Max-Age={limit}" in resp.headers["set-cookie"]


# ----------------------------------------------------------------------
# netinfo / CLI
# ----------------------------------------------------------------------
def test_netinfo_snapshot_from_the_future_is_stale(env):
    netinfo.write_cache(netinfo.NetInfo(detected_at=time.time() + 86_400))
    assert netinfo.read_cache() is None


def test_cli_reports_database_errors_without_traceback(env, capsys):
    from uaeg.cli import main

    paths.database_path().write_bytes(b"this is not a database" * 100)
    assert main(["keys", "list"]) == 1
    assert "error:" in capsys.readouterr().err
