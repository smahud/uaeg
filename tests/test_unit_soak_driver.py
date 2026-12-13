"""Soak driver closure tests (final round, 2026-12-14).

Regression tests for the six soak-driver defects (S1-S6) identified by
the final closure audit, plus the evaluator's plan-§4 completeness
(criteria #4/#5/#6/#7 were claimed but never implemented). Every test
exercises the REAL driver code: real TLS handshakes against a real
local TLS server, real SQLite databases created by the real Store
schema, real transport failures, and the real evaluator over recorded
evidence files. tests/test_e2e_soak_driver.py covers the same paths
against a real UAEG server over the real MCP protocol.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import ssl
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import soak_driver  # noqa: E402
from soak_driver import (  # noqa: E402
    LONG_ACTIVE_COUNT,
    LONG_IDLE_COUNT,
    ServerWatch,
    SoakState,
    Workload,
    evaluate,
    parse_db_ts,
    resolve_tls_ca,
    stale_counts,
    tls_context,
)

HERE = Path(__file__).resolve().parent


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------
def ns(**kw):
    base = dict(base_url="https://127.0.0.1:3902", key_file=None,
                data_dir="/nonexistent", metrics_dir="/tmp/does-not-exist",
                state_file="/tmp/does-not-exist/state.json",
                duration_days=14.0, tls_ca=None,
                jobs_cap_bytes=4_294_967_296, evaluate=False)
    base.update(kw)
    return SimpleNamespace(**base)


def write_state(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def wjsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def ts_minutes_ago(m: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=m)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(
        timespec="milliseconds")


class FakeSession:
    """Records every MCP call; answers like the real tools do."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    async def call(self, name: str, arguments: dict) -> dict:
        self.calls.append((name, arguments))
        if name == "shell_open":
            return {"ok": True, "session_id": f"sid-{len(self.calls)}"}
        if name == "shell_exec":
            return {"ok": True, "background": True, "job_id": "job-1"}
        if name == "shell_input":
            return {"ok": True, "wrote": len(arguments.get("data", ""))}
        return {"ok": True}


# ----------------------------------------------------------------------
# S1: TLS verification is always on; fail closed without an anchor
# ----------------------------------------------------------------------
def test_resolve_tls_ca_fails_closed(tmp_path):
    # no anchor anywhere -> None (the driver must refuse to run)
    args = ns(data_dir=str(tmp_path), tls_ca=None)
    assert resolve_tls_ca(args) is None
    # default anchor: the server's self-signed certificate
    crt = tmp_path / "tls" / "self-signed.crt"
    crt.parent.mkdir(parents=True)
    crt.write_bytes(b"x")
    assert resolve_tls_ca(ns(data_dir=str(tmp_path))) == crt
    # explicit --tls-ca wins; a nonexistent explicit path fails closed
    other = tmp_path / "other.pem"
    other.write_bytes(b"y")
    assert resolve_tls_ca(ns(data_dir=str(tmp_path), tls_ca=str(other))) == other
    assert resolve_tls_ca(ns(data_dir=str(tmp_path),
                             tls_ca=str(tmp_path / "missing.pem"))) is None


def _make_cert(tmp_path: Path, name: str) -> tuple[Path, Path]:
    cert, key = tmp_path / f"{name}.crt", tmp_path / f"{name}.key"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(key), "-out", str(cert), "-days", "2",
         "-subj", "/CN=localhost"],
        check=True, capture_output=True)
    assert cert.is_file() and key.is_file()
    return cert, key


async def _serve_tls(cert: Path, key: Path, port: int, stop: asyncio.Event):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))

    async def handler(reader, writer):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = await reader.read(256)
            if not chunk:
                break
            data += chunk
        body = b'{"status": "ok", "version": "soak-test"}'
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\n".encode()
            + b"Connection: close\r\n\r\n" + body)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handler, "127.0.0.1", port, ssl=ctx)
    async with server:
        await stop.wait()


