"""Soak driver closure tests (round 2, 2026-12-14).

Regression tests for the seven defects (F1-F7) identified by the
independent follow-up audit of PR #3, on top of the original six
closure defects (S1-S6), and for the seven residual findings (A1-A7)
of the 2026-12-15 final production-readiness audit. Every test exercises
the REAL driver code: real TLS handshakes against real local TLS
servers, real SQLite databases created by the real Store schema, real
/proc parsing, real transport failures, and the real evaluator over
recorded evidence files. tests/test_e2e_soak_driver.py covers the same
paths against a real UAEG server over the real MCP protocol.

F1  soak clock starts only after successful preflight
F2  authenticated MCP workload is mandatory (no health-only soaks)
F3  evaluator enforces workload counts, metric coverage, daily doctors,
    and the restart schedule (one restart event proves nothing)
F4  server restarts between health probes are detected (identity)
F5  reconciliation fails closed (unknown is never zero; PID-reuse proof)
F6  /proc stat parsing: PPID index, page size, robustness
F7  RSS measured over the timestamp-defined final 24h window

A1  explained downtime is merged (no double counting) and every gap is
    judged by its UNEXPLAINED residual
A2  restart classification is identity-based; outages are preserved as
    separate events, never counted as restarts
A3  incomplete process identity is UNKNOWN, never fabricated zeros;
    empty-to-valid transitions are never restarts
A4  idle PTY closure evidence covers the full tracked population and
    the persisted registry
A5  doctor snapshots are validated against the real uaeg.doctor/v1
    contract (an empty JSON object is not evidence)
A6  storage samples must carry the mandatory metrics (None != 0)
A7  job reconciliation: missing stamps / unreadable /proc are UNKNOWN,
    never 'dead'
"""

from __future__ import annotations

import asyncio
import builtins
import io
import json
import os
import shutil
import sqlite3
import ssl
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import soak_driver  # noqa: E402
from soak_driver import (  # noqa: E402
    LONG_ACTIVE_COUNT,
    LONG_IDLE_COUNT,
    ServerRestartTracker,
    SoakState,
    Workload,
    evaluate,
    note_restart_during_downtime,
    parse_db_ts,
    parse_stat_fields,
    read_key_file,
    reconcile,
    resolve_tls_ca,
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


def zts(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(
        timespec="milliseconds")


def _ticks(start: float, end: float, step: float) -> list[float]:
    """Tick timestamps [start, end] at `step` - computed as start + k*step
    (never accumulated) so boundary comparisons stay exact."""
    return [start + k * step
            for k in range(int((end - start) / step) + 1)]


def _doctor_doc(generated: float | None = None) -> str:
    """A realistic `uaeg doctor --json` document exactly per the
    production uaeg.doctor/v1 contract (src/uaeg/cli.py cmd_doctor):
    schema, schema_version, checks[] with PASS|FAIL, notes[], summary,
    exit_code. Used for daily-snapshot evidence in fixtures (A5)."""
    names = ("config", "data dir", "database", "service (systemd)",
             "MCP listener", "dashboard listener", "health endpoint",
             "TLS certificate", "execution user", "dashboard auth",
             "exec shell", "disk space")
    doc = {
        "schema": "uaeg.doctor",
        "schema_version": 1,
        "version": "1.1.0",
        "generated_utc": zts(generated if generated is not None
                             else time.time()),
        "host": "soak-staging",
        "checks": [{"name": n, "status": "PASS", "detail": "ok"}
                   for n in names],
        "notes": ["self-signed: hosted MCP clients will NOT trust this "
                  "certificate"],
        "summary": {"pass": len(names), "fail": 0, "warnings": 1},
        "exit_code": 0,
    }
    return json.dumps(doc, indent=2)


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


class ClientSpy(httpx.AsyncClient):
    """F2: proves run_driver closes the HTTP client when MCP
    initialization fails (instead of leaking it or continuing)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.aclose_calls = 0

    async def aclose(self):
        self.aclose_calls += 1
        await super().aclose()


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


async def _serve_mcp_tls(cert: Path, key: Path, port: int,
                         stop: asyncio.Event, reject: bool = False):
    """A minimal TLS MCP endpoint: answers the initialize handshake, the
    initialized notification (202), tools/call, and GET /healthz. With
    reject=True every POST /mcp gets 401 (rejected authentication)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))

    async def handler(reader, writer):
        try:
            while True:
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = await reader.read(256)
                    if not chunk:
                        return
                    data += chunk
                head, _, rest = data.partition(b"\r\n\r\n")
                length = 0
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1])
                while len(rest) < length:
                    chunk = await reader.read(256)
                    if not chunk:
                        return
                    rest += chunk
                first = head.split(b"\r\n", 1)[0]

                def respond(status: bytes, body: bytes,
                            ctype: bytes = b"application/json",
                            extra: bytes = b""):
                    writer.write(
                        b"HTTP/1.1 " + status + b"\r\nContent-Type: "
                        + ctype + b"\r\n" + extra
                        + f"Content-Length: {len(body)}\r\n".encode()
                        + b"\r\n" + body)

                if reject and first.startswith(b"POST /mcp"):
                    respond(b"401 Unauthorized", b'{"error": "auth"}')
                    await writer.drain()
                    writer.close()
                    return
                if first.startswith(b"GET /healthz"):
                    respond(b"200 OK",
                            b'{"status": "ok", "version": "soak-test"}')
                elif b'"notifications/initialized"' in rest:
                    respond(b"202 Accepted", b"")
                elif b'"initialize"' in rest:
                    body = json.dumps({
                        "jsonrpc": "2.0", "id": 1,
                        "result": {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {},
                            "serverInfo": {"name": "soak-fake",
                                           "version": "1"}}}).encode()
                    respond(b"200 OK", body,
                            extra=b"mcp-session-id: fake-sess\r\n")
                else:  # tools/call
                    body = json.dumps({
                        "jsonrpc": "2.0", "id": 2,
                        "result": {"content": [
                            {"type": "text", "text": "{}"}]}}).encode()
                    respond(b"200 OK", body)
                await writer.drain()
        except (ConnectionError, ssl.SSLError):
            pass

    server = await asyncio.start_server(handler, "127.0.0.1", port, ssl=ctx)
    async with server:
        await stop.wait()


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
# F1/F2: preflight - the soak clock starts only after EVERY mandatory
# check succeeds, and an authenticated workload is mandatory
# ----------------------------------------------------------------------
def test_read_key_file_validation(tmp_path):
    secret, err = read_key_file(str(tmp_path / "absent.txt"))
    assert secret is None and "cannot be read" in err
    kf = tmp_path / "key.txt"
    kf.write_text("")
    secret, err = read_key_file(str(kf))
    assert secret is None and "no uaeg_ agent key" in err
    kf.write_text("some preamble\nno token here\n")
    secret, err = read_key_file(str(kf))
    assert secret is None and "no uaeg_ agent key" in err
    kf.write_text("agent key: uaeg_unit-test-secret\n")
    secret, err = read_key_file(str(kf))
    assert secret == "uaeg_unit-test-secret" and err == ""
    assert read_key_file(None)[0] is None


def _fake_subprocess(monkeypatch):
    """unit-test stand-in: `uaeg doctor` answers rc 0; systemctl/pgrep
    answer no-pid so server_identity() stays None in unit tests. Every
    other command (openssl, sleep, ...) delegates to the real run."""
    real_run = subprocess.run

    def fake_run(cmd, **kw):
        if "doctor" in cmd:
            return SimpleNamespace(returncode=0,
                                   stdout='{"summary": {"ok": true}}',
                                   stderr="")
        if cmd and cmd[0] in ("systemctl", "pgrep"):
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        return real_run(cmd, **kw)

    monkeypatch.setattr(soak_driver.subprocess, "run", fake_run)


async def _run_driver(args) -> int:
    return await soak_driver.run_driver(args)


@pytest.mark.asyncio
async def test_preflight_missing_tls_anchor_never_touches_the_clock(tmp_path):
    args = ns(data_dir=str(tmp_path), metrics_dir=str(tmp_path / "m"),
              state_file=str(tmp_path / "state.json"),
              key_file=str(tmp_path / "key.txt"), duration_days=0.00002)
    (tmp_path / "key.txt").write_text("uaeg_some-secret\n")
    rc = await _run_driver(args)
    assert rc == 2
    assert not (tmp_path / "state.json").exists(), \
        "a failed preflight must never create a soak start timestamp"


@pytest.mark.asyncio
async def test_preflight_invalid_tls_anchor_never_touches_the_clock(tmp_path):
    garbage = tmp_path / "garbage.pem"
    garbage.write_bytes(b"definitely not a certificate")
    args = ns(tls_ca=str(garbage), data_dir=str(tmp_path),
              metrics_dir=str(tmp_path / "m"),
              state_file=str(tmp_path / "state.json"),
              key_file=str(tmp_path / "key.txt"), duration_days=0.00002)
    (tmp_path / "key.txt").write_text("uaeg_some-secret\n")
    rc = await _run_driver(args)
    assert rc == 2
    assert not (tmp_path / "state.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("key_content", [
    None,  # missing --key-file entirely
    "file-does-not-exist",
    "",
    "no uaeg_ token in this file\n",
], ids=["no-keyfile-arg", "missing-file", "empty-file", "no-token"])
async def test_preflight_key_problems_are_fatal(tmp_path, key_content):
    cert, _ = _make_cert(tmp_path, "anchor")
    key_file = None
    if key_content == "file-does-not-exist":
        key_file = str(tmp_path / "absent.key")
    elif key_content is not None:
        kf = tmp_path / "key.txt"
        kf.write_text(key_content)
        key_file = str(kf)
    args = ns(tls_ca=str(cert), data_dir=str(tmp_path),
              metrics_dir=str(tmp_path / "m"),
              state_file=str(tmp_path / "state.json"),
              key_file=key_file, duration_days=0.00002)
    rc = await _run_driver(args)
    assert rc == 2, "a health-only soak (session=None) must never start"
    assert not (tmp_path / "state.json").exists()
    assert not (tmp_path / "m" / "health.jsonl").exists()


@pytest.mark.asyncio
async def test_preflight_mcp_failure_closes_client_and_leaves_clock(tmp_path):
    """F2: MCP initialization failure is fatal, the HTTP client is
    closed, and the soak clock is never started."""
    cert, _ = _make_cert(tmp_path, "anchor")
    kf = tmp_path / "key.txt"
    kf.write_text("uaeg_some-secret\n")
    args = ns(tls_ca=str(cert), data_dir=str(tmp_path),
              base_url=f"https://127.0.0.1:{_free_port()}",  # nothing there
              metrics_dir=str(tmp_path / "m"),
              state_file=str(tmp_path / "state.json"),
              key_file=str(kf), duration_days=0.00002)
    spy_holder: list[ClientSpy] = []
    orig = httpx.AsyncClient

    def spy_factory(*a, **kw):
        spy = ClientSpy(*a, **kw)
        spy_holder.append(spy)
        return spy

    import unittest.mock as mock
    with mock.patch.object(httpx, "AsyncClient", spy_factory):
        rc = await _run_driver(args)
    assert rc == 2
    assert not (tmp_path / "state.json").exists()
    assert spy_holder, "the driver must have created an HTTP client"
    assert spy_holder[0].aclose_calls == 1, \
        "the client must be closed when initialization fails"
    assert spy_holder[0].is_closed


