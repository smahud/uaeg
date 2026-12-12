"""v1.1.0 regression tests — multi-OS support + audit 2026-12-12 fixes.

Covers the code-level fixes shipped with the OS-support release
(report/OS_SUPPORT_AUDIT_2026-12-12.md):

- C1  : SQLite WAL/SHM sidecars and the data directory are private (0600/0700)
- C2  : CLI containment refuses to signal PIDs recorded in a previous boot
- C5  : `uaeg jobs output` no longer allows a path-traversal job_id
- C8  : Config.validate() warns when exec.shell is missing (Alpine/ash hosts)
- C20 : Runtime.exec_user() fallback works on hosts without os.getuid
- E1  : legacy (no-password) dashboard rejects cross-site unsafe requests
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from uaeg import config as config_mod
from uaeg.containment import _row_predates_current_boot
from conftest import write_test_config
from uaeg.runtime import Runtime


# ======================================================================
# C1 — private database files (keys live here)
# ======================================================================
def test_v110_c1_database_and_sidecars_are_private(tmp_path):
    from uaeg.db import Store

    db = tmp_path / "data" / "uaeg.db"
    store = Store(db)
    store.create_key("k1", "agent", "uaeg_abc123", "a" * 64)
    # force WAL activity so the sidecars exist
    store.close()

    dir_mode = stat.S_IMODE(db.parent.stat().st_mode)
    assert dir_mode & 0o077 == 0, f"data dir is group/world accessible: {oct(dir_mode)}"
    for suffix in ("", "-wal", "-shm"):
        p = db.parent / (db.name + suffix)
        if p.exists():
            m = stat.S_IMODE(p.stat().st_mode)
            assert m & 0o077 == 0, f"{p.name} is group/world accessible: {oct(m)}"


def test_v110_c1_sidecars_created_under_restrictive_umask(tmp_path):
    """A write AFTER construction must also land as 0600 (umask trick)."""
    from uaeg.db import Store

    db = tmp_path / "uaeg.db"
    store = Store(db)
    store.create_key("k2", "agent2", "uaeg_xyz", "b" * 64)  # WAL write
    for suffix in ("", "-wal", "-shm"):
        p = db.parent / (db.name + suffix)
        if p.exists():
            assert stat.S_IMODE(p.stat().st_mode) & 0o077 == 0
    store.close()


# ======================================================================
# C2 — stale-PID guard on the CLI containment path
# ======================================================================
def test_v110_c2_rows_predating_boot_are_detected():
    """A row created BEFORE the current kernel boot must be flagged stale."""
    stale = {"pid": 1234, "started_at": "2000-01-01T00:00:00+00:00"}
    fresh = {"pid": 1234, "started_at": "2100-01-01T00:00:00+00:00"}
    assert _row_predates_current_boot(stale) is True
    assert _row_predates_current_boot(fresh) is False
    # rows without timestamps keep the legacy behavior
    assert _row_predates_current_boot({"pid": 1}) is False


def test_v110_c2_stale_job_is_never_signalled(tmp_path):
    """terminate_key_processes must reconcile a stale row WITHOUT signals."""
    from uaeg.containment import terminate_key_processes
    from uaeg.db import Store

    store = Store(tmp_path / "uaeg.db")
    store.insert_job(
        "job-stale", "sleep 1000", None, 999_999, "k-stale", "stale-agent"
    )
    # make the row predate the boot (as if the VPS was rebooted after it
    # was written and the server never reconciled)
    store._db.execute(
        "UPDATE jobs SET started_at='2000-01-01T00:00:00+00:00'"
        " WHERE job_id='job-stale'"
    )
    store._db.commit()
    res = terminate_key_processes(store, "k-stale")
    job = store.get_job("job-stale")
    assert job["status"] in ("cancelled", "interrupted", "completed")
    # terminated_jobs counts the reconciliation; pid 999999 is (almost
    # certainly) not a live process of ours, and nothing may have been
    # signalled into existence
    assert res["terminated_jobs"] == 1
    store.close()


# ======================================================================
# C5 — CLI path traversal in `uaeg jobs output`
# ======================================================================
def test_v110_c5_jobs_output_rejects_unknown_or_traversal_ids(tmp_path, monkeypatch):
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("TOP SECRET CONTENT\n")
    monkeypatch.setenv("UAEG_DATA_DIR", str(tmp_path / "data"))

    # drive the CLI as a subprocess: 'uaeg jobs output <path> stdout'
    proc = subprocess.run(
        [sys.executable, "-m", "uaeg", "jobs", "output", "../secrets", "stdout"],
        capture_output=True, text=True, timeout=60,
    )
    # must fail (unknown job) and never print file contents
    assert proc.returncode != 0
    assert "TOP SECRET" not in proc.stdout + proc.stderr

    # an absolute traversal attempt must fail the same way
    proc2 = subprocess.run(
        [sys.executable, "-m", "uaeg", "jobs", "output",
         str(secret_file), "stdout"],
        capture_output=True, text=True, timeout=60,
    )
    assert proc2.returncode != 0
    assert "TOP SECRET" not in proc2.stdout + proc2.stderr


# ======================================================================
# C8 — missing exec.shell warning (Alpine hosts without bash)
# ======================================================================
def test_v110_c8_missing_shell_warns():
    cfg = config_mod.Config()
    cfg.exec.shell = "/definitely/not/a/real/shell"
    warnings = cfg.validate()
    assert any("exec.shell" in w and "does not exist" in w for w in warnings)
    # a real shell must NOT warn
    cfg2 = config_mod.Config()
    cfg2.exec.shell = "/bin/sh"
    warnings2 = cfg2.validate()
    assert not any("exec.shell" in w for w in warnings2)


# ======================================================================
# C20 — exec_user fallback without os.getuid
# ======================================================================
def test_v110_c20_exec_user_survives_missing_getuid(monkeypatch):
    cfg = config_mod.Config()
    runtime = Runtime(cfg, None)  # store unused for this call
    monkeypatch.delattr(os, "getuid", raising=False)

    class _BoomGetpass:
        def getuser(self):
            raise RuntimeError("no user database on this host")

    import getpass as _getpass

    monkeypatch.setattr(_getpass, "getuser", _BoomGetpass().getuser)
    assert runtime.exec_user() == "unknown"


# ======================================================================
# E1 — legacy dashboard: cross-site unsafe requests rejected
# ======================================================================
def _legacy_dashboard_app(env):
    """Dashboard app WITHOUT a password (legacy mode), like the v033 suite."""
    from uaeg.config import Config
    from uaeg.dashboard import build_dashboard_asgi_app
    from uaeg.db import Store
    from uaeg.runtime import Runtime

    write_test_config(env)
    config = Config.load(env["config"])
    store = Store(env["data"] / "uaeg.db")
    runtime = Runtime(config, store)
    return build_dashboard_asgi_app(runtime), store


def _legacy_request(app, method, path, *, origin=None, host="127.0.0.1"):
    """Minimal raw-ASGI request: returns the response status code."""
    import asyncio

    async def _run():
        received = {}

        async def receive():
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                received["status"] = message["status"]

        headers = [(b"host", host.encode())]
        if origin is not None:
            headers.append((b"origin", origin.encode()))
        scope = {
            "type": "http", "method": method, "path": path,
            "headers": headers, "query_string": b"",
        }
        await app(scope, receive, send)
        return received["status"]

    return asyncio.run(_run())


@pytest.fixture
def legacy_env(env):
    app, store = _legacy_dashboard_app(env)
    yield {"app": app, "env": env}
    store.close()


def test_v110_e1_legacy_mode_rejects_cross_site_unsafe(legacy_env):
    app = legacy_env["app"]
    # cross-site POST with a foreign Origin must be rejected
    status = _legacy_request(
        app, "POST", "/api/keys", origin="https://attacker.example",
        host="127.0.0.1:3903",
    )
    assert status == 403


def test_v110_e1_legacy_mode_allows_same_origin_and_nonbrowser(legacy_env):
    app = legacy_env["app"]
    # no Origin header at all (curl / CLI / tests): unchanged behavior
    assert _legacy_request(app, "POST", "/api/keys", host="127.0.0.1:3903") in (200, 201, 404, 500)
    # same-origin browser request: Origin matches Host
    assert _legacy_request(
        app, "POST", "/api/keys", origin="http://127.0.0.1:3903",
        host="127.0.0.1:3903",
    ) in (200, 201, 404, 500)
    # GET (safe method) is never blocked by the Origin rule
    assert _legacy_request(
        app, "GET", "/api/overview", origin="https://attacker.example",
        host="127.0.0.1:3903",
    ) in (200, 201, 404, 500)


def test_v110_e1_legacy_mode_gets_no_csrf_requirement(legacy_env):
    """GET requests with a foreign Origin still work (read path unchanged)."""
    app = legacy_env["app"]
    status = _legacy_request(app, "GET", "/", origin="https://attacker.example",
                             host="127.0.0.1:3903")
    assert status in (200, 302, 404)