def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.asyncio
async def test_tls_verification_pinned_anchor(tmp_path):
    """Real TLS handshake: the pinned anchor is accepted, a FOREIGN
    anchor is rejected as a transport failure (S1 + S2 end-to-end)."""
    cert_a, key_a = _make_cert(tmp_path, "a")
    cert_b, _ = _make_cert(tmp_path, "b")
    port = _free_port()
    stop = asyncio.Event()
    server_task = asyncio.ensure_future(_serve_tls(cert_a, key_a, port, stop))
    try:
        await asyncio.sleep(0.3)  # let the listener bind
        state = SoakState(tmp_path / "state.json")
        wl_a = Workload(tmp_path, None, f"https://127.0.0.1:{port}",
                        tls_context(cert_a), tmp_path / "errors.jsonl",
                        state, tmp_path)
        ok = await wl_a.health_once()
        assert ok is True
        sample = json.loads((tmp_path / "health.jsonl").read_text().splitlines()[-1])
        assert sample["status"] == 200

        # wrong anchor: the handshake itself fails -> S2 captures it as a
        # health error and STILL writes the status-0 sample
        wl_b = Workload(tmp_path, None, f"https://127.0.0.1:{port}",
                        tls_context(cert_b), tmp_path / "errors.jsonl",
                        state, tmp_path)
        ok_b = await wl_b.health_once()
        assert ok_b is False
        sample_b = json.loads((tmp_path / "health.jsonl").read_text().splitlines()[-1])
        assert sample_b["status"] == 0
        err = json.loads((tmp_path / "errors.jsonl").read_text().splitlines()[-1])
        assert err["kind"] == "health"
        assert state.data["counts"]["health"] == 2
    finally:
        stop.set()
        server_task.cancel()


# ----------------------------------------------------------------------
# S2: transport failures (connection refused) never lose a sample
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_health_transport_failure_records_sample(tmp_path):
    port = _free_port()  # nothing listens here
    cert, _ = _make_cert(tmp_path, "anchor")
    state = SoakState(tmp_path / "state.json")
    wl = Workload(tmp_path, None, f"https://127.0.0.1:{port}",
                  tls_context(cert), tmp_path / "errors.jsonl", state, tmp_path)
    ok = await wl.health_once()
    assert ok is False
    sample = json.loads((tmp_path / "health.jsonl").read_text().splitlines()[-1])
    assert sample["status"] == 0 and sample["latency_ms"] > 0
    err = json.loads((tmp_path / "errors.jsonl").read_text().splitlines()[-1])
    assert err["kind"] == "health" and "exc" in err
    assert state.data["counts"]["health"] == 1


# ----------------------------------------------------------------------
# S3/S4: error budget uses ATTEMPT counts; driver errors are included
# ----------------------------------------------------------------------
def _budget_fixture(tmp_path, *, health_rows, error_rows, counts,
                     restarts=None, sessions=None, proc=None, store=None,
                     duration_days=14.0, jobs_cap_bytes=4_294_967_296):
    mdir = tmp_path / "metrics"
    mdir.mkdir(exist_ok=True)
    wjsonl(mdir / "health.jsonl", health_rows)
    wjsonl(mdir / "errors.jsonl", error_rows)
    if restarts is not None:
        wjsonl(mdir / "restarts.jsonl", restarts)
    if sessions is not None:
        wjsonl(mdir / "sessions.jsonl", sessions)
    if proc is not None:
        wjsonl(mdir / "process.jsonl", proc)
    if store is not None:
        wjsonl(mdir / "storage.jsonl", store)
    write_state(tmp_path / "state.json", {
        "start_epoch": time.time() - 15 * 86400,
        "counts": counts, "interruptions": []})
    return ns(metrics_dir=str(mdir), state_file=str(tmp_path / "state.json"),
              duration_days=duration_days, jobs_cap_bytes=jobs_cap_bytes)


GOOD_HEALTH = [{"ts": ts_minutes_ago(m), "status": 200, "latency_ms": 5.0}
               for m in range(20)]


def test_error_budget_denominator_uses_attempt_counts(tmp_path, capsys):
    """5000 real attempts with 3 request errors -> 0.06%: within budget.
    The OLD code divided by the health-sample count (20), which would
    have reported 15% for a perfectly healthy soak."""
    counts = {"health": 2000, "mcp": 1500, "job": 1000, "pty": 400,
              "pty_long": 100}
    errors = [{"ts": ts_minutes_ago(1), "kind": k, "exc": "x"} for k in
              ("mcp", "mcp", "job")]
    args = _budget_fixture(tmp_path, health_rows=GOOD_HEALTH, error_rows=errors,
                           counts=counts)
    assert evaluate(args) == 1  # other criteria fail on this tiny fixture
    out = capsys.readouterr().out
    assert "error rate above 0.1%" not in out