@pytest.mark.asyncio
async def test_preflight_rejected_authentication_is_fatal(tmp_path):
    """F2: a live server that REJECTS the key (401) fails the preflight
    with a non-zero exit and an untouched clock."""
    cert, key = _make_cert(tmp_path, "anchor")
    port = _free_port()
    stop = asyncio.Event()
    server_task = asyncio.ensure_future(
        _serve_mcp_tls(cert, key, port, stop, reject=True))
    try:
        await asyncio.sleep(0.3)
        kf = tmp_path / "key.txt"
        kf.write_text("uaeg_rejected-secret\n")
        args = ns(tls_ca=str(cert), data_dir=str(tmp_path),
                  base_url=f"https://127.0.0.1:{port}",
                  metrics_dir=str(tmp_path / "m"),
                  state_file=str(tmp_path / "state.json"),
                  key_file=str(kf), duration_days=0.00002)
        rc = await _run_driver(args)
        assert rc == 2
        assert not (tmp_path / "state.json").exists()
    finally:
        stop.set()
        server_task.cancel()


@pytest.mark.asyncio
async def test_preflight_success_starts_the_clock_exactly_once(
        tmp_path, monkeypatch, capsys):
    """F1 positive control: every preflight check passes -> the clock
    starts exactly once, the workload runs, and evidence is written."""
    _fake_subprocess(monkeypatch)
    cert, key = _make_cert(tmp_path, "anchor")
    port = _free_port()
    stop = asyncio.Event()
    server_task = asyncio.ensure_future(
        _serve_mcp_tls(cert, key, port, stop))
    try:
        await asyncio.sleep(0.3)
        kf = tmp_path / "key.txt"
        kf.write_text("agent secret: uaeg_unit-secret\n")
        mdir = tmp_path / "m"
        args = ns(tls_ca=str(cert), data_dir=str(tmp_path),
                  base_url=f"https://127.0.0.1:{port}",
                  metrics_dir=str(mdir),
                  state_file=str(tmp_path / "state.json"),
                  key_file=str(kf), duration_days=0.00002)
        rc = await _run_driver(args)
        assert rc == 0
        st = json.loads((tmp_path / "state.json").read_text())
        assert abs(st["start_epoch"] - time.time()) < 30
        assert st["tls"]["sha256"] == soak_driver.hashlib.sha256(
            cert.read_bytes()).hexdigest()
        for kind in ("health", "mcp", "job", "pty", "pty_long"):
            assert st["counts"].get(kind, 0) >= 1, \
                f"the {kind} workload must have run after preflight"
        assert (mdir / "health.jsonl").is_file()
        assert (mdir / "days.jsonl").is_file()  # doctor snapshot evidence
        out = capsys.readouterr()
        assert "uaeg_unit-secret" not in out.out + out.err
    finally:
        stop.set()
        server_task.cancel()


@pytest.mark.asyncio
async def test_preflight_success_resumes_existing_soak(tmp_path, monkeypatch):
    """F1: resumability is preserved - an existing start_epoch is never
    reset and the driver gap is recorded as an interruption."""
    _fake_subprocess(monkeypatch)
    cert, key = _make_cert(tmp_path, "anchor")
    port = _free_port()
    stop = asyncio.Event()
    server_task = asyncio.ensure_future(
        _serve_mcp_tls(cert, key, port, stop))
    try:
        await asyncio.sleep(0.3)
        kf = tmp_path / "key.txt"
        kf.write_text("uaeg_unit-secret\n")
        state_path = tmp_path / "state.json"
        original_start = time.time() - 100
        write_state(state_path, {
            "start_epoch": original_start,
            "start_utc": zts(original_start),
            "last_seen_epoch": time.time() - 50,
            "interruptions": [], "counts": {"health": 5}})
        args = ns(tls_ca=str(cert), data_dir=str(tmp_path),
                  base_url=f"https://127.0.0.1:{port}",
                  metrics_dir=str(tmp_path / "m"),
                  state_file=str(state_path),
                  key_file=str(kf),
                  # the resumed soak started 100 s ago; the window must
                  # still have ~4 s left so the loop actually runs
                  duration_days=0.0012)
        rc = await _run_driver(args)
        assert rc == 0
        st = json.loads(state_path.read_text())
        assert st["start_epoch"] == original_start, \
            "a resumed soak must NEVER reset the duration window"
        assert len(st["interruptions"]) == 1
        assert 40 <= st["interruptions"][0]["gap_seconds"] <= 120
        assert st["counts"]["health"] >= 6  # old counter preserved+extended
    finally:
        stop.set()
        server_task.cancel()


@pytest.mark.asyncio
async def test_failed_preflight_does_not_modify_existing_state(tmp_path):
    """F1: a failed resume preflight leaves the previous VALID soak
    state byte-identical (timestamp AND interruption history)."""
    state_path = tmp_path / "state.json"
    good = {"start_epoch": time.time() - 5000,
            "start_utc": zts(time.time() - 5000),
            "last_seen_epoch": time.time() - 60,
            "interruptions": [
                {"ended_utc": zts(time.time() - 3600), "gap_seconds": 90}],
            "counts": {"health": 42}}
    write_state(state_path, good)
    before = state_path.read_text()
    # preflight failure 1: no TLS anchor
    args = ns(data_dir=str(tmp_path), metrics_dir=str(tmp_path / "m"),
              state_file=str(state_path),
              key_file=str(tmp_path / "key.txt"), duration_days=0.00002)
    (tmp_path / "key.txt").write_text("uaeg_some-secret\n")
    assert await _run_driver(args) == 2
    # preflight failure 2: missing key file
    cert, _ = _make_cert(tmp_path, "anchor")
    args2 = ns(tls_ca=str(cert), data_dir=str(tmp_path),
               metrics_dir=str(tmp_path / "m"), state_file=str(state_path),
               key_file=str(tmp_path / "absent.key"), duration_days=0.00002)
    assert await _run_driver(args2) == 2
    assert state_path.read_text() == before, \
        "failed preflight must not modify the previous valid soak state"


@pytest.mark.asyncio
async def test_preflight_never_logs_the_secret(tmp_path, capsys):
    """F2: no preflight error path may leak the authentication secret."""
    cert, _ = _make_cert(tmp_path, "anchor")
    kf = tmp_path / "key.txt"
    kf.write_text("uaeg_TOPSECRETTOKEN123\n")
    args = ns(tls_ca=str(cert), data_dir=str(tmp_path),
              base_url=f"https://127.0.0.1:{_free_port()}",
              metrics_dir=str(tmp_path / "m"),
              state_file=str(tmp_path / "state.json"),
              key_file=str(kf), duration_days=0.00002)
    assert await _run_driver(args) == 2
    out = capsys.readouterr()
    assert "uaeg_TOPSECRETTOKEN123" not in out.out + out.err


# ----------------------------------------------------------------------
# F4: server restarts BETWEEN health probes are detected by identity
# ----------------------------------------------------------------------
def _tracker(tmp_path: Path, prev=None):
    state = SoakState(tmp_path / "state.json")
    if prev is not None:
        state.data["server"] = prev
    tr = ServerRestartTracker(state, tmp_path / "restarts.jsonl",
                               tmp_path, None)
    return state, tr


def _events(tmp_path: Path) -> list[dict]:
    p = tmp_path / "restarts.jsonl"
    if not p.is_file():
        return []
    return [json.loads(l) for l in p.read_text().splitlines()]


def test_identity_pid_change_records_restart_between_probes(
        tmp_path, monkeypatch):
    state, tr = _tracker(tmp_path, prev=[10, 1000, "boot-1"])
    monkeypatch.setattr(soak_driver, "server_identity",
                        lambda: (11, 2000, "boot-1"))
    rec = tr.observe_health(True, time.time())
    assert rec is not None
    assert rec["detected"] == "identity-change-between-probes"
    assert rec["type"] == "service-restart"
    assert rec["server_before"] == [10, 1000, "boot-1"]
    assert rec["server_after"] == [11, 2000, "boot-1"]
    # the new identity is persisted only after the previous one was processed
    assert state.data["server"] == [11, 2000, "boot-1"]
    assert len(_events(tmp_path)) == 1


def test_identity_same_pid_new_start_time_records_restart(
        tmp_path, monkeypatch):
    state, tr = _tracker(tmp_path, prev=[10, 1000, "boot-1"])
    monkeypatch.setattr(soak_driver, "server_identity",
                        lambda: (10, 999, "boot-1"))
    rec = tr.observe_health(True, time.time())
    assert rec is not None
    assert rec["type"] == "service-restart"
    assert state.data["server"] == [10, 999, "boot-1"]


def test_identity_boot_id_change_is_an_os_reboot(tmp_path, monkeypatch):
    state, tr = _tracker(tmp_path, prev=[10, 1000, "boot-1"])
    monkeypatch.setattr(soak_driver, "server_identity",
                        lambda: (11, 2000, "boot-2"))
    rec = tr.observe_health(True, time.time())
    assert rec is not None
    assert rec["type"] == "os-reboot", \
        "an OS reboot must be identified from the boot id, never assumed"


def test_restart_shorter_than_health_interval_is_detected(
        tmp_path, monkeypatch):
    """F4 core case: the server restarted and recovered ENTIRELY between
    two health probes - every sampled check returned HTTP 200, so the
    health series alone can never see it. The identity check must."""
    state, tr = _tracker(tmp_path, prev=[10, 1000, "boot-1"])
    ids = iter([(10, 1000, "boot-1"), (10, 1000, "boot-1"),
                (11, 2000, "boot-1")])
    monkeypatch.setattr(soak_driver, "server_identity", lambda: next(ids))
    t0 = time.time()
    assert tr.observe_health(True, t0) is None       # probe 1: healthy
    assert tr.observe_health(True, t0 + 10) is None  # probe 2: healthy
    # the server restarts AND recovers between probe 2 and probe 3
    rec = tr.observe_health(True, t0 + 20)           # probe 3: healthy too
    assert rec is not None, ("a restart between all-200 probes must still "
                             "produce a restart event")
    assert rec["detected"] == "identity-change-between-probes"
    assert rec["down_s"] <= 2 * soak_driver.HEALTH_INTERVAL_S
    assert rec["type"] == "service-restart"


def test_identity_change_detected_between_metric_samples(
        tmp_path, monkeypatch):
    """Metric samples land every 300 s; the restart below lands between
    two 10 s health probes. The event must be recorded at probe cadence
    (identity is checked on every health probe, not only on metric
    ticks)."""
    state, tr = _tracker(tmp_path, prev=[10, 1000, "boot-1"])
    ids = iter([(10, 1000, "boot-1"), (11, 2000, "boot-1")])
    monkeypatch.setattr(soak_driver, "server_identity", lambda: next(ids))
    t0 = time.time()
    assert tr.observe_health(True, t0) is None
    rec = tr.observe_health(True, t0 + 10)
    assert rec is not None
    assert rec["detected"] == "identity-change-between-probes"


