"""E2E: the soak driver against a REAL UAEG server (closure round).

Exercises the driver's corrected paths over the real MCP protocol and
real TLS: pinned-anchor verification (S1), health sampling with a sample
for EVERY attempt (S2), real per-kind workload counters (S3), the
long-lived shell population (3 active + 2 idle) with DB-only liveness
polls (S5/S6), and a REAL server restart producing reconciliation
evidence - then runs the real evaluator over the real recorded evidence.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from conftest import Server, make_key, write_test_config

import soak_driver
from perf_harness import McpSession
from soak_driver import (
    ServerWatch,
    SoakState,
    Workload,
    evaluate,
    resolve_tls_ca,
    tls_context,
)


@pytest.fixture()
def server(env):
    cfg = write_test_config(env, session_idle_timeout_s=86400)
    mcp_port = json.loads(cfg.read_text())["mcp"]["port"]
    dash_port = json.loads(cfg.read_text())["dashboard"]["port"]
    _, srv_secret = make_key(env)
    srv = Server(env, mcp_port, dash_port)
    srv.secret = srv_secret
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


@pytest.mark.asyncio
async def test_driver_paths_against_real_server(tmp_path, env, server, capsys):
    tmp = tmp_path / "soak"
    tmp.mkdir()
    state_file = tmp / "state.json"

    # ---- S1: the pinned anchor is the server's own generated cert ----
    ca = resolve_tls_ca(SimpleNamespace(tls_ca=None, data_dir=str(env["data"])))
    assert ca is not None and ca.is_file(), (
        "a live install must expose its self-signed certificate as the "
        "driver's default TLS anchor")

    # the secret from the fixture's key (printed once at creation)
    secret = server.secret

    client = httpx.AsyncClient(verify=tls_context(ca), timeout=30)
    sess = McpSession(client, port=server.mcp_port, secret=secret)
    await sess.initialize()

    state = SoakState(state_file)
    wl = Workload(tmp, sess, f"https://127.0.0.1:{server.mcp_port}",
                  tls_context(ca), tmp / "errors.jsonl", state, env["data"])

    # ---- S2: health over VERIFIED TLS; a sample for every attempt ----
    assert await wl.health_once() is True
    assert await wl.health_once() is True
    health = [json.loads(l) for l in (tmp / "health.jsonl").read_text().splitlines()]
    assert [h["status"] for h in health] == [200, 200]
    assert state.data["counts"]["health"] == 2

    # ---- S3: real workload attempts are counted per kind ----
    await wl.mcp_once()
    await wl.job_once()
    await wl.pty_cycle()
    counts = state.data["counts"]
    assert counts["mcp"] == 1 and counts["job"] == 1 and counts["pty"] == 1

    # ---- S5: 3 active + 2 idle long-lived shells on the real PTY
    # subsystem; the registry is persisted (S6) ----
    await wl.long_shell_ensure()
    reg = state.data["long_shells"]
    assert len(reg) == 5
    assert sum(1 for e in reg if e["kind"] == "active") == 3
    assert sum(1 for e in reg if e["kind"] == "idle") == 2
    await wl.long_shell_keepalive()
    # DB-only liveness poll: all five still open -> no events, intact registry
    assert wl.poll_long_shells() == 0
    assert len(state.data["long_shells"]) == 5
    # the registry survives a driver restart (S6)
    wl_reloaded = Workload(tmp, sess, "", None, tmp / "errors.jsonl",
                           SoakState(state_file), env["data"])
    assert len(wl_reloaded.state.data["long_shells"]) == 5

    # ---- a real long-running background job, then a REAL restart ----
    job = await sess.call("shell_exec", {"command": "sleep 300",
                                         "background": True})
    jid = job["job_id"]
    assert jid

    watch = ServerWatch(json.loads(
        (tmp / "health.jsonl").read_text().splitlines()[-1]))
    server.stop()
    down_ts = time.time()
    assert await wl.health_once() is False  # status-0 sample while down
    assert watch.observe(False, down_ts) is None  # episode opens
    server.start()
    assert await wl.health_once() is True
    evt = watch.observe(True, time.time())
    assert evt is not None, "bad->good transition must emit a restart event"

    rec = {
        "ts": soak_driver.utcnow(), "detected": "health-episode-recovery",
        "gap_start": evt["gap_start"], "recovered_at": evt["recovered_at"],
        "down_s": round(evt["recovered_at"] - evt["gap_start"], 1),
        **soak_driver.stale_counts(env["data"], evt["gap_start"]),
    }
    with (tmp / "restarts.jsonl").open("a") as fh:
        fh.write(json.dumps(rec) + "\n")
    # the surviving job keeps a live pid (not stale); the pre-restart idle
    # shell was reconciled to 'interrupted' (not 'open')
    assert rec["stale_running_jobs"] == 0, rec
    assert rec["stale_open_sessions"] == 0, rec

    # the idle shell's death is recorded; the registry prunes it (S6)
    assert wl.poll_long_shells() >= 1
    rows = [json.loads(l) for l in (tmp / "sessions.jsonl").read_text().splitlines()]
    idle_rows = [r for r in rows if r["kind"] == "idle"]
    assert idle_rows and idle_rows[0]["detected"] == "closed"
    remaining = {e["sid"] for e in state.data["long_shells"]}
    assert idle_rows[0]["sid"] not in remaining

    # the still-running job keeps its 'running' row across the restart
    # (reattach by live pid) - query via a FRESH MCP session
    sess2 = McpSession(client, port=server.mcp_port, secret=secret)
    await sess2.initialize()
    st = await sess2.call("job_status", {"job_id": jid})
    assert st.get("status") in ("running", "completed")
    await sess2.call("job_cancel", {"job_id": jid})

    # ---- the real evaluator over the real recorded evidence ----
    state.data["start_epoch"] = time.time() - 1800  # 30 min ago
    state.save()
    args = SimpleNamespace(metrics_dir=str(tmp), state_file=str(state_file),
                           duration_days=0.0001, jobs_cap_bytes=4_294_967_296)
    rc = evaluate(args)
    out = capsys.readouterr().out
    assert rc in (0, 1)
    # the deliberate outage sample feeds the budget (S2/S3 end-to-end)
    assert "error rate above 0.1%" in out
    assert "1 health failures" in out
    # reconciliation evidence was clean; the outage was short
    assert "left unreconciled rows" not in out
    assert "restart recovery exceeded" not in out
    # the active shells also died at the restart - attributed to the
    # restart window, NOT read as "closed while healthy"
    assert "an ACTIVE shell" not in out

    await client.aclose()