def test_error_budget_fails_over_budget(tmp_path, capsys):
    counts = {"health": 2000, "mcp": 1500, "job": 1000, "pty": 400,
              "pty_long": 100}
    errors = [{"ts": ts_minutes_ago(1), "kind": "mcp", "exc": "x"}] * 10
    args = _budget_fixture(tmp_path, health_rows=GOOD_HEALTH, error_rows=errors,
                           counts=counts)
    evaluate(args)
    out = capsys.readouterr().out
    assert "error rate above 0.1%" in out
    assert "10 MCP/driver errors over 5000 recorded attempts" in out


def test_error_budget_counts_driver_errors(tmp_path, capsys):
    """S4: driver-level errors used to be invisible to the evaluator."""
    counts = {"health": 2000, "mcp": 1500, "job": 1000, "pty": 400,
              "pty_long": 100}
    errors = [{"ts": ts_minutes_ago(1), "kind": "driver", "exc": "x"}] * 10
    args = _budget_fixture(tmp_path, health_rows=GOOD_HEALTH, error_rows=errors,
                           counts=counts)
    evaluate(args)
    out = capsys.readouterr().out
    assert "error rate above 0.1%" in out


def test_error_budget_requires_attempt_counts(tmp_path, capsys):
    args = _budget_fixture(tmp_path, health_rows=GOOD_HEALTH, error_rows=[],
                           counts={})
    evaluate(args)
    out = capsys.readouterr().out
    assert "insufficient request-count evidence" in out


def test_status_zero_health_samples_count_as_failures(tmp_path, capsys):
    """S2 pays off: transport failures recorded as status-0 samples feed
    the budget even with no kind=health error lines at all."""
    counts = {"health": 2000, "mcp": 1500, "job": 1000, "pty": 400,
              "pty_long": 100}
    rows = list(GOOD_HEALTH) + [
        {"ts": ts_minutes_ago(0.5), "status": 0, "latency_ms": 3.0}] * 60
    args = _budget_fixture(tmp_path, health_rows=rows, error_rows=[],
                           counts=counts)
    evaluate(args)
    out = capsys.readouterr().out
    assert "error rate above 0.1%" in out
    assert "60 health failures" in out


# ----------------------------------------------------------------------
# gating
# ----------------------------------------------------------------------
def test_evaluator_in_progress_before_full_duration(tmp_path, capsys):
    write_state(tmp_path / "state.json",
                {"start_epoch": time.time() - 5 * 86400, "interruptions": []})
    args = ns(metrics_dir=str(tmp_path), state_file=str(tmp_path / "state.json"),
              duration_days=14.0)
    assert evaluate(args) == 2
    assert "IN PROGRESS" in capsys.readouterr().out


# ----------------------------------------------------------------------
# S2/S4: episode semantics (server down vs driver down)
# ----------------------------------------------------------------------
def _episode_fixture(tmp_path, rows):
    counts = {"health": 5000, "mcp": 100, "job": 10, "pty": 5, "pty_long": 5}
    return _budget_fixture(tmp_path, health_rows=rows, error_rows=[],
                           counts=counts)


def test_short_episode_within_budget(tmp_path, capsys):
    rows = ([
        {"ts": ts_minutes_ago(10), "status": 200, "latency_ms": 5},
        {"ts": ts_minutes_ago(9.9), "status": 0, "latency_ms": 3},
        {"ts": ts_minutes_ago(9.8), "status": 0, "latency_ms": 3},
        {"ts": ts_minutes_ago(9.75), "status": 200, "latency_ms": 5},  # 30s outage
    ] + [{"ts": ts_minutes_ago(m), "status": 200, "latency_ms": 5}
         for m in range(9, 0, -1)])
    args = _episode_fixture(tmp_path, rows)
    evaluate(args)
    out = capsys.readouterr().out
    assert "restart recovery exceeded" not in out
    assert "UNRECOVERED episode" not in out


def test_long_episode_over_budget(tmp_path, capsys):
    rows = ([
        {"ts": ts_minutes_ago(10), "status": 200, "latency_ms": 5},
        {"ts": ts_minutes_ago(9), "status": 0, "latency_ms": 3},
        {"ts": ts_minutes_ago(8), "status": 0, "latency_ms": 3},
        {"ts": ts_minutes_ago(7), "status": 200, "latency_ms": 5},  # 3 min outage
    ] + [{"ts": ts_minutes_ago(m), "status": 200, "latency_ms": 5}
         for m in range(6, 0, -1)])
    args = _episode_fixture(tmp_path, rows)
    evaluate(args)
    assert "restart recovery exceeded the 30s budget" in capsys.readouterr().out