def test_unavailable_server_identity_keeps_previous(tmp_path, monkeypatch):
    """F4: identity None (server pid not determinable) must never fabricate
    a restart nor discard the previous identity."""
    state, tr = _tracker(tmp_path, prev=[10, 1000, "boot-1"])
    monkeypatch.setattr(soak_driver, "server_identity", lambda: None)
    assert tr.observe_health(True, time.time()) is None
    assert state.data["server"] == [10, 1000, "boot-1"]
    assert _events(tmp_path) == []


def test_restart_during_driver_downtime_is_recorded(tmp_path, monkeypatch):
    mdir = tmp_path / "metrics"
    mdir.mkdir()
    wjsonl(mdir / "health.jsonl", [
        {"ts": ts_minutes_ago(3), "status": 200, "latency_ms": 5}])
    state = SoakState(tmp_path / "state.json")
    state.data["server"] = [10, 1000, "boot-1"]
    monkeypatch.setattr(soak_driver, "server_identity",
                        lambda: (11, 2000, "boot-1"))
    rec = note_restart_during_downtime(state, mdir, tmp_path)
    assert rec is not None
    assert rec["detected"] == "identity-change-during-gap"
    assert rec["type"] == "service-restart"
    assert state.data["server"] == [11, 2000, "boot-1"]
    rows = _events_from(mdir)
    assert len(rows) == 1
    assert rows[0]["recovered_at"] >= rec["gap_start"]


def _events_from(mdir: Path) -> list[dict]:
    return [json.loads(l)
            for l in (mdir / "restarts.jsonl").read_text().splitlines()]


def test_downtime_restart_with_bad_tail_defers_to_episode_path(
        tmp_path, monkeypatch):
    """The server was already DOWN when the driver stopped: the recovery
    path records the restart (with this pre-restart identity), so the
    identity must NOT be overwritten here."""
    mdir = tmp_path / "metrics"
    mdir.mkdir()
    wjsonl(mdir / "health.jsonl", [
        {"ts": ts_minutes_ago(3), "status": 0, "latency_ms": 5}])
    state = SoakState(tmp_path / "state.json")
    state.data["server"] = [10, 1000, "boot-1"]
    monkeypatch.setattr(soak_driver, "server_identity",
                        lambda: (11, 2000, "boot-1"))
    assert note_restart_during_downtime(state, mdir, tmp_path) is None
    assert state.data["server"] == [10, 1000, "boot-1"]
    assert not (mdir / "restarts.jsonl").exists()


def test_identity_change_during_episode_recovery_recorded_once(
        tmp_path, monkeypatch):
    """A restart observed as a health EPISODE (probe fails, server
    recovers): the event is recorded once, with identity context."""
    state, tr = _tracker(tmp_path, prev=[10, 1000, "boot-1"])
    ids = iter([(10, 1000, "boot-1"), None, (11, 2000, "boot-1"),
                (11, 2000, "boot-1")])
    monkeypatch.setattr(soak_driver, "server_identity", lambda: next(ids))
    t0 = time.time()
    assert tr.observe_health(True, t0) is None
    assert tr.observe_health(False, t0 + 10) is None   # episode opens
    rec = tr.observe_health(True, t0 + 40)              # recovery
    assert rec is not None
    assert rec["detected"] == "health-episode-recovery"
    assert rec["server_before"] == [10, 1000, "boot-1"]
    assert rec["server_after"] == [11, 2000, "boot-1"]
    assert tr.observe_health(True, t0 + 50) is None    # no double event
    assert len(_events(tmp_path)) == 1


# ----------------------------------------------------------------------
# F5: reconciliation fails closed
# ----------------------------------------------------------------------
def _real_db(tmp_path: Path) -> Path:
    from uaeg.db import Store
    db = tmp_path / "uaeg.db"
    store = Store(db)
    store.close()
    return db


def _insert_job(con, job_id, pid, started_epoch, status="running"):
    con.execute(
        "INSERT INTO jobs(job_id, key_id, key_name, command, cwd, status,"
        " pid, started_at) VALUES(?,?,?,?,?,?,?,?)",
        (job_id, "k", "n", "sleep 300", None, status, pid,
         iso(started_epoch)))


def _stamp_job(data_dir: Path, job_id: str, boot: str, pid_start) -> None:
    d = Path(data_dir) / "jobs" / job_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "boot_id").write_text(boot + "\n", encoding="ascii")
    (d / "pid_start").write_text(f"{pid_start}\n", encoding="ascii")


def _current_boot() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text(
        encoding="ascii").strip()


def test_reconcile_missing_db_is_unknown(tmp_path):
    got = reconcile(tmp_path, time.time() - 60)
    assert got["status"] == "db-unavailable"
    assert got["stale_running_jobs"] is None
    assert got["stale_open_sessions"] is None


def test_reconcile_corrupt_db_is_unknown(tmp_path):
    (tmp_path / "uaeg.db").write_bytes(b"this is not a sqlite database")
    got = reconcile(tmp_path, time.time() - 60)
    assert got["status"] == "db-corrupt"
    assert got["stale_running_jobs"] is None


@pytest.mark.skipif(os.geteuid() == 0,
                    reason="root ignores file permissions")
def test_reconcile_unreadable_db_is_unknown(tmp_path):
    db = _real_db(tmp_path)
    db.chmod(0o000)
    try:
        got = reconcile(tmp_path, time.time() - 60)
        assert got["status"] in ("db-unreadable", "db-corrupt",
                                 "query-failed")
        assert got["stale_running_jobs"] is None
    finally:
        db.chmod(0o644)


def test_reconcile_missing_tables_is_a_query_failure(tmp_path):
    (tmp_path / "uaeg.db").write_bytes(b"")  # valid empty sqlite file
    con = sqlite3.connect(tmp_path / "uaeg.db")
    con.execute("CREATE TABLE unrelated(x)")
    con.commit()
    con.close()
    got = reconcile(tmp_path, time.time() - 60)
    assert got["status"] == "query-failed"
    assert got["stale_running_jobs"] is None


def test_reconcile_wrong_columns_is_a_query_failure(tmp_path):
    (tmp_path / "uaeg.db").write_bytes(b"")
    con = sqlite3.connect(tmp_path / "uaeg.db")
    con.execute("CREATE TABLE jobs(job_id TEXT)")  # no pid column
    con.commit()
    con.close()
    got = reconcile(tmp_path, time.time() - 60)
    assert got["status"] == "query-failed"


def test_reconcile_dead_pid_is_stale(tmp_path):
    db = _real_db(tmp_path)
    cutoff = time.time() - 60
    con = sqlite3.connect(db)
    _insert_job(con, "dead-none", None, cutoff - 30)
    proc = subprocess.Popen(["sleep", "30"])
    proc.terminate()
    proc.wait()  # the pid is gone now
    _insert_job(con, "dead-pid", proc.pid, cutoff - 30)
    con.commit()
    con.close()
    got = reconcile(tmp_path, cutoff)
    assert got["status"] == "ok"
    assert got["stale_running_jobs"] == 2


def test_reconcile_recycled_pid_is_stale(tmp_path):
    """F5C: a DIFFERENT process now owns the pid (start-time mismatch) -
    the original job did NOT survive, and must be counted as stale."""
    db = _real_db(tmp_path)
    cutoff = time.time() - 60
    other = subprocess.Popen(["sleep", "30"])
    try:
        real_start = soak_driver._proc_start_time(other.pid) or 0
        # the stamp records a DIFFERENT start time than the live process
        _stamp_job(tmp_path, "recycled", _current_boot(), real_start + 99999)
        con = sqlite3.connect(db)
        _insert_job(con, "recycled", other.pid, cutoff - 30)
        con.commit()
        con.close()
        got = reconcile(tmp_path, cutoff)
        assert got["status"] == "ok"
        assert got["stale_running_jobs"] == 1
    finally:
        other.terminate()
        other.wait()


def test_reconcile_surviving_process_is_not_stale(tmp_path):
    """A job that genuinely survived the restart (identity PROVEN by the
    boot id + pid start-time stamps) is not stale."""
    db = _real_db(tmp_path)
    cutoff = time.time() - 60
    live = subprocess.Popen(["sleep", "30"])
    try:
        start = soak_driver._proc_start_time(live.pid)
        assert start is not None
        _stamp_job(tmp_path, "live", _current_boot(), start)
        con = sqlite3.connect(db)
        _insert_job(con, "live", live.pid, cutoff - 30)
        con.commit()
        con.close()
        got = reconcile(tmp_path, cutoff)
        assert got["status"] == "ok"
        assert got["stale_running_jobs"] == 0
        assert got["running_jobs_at_check"] == 1
    finally:
        live.terminate()
        live.wait()


def test_reconcile_unstamped_live_pid_is_unknown(tmp_path):
    """F5C PID-reuse protection: /proc/<pid> existence alone proves
    nothing - an unstamped running job with a live pid is UNKNOWN, never
    'survived', never stale-zero."""
    db = _real_db(tmp_path)
    cutoff = time.time() - 60
    live = subprocess.Popen(["sleep", "30"])
    try:
        con = sqlite3.connect(db)
        _insert_job(con, "legacy", live.pid, cutoff - 30)
        con.commit()
        con.close()
        got = reconcile(tmp_path, cutoff)
        assert got["status"] == "identity-unproven"
        assert got["stale_running_jobs"] == 0
        assert got["unproven_running_jobs"] == ["legacy"]
    finally:
        live.terminate()
        live.wait()


def test_reconcile_sessions_and_zero_stale_ok(tmp_path):
    db = _real_db(tmp_path)
    cutoff = time.time() - 60
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO sessions(session_id, key_id, key_name, command, cwd,"
        " status, pid, created_at) VALUES(?,?,?,?,?,?,?,?)",
        ("s-old", "k", "n", "bash", None, "open", 123, iso(cutoff - 30)))
    con.execute(
        "INSERT INTO sessions(session_id, key_id, key_name, command, cwd,"
        " status, pid, created_at) VALUES(?,?,?,?,?,?,?,?)",
        ("s-new", "k", "n", "bash", None, "open", 124, iso(cutoff + 30)))
    con.commit()
    con.close()
    got = reconcile(tmp_path, cutoff)
    assert got["status"] == "ok"
    assert got["stale_open_sessions"] == 1  # only the pre-restart one


def test_reconcile_clean_db_is_ok(tmp_path):
    _real_db(tmp_path)
    got = reconcile(tmp_path, time.time() - 60)
    assert got["status"] == "ok"
    assert got["stale_running_jobs"] == 0
    assert got["stale_open_sessions"] == 0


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


# ----------------------------------------------------------------------
# F6: /proc stat parsing (PPID index, page size, robustness)
# ----------------------------------------------------------------------
def test_parse_stat_fields_state_ppid_session():
    # after the comm: state ppid pgrp session tty_nr ...
    fields = parse_stat_fields(
        "42 (bash) S 7 1050 32901 32901 -1 4194560 0 0 0 1 2 3 4 5 6 7 8")
    assert fields[0] == "S"      # state
    assert fields[1] == "7"      # PPID (the old parser read index 3)
    assert fields[2] == "1050"   # pgrp
    assert fields[3] == "32901"  # session id - NOT the parent pid


