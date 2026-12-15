"""E2E: the soak driver against a REAL UAEG server (closure round 2).

Exercises the driver's corrected paths over the real MCP protocol and
real TLS: pinned-anchor verification (S1), health sampling with a sample
for EVERY attempt (S2), real per-kind workload counters (S3), the
long-lived shell population (3 active + 2 idle) with DB-only liveness
polls (S5/S6), a REAL server restart producing reconciliation evidence,
a restart SHORTER than the health interval detected by identity (F4),
and the real preflight contract (F1/F2: a failed authenticated
preflight exits non-zero and never touches the soak clock) - then runs
the real evaluator over the real recorded evidence.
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
    ServerRestartTracker,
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

    # ---- F4: adopt the live server identity via the restart tracker ----
    tracker = ServerRestartTracker(
        state, tmp / "restarts.jsonl", env["data"],
        json.loads((tmp / "health.jsonl").read_text().splitlines()[-1]))
    ok = await wl.health_once()
    assert ok is True
    assert tracker.observe_health(ok, time.time()) is None  # adopts identity

    # ---- a real long-running background job, then a REAL restart ----
    job = await sess.call("shell_exec", {"command": "sleep 300",
                                         "background": True})
    jid = job["job_id"]
    assert jid

    server.stop()
    down_ts = time.time()
    assert await wl.health_once() is False  # status-0 sample while down
    assert tracker.observe_health(False, down_ts) is None  # episode opens
    server.start()
    assert await wl.health_once() is True
    rec = tracker.observe_health(True, time.time())
    assert rec is not None, "bad->good transition must emit a restart event"
    assert rec["detected"] == "health-episode-recovery"
    assert rec["type"] == "service-restart"
    assert rec["server_before"] != rec["server_after"]
    # the surviving job keeps a live pid (identity proven, not stale); the
    # pre-restart idle shell was reconciled to 'interrupted' (not 'open')
    assert rec["status"] == "ok", rec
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

    # ---- F4: a restart SHORTER than the 10 s health interval ----
    # the server goes down and comes back entirely between two probes:
    # every sampled health check stays HTTP 200, so only the identity
    # change can see it.
    server.stop()
    server.start()
    ok = await wl.health_once()
    assert ok is True, "the quick restart recovered before the next probe"
    quick = tracker.observe_health(ok, time.time())
    assert quick is not None, (
        "a restart between two all-200 probes must still be detected")
    assert quick["detected"] == "identity-change-between-probes"
    assert quick["type"] == "service-restart"
    assert quick["status"] == "ok", quick
    assert quick["stale_running_jobs"] == 0, quick
    assert quick["stale_open_sessions"] == 0, quick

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
    # reconciliation evidence was successful on every recorded restart
    assert "left unreconciled rows" not in out
    assert "reconciliation evidence is UNKNOWN" not in out
    # the outage was short; both restarts recovered immediately
    assert "restart recovery exceeded" not in out
    # the active shells also died at the restarts - attributed to the
    # restart windows, NOT read as "closed while healthy"
    assert "an ACTIVE shell" not in out

    await client.aclose()


@pytest.mark.asyncio
async def test_run_driver_preflight_success_and_failure(tmp_path, env, server):
    """F1/F2 end-to-end against the real server: a passing preflight
    starts the clock and runs the workload; a REJECTED key exits
    non-zero and leaves the previous valid soak state untouched."""

    def driver_args(d: Path, key_file: Path):
        return SimpleNamespace(
            base_url=f"https://127.0.0.1:{server.mcp_port}",
            key_file=str(key_file), data_dir=str(env["data"]),
            metrics_dir=str(d / "m"), state_file=str(d / "state.json"),
            duration_days=0.00002, tls_ca=None,
            jobs_cap_bytes=4_294_967_296, evaluate=False)

    # ---- success: real anchor, real key, real MCP initialize ----
    good = tmp_path / "run-good"
    good.mkdir()
    key = good / "key.txt"
    key.write_text(f"agent secret {server.secret}\n")
    rc = await soak_driver.run_driver(driver_args(good, key))
    assert rc == 0
    st = json.loads((good / "state.json").read_text())
    assert st["start_epoch"], "a successful preflight must start the clock"
    assert st["tls"]["sha256"], "the TLS anchor evidence must be recorded"
    for kind in ("health", "mcp", "job", "pty"):
        assert st["counts"].get(kind, 0) >= 1, \
            f"the {kind} workload must run after a successful preflight"
    assert (good / "m" / "health.jsonl").is_file()
    assert (good / "m" / "days.jsonl").is_file(), \
        "the first loop pass must record a daily doctor snapshot"

    # ---- failure: rejected authentication, existing state untouched ----
    bad = tmp_path / "run-bad"
    bad.mkdir()
    bad_key = bad / "key.txt"
    bad_key.write_text("uaeg_rejected-on-purpose\n")
    pre_state = {"start_epoch": time.time() - 900,
                 "start_utc": soak_driver.utcnow(),
                 "last_seen_epoch": time.time() - 60,
                 "interruptions": [{"ended_utc": soak_driver.utcnow(),
                                    "gap_seconds": 30}],
                 "counts": {"health": 7}}
    (bad / "state.json").write_text(json.dumps(pre_state))
    before = (bad / "state.json").read_text()
    rc = await soak_driver.run_driver(driver_args(bad, bad_key))
    assert rc == 2, "a rejected key must fail the preflight non-zero"
    assert (bad / "state.json").read_text() == before, (
        "a failed preflight must not modify the previous valid soak "
        "timestamp or interruption history")
    assert not (bad / "m" / "health.jsonl").exists(), \
        "no workload may run after a failed preflight"