def test_unrecovered_episode_at_end_of_series(tmp_path, capsys):
    rows = ([{"ts": ts_minutes_ago(5), "status": 200, "latency_ms": 5}] +
            [{"ts": ts_minutes_ago(m), "status": 0, "latency_ms": 3}
             for m in range(4, 0, -1)])
    args = _episode_fixture(tmp_path, rows)
    evaluate(args)
    assert "UNRECOVERED episode" in capsys.readouterr().out


def test_driver_gap_is_not_a_server_outage(tmp_path, capsys):
    """A 10-minute DRIVER downtime gap (no samples at all) must never be
    read as a server outage."""
    rows = ([{"ts": ts_minutes_ago(20), "status": 200, "latency_ms": 5}] +
            [{"ts": ts_minutes_ago(m), "status": 200, "latency_ms": 5}
             for m in range(9, 0, -1)])  # 11-minute hole in the middle
    args = _episode_fixture(tmp_path, rows)
    evaluate(args)
    out = capsys.readouterr().out
    assert "restart recovery exceeded" not in out
    assert "UNRECOVERED episode" not in out


def test_server_watch_transition_emits_event():
    watch = ServerWatch({"status": 200, "ts": ts_minutes_ago(5)})
    assert watch.observe(True, time.time()) is None
    before = time.time()
    assert watch.observe(False, before) is None          # episode starts
    evt = watch.observe(True, time.time())                # recovery
    assert evt is not None
    assert evt["gap_start"] == watch.last_ok or evt["gap_start"] < before
    assert watch.observe(True, time.time()) is None       # steady again


# ----------------------------------------------------------------------
# §4.6: restart reconciliation evidence (stale rows)
# ----------------------------------------------------------------------
def _real_db(tmp_path: Path) -> Path:
    from uaeg.db import Store
    db = tmp_path / "uaeg.db"
    store = Store(db)
    store.close()
    return db


def test_stale_counts_against_real_schema(tmp_path):
    db = _real_db(tmp_path)
    live = subprocess.Popen(["sleep", "30"])
    try:
        cutoff = time.time() - 60
        con = sqlite3.connect(db)
        # a genuinely-alive job (survived the restart): excluded
        con.execute(
            "INSERT INTO jobs(job_id, key_id, key_name, command, cwd, status,"
            " pid, started_at) VALUES(?,?,?,?,?,?,?,?)",
            ("live", "k", "n", "sleep 300", None, "running", live.pid,
             iso(cutoff - 30)))
        # an unreconciled dead job (pid gone, still 'running')
        con.execute(
            "INSERT INTO jobs(job_id, key_id, key_name, command, cwd, status,"
            " pid, started_at) VALUES(?,?,?,?,?,?,?,?)",
            ("dead", "k", "n", "sleep 300", None, "running", None,
             iso(cutoff - 30)))
        # an old-but-alive session that reconciliation missed
        con.execute(
            "INSERT INTO sessions(session_id, key_id, key_name, command, cwd,"
            " status, pid, created_at) VALUES(?,?,?,?,?,?,?,?)",
            ("s-old", "k", "n", "bash", None, "open", 123, iso(cutoff - 30)))
        # a session opened AFTER the restart: excluded
        con.execute(
            "INSERT INTO sessions(session_id, key_id, key_name, command, cwd,"
            " status, pid, created_at) VALUES(?,?,?,?,?,?,?,?)",
            ("s-new", "k", "n", "bash", None, "open", 124, iso(cutoff + 30)))
        con.commit()
        con.close()
        got = stale_counts(tmp_path, cutoff)
        assert got["stale_running_jobs"] == 1  # only 'dead'
        assert got["stale_open_sessions"] == 1  # only 's-old'
    finally:
        live.terminate()
        live.wait()


def test_reconciliation_failure_fails_the_evaluator(tmp_path, capsys):
    counts = {"health": 5000, "mcp": 100, "job": 10, "pty": 5, "pty_long": 5}
    restarts = [{"ts": ts_minutes_ago(60), "detected": "health-episode-recovery",
                 "gap_start": time.time() - 3700, "recovered_at": time.time() - 3600,
                 "stale_running_jobs": 1, "stale_open_sessions": 2}]
    args = _budget_fixture(tmp_path, health_rows=GOOD_HEALTH, error_rows=[],
                           counts=counts, restarts=restarts)
    evaluate(args)
    out = capsys.readouterr().out
    assert "left unreconciled rows" in out
    assert "stale running jobs=1" in out