def test_parse_stat_fields_comm_with_spaces():
    fields = parse_stat_fields("42 (my weird proc) R 9 1 1 0 x")
    assert fields[1] == "9"


def test_parse_stat_fields_comm_with_parentheses():
    fields = parse_stat_fields("42 ((a)b)c)) R 9 1 1 0 x")
    assert fields[1] == "9"
    # the starttime field (index 19) still parses for server_identity
    stat = "1 (systemd) S 0 1 1 0 -1 4194560 0 0 0 2 30 41 50 1 0 7 " \
           "10 11 12 13 14 15 16 17 18 19 20 21 22 23 24"
    assert parse_stat_fields(stat)[19] == "12"


def test_parse_stat_fields_malformed():
    assert parse_stat_fields("no closing paren") is None
    assert parse_stat_fields("(only comm") is None
    assert parse_stat_fields("42 () ") is None


def test_proc_metric_children_counts_real_children():
    sleeper = subprocess.Popen(["sleep", "30"])
    try:
        mine = soak_driver.proc_metric(os.getpid())
        assert mine["children"] >= 1
        assert soak_driver.proc_metric(sleeper.pid)["children"] == 0
    finally:
        sleeper.terminate()
        sleeper.wait()


def test_proc_metric_counts_children_with_weird_names(tmp_path):
    """A child whose comm contains spaces AND parentheses must still be
    counted as a child (rsplit at the last ')')."""
    weird = tmp_path / "weird (name) v"
    shutil.copyfile("/bin/sleep", weird)
    weird.chmod(0o755)
    before = soak_driver.proc_metric(os.getpid())["children"]
    proc = subprocess.Popen([str(weird), "30"])
    try:
        after = soak_driver.proc_metric(os.getpid())["children"]
        assert after >= before + 1
    finally:
        proc.terminate()
        proc.wait()


def test_proc_metric_missing_process():
    proc = subprocess.Popen(["sleep", "30"])
    proc.terminate()
    proc.wait()
    got = soak_driver.proc_metric(proc.pid)
    assert got["rss_kb"] is None
    assert got["fds"] is None


def test_proc_metric_skips_malformed_proc_entries(tmp_path, monkeypatch):
    fake = tmp_path / "proc"
    (fake / "111").mkdir(parents=True)
    (fake / "111" / "stat").write_text(
        "111 (good child) S 222 1 1 0 -1 0 0 0 0 0 1 2 3 4 5 6 7 8 9 10")
    (fake / "999").mkdir()
    (fake / "999" / "stat").write_text("garbage with no closing paren")
    monkeypatch.setattr(soak_driver, "_proc_entries",
                        lambda: [fake / "111", fake / "999"])
    assert soak_driver.proc_metric(222)["children"] == 1


@pytest.mark.parametrize("page", [4096, 65536])
def test_proc_metric_uses_the_actual_page_size(monkeypatch, page):
    """F6: RSS must convert statm pages with os.sysconf('SC_PAGE_SIZE'),
    not a hardcoded 4-KiB assumption (16x wrong on 64-KiB hosts).
    Deterministic: the statm SOURCE is faked - a live process's RSS can
    grow between the reference read and the probe (observed on CI's
    x86_64 runners: 22 pages read by the test, 52 pages by the probe)."""
    real_sysconf = os.sysconf

    def fake_sysconf(name):
        if name == "SC_PAGE_SIZE":
            return page
        return real_sysconf(name)

    monkeypatch.setattr(soak_driver.os, "sysconf", fake_sysconf)

    real_open = builtins.open

    def fake_open(path, *args, **kwargs):
        if str(path) == "/proc/424242/statm":
            return io.StringIO("512 22 10 4 0 6 0\n")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    got = soak_driver.proc_metric(424242)
    assert got["rss_kb"] == 22 * page // 1024


def test_identity_changed_semantics():
    assert soak_driver.identity_changed([1, 10, "b"], [2, 10, "b"])  # pid
    assert soak_driver.identity_changed([1, 10, "b"], [1, 11, "b"])  # start
    assert soak_driver.identity_changed([1, 10, "b"], [1, 10, "c"])  # boot
    assert not soak_driver.identity_changed([1, 10, "b"], [1, 10, "b"])
    # A3: an incomplete identity on either side is inconclusive - a
    # legacy 2-field state (no boot id), a fabricated zero start time or
    # an empty boot id can never PROVE a restart, including an
    # empty-to-valid identity transition.
    assert not soak_driver.identity_changed([1, 10], [1, 10])
    assert not soak_driver.identity_changed([1, 10], [1, 11])
    assert not soak_driver.identity_changed([1, 0, "b"], [1, 11, "b"])
    assert not soak_driver.identity_changed([1, 10, ""], [1, 10, "b"])
    assert not soak_driver.identity_changed([1, 10, "b"], [1, 0, "b"])


# ----------------------------------------------------------------------
# S2/S4: reconciliation evidence in the evaluator
# ----------------------------------------------------------------------
def test_reconciliation_failure_fails_the_evaluator(tmp_path, capsys):
    counts = {"health": 5000, "mcp": 100, "job": 10, "pty": 5, "pty_long": 5}
    restarts = [{"ts": ts_minutes_ago(60), "detected": "health-episode-recovery",
                 "type": "service-restart",
                 "gap_start": time.time() - 3700, "recovered_at": time.time() - 3600,
                 "stale_running_jobs": 1, "stale_open_sessions": 2,
                 "status": "ok"}]
    args = _budget_fixture(tmp_path, health_rows=GOOD_HEALTH, error_rows=[],
                           counts=counts, restarts=restarts)
    evaluate(args)
    out = capsys.readouterr().out
    assert "left unreconciled rows" in out
    assert "stale running jobs=1" in out


def test_unknown_reconciliation_evidence_fails_the_evaluator(tmp_path, capsys):
    """F5B: a restart whose reconciliation evidence is UNKNOWN (missing
    DB, corrupt DB, unproven identity...) can never PASS - unknown is
    not zero."""
    counts = {"health": 5000, "mcp": 100, "job": 10, "pty": 5, "pty_long": 5}
    for status in (None, "db-unavailable", "db-corrupt", "db-unreadable",
                   "query-failed", "identity-unproven"):
        restarts = [{"ts": ts_minutes_ago(60),
                     "detected": "health-episode-recovery",
                     "type": "service-restart",
                     "gap_start": time.time() - 3700,
                     "recovered_at": time.time() - 3600,
                     "stale_running_jobs": 0, "stale_open_sessions": 0}]
        if status is not None:
            restarts[0]["status"] = status
        args = _budget_fixture(tmp_path, health_rows=GOOD_HEALTH,
                               error_rows=[], counts=counts,
                               restarts=restarts)
        evaluate(args)
        out = capsys.readouterr().out
        assert "reconciliation evidence is UNKNOWN" in out, status
        assert "left unreconciled rows" not in out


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
                                      "detected": "x", "type": "service-restart",
                                      "gap_start": 0,
                                      "recovered_at": 0,
                                      "stale_running_jobs": 0,
                                      "stale_open_sessions": 0,
                                      "status": "ok"}])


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
         "jobs_bytes": 5_000_000_000, "jobs_truncated_markers": 2,
         "audit_rows": 1000, "active_jobs": 0, "open_sessions": 5,
         "disk_free_kb": 999999}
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
         "jobs_bytes": 1_000_000, "jobs_truncated_markers": 3,
         "audit_rows": 1000, "active_jobs": 0, "open_sessions": 5,
         "disk_free_kb": 999999}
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


@pytest.mark.asyncio
async def test_pty_cycle_records_one_attempt_not_protocol_subcalls(tmp_path):
    """F3: the counters are per WORKLOAD ATTEMPT - one PTY cycle issues
    several MCP subcalls (open/input/output/close) but records exactly
    ONE pty attempt."""
    fake = FakeSession()
    state = SoakState(tmp_path / "state.json")
    wl = Workload(tmp_path, fake, "", None, tmp_path / "errors.jsonl",
                  state, tmp_path)
    await wl.pty_cycle()
    assert len(fake.calls) >= 3, "the cycle issues multiple MCP subcalls"
    assert state.data["counts"]["pty"] == 1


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
# F3: the evaluator enforces EVIDENCE, not elapsed time
# ----------------------------------------------------------------------
def _complete_fixture(tmp_path, duration_days=1.0, *, health_skip=None,
                      health_step=10.0):
    """A COMPLETE, plan-rate evidence set for a (small) duration - the
    evaluator's expectations scale with --duration-days. Returns
    (args, metrics_dir, state_path)."""
    start = time.time() - duration_days * 86400 - 3600
    end = start + duration_days * 86400
    mdir = tmp_path / "metrics"
    mdir.mkdir(exist_ok=True)
    health_rows = [
        {"ts": zts(t), "status": 200, "latency_ms": 4.0}
        for t in _ticks(start, end, health_step)
        if not (health_skip and health_skip[0] <= t < health_skip[1])]
    proc_rows = [{"ts": zts(t), "pid": 4242, "rss_kb": 48000, "fds": 40,
                  "children": 2} for t in _ticks(start, end, 300)]
    store_rows = [
        {"ts": zts(t), "db_bytes": 2_000_000, "wal_bytes": 0,
         "jobs_bytes": 1_000_000, "jobs_truncated_markers": 0,
         "disk_free_kb": 999999, "audit_rows": 1000, "active_jobs": 0,
         "open_sessions": 5} for t in _ticks(start, end, 300)]
    day_rows = []
    d = datetime.fromtimestamp(start, timezone.utc).date()
    last_day = datetime.fromtimestamp(end, timezone.utc).date()
    while d <= last_day:
        midnight = datetime(d.year, d.month, d.day, tzinfo=timezone.utc
                            ).timestamp()
        t = max(start + 60, midnight + 60)
        if t < end:
            day_rows.append({"ts": zts(t), "rc": 0,
                             "doctor": _doctor_doc(t)})
        d += timedelta(days=1)
    mid = start + duration_days * 43200
    restarts = [
        {"ts": zts(mid - 600), "detected": "health-episode-recovery",
         "type": "service-restart", "gap_start": mid - 630,
         "recovered_at": mid - 600, "down_s": 30.0,
         "stale_running_jobs": 0, "stale_open_sessions": 0,
         "status": "ok", "running_jobs_at_check": 2},
        {"ts": zts(mid + 600), "detected": "identity-change-between-probes",
         "type": "service-restart", "gap_start": mid + 590,
         "recovered_at": mid + 600, "down_s": 10.0,
         "stale_running_jobs": 0, "stale_open_sessions": 0,
         "status": "ok", "running_jobs_at_check": 1},
    ]
    opened = start + 3600
    sessions = [
        {"ts": zts(mid), "sid": f"idle-{i}", "kind": "idle",
         "opened_epoch": opened, "opened_utc": zts(opened),
         "closed_at": iso(opened + 24 * 3600), "detected": "closed"}
        for i in (1, 2)]  # the full plan §2 idle population (A4)
    counts = {
        "health": int(8640 * duration_days) + 10,
        "mcp": int(6000 * duration_days) + 5,
        "job": int(200 * duration_days) + 1,
        "pty": int(40 * duration_days) + 1,
        "pty_long": 50,
    }
    wjsonl(mdir / "health.jsonl", health_rows)
    wjsonl(mdir / "process.jsonl", proc_rows)
    wjsonl(mdir / "storage.jsonl", store_rows)
    wjsonl(mdir / "days.jsonl", day_rows)
    wjsonl(mdir / "restarts.jsonl", restarts)
    wjsonl(mdir / "sessions.jsonl", sessions)
    wjsonl(mdir / "errors.jsonl", [])
    state_path = tmp_path / "state.json"
    write_state(state_path, {
        "start_epoch": start, "counts": counts, "interruptions": []})
    args = ns(metrics_dir=str(mdir), state_file=str(state_path),
              duration_days=duration_days)
    return args, mdir, state_path


def _set_counts(state_path: Path, **kw) -> None:
    st = json.loads(state_path.read_text())
    st["counts"].update(kw)
    state_path.write_text(json.dumps(st))


def test_complete_small_scale_evidence_passes(tmp_path, capsys):
    """Positive control for the coverage machinery: a complete, plan-rate
    evidence set at a small duration PASSes (all criteria scale with
    --duration-days)."""
    args, _, _ = _complete_fixture(tmp_path, duration_days=1.0)
    assert evaluate(args) == 0, capsys.readouterr().out
    assert "RESULT: PASS" in capsys.readouterr().out


@pytest.mark.parametrize("minutes_after_midnight", [5, 65, 90, 720, 1435])
def test_complete_evidence_passes_at_any_time_of_day(
        tmp_path, capsys, monkeypatch, minutes_after_midnight):
    """Regression (CI run near midnight UTC): a short first/last UTC day
    must not reject complete evidence."""
    midnight = time.time() // 86400 * 86400
    now = midnight + minutes_after_midnight * 60 + 0.37
    monkeypatch.setattr(time, "time", lambda: now)
    args, _, _ = _complete_fixture(tmp_path, duration_days=1.0)
    assert evaluate(args) == 0, capsys.readouterr().out


def test_evaluator_rejects_missing_process_metrics(tmp_path, capsys):
    args, mdir, _ = _complete_fixture(tmp_path)
    (mdir / "process.jsonl").unlink()
    evaluate(args)
    assert "no process metric samples recorded" in capsys.readouterr().out


def test_evaluator_rejects_missing_storage_metrics(tmp_path, capsys):
    args, mdir, _ = _complete_fixture(tmp_path)
    (mdir / "storage.jsonl").unlink()
    evaluate(args)
    assert "no storage metric samples recorded" in capsys.readouterr().out


def test_evaluator_rejects_insufficient_health_attempts(tmp_path, capsys):
    args, _, state_path = _complete_fixture(tmp_path)
    _set_counts(state_path, health=3)
    evaluate(args)
    assert "insufficient health attempts: 3 recorded" in capsys.readouterr().out


def test_evaluator_rejects_insufficient_mcp_requests(tmp_path, capsys):
    args, _, state_path = _complete_fixture(tmp_path)
    _set_counts(state_path, mcp=42)
    evaluate(args)
    assert "insufficient mcp attempts: 42 recorded" in capsys.readouterr().out


def test_evaluator_rejects_insufficient_job_attempts(tmp_path, capsys):
    args, _, state_path = _complete_fixture(tmp_path)
    _set_counts(state_path, job=7)
    evaluate(args)
    assert "insufficient job attempts: 7 recorded" in capsys.readouterr().out


def test_evaluator_rejects_insufficient_pty_attempts(tmp_path, capsys):
    args, _, state_path = _complete_fixture(tmp_path)
    _set_counts(state_path, pty=0)
    evaluate(args)
    assert "insufficient pty attempts: 0 recorded" in capsys.readouterr().out


def test_evaluator_rejects_missing_doctor_snapshots(tmp_path, capsys):
    args, mdir, _ = _complete_fixture(tmp_path, duration_days=1.0)
    (mdir / "days.jsonl").unlink()
    evaluate(args)
    assert "no doctor snapshot for" in capsys.readouterr().out


def test_evaluator_rejects_missing_mid_soak_doctor_snapshot(tmp_path, capsys):
    args, mdir, _ = _complete_fixture(tmp_path, duration_days=3.0)
    rows = [json.loads(l) for l in (mdir / "days.jsonl").read_text().splitlines()]
    victim = rows[1]["ts"]  # one middle day
    rows = [r for r in rows if r["ts"] != victim]
    wjsonl(mdir / "days.jsonl", rows)
    evaluate(args)
    out = capsys.readouterr().out
    assert "no doctor snapshot for" in out
    assert victim[:10] in out


def test_evaluator_rejects_failing_doctor_snapshot(tmp_path, capsys):
    args, mdir, _ = _complete_fixture(tmp_path)
    rows = [json.loads(l) for l in (mdir / "days.jsonl").read_text().splitlines()]
    rows[0]["rc"] = 3
    wjsonl(mdir / "days.jsonl", rows)
    evaluate(args)
    assert "exited rc=3" in capsys.readouterr().out


def test_evaluator_rejects_missing_reboot_evidence(tmp_path, capsys):
    """F3D: a day-7 OS reboot must be evidenced by an explicit boot-id
    event; a soak with only service restarts FAILs."""
    start = time.time() - 7.2 * 86400
    mdir = tmp_path / "metrics"
    mdir.mkdir()
    restarts = [
        {"ts": zts(start + (i + 1) * 86400),
         "detected": "health-episode-recovery", "type": "service-restart",
         "gap_start": start + (i + 1) * 86400 - 30,
         "recovered_at": start + (i + 1) * 86400,
         "stale_running_jobs": 0, "stale_open_sessions": 0,
         "status": "ok", "running_jobs_at_check": 1}
        for i in range(5)]
    wjsonl(mdir / "restarts.jsonl", restarts)
    write_state(tmp_path / "state.json", {
        "start_epoch": start,
        "counts": {"health": 100, "mcp": 100, "job": 10, "pty": 5,
                   "pty_long": 5}, "interruptions": []})
    args = ns(metrics_dir=str(mdir), state_file=str(tmp_path / "state.json"),
              duration_days=7.0)
    evaluate(args)
    assert "no OS-reboot evidence" in capsys.readouterr().out


def test_evaluator_rejects_missing_daily_restart_evidence(tmp_path, capsys):
    """F3D: one restart event is NOT proof that the planned daily
    restart schedule ran."""
    start = time.time() - 3.5 * 86400  # mid-day start -> 2 full UTC days
    mdir = tmp_path / "metrics"
    mdir.mkdir()
    restarts = [
        {"ts": zts(start + 86400), "detected": "health-episode-recovery",
         "type": "service-restart", "gap_start": start + 86400 - 30,
         "recovered_at": start + 86400, "stale_running_jobs": 0,
         "stale_open_sessions": 0, "status": "ok",
         "running_jobs_at_check": 1}]
    wjsonl(mdir / "restarts.jsonl", restarts)
    write_state(tmp_path / "state.json", {
        "start_epoch": start,
        "counts": {"health": 100, "mcp": 100, "job": 10, "pty": 5,
                   "pty_long": 5}, "interruptions": []})
    args = ns(metrics_dir=str(mdir), state_file=str(tmp_path / "state.json"),
              duration_days=3.0)
    evaluate(args)
    assert "no service-restart evidence for" in capsys.readouterr().out


def test_evaluator_rejects_restarts_without_active_jobs(tmp_path, capsys):
    """F3D: plan §2 requires active jobs present during >= 2 restart
    tests - a schedule of empty restarts proves nothing about
    reconciliation under load."""
    args, mdir, state_path = _complete_fixture(tmp_path, duration_days=1.0)
    rows = [json.loads(l) for l in (mdir / "restarts.jsonl").read_text().splitlines()]
    for r in rows:
        r["running_jobs_at_check"] = 0
    wjsonl(mdir / "restarts.jsonl", rows)
    evaluate(args)
    assert "exercised active jobs during only 0 restart(s)" \
        in capsys.readouterr().out


def test_evaluator_rejects_excessive_sample_gaps(tmp_path, capsys):
    """F3B: a monitoring hole no recorded interruption explains is an
    unexplained gap, not downtime."""
    start = time.time() - 0.5 * 86400 - 600
    hole = (start + 3600, start + 3600 + 7200)
    args, _, _ = _complete_fixture(tmp_path, duration_days=0.5,
                                   health_skip=hole)
    evaluate(args)
    out = capsys.readouterr().out
    assert "unexplained health metric gap" in out


def test_recorded_interruption_explains_a_sample_gap(tmp_path, capsys):
    """F3B positive control: the SAME gap, but recorded as a driver
    interruption (plan §6 resume policy), is legitimate downtime - not an
    unexplained monitoring gap."""
    start = time.time() - 0.5 * 86400 - 600
    hole = (start + 3600, start + 3600 + 7200)
    args, mdir, state_path = _complete_fixture(tmp_path, duration_days=0.5,
                                               health_skip=hole)
    st = json.loads(state_path.read_text())
    st["interruptions"] = [
        {"ended_utc": zts(hole[1]), "gap_seconds": hole[1] - hole[0]}]
    state_path.write_text(json.dumps(st))
    evaluate(args)
    out = capsys.readouterr().out
    assert "unexplained health metric gap" not in out
    assert "unexplained" not in out


def test_evaluator_rejects_incomplete_final_72h_coverage(tmp_path, capsys):
    """F3E: the FD window must be timestamp-complete - 24 samples over a
    nominal 72 hours (the old threshold) must FAIL."""
    start = int(time.time()) - int(4.2 * 86400)
    end = start + 4 * 86400
    mdir = tmp_path / "metrics"
    mdir.mkdir()
    # process samples only in the first 1.2 days and the final 8 hours
    proc_rows = [
        {"ts": zts(t), "pid": 4242, "rss_kb": 48000, "fds": 40,
         "children": 2}
        for t in _ticks(start, start + 1.2 * 86400, 300)]
    proc_rows += [
        {"ts": zts(t), "pid": 4242, "rss_kb": 48000, "fds": 40,
         "children": 2}
        for t in _ticks(end - 8 * 3600, end, 300)]
    wjsonl(mdir / "process.jsonl", proc_rows)
    write_state(tmp_path / "state.json", {
        "start_epoch": start,
        "counts": {"health": 40000, "mcp": 30000, "job": 800, "pty": 160,
                   "pty_long": 50}, "interruptions": []})
    args = ns(metrics_dir=str(mdir), state_file=str(tmp_path / "state.json"),
              duration_days=4.0)
    evaluate(args)
    assert "insufficient fd coverage in the final 72h window" \
        in capsys.readouterr().out