def test_no_restart_evidence_fails_the_evaluator(tmp_path, capsys):
    counts = {"health": 5000, "mcp": 100, "job": 10, "pty": 5, "pty_long": 5}
    args = _budget_fixture(tmp_path, health_rows=GOOD_HEALTH, error_rows=[],
                           counts=counts, restarts=[])
    evaluate(args)
    assert "no restart evidence recorded" in capsys.readouterr().out


# ----------------------------------------------------------------------
# §4.7: idle sweep evidence (S5/S6)
# ----------------------------------------------------------------------
def _sweep_fixture(tmp_path, sessions, counts=None):
    counts = counts or {"health": 5000, "mcp": 100, "job": 10, "pty": 5,
                        "pty_long": 5}
    return _budget_fixture(tmp_path, health_rows=GOOD_HEALTH, error_rows=[],
                           counts=counts, sessions=sessions,
                           restarts=[{"ts": ts_minutes_ago(60),
                                      "detected": "x", "gap_start": 0,
                                      "recovered_at": 0,
                                      "stale_running_jobs": 0,
                                      "stale_open_sessions": 0}])


def test_idle_sweep_within_budget_passes(tmp_path, capsys):
    opened = time.time() - 30 * 3600
    closed = opened + 24.5 * 3600
    sessions = [{"ts": ts_minutes_ago(1), "sid": "s1", "kind": "idle",
                 "opened_epoch": opened, "opened_utc": ts_minutes_ago(1790),
                 "closed_at": iso(closed), "detected": "closed"}]
    args = _sweep_fixture(tmp_path, sessions)
    evaluate(args)
    out = capsys.readouterr().out
    assert "was closed only after" not in out
    assert "an ACTIVE shell" not in out


def test_idle_sweep_over_budget_fails(tmp_path, capsys):
    opened = time.time() - 40 * 3600
    closed = opened + 30 * 3600
    sessions = [{"ts": ts_minutes_ago(1), "sid": "s1", "kind": "idle",
                 "opened_epoch": opened, "opened_utc": ts_minutes_ago(2390),
                 "closed_at": iso(closed), "detected": "closed"}]
    args = _sweep_fixture(tmp_path, sessions)
    evaluate(args)
    assert "was closed only after 30.0 h" in capsys.readouterr().out


def test_active_shell_closed_while_healthy_fails(tmp_path, capsys):
    opened = time.time() - 30 * 3600
    sessions = [{"ts": ts_minutes_ago(1), "sid": "s1", "kind": "active",
                 "opened_epoch": opened, "opened_utc": ts_minutes_ago(1790),
                 "closed_at": iso(opened + 25 * 3600), "detected": "closed"}]
    args = _sweep_fixture(tmp_path, sessions)
    evaluate(args)
    assert "an ACTIVE shell" in capsys.readouterr().out


def test_missing_idle_sweep_evidence_fails(tmp_path, capsys):
    args = _sweep_fixture(tmp_path, sessions=[])
    evaluate(args)
    assert "no idle-session closure evidence" in capsys.readouterr().out


# ----------------------------------------------------------------------
# §4.4: job storage caps
# ----------------------------------------------------------------------
def test_job_storage_over_cap_fails(tmp_path, capsys):
    counts = {"health": 5000, "mcp": 100, "job": 10, "pty": 5, "pty_long": 5}
    store_rows = [
        {"ts": ts_minutes_ago(m), "db_bytes": 1_000_000,
         "jobs_bytes": 5_000_000_000, "jobs_truncated_markers": 2}
        for m in range(10, 0, -1)]
    args = _budget_fixture(tmp_path, health_rows=GOOD_HEALTH, error_rows=[],
                           counts=counts, store=store_rows,
                           jobs_cap_bytes=4_294_967_296)
    evaluate(args)
    out = capsys.readouterr().out
    assert "job artifact storage exceeded the cap" in out
    assert "5000000000 > 4294967296" in out