def test_evaluator_rejects_malformed_evidence_lines(tmp_path, capsys):
    args, mdir, _ = _complete_fixture(tmp_path)
    with (mdir / "health.jsonl").open("a") as fh:
        fh.write("{not json at all\n")
    evaluate(args)
    assert "malformed evidence line(s) in health.jsonl" \
        in capsys.readouterr().out


# ----------------------------------------------------------------------
# F7: the RSS measurement window is the timestamp-defined final 24 h
# ----------------------------------------------------------------------
def _rss_fixture(tmp_path, duration_days=2.0, rss_for=None):
    # integer-aligned start: jsonl timestamps have second precision, so
    # window-boundary comparisons must survive the round-trip exactly
    start = int(time.time()) - int(duration_days * 86400) - 600
    end = start + int(duration_days * 86400)
    mdir = tmp_path / "metrics"
    mdir.mkdir(parents=True, exist_ok=True)

    def rss_at(t):
        return rss_for(t) if rss_for else 48000

    proc_rows = [{"ts": zts(t), "pid": 4242, "rss_kb": rss_at(t),
                  "fds": 40, "children": 2}
                 for t in _ticks(start, end, 300)]
    wjsonl(mdir / "process.jsonl", proc_rows)
    write_state(tmp_path / "state.json", {
        "start_epoch": start,
        "counts": {"health": 20000, "mcp": 12000, "job": 400, "pty": 80,
                   "pty_long": 50}, "interruptions": []})
    return ns(metrics_dir=str(mdir), state_file=str(tmp_path / "state.json"),
              duration_days=duration_days)


def test_rss_growth_inside_final_24h_window_fails(tmp_path, capsys):
    start = int(time.time()) - 2 * 86400 - 600
    end = start + 2 * 86400

    def rss_at(t):  # spike in the final 12 h: INSIDE the window
        return 60000 if end - t <= 12 * 3600 else 48000

    args = _rss_fixture(tmp_path, rss_for=rss_at)
    evaluate(args)
    out = capsys.readouterr().out
    assert "RSS grew" in out
    assert "final-24h max" in out


def test_rss_growth_outside_final_24h_window_not_reported(tmp_path, capsys):
    """F7: a spike 24-36 h before the end is OUTSIDE the reported
    measurement window and must not be labelled 'last-day max'."""
    start = int(time.time()) - 2 * 86400 - 600
    end = start + 2 * 86400

    def rss_at(t):
        age = end - t
        return 60000 if 24 * 3600 < age <= 36 * 3600 else 48000

    args = _rss_fixture(tmp_path, rss_for=rss_at)
    evaluate(args)
    out = capsys.readouterr().out
    assert "RSS grew" not in out


def test_rss_window_boundary_is_inclusive(tmp_path, capsys):
    """A spike exactly AT the 24 h window edge counts; one tick before
    the edge does not."""
    start = int(time.time()) - 2 * 86400 - 600
    end = start + 2 * 86400
    edge = end - 86400  # exactly on a 300 s tick (2-day fixture)

    def rss_at(t):
        return 60000 if t == edge else 48000

    args = _rss_fixture(tmp_path, rss_for=rss_at)
    evaluate(args)
    assert "RSS grew" in capsys.readouterr().out

    # the same spike on the LAST tick BEFORE the window opens is excluded
    def rss_at_just_before(t):
        return 60000 if t == edge - 300 else 48000

    args2 = _rss_fixture(tmp_path / "case2", rss_for=rss_at_just_before)
    evaluate(args2)
    assert "RSS grew" not in capsys.readouterr().out


def test_rss_window_rejects_8h_only_coverage(tmp_path, capsys):
    """F7: 8 hours of samples inside the final 24 h window is NOT a
    complete measurement window (the old proc[-96:] slice)."""
    start = int(time.time()) - 2 * 86400 - 600
    end = start + 2 * 86400
    mdir = tmp_path / "metrics"
    mdir.mkdir()
    proc_rows = [
        {"ts": zts(t), "pid": 4242, "rss_kb": 48000, "fds": 40,
         "children": 2}
        for t in list(_ticks(start, start + 86400, 300))
        + list(_ticks(end - 8 * 3600, end, 300))]
    wjsonl(mdir / "process.jsonl", proc_rows)
    write_state(tmp_path / "state.json", {
        "start_epoch": start,
        "counts": {"health": 20000, "mcp": 12000, "job": 400, "pty": 80,
                   "pty_long": 50}, "interruptions": []})
    args = ns(metrics_dir=str(mdir), state_file=str(tmp_path / "state.json"),
              duration_days=2.0)
    evaluate(args)
    assert "insufficient RSS coverage in the final 24h window" \
        in capsys.readouterr().out


def test_rss_window_rejects_sparse_samples(tmp_path, capsys):
    """Present at the edges but hourly (24 samples vs ~274 required):
    the window is not demonstrably covered."""
    start = int(time.time()) - 2 * 86400 - 600
    end = start + 2 * 86400
    mdir = tmp_path / "metrics"
    mdir.mkdir()
    proc_rows = [
        {"ts": zts(t), "pid": 4242, "rss_kb": 48000, "fds": 40,
         "children": 2}
        for t in _ticks(start, end, 3600)]
    wjsonl(mdir / "process.jsonl", proc_rows)
    write_state(tmp_path / "state.json", {
        "start_epoch": start,
        "counts": {"health": 20000, "mcp": 12000, "job": 400, "pty": 80,
                   "pty_long": 50}, "interruptions": []})
    args = ns(metrics_dir=str(mdir), state_file=str(tmp_path / "state.json"),
              duration_days=2.0)
    evaluate(args)
    assert "insufficient RSS coverage in the final 24h window" \
        in capsys.readouterr().out


# ----------------------------------------------------------------------
# full PASS path over a complete, genuine-looking 14-day evidence set
# (full plan rates: 120,960 health samples, 84,000 MCP attempts, daily
# service restarts, the day-7 OS reboot, doctor snapshots every day)
# ----------------------------------------------------------------------
def test_evaluator_pass_on_complete_evidence(tmp_path, capsys):
    duration = 14.0
    start = time.time() - 15 * 86400
    end = start + duration * 86400
    mdir = tmp_path / "metrics"
    mdir.mkdir()
    # a recorded 120 s driver interruption (with a matching sample hole)
    hole0 = start + 5 * 86400
    hole = (hole0, hole0 + 120)
    with (mdir / "health.jsonl").open("w") as fh:
        for t in _ticks(start, end, 10):
            if hole[0] <= t < hole[1]:
                continue
            fh.write(json.dumps(
                {"ts": zts(t), "status": 200, "latency_ms": 4.0}) + "\n")
    with (mdir / "process.jsonl").open("w") as fh:
        for t in _ticks(start, end, 300):
            fh.write(json.dumps(
                {"ts": zts(t), "pid": 4242, "rss_kb": 48000, "fds": 40,
                 "children": 2}) + "\n")
    with (mdir / "storage.jsonl").open("w") as fh:
        for t in _ticks(start, end, 300):
            fh.write(json.dumps(
                {"ts": zts(t), "db_bytes": 2_000_000, "wal_bytes": 0,
                 "jobs_bytes": 1_000_000, "jobs_truncated_markers": 0,
                 "disk_free_kb": 999999, "audit_rows": 1000,
                 "active_jobs": 0, "open_sessions": 5}) + "\n")
    # daily doctor snapshots for every covered UTC day - REAL
    # uaeg.doctor/v1 documents (A5: an empty JSON object is not evidence)
    day_rows = []
    d = datetime.fromtimestamp(start, timezone.utc).date()
    while d <= datetime.fromtimestamp(end, timezone.utc).date():
        midnight = datetime(d.year, d.month, d.day, tzinfo=timezone.utc
                            ).timestamp()
        t = max(start + 60, midnight + 60)
        if t < end:
            day_rows.append({"ts": zts(t), "rc": 0, "doctor": _doctor_doc(t)})
        d += timedelta(days=1)
    wjsonl(mdir / "days.jsonl", day_rows)
    # daily service restarts (one per FULL UTC day) + the day-7 reboot
    restarts = []
    d = datetime.fromtimestamp(start, timezone.utc).date() + timedelta(days=1)
    while datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() \
            + 86400 <= end:
        at = datetime(d.year, d.month, d.day, 3, 0, tzinfo=timezone.utc
                      ).timestamp()
        restarts.append({
            "ts": zts(at), "detected": "health-episode-recovery",
            "type": "service-restart", "gap_start": at - 25,
            "recovered_at": at, "down_s": 25.0,
            "stale_running_jobs": 0, "stale_open_sessions": 0,
            "status": "ok", "running_jobs_at_check": 2})
        d += timedelta(days=1)
    reboot_at = start + 7 * 86400
    restarts.append({
        "ts": zts(reboot_at), "detected": "identity-change-during-gap",
        "type": "os-reboot", "gap_start": reboot_at - 180,
        "recovered_at": reboot_at, "down_s": 180.0,
        "server_before": [900, 10, "boot-a"],
        "server_after": [901, 20, "boot-b"],
        "stale_running_jobs": 0, "stale_open_sessions": 0,
        "status": "ok", "running_jobs_at_check": 1})
    wjsonl(mdir / "restarts.jsonl", restarts)
    opened = start + 3600
    sessions = [
        {"ts": zts(start + 2 * 86400), "sid": f"idle-{i}", "kind": "idle",
         "opened_epoch": opened, "opened_utc": zts(opened),
         "closed_at": iso(opened + 24 * 3600), "detected": "closed"}
        for i in range(3)]
    wjsonl(mdir / "sessions.jsonl", sessions)
    wjsonl(mdir / "errors.jsonl", [])
    write_state(tmp_path / "state.json", {
        "start_epoch": start,
        "counts": {"health": 121000, "mcp": 84000, "job": 2800,
                   "pty": 560, "pty_long": 700},
        "interruptions": [
            {"ended_utc": zts(hole[1]),
             "gap_seconds": hole[1] - hole[0]}]})
    args = ns(metrics_dir=str(mdir), state_file=str(tmp_path / "state.json"),
              duration_days=duration)
    capsys.readouterr()  # drain
    assert evaluate(args) == 0, capsys.readouterr().out
    assert "RESULT: PASS" in capsys.readouterr().out


# ----------------------------------------------------------------------
# Residual audit findings A1-A7 (final production-readiness closure,
# 2026-12-15): every confirmed defect gets a discriminating regression
# test - the test FAILS on the pre-fix code, PASSES after the fix.
# ----------------------------------------------------------------------
# A1: explained-downtime accounting
# ----------------------------------------------------------------------
def test_a1_merge_intervals_unions_overlaps_and_adjacency():
    """A1: overlapping or ADJACENT explained intervals collapse into one
    union interval before coverage arithmetic - the same second of
    downtime is never counted twice."""
    merge = soak_driver._merge_intervals
    assert merge([(0.0, 100.0), (50.0, 150.0)]) == [(0.0, 150.0)]
    assert merge([(0.0, 100.0), (100.0, 200.0)]) == [(0.0, 200.0)]
    assert merge([(0.0, 50.0), (100.0, 150.0)]) == \
        [(0.0, 50.0), (100.0, 150.0)]
    assert merge([(20.0, 80.0), (0.0, 40.0), (10.0, 60.0)]) == [(0.0, 80.0)]
    assert merge([(200.0, 100.0), (0.0, 50.0)]) == [(0.0, 50.0)]  # reversed


def test_a1_gap_with_small_restart_window_is_not_fully_explained(
        tmp_path, capsys):
    """A1: a 60-minute monitoring gap containing only 30 s of recorded
    restart time is NOT fully explained - the unexplained residual
    (~59.5 min) must fail the gap criterion. The old any-overlap logic
    excused the entire gap whenever any restart window touched it."""
    start = time.time() - 0.5 * 86400 - 600
    hole = (start + 3600, start + 3600 + 3600)
    args, mdir, _ = _complete_fixture(tmp_path, duration_days=0.5,
                                      health_skip=hole)
    mid_hole = hole[0] + 1800
    restarts = [{
        "ts": zts(mid_hole), "detected": "health-episode-recovery",
        "type": "service-restart", "gap_start": mid_hole,
        "recovered_at": mid_hole + 30, "down_s": 30.0,
        "stale_running_jobs": 0, "stale_open_sessions": 0,
        "status": "ok", "running_jobs_at_check": 1}]
    wjsonl(mdir / "restarts.jsonl", restarts)
    evaluate(args)
    out = capsys.readouterr().out
    assert "unexplained health metric gap" in out, (
        "a 60-min gap with 30 s of explained restart time must fail - "
        "the residual is unexplained downtime")


def test_a1_overlapping_interruptions_covering_a_gap_are_accepted(
        tmp_path, capsys):
    """A1 positive control: the same interruption recorded twice (fully
    overlapping) still legitimately excuses the covered gap - merging
    does not break legitimate explanation."""
    start = time.time() - 0.5 * 86400 - 600
    hole = (start + 3600, start + 3600 + 7200)
    args, _, state_path = _complete_fixture(tmp_path, duration_days=0.5,
                                             health_skip=hole)
    st = json.loads(state_path.read_text())
    st["interruptions"] = [
        {"ended_utc": zts(hole[1]), "gap_seconds": hole[1] - hole[0]},
        {"ended_utc": zts(hole[1]), "gap_seconds": hole[1] - hole[0]},
    ]
    state_path.write_text(json.dumps(st))
    evaluate(args)
    out = capsys.readouterr().out
    assert "unexplained" not in out


def test_a1_overlapping_explained_downtime_is_not_double_counted(
        tmp_path, capsys):
    """A1: two overlapping recorded interruptions covering the SAME
    30-minute window excuse 30 minutes of monitoring, never 60. The
    storage series below (265 samples) is INSUFFICIENT for the
    union-adjusted floor (268 required) but SUFFICIENT for the
    double-counted floor (263) the old sum-of-overlaps arithmetic
    produced."""
    args, mdir, state_path = _complete_fixture(tmp_path, duration_days=1.0)
    st = json.loads(state_path.read_text())
    start = st["start_epoch"]
    hole0 = start + 86400 / 3
    st["interruptions"] = [
        {"ended_utc": zts(hole0 + 1800), "gap_seconds": 1800.0},
        {"ended_utc": zts(hole0 + 1800), "gap_seconds": 1800.0},
    ]
    state_path.write_text(json.dumps(st))
    rows = [json.loads(l)
            for l in (mdir / "storage.jsonl").read_text().splitlines()]
    thinned = [r for k, r in enumerate(rows) if k % 12 != 11]
    assert len(thinned) == 265  # scattered removals, no hole > 2 intervals
    wjsonl(mdir / "storage.jsonl", thinned)
    evaluate(args)
    out = capsys.readouterr().out
    # the union-adjusted floor is 268 (the double-counted old floor was
    # 263) - the thinned series must miss it
    assert "storage metric coverage:" in out
    assert "268 required" in out
    assert "263 required" not in out


# ----------------------------------------------------------------------
# A2: restart classification is identity-based
# ----------------------------------------------------------------------
def test_a2_outage_with_unchanged_identity_is_not_a_restart(
        tmp_path, monkeypatch):
    """A2: a temporary health-check outage with the server identity
    UNCHANGED (same pid, start time, boot id - a network/health-check
    failure) is an OUTAGE: preserved as a separate event, never counted
    as a service restart."""
    state, tr = _tracker(tmp_path, prev=[10, 1000, "boot-1"])
    monkeypatch.setattr(soak_driver, "server_identity",
                        lambda: (10, 1000, "boot-1"))
    t0 = time.time()
    assert tr.observe_health(True, t0) is None
    assert tr.observe_health(False, t0 + 10) is None   # episode opens
    rec = tr.observe_health(True, t0 + 40)              # recovery
    assert rec is not None
    assert rec["detected"] == "health-episode-recovery"
    assert rec["type"] == "outage"
    assert rec["confirmed"] is False
    assert rec["server_before"] == rec["server_after"] == [10, 1000, "boot-1"]


def test_a2_missing_identity_at_recovery_is_not_a_confirmed_restart(
        tmp_path, monkeypatch):
    """A2: identity evidence unavailable at recovery - the event is
    UNKNOWN, never a confirmed restart."""
    state, tr = _tracker(tmp_path, prev=[10, 1000, "boot-1"])
    ids = iter([(10, 1000, "boot-1"), None, None])
    monkeypatch.setattr(soak_driver, "server_identity", lambda: next(ids))
    t0 = time.time()
    assert tr.observe_health(True, t0) is None
    assert tr.observe_health(False, t0 + 10) is None
    rec = tr.observe_health(True, t0 + 40)
    assert rec is not None
    assert rec["type"] == "unknown"
    assert rec["confirmed"] is False


def test_a2_genuine_restarts_are_confirmed_from_identity():
    """A2: a genuine process identity change still classifies as a
    confirmed restart / OS reboot."""
    evt_pid = soak_driver.build_restart_event(
        "x", 0.0, 10.0, Path("/nonexistent"),
        prev_identity=[10, 1000, "boot-1"], new_identity=[11, 2000, "boot-1"])
    evt_boot = soak_driver.build_restart_event(
        "x", 0.0, 10.0, Path("/nonexistent"),
        prev_identity=[10, 1000, "boot-1"], new_identity=[11, 2000, "boot-2"])
    assert (evt_pid["type"], evt_pid["confirmed"]) == \
        ("service-restart", True)
    assert (evt_boot["type"], evt_boot["confirmed"]) == ("os-reboot", True)


def test_a2_outage_events_do_not_satisfy_restart_requirements(
        tmp_path, capsys):
    """A2: outage events never satisfy the plan §2 daily service-restart
    requirement and never count as restart tests exercising active jobs -
    health recovery alone is not restart evidence."""
    start = time.time() - 3.5 * 86400  # mid-day start -> full UTC days
    mdir = tmp_path / "metrics"
    mdir.mkdir()
    restarts = [
        {"ts": zts(start + (i + 1) * 86400),
         "detected": "health-episode-recovery", "type": "outage",
         "confirmed": False,
         "gap_start": start + (i + 1) * 86400 - 30,
         "recovered_at": start + (i + 1) * 86400,
         "stale_running_jobs": 0, "stale_open_sessions": 0,
         "status": "ok", "running_jobs_at_check": 2}
        for i in range(3)]
    wjsonl(mdir / "restarts.jsonl", restarts)
    write_state(tmp_path / "state.json", {
        "start_epoch": start,
        "counts": {"health": 100, "mcp": 100, "job": 10, "pty": 5,
                   "pty_long": 5}, "interruptions": []})
    args = ns(metrics_dir=str(mdir), state_file=str(tmp_path / "state.json"),
              duration_days=3.0)
    evaluate(args)
    out = capsys.readouterr().out
    assert "no service-restart evidence for" in out
    assert "exercised active jobs during only 0 restart(s)" in out


# ----------------------------------------------------------------------
# A3: incomplete process identity is UNKNOWN, never fabricated
# ----------------------------------------------------------------------
def test_a3_server_identity_missing_start_time_is_unknown(monkeypatch):
    """A3: a pid whose process start time cannot be read must not be
    turned into a fabricated zero start time - the identity is UNKNOWN."""
    monkeypatch.setattr(soak_driver, "server_pid", lambda: 4242)
    monkeypatch.setattr(soak_driver, "_proc_start_time", lambda pid: None)
    assert soak_driver.server_identity() is None


def test_a3_server_identity_missing_boot_id_is_unknown(monkeypatch):
    """A3: a missing boot id is not evidence of anything (least of all an
    OS reboot) - the identity is UNKNOWN, never (pid, start, '')."""
    monkeypatch.setattr(soak_driver, "server_pid", lambda: 4242)
    monkeypatch.setattr(soak_driver, "_proc_start_time", lambda pid: 12345)
    monkeypatch.setattr(soak_driver, "_boot_id", lambda: "")
    assert soak_driver.server_identity() is None


def test_a3_identity_components_are_validated():
    """A3: a zero start time / zero pid / empty boot id are fabricated
    placeholders, not valid identity components."""
    assert soak_driver._identity_complete([4242, 12345, "boot-1"])
    assert not soak_driver._identity_complete([4242, 0, "boot-1"])
    assert not soak_driver._identity_complete([4242, 12345, ""])
    assert not soak_driver._identity_complete([4242, 12345])
    assert not soak_driver._identity_complete([0, 12345, "boot-1"])


def test_a3_identity_transition_empty_to_valid_is_not_a_restart(
        tmp_path, monkeypatch):
    """A3: a persisted incomplete identity (fabricated zero start, empty
    boot) followed by a newly available COMPLETE identity is evidence of
    NOTHING: no restart event, and the usable identity replaces the
    unusable one silently."""
    state, tr = _tracker(tmp_path, prev=[900, 0, ""])
    monkeypatch.setattr(soak_driver, "server_identity",
                        lambda: (900, 4242, "boot-1"))
    assert tr.observe_health(True, time.time()) is None
    assert _events(tmp_path) == []
    assert state.data["server"] == [900, 4242, "boot-1"]


# ----------------------------------------------------------------------
# A4: complete idle PTY closure evidence
# ----------------------------------------------------------------------
def test_a4_two_idle_sessions_only_one_closed_fails(tmp_path, capsys):
    """A4: the tracked idle population is TWO sessions (plan §2); closure
    evidence for only one of them is incomplete evidence: the second,
    30 h old and still in the registry, was never swept."""
    opened = time.time() - 30 * 3600
    sessions = [{"ts": ts_minutes_ago(1), "sid": "idle-1", "kind": "idle",
                 "opened_epoch": opened, "opened_utc": ts_minutes_ago(1790),
                 "closed_at": iso(opened + 24 * 3600), "detected": "closed"}]
    args = _sweep_fixture(tmp_path, sessions)
    st_path = Path(args.state_file)
    st = json.loads(st_path.read_text())
    # idle-2 opened 30 h before the WINDOW END (long past its 25 h sweep
    # budget) and never closed - incomplete population evidence
    window_end = st["start_epoch"] + 14 * 86400
    unswept_opened = window_end - 30 * 3600
    st["long_shells"] = [{"sid": "idle-2", "kind": "idle",
                           "opened_epoch": unswept_opened,
                           "opened_utc": zts(unswept_opened)}]
    st_path.write_text(json.dumps(st))
    evaluate(args)
    out = capsys.readouterr().out
    assert "tracked idle session idle-2 was never swept" in out
    assert "still open" in out