def test_truncated_markers_are_evidence_not_failure(tmp_path, capsys):
    counts = {"health": 5000, "mcp": 100, "job": 10, "pty": 5, "pty_long": 5}
    store_rows = [
        {"ts": ts_minutes_ago(m), "db_bytes": 1_000_000,
         "jobs_bytes": 1_000_000, "jobs_truncated_markers": 3}
        for m in range(10, 0, -1)]
    args = _budget_fixture(tmp_path, health_rows=GOOD_HEALTH, error_rows=[],
                           counts=counts, store=store_rows)
    evaluate(args)
    out = capsys.readouterr().out
    assert "job artifact storage exceeded the cap" not in out
    assert ".truncated markers observed: 3" in out


# ----------------------------------------------------------------------
# S6: long-shell registry lifecycle
# ----------------------------------------------------------------------
def test_poll_long_shells_prunes_and_records(tmp_path):
    db = _real_db(tmp_path)
    cutoff = time.time() - 60
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO sessions(session_id, key_id, key_name, command, cwd,"
        " status, pid, created_at, closed_at) VALUES(?,?,?,?,?,?,?,?,?)",
        ("s-alive", "k", "n", "bash", None, "open", 1, iso(cutoff), None))
    con.execute(
        "INSERT INTO sessions(session_id, key_id, key_name, command, cwd,"
        " status, pid, created_at, closed_at) VALUES(?,?,?,?,?,?,?,?,?)",
        ("s-swept", "k", "n", "bash", None, "closed", 2, iso(cutoff),
         iso(time.time() - 3600)))
    con.execute(
        "INSERT INTO sessions(session_id, key_id, key_name, command, cwd,"
        " status, pid, created_at, closed_at) VALUES(?,?,?,?,?,?,?,?,?)",
        ("s-died", "k", "n", "bash", None, "interrupted", 3, iso(cutoff),
         iso(time.time() - 3500)))
    con.commit()
    con.close()

    state = SoakState(tmp_path / "state.json")
    state.data["long_shells"] = [
        {"sid": "s-alive", "kind": "active", "opened_epoch": cutoff,
         "opened_utc": ts_minutes_ago(1)},
        {"sid": "s-swept", "kind": "idle", "opened_epoch": cutoff,
         "opened_utc": ts_minutes_ago(1)},
        {"sid": "s-died", "kind": "idle", "opened_epoch": cutoff,
         "opened_utc": ts_minutes_ago(1)},
    ]
    wl = Workload(tmp_path, None, "", None, tmp_path / "errors.jsonl",
                  state, tmp_path)
    events = wl.poll_long_shells()
    assert events == 2
    # registry: the dead ids are GONE, the live one stays (S6)
    assert [e["sid"] for e in state.data["long_shells"]] == ["s-alive"]
    # the pruned registry survives a SoakState reload (driver restart)
    reloaded = SoakState(tmp_path / "state.json")
    assert [e["sid"] for e in reloaded.data["long_shells"]] == ["s-alive"]
    rows = [json.loads(l) for l in
            (tmp_path / "sessions.jsonl").read_text().splitlines()]
    by_sid = {r["sid"]: r for r in rows}
    assert by_sid["s-swept"]["detected"] == "closed"
    assert by_sid["s-swept"]["kind"] == "idle"
    assert by_sid["s-died"]["detected"] == "interrupted"
    assert parse_db_ts(by_sid["s-swept"]["closed_at"]) > 0


# ----------------------------------------------------------------------
# loop fidelity: the long-job cancel must not block the driver loop
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_long_job_cancel_is_scheduled_not_inline(tmp_path, monkeypatch):
    monkeypatch.setattr(soak_driver, "CANCEL_DELAY_S", 0.05)
    monkeypatch.setattr(soak_driver.random, "random", lambda: 0.01)  # long branch
    fake = FakeSession()
    state = SoakState(tmp_path / "state.json")
    wl = Workload(tmp_path, fake, "", None, tmp_path / "errors.jsonl",
                  state, tmp_path)
    t0 = time.monotonic()
    await wl.job_once()
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0, (
        f"job_once blocked the loop for {elapsed:.1f}s - an inline sleep "
        "fabricates a health-sample outage")
    assert ("shell_exec", {"command": "sleep 600", "background": True}) in fake.calls
    await asyncio.sleep(0.4)  # let the scheduled cancel fire
    assert ("job_cancel", {"job_id": "job-1"}) in fake.calls
    assert state.data["counts"]["job"] == 1