def test_a4_idle_population_below_plan_fails(tmp_path, capsys):
    """A4: closure evidence for a SINGLE idle session does not cover the
    plan §2 two-session tracked idle population - one lucky closure
    event proves nothing about the planned population."""
    opened = time.time() - 30 * 3600
    sessions = [{"ts": ts_minutes_ago(1), "sid": "s1", "kind": "idle",
                 "opened_epoch": opened, "opened_utc": ts_minutes_ago(1790),
                 "closed_at": iso(opened + 24 * 3600), "detected": "closed"}]
    args = _sweep_fixture(tmp_path, sessions)
    evaluate(args)
    assert "idle-sweep evidence covers only 1 tracked idle session(s)" \
        in capsys.readouterr().out


def test_a4_pending_idle_session_within_budget_is_legitimate(
        tmp_path, capsys):
    """A4 positive: an idle session still in the registry at the end of
    the window but WITHIN its 25 h sweep budget (a recent generation
    awaiting its first sweep) is not missing evidence."""
    opened = time.time() - 30 * 3600
    sessions = [{"ts": ts_minutes_ago(1), "sid": "idle-1", "kind": "idle",
                 "opened_epoch": opened, "opened_utc": ts_minutes_ago(1790),
                 "closed_at": iso(opened + 24 * 3600), "detected": "closed"}]
    args = _sweep_fixture(tmp_path, sessions)
    st_path = Path(args.state_file)
    st = json.loads(st_path.read_text())
    window_end = st["start_epoch"] + 14 * 86400
    st["long_shells"] = [{"sid": "idle-2", "kind": "idle",
                          "opened_epoch": window_end - 10 * 3600,
                          "opened_utc": zts(window_end - 10 * 3600)}]
    st_path.write_text(json.dumps(st))
    evaluate(args)
    out = capsys.readouterr().out
    assert "never swept" not in out
    assert "covers only" not in out


# ----------------------------------------------------------------------
# A5: doctor JSON evidence is structurally validated
# ----------------------------------------------------------------------
def test_a5_empty_doctor_json_object_is_not_evidence(tmp_path, capsys):
    """A5: an EMPTY JSON object ({}) is not a doctor snapshot - rc=0
    alone is not evidence."""
    args, mdir, _ = _complete_fixture(tmp_path, duration_days=1.0)
    rows = [json.loads(l) for l in (mdir / "days.jsonl").read_text().splitlines()]
    rows[0]["doctor"] = "{}"
    wjsonl(mdir / "days.jsonl", rows)
    evaluate(args)
    assert "is not valid doctor evidence: empty JSON document" \
        in capsys.readouterr().out


def test_a5_malformed_doctor_json_is_rejected(tmp_path, capsys):
    args, mdir, _ = _complete_fixture(tmp_path, duration_days=1.0)
    rows = [json.loads(l) for l in (mdir / "days.jsonl").read_text().splitlines()]
    rows[0]["doctor"] = "{not json at all"
    wjsonl(mdir / "days.jsonl", rows)
    evaluate(args)
    assert "is not valid doctor evidence: malformed JSON" \
        in capsys.readouterr().out


def test_a5_doctor_missing_mandatory_fields_is_rejected(tmp_path, capsys):
    args, mdir, _ = _complete_fixture(tmp_path, duration_days=1.0)
    rows = [json.loads(l) for l in (mdir / "days.jsonl").read_text().splitlines()]
    rows[0]["doctor"] = json.dumps(
        {"schema": "uaeg.doctor", "schema_version": 1})
    wjsonl(mdir / "days.jsonl", rows)
    evaluate(args)
    out = capsys.readouterr().out
    assert "is not valid doctor evidence" in out
    assert "no checks recorded" in out
    # a wrong schema is equally rejected
    rows[0]["doctor"] = json.dumps({"status": "ok"})
    wjsonl(mdir / "days.jsonl", rows)
    evaluate(args)
    out = capsys.readouterr().out
    assert "not a uaeg.doctor/v1 document" in out


def test_a5_doctor_with_failing_checks_is_rejected(tmp_path, capsys):
    args, mdir, _ = _complete_fixture(tmp_path, duration_days=1.0)
    rows = [json.loads(l) for l in (mdir / "days.jsonl").read_text().splitlines()]
    doc = json.loads(_doctor_doc())
    doc["checks"][0]["status"] = "FAIL"
    rows[0]["doctor"] = json.dumps(doc)
    wjsonl(mdir / "days.jsonl", rows)
    evaluate(args)
    out = capsys.readouterr().out
    assert "is not valid doctor evidence" in out
    assert "check(s) FAILED" in out


def test_a5_valid_doctor_document_is_accepted(tmp_path, capsys):
    """A5: a complete, all-PASS uaeg.doctor/v1 document per the real
    production contract is valid daily doctor evidence."""
    args, mdir, _ = _complete_fixture(tmp_path, duration_days=1.0)
    rc = evaluate(args)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "not valid doctor evidence" not in out


# ----------------------------------------------------------------------
# A6: storage metric completeness (None != 0)
# ----------------------------------------------------------------------
def test_a6_storage_samples_missing_mandatory_metrics_fail(
        tmp_path, capsys):
    """A6: a storage sample missing any mandatory metric is incomplete
    evidence; the failure reports WHICH metrics are missing and in how
    many samples."""
    args, mdir, _ = _complete_fixture(tmp_path, duration_days=1.0)
    rows = [json.loads(l)
            for l in (mdir / "storage.jsonl").read_text().splitlines()]
    rows[0].pop("audit_rows")
    rows[1].pop("active_jobs")
    rows[2].pop("open_sessions")
    rows[3].pop("disk_free_kb")
    rows[4].pop("db_bytes")
    wjsonl(mdir / "storage.jsonl", rows)
    evaluate(args)
    out = capsys.readouterr().out
    assert "storage metric completeness: 5 of" in out
    for field in ("audit_rows", "active_jobs", "open_sessions",
                  "disk_free_kb", "db_bytes"):
        assert f"{field} missing in 1 sample(s)" in out
    assert "incomplete rows are not valid storage evidence" in out


def test_a6_all_incomplete_storage_rows_yield_no_valid_samples(
        tmp_path, capsys):
    """A6: when no storage row carries the mandatory metrics, none of
    them count as valid storage samples."""
    args, mdir, _ = _complete_fixture(tmp_path, duration_days=1.0)
    rows = [json.loads(l)
            for l in (mdir / "storage.jsonl").read_text().splitlines()]
    for r in rows:
        r.pop("disk_free_kb")
    wjsonl(mdir / "storage.jsonl", rows)
    evaluate(args)
    out = capsys.readouterr().out
    assert "storage metric completeness: 289 of 289 sample(s) incomplete" \
        in out
    assert "disk_free_kb missing in 289 sample(s)" in out
    assert "no storage metric samples recorded" in out
    assert "insufficient storage samples" in out


def test_a6_zero_valued_metrics_are_complete_evidence(tmp_path, capsys):
    """A6: a legitimate ZERO (no audit rows, no active jobs, no open
    sessions, no free disk) is a real measurement - only None (the
    metric is unavailable) is incomplete evidence."""
    args, mdir, _ = _complete_fixture(tmp_path, duration_days=1.0)
    rows = [json.loads(l)
            for l in (mdir / "storage.jsonl").read_text().splitlines()]
    for r in rows:
        r.update({"audit_rows": 0, "active_jobs": 0, "open_sessions": 0,
                  "disk_free_kb": 0})
    wjsonl(mdir / "storage.jsonl", rows)
    rc = evaluate(args)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "storage metric completeness" not in out


# ----------------------------------------------------------------------
# A7: reconciliation identity evidence fails closed
# ----------------------------------------------------------------------
def test_a7_missing_boot_stamp_is_unknown(tmp_path):
    """A7: a running job row with a pid_start stamp but NO boot_id
    stamp has incomplete identity evidence - UNKNOWN, never 'survived',
    never a clean zero-stale PASS."""
    db = _real_db(tmp_path)
    cutoff = time.time() - 60
    live = subprocess.Popen(["sleep", "30"])
    try:
        start = soak_driver._proc_start_time(live.pid)
        assert start is not None
        _stamp_job(tmp_path, "j", _current_boot(), start)
        (tmp_path / "jobs" / "j" / "boot_id").unlink()
        con = sqlite3.connect(db)
        _insert_job(con, "j", live.pid, cutoff - 30)
        con.commit()
        con.close()
        got = reconcile(tmp_path, cutoff)
        assert got["status"] == "identity-unproven"
        assert got["unproven_running_jobs"] == ["j"]
        assert got["stale_running_jobs"] == 0
    finally:
        live.terminate()
        live.wait()


def test_a7_unreadable_proc_stat_is_unknown_not_dead(
        tmp_path, monkeypatch):
    """A7: the pid is ALIVE but its /proc/<pid>/stat cannot be read -
    the survival verdict is UNKNOWN, never 'dead': an unreadable /proc
    entry is not a confirmed death."""
    db = _real_db(tmp_path)
    cutoff = time.time() - 60
    live = subprocess.Popen(["sleep", "30"])
    try:
        start = soak_driver._proc_start_time(live.pid)
        assert start is not None
        _stamp_job(tmp_path, "j", _current_boot(), start)
        con = sqlite3.connect(db)
        _insert_job(con, "j", live.pid, cutoff - 30)
        con.commit()
        con.close()
        monkeypatch.setattr(soak_driver, "_proc_start_time", lambda pid: None)
        got = reconcile(tmp_path, cutoff)
        assert got["status"] == "identity-unproven"
        assert got["unproven_running_jobs"] == ["j"]
        assert got["stale_running_jobs"] == 0
    finally:
        live.terminate()
        live.wait()


def test_a7_unavailable_current_boot_id_is_unknown(tmp_path, monkeypatch):
    """A7: without the CURRENT boot id the stamp comparison cannot run -
    the verdict is UNKNOWN, never clean reconciliation."""
    db = _real_db(tmp_path)
    cutoff = time.time() - 60
    live = subprocess.Popen(["sleep", "30"])
    try:
        start = soak_driver._proc_start_time(live.pid)
        assert start is not None
        _stamp_job(tmp_path, "j", _current_boot(), start)
        con = sqlite3.connect(db)
        _insert_job(con, "j", live.pid, cutoff - 30)
        con.commit()
        con.close()
        monkeypatch.setattr(soak_driver, "_boot_id", lambda: "")
        got = reconcile(tmp_path, cutoff)
        assert got["status"] == "identity-unproven"
        assert got["unproven_running_jobs"] == ["j"]
    finally:
        live.terminate()
        live.wait()