# ----------------------------------------------------------------------
# S5: the long-lived population matches the plan (3 active + 2 idle)
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_long_shell_population_matches_plan(tmp_path):
    fake = FakeSession()
    state = SoakState(tmp_path / "state.json")
    wl = Workload(tmp_path, fake, "", None, tmp_path / "errors.jsonl",
                  state, tmp_path)
    await wl.long_shell_ensure()
    reg = state.data["long_shells"]
    assert len(reg) == LONG_ACTIVE_COUNT + LONG_IDLE_COUNT
    assert sum(1 for e in reg if e["kind"] == "active") == LONG_ACTIVE_COUNT
    assert sum(1 for e in reg if e["kind"] == "idle") == LONG_IDLE_COUNT
    # quota maintained across a reload: no duplicates after a re-ensure
    wl2 = Workload(tmp_path, fake, "", None, tmp_path / "errors.jsonl",
                   SoakState(tmp_path / "state.json"), tmp_path)
    await wl2.long_shell_ensure()
    assert len(SoakState(tmp_path / "state.json").data["long_shells"]) == 5


@pytest.mark.asyncio
async def test_keepalive_touches_only_active_shells(tmp_path):
    fake = FakeSession()
    state = SoakState(tmp_path / "state.json")
    state.data["long_shells"] = [
        {"sid": "act-1", "kind": "active", "opened_epoch": 1, "opened_utc": "x"},
        {"sid": "idl-1", "kind": "idle", "opened_epoch": 1, "opened_utc": "x"},
    ]
    wl = Workload(tmp_path, fake, "", None, tmp_path / "errors.jsonl",
                  state, tmp_path)
    await wl.long_shell_keepalive()
    touched = [a.get("session_id") for n, a in fake.calls if n == "shell_input"]
    assert touched == ["act-1"], "idle shells must never receive client input"


# ----------------------------------------------------------------------
# full PASS path over a complete, genuine-looking evidence set
# ----------------------------------------------------------------------
def test_evaluator_pass_on_complete_evidence(tmp_path, capsys):
    counts = {"health": 20000, "mcp": 84000, "job": 2800, "pty": 560,
              "pty_long": 700}
    # 15 days of samples so day-1 RSS coverage and the final-72h fd window
    # are both genuinely populated (5-min process/storage, 10-min health)
    proc_rows = [
        {"ts": ts_minutes_ago(m), "pid": 4242,
         "rss_kb": 48000, "fds": 40, "children": 2}
        for m in range(21600, 0, -150)]
    store_rows = [
        {"ts": ts_minutes_ago(m), "db_bytes": 2_000_000, "wal_bytes": 0,
         "jobs_bytes": 1_000_000, "jobs_truncated_markers": 0,
         "disk_free_kb": 999999, "audit_rows": 1000, "active_jobs": 0,
         "open_sessions": 5}
        for m in range(21600, 0, -150)]
    health_rows = [
        {"ts": ts_minutes_ago(m), "status": 200, "latency_ms": 4.0}
        for m in range(21600, 0, -10)]
    restarts = [
        {"ts": ts_minutes_ago(m), "detected": "health-episode-recovery",
         "gap_start": time.time() - m * 60, "recovered_at": time.time() - m * 60 + 8,
         "stale_running_jobs": 0, "stale_open_sessions": 0}
        for m in (600, 300, 60)]
    opened = time.time() - 26 * 3600
    sessions = [
        {"ts": ts_minutes_ago(60), "sid": f"idle-{i}", "kind": "idle",
         "opened_epoch": opened, "opened_utc": ts_minutes_ago(1560),
         "closed_at": iso(opened + 25 * 3600 - 600), "detected": "closed"}
        for i in range(3)]
    mdir = tmp_path / "metrics"
    mdir.mkdir()
    wjsonl(mdir / "process.jsonl", proc_rows)
    wjsonl(mdir / "storage.jsonl", store_rows)
    wjsonl(mdir / "health.jsonl", health_rows)
    wjsonl(mdir / "errors.jsonl", [])
    wjsonl(mdir / "restarts.jsonl", restarts)
    wjsonl(mdir / "sessions.jsonl", sessions)
    write_state(tmp_path / "state.json", {
        "start_epoch": time.time() - 15 * 86400, "counts": counts,
        "interruptions": [{"ended_utc": ts_minutes_ago(700),
                           "gap_seconds": 120}]})
    args = ns(metrics_dir=str(mdir), state_file=str(tmp_path / "state.json"),
              duration_days=14.0)
    assert evaluate(args) == 0, capsys.readouterr().out
    assert "RESULT: PASS" in capsys.readouterr().out
