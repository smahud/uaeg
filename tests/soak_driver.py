#!/usr/bin/env python3
"""UAEG 14-day soak test driver (final closure round, 2026-12-14).

Implements the workload, metrics and evaluation contract of
report/V3_SOAK_TEST_PLAN.md against a REAL, ALREADY RUNNING staging
server. This is the harness the previous program described but never
shipped; running it requires the staging VPS this sandbox cannot
provide (that is why the soak gate itself is BLOCKED, not NOT PREPARED).

Run ON the staging host, from a repository checkout (dev install so
httpx is available), as root or a user that can read the service
process and the data directory:

    python3 tests/soak_driver.py \
        --base-url https://127.0.0.1:3902 \
        --key-file /root/soak-key.txt \
        --data-dir /var/lib/uaeg \
        --metrics-dir /var/lib/uaeg-soak \
        --duration-days 14

TLS (closure fix S1): the driver NEVER disables certificate
verification. It builds its SSL context from the server's own
certificate (default: ``<data-dir>/tls/self-signed.crt``, the product's
documented pinned-cert trust model) or an explicit ``--tls-ca`` path,
fails closed when no certificate can be resolved, and records the
resolved anchor's SHA-256 in the soak state as evidence. Hostname
matching is off because the anchor IS the pinned server identity; the
chain/anchor verification itself is mandatory (CERT_REQUIRED).

Modes:
    (default)  run the workload + metrics recorder until the duration
               has elapsed (resumable: a state file records the start;
               re-running continues the SAME soak and logs the gap)
    --evaluate evaluate the recorded metrics against the plan's
               acceptance criteria and print PASS / FAIL / IN PROGRESS
               (exit 0 / 1 / 2)

Evidence (per --metrics-dir): timestamped JSONL per metric
(health.jsonl, process.jsonl, storage.jsonl, errors.jsonl, days.jsonl,
sessions.jsonl for the PTY idle-sweep lifecycle, restarts.jsonl for
restart-reconciliation evidence), daily `uaeg doctor --json` snapshots,
and a driver log. A soak is PASS only after the FULL duration has
elapsed - never before.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import os
import random
import signal
import sqlite3
import ssl
import subprocess
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from perf_harness import McpSession  # noqa: E402

METRIC_INTERVAL_S = 300  # plan §3: sample every 5 min
HEALTH_INTERVAL_S = 10   # plan §2: health check every 10 s

# Long-lived PTY workload (plan §2): 5 shells total, of which exactly
# LONG_IDLE_COUNT are deliberately never touched after open (24 h idle
# sweep evidence); the rest are kept demonstrably active by periodic
# keepalive input, proving the sweep never closes an active session.
LONG_ACTIVE_COUNT = 3
LONG_IDLE_COUNT = 2
# plan §4.7: idle sessions must be swept within 24 h + 1 h.
SWEEP_BUDGET_S = 25 * 3600
# plan §4.5: every restart recovers to healthy within 30 s (plus one
# 10 s health-sampling interval of slack).
EPISODE_RECOVERY_BUDGET_S = 30 + HEALTH_INTERVAL_S
# plan §2: 5% of background jobs are long-running (10 min) and cancelled
# ~30 s in. The cancel is SCHEDULED, never an inline sleep (see job_once).
CANCEL_DELAY_S = 30


def utcnow() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_db_ts(ts: str) -> float:
    """Parse the store's ISO timestamps (millisecond precision, UTC)."""
    return dt.datetime.fromisoformat(ts).timestamp()


def parse_ts(ts: str) -> float:
    return dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=dt.timezone.utc).timestamp()


def jline(path: Path, obj: dict) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj) + "\n")


# ----------------------------------------------------------------------
# TLS (closure fix S1): verification is ALWAYS on; the trust anchor is
# the server's own certificate (pinned-cert model), never verify=False.
# ----------------------------------------------------------------------
def resolve_tls_ca(args) -> Path | None:
    """Resolve the trust anchor: explicit --tls-ca, else the server's
    self-signed certificate under the data directory. None = fail closed."""
    if args.tls_ca:
        p = Path(args.tls_ca)
        if not p.is_file():
            return None
        return p
    default = Path(args.data_dir) / "tls" / "self-signed.crt"
    if default.is_file():
        return default
    return None


def tls_context(ca: Path) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=str(ca))
    # The anchor IS the pinned server identity (product trust model);
    # the chain/anchor verification stays mandatory (CERT_REQUIRED).
    ctx.check_hostname = False
    return ctx


def server_pid() -> int | None:
    for cmd in (
        ["systemctl", "show", "-p", "MainPID", "--value", "uaeg"],
        ["pgrep", "-f", "uaeg serve"],
    ):
        try:
            out = subprocess.run(
                cmd, capture_output=True, text=True, timeout=10
            ).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            continue
        for line in out.splitlines():
            if line.isdigit() and int(line) > 0:
                return int(line)
    return None


def server_identity() -> tuple[int, int] | None:
    """(pid, kernel start ticks) - detects a restart even across a driver
    restart (PID reuse is distinguished by the start time)."""
    pid = server_pid()
    if pid is None:
        return None
    try:
        parts = open(f"/proc/{pid}/stat", encoding="ascii").read()
        # field 22 (starttime) of the comm-parsed stat line
        return (pid, int(parts.rsplit(")", 1)[1].split()[19]))
    except (OSError, IndexError, ValueError):
        return (pid, 0)


def proc_metric(pid: int | None) -> dict:
    if pid is None:
        return {"rss_kb": None, "fds": None, "children": None}
    rss = fds = children = None
    try:
        with open(f"/proc/{pid}/statm", encoding="ascii") as fh:
            rss = int(fh.read().split()[1]) * 4  # pages -> KiB
    except (OSError, IndexError, ValueError):
        pass
    try:
        fds = len(os.listdir(f"/proc/{pid}/fd"))
    except OSError:
        pass
    try:
        children = sum(
            1 for p in Path("/proc").iterdir()
            if p.name.isdigit()
            and (p / "stat").exists()
            and int((p / "stat").read_text().rsplit(")", 1)[1].split()[3]) == pid
        )
    except (OSError, IndexError, ValueError):
        pass
    return {"rss_kb": rss, "fds": fds, "children": children}


def storage_metric(data_dir: Path) -> dict:
    m = {"db_bytes": None, "wal_bytes": None, "jobs_bytes": None,
         "jobs_truncated_markers": None,
         "disk_free_kb": None, "audit_rows": None,
         "active_jobs": None, "open_sessions": None}
    db = data_dir / "uaeg.db"
    if db.is_file():
        m["db_bytes"] = db.stat().st_size
        wal = data_dir / "uaeg.db-wal"
        m["wal_bytes"] = wal.stat().st_size if wal.exists() else 0
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            m["audit_rows"] = con.execute(
                "SELECT COUNT(*) FROM exec_logs").fetchone()[0]
            m["active_jobs"] = con.execute(
                "SELECT COUNT(*) FROM jobs WHERE status='running'").fetchone()[0]
            m["open_sessions"] = con.execute(
                "SELECT COUNT(*) FROM sessions WHERE status='open'").fetchone()[0]
            con.close()
        except sqlite3.Error:
            pass
    jobs = data_dir / "jobs"
    if jobs.is_dir():
        files = [f for f in jobs.rglob("*") if f.is_file()]
        m["jobs_bytes"] = sum(f.stat().st_size for f in files)
        # plan §4.4 evidence: the per-stream cap engaged (engaged caps are
        # correct behavior, not a failure).
        m["jobs_truncated_markers"] = sum(
            1 for f in files if f.name.endswith(".truncated"))
    try:
        st = os.statvfs(data_dir)
        m["disk_free_kb"] = st.f_bavail * st.f_frsize // 1024
    except OSError:
        pass
    return m


def _ro_connect(data_dir: Path) -> sqlite3.Connection | None:
    db = Path(data_dir) / "uaeg.db"
    if not db.is_file():
        return None
    try:
        return sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except sqlite3.Error:
        return None


def stale_counts(data_dir: Path, cutoff_epoch: float) -> dict:
    """Restart-reconciliation evidence (plan §4.6), computed against the
    live database: after a restart, no job that was running before the
    cut-off may still be reported 'running' without a live pid, and no
    session opened before the cut-off may still be 'open'. Jobs that
    legitimately survive a restart (reattached, live pid) are expected to
    still be 'running' - they are excluded by the pid liveness check.
    Blind spot (documented): the cut-off is the last successful health
    check before the outage, so jobs spawned in the final sampling
    interval (<= 10 s) before the crash escape the count."""
    cutoff = dt.datetime.fromtimestamp(
        cutoff_epoch, dt.timezone.utc).isoformat(timespec="milliseconds")
    out = {"stale_running_jobs": 0, "stale_open_sessions": 0}
    con = _ro_connect(data_dir)
    if con is None:
        return out
    try:
        rows = con.execute(
            "SELECT pid FROM jobs WHERE status='running' AND started_at < ?",
            (cutoff,)).fetchall()
        for (pid,) in rows:
            if pid and Path(f"/proc/{pid}").exists():
                continue  # survived the restart and is genuinely alive
            out["stale_running_jobs"] += 1
        out["stale_open_sessions"] = con.execute(
            "SELECT COUNT(*) FROM sessions WHERE status='open' "
            "AND created_at < ?", (cutoff,)).fetchone()[0]
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return out


def long_shell_rows(data_dir: Path, sids: list[str]) -> dict[str, tuple]:
    """DB-only liveness poll for the long-lived shells. Deliberately does
    NOT use MCP calls: shell_input/shell_output refresh the server's
    idle clock (N2) and would keep the idle sessions alive, defeating the
    24 h sweep evidence."""
    if not sids:
        return {}
    con = _ro_connect(data_dir)
    if con is None:
        return {}
    out: dict[str, tuple] = {}
    try:
        q = ",".join("?" * len(sids))
        for sid, status, closed_at in con.execute(
            f"SELECT session_id, status, closed_at FROM sessions "
            f"WHERE session_id IN ({q})", sids):
            out[sid] = (status, closed_at)
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return out


class SoakState:
    """Resume policy (plan §6): one soak = one start timestamp; a restarted
    driver CONTINUES the same soak and records the interruption. Also
    carries the per-kind request counters (closure fix S3: the error
    budget's denominator) and the long-lived shell registry (S6)."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict = {}
        if path.is_file():
            try:
                self.data = json.loads(path.read_text())
            except (OSError, ValueError):
                self.data = {}

    def start(self, now: float) -> None:
        if "start_epoch" not in self.data:
            self.data["start_epoch"] = now
            self.data["start_utc"] = utcnow()
            self.data["interruptions"] = []
        self.save()

    def note_interruption(self, gap_s: float) -> None:
        self.data.setdefault("interruptions", []).append(
            {"ended_utc": utcnow(), "gap_seconds": round(gap_s, 1)})
        self.save()

    def bump(self, kind: str, n: int = 1) -> None:
        counts = self.data.setdefault("counts", {})
        counts[kind] = counts.get(kind, 0) + n

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.path)


class ServerWatch:
    """Tracks health episodes (closure fix S2/S4): with a sample written
    for EVERY health attempt (transport failures included, status 0), a
    run of consecutive non-200 samples means the SERVER was unreachable;
    a gap between samples means the DRIVER was down. Only the former is a
    restart candidate. bad->good transitions emit restart events."""

    def __init__(self, last_health: dict | None):
        if last_health is not None and last_health.get("status") == 200:
            self.last_ok = parse_ts(last_health["ts"])
            self.in_episode = False
        else:
            self.last_ok = None
            self.in_episode = last_health is not None

    def observe(self, ok: bool, ts: float) -> dict | None:
        """Record one health result; return a restart event dict when a
        bad episode just recovered, else None."""
        if ok:
            if self.in_episode:
                self.in_episode = False
                gap_start = self.last_ok if self.last_ok is not None else ts - 60
                return {"recovered_at": ts, "gap_start": gap_start}
            self.last_ok = ts
            return None
        self.in_episode = True
        return None


def _health_tail(mdir: Path) -> dict | None:
    path = mdir / "health.jsonl"
    if not path.is_file():
        return None
    last = None
    for line in path.read_text().splitlines():
        try:
            last = json.loads(line)
        except ValueError:
            continue
    return last


class Workload:
    """plan §2 workload profile, executed as period tasks with jitter."""

    def __init__(self, mdir: Path, session: McpSession | None,
                 base_url: str, ssl_ctx, errors_path: Path, state: SoakState,
                 data_dir: Path):
        self.mdir = mdir
        self.s = session
        self.base_url = base_url
        self.ssl_ctx = ssl_ctx
        self.errors_path = errors_path
        self.state = state
        self.data_dir = data_dir
        self.health_path = mdir / "health.jsonl"

    @property
    def registry(self) -> list[dict]:
        return self.state.data.setdefault("long_shells", [])

    async def health_once(self) -> bool:
        """One health attempt. ALWAYS writes exactly one health.jsonl
        sample (status 0 on transport failure - closure fix S2) and one
        errors.jsonl line on failure, and bumps the health counter."""
        self.state.bump("health")
        started = time.monotonic()
        status, ok = 0, False
        try:
            async with httpx.AsyncClient(verify=self.ssl_ctx, timeout=5) as c:
                r = await c.get(f"{self.base_url}/healthz")
                status = r.status_code
                try:
                    body = r.json()
                except ValueError:
                    body = {}
                # /healthz answers {"status": "ok", "version": ...}
                ok = status == 200 and body.get("status") == "ok"
                if not ok:
                    jline(self.errors_path, {
                        "ts": utcnow(), "kind": "health",
                        "status": status, "body": str(body)[:200]})
        except (httpx.HTTPError, OSError) as exc:
            # closure fix S2: httpx transport errors (connect/timeout/
            # read) are HTTPError, not OSError - both are captured, the
            # sample is still written, and the error is classified.
            jline(self.errors_path, {
                "ts": utcnow(), "kind": "health", "exc": str(exc)[:200]})
        latency_ms = round((time.monotonic() - started) * 1000, 1)
        jline(self.health_path, {"ts": utcnow(), "status": status,
                                 "latency_ms": latency_ms})
        return ok

    async def mcp_once(self) -> None:
        if self.s is None:
            return
        self.state.bump("mcp")
        roll = random.random()
        try:
            if roll < 0.80:
                await self.s.call("shell_exec", {"command": f"echo soak-{time.time()}"})
            elif roll < 0.95:
                await self.s.call("shell_exec", {
                    "command": "head -c 65536 /dev/zero | base64 | head -c 65536"})
            else:  # intentional error path (excluded from the error budget)
                await self.s.call("shell_exec", {"command": "exit 3"})
        except Exception as exc:  # noqa: BLE001 - recorded, never fatal
            jline(self.errors_path, {"ts": utcnow(), "kind": "mcp",
                                     "exc": repr(exc)[:300]})

    async def job_once(self) -> None:
        if self.s is None:
            return
        self.state.bump("job")
        try:
            if random.random() < 0.05:  # 5% long-running, cancelled later
                job = await self.s.call("shell_exec", {
                    "command": "sleep 600", "background": True})
                jid = job.get("job_id")
                if jid:
                    # closure fix (loop fidelity): schedule the cancel
                    # instead of sleeping inline - a 30 s inline sleep used
                    # to stall the whole driver loop (no health samples for
                    # 30 s), fabricating a server outage that never happened.
                    asyncio.get_running_loop().call_later(
                        CANCEL_DELAY_S, lambda: asyncio.ensure_future(
                            self._cancel_later(jid)))
            else:
                await self.s.call("shell_exec", {
                    "command": f"sleep {random.uniform(0.5, 5):.1f}",
                    "background": True})
        except Exception as exc:  # noqa: BLE001
            jline(self.errors_path, {"ts": utcnow(), "kind": "job",
                                     "exc": repr(exc)[:300]})

    async def _cancel_later(self, jid: str) -> None:
        try:
            await self.s.call("job_cancel", {"job_id": jid})
        except Exception as exc:  # noqa: BLE001
            jline(self.errors_path, {"ts": utcnow(), "kind": "job",
                                     "exc": repr(exc)[:300]})

    async def pty_cycle(self) -> None:
        if self.s is None:
            return
        self.state.bump("pty")
        try:
            info = await self.s.call("shell_open", {"command": "bash"})
            sid = info.get("session_id")
            if not sid:
                return
            await self.s.call("shell_input", {"session_id": sid,
                                              "data": "echo pty-soak"})
            await asyncio.sleep(1.0)
            await self.s.call("shell_output", {"session_id": sid, "since_seq": 0})
            await self.s.call("shell_close", {"session_id": sid})
        except Exception as exc:  # noqa: BLE001
            jline(self.errors_path, {"ts": utcnow(), "kind": "pty",
                                     "exc": repr(exc)[:300]})

    async def long_shell_ensure(self) -> None:
        """Maintain the plan §2 long-lived population: LONG_ACTIVE_COUNT
        shells kept demonstrably active + LONG_IDLE_COUNT never touched
        (24 h sweep evidence). The registry is PERSISTED in the soak
        state, so a driver restart continues tracking the same shells and
        expired identifiers are removed by the DB poll (closure fix S5/S6)."""
        if self.s is None:
            return
        need_active = LONG_ACTIVE_COUNT - sum(
            1 for e in self.registry if e["kind"] == "active")
        need_idle = LONG_IDLE_COUNT - sum(
            1 for e in self.registry if e["kind"] == "idle")
        for kind, n in (("active", need_active), ("idle", need_idle)):
            for _ in range(max(0, n)):
                try:
                    self.state.bump("pty_long")
                    info = await self.s.call("shell_open", {"command": "bash"})
                    if info.get("session_id"):
                        self.registry.append({
                            "sid": info["session_id"], "kind": kind,
                            "opened_epoch": time.time(), "opened_utc": utcnow()})
                        self.state.save()
                except Exception as exc:  # noqa: BLE001
                    jline(self.errors_path, {"ts": utcnow(), "kind": "pty-long",
                                             "exc": repr(exc)[:300]})
                    return

    async def long_shell_keepalive(self) -> None:
        """Refresh the idle clock of the ACTIVE long shells only (their
        input is client activity per N2); the idle ones are deliberately
        never touched from the client side."""
        for e in self.registry:
            if e["kind"] != "active":
                continue
            try:
                self.state.bump("pty_long")
                resp = await self.s.call("shell_input", {
                    "session_id": e["sid"], "data": "echo keepalive\n"})
                if resp.get("ok") is False:
                    jline(self.errors_path, {
                        "ts": utcnow(), "kind": "pty-long",
                        "sid": e["sid"], "note": "keepalive refused (closed?)"})
            except Exception as exc:  # noqa: BLE001
                jline(self.errors_path, {"ts": utcnow(), "kind": "pty-long",
                                         "sid": e["sid"], "exc": repr(exc)[:300]})

    def poll_long_shells(self) -> int:
        """DB-only liveness poll (never via MCP - see long_shell_rows).
        Records lifecycle events to sessions.jsonl, prunes closed shells
        from the registry (S6) and returns the number of events."""
        events = 0
        rows = (long_shell_rows(self.data_dir, [e["sid"] for e in self.registry])
                if self.registry else {})
        kept: list[dict] = []
        for e in self.registry:
            row = rows.get(e["sid"])
            if row is None or row[0] == "open":
                kept.append(e)  # unknown or alive - keep tracking
                continue
            status, closed_at = row
            # 'closed' covers every closer (idle sweep, graceful shutdown,
            # child exit) - the attribution to a specific closer is made by
            # the evaluator against the restart evidence, never assumed here
            jline(self.mdir / "sessions.jsonl", {
                "ts": utcnow(), "sid": e["sid"], "kind": e["kind"],
                "opened_epoch": e["opened_epoch"], "opened_utc": e["opened_utc"],
                "closed_at": closed_at,
                "detected": "closed" if status == "closed" else "interrupted"})
            events += 1
        if events:
            self.state.data["long_shells"] = kept
            self.state.save()
        return events


async def run_driver(args) -> int:
    mdir = Path(args.metrics_dir)
    mdir.mkdir(parents=True, exist_ok=True)
    state = SoakState(Path(args.state_file))
    now = time.time()
    last_seen = state.data.get("last_seen_epoch")
    state.start(now)
    if last_seen is not None:
        state.note_interruption(max(0.0, now - last_seen))
    deadline = state.data["start_epoch"] + args.duration_days * 86400

    # ---- TLS trust anchor (closure fix S1): fail closed, never off. ----
    ca = resolve_tls_ca(args)
    if ca is None:
        print(
            "soak driver: NO TLS trust anchor - refusing to run with "
            "certificate verification disabled.\n"
            f"  tried: --tls-ca (not given); {args.data_dir}/tls/self-signed.crt "
            "(absent).\n"
            "  Fix: pass --tls-ca <path> (e.g. the deployed certificate, or "
            "the self-signed pair the service generated) and re-run.",
            file=sys.stderr)
        return 2
    ctx = tls_context(ca)
    state.data["tls"] = {
        "ca": str(ca),
        "sha256": hashlib.sha256(ca.read_bytes()).hexdigest(),
        "model": "pinned-cert (CERT_REQUIRED, chain verified; hostname check "
                 "off - the anchor is the pinned server identity)",
    }
    state.save()

    secret = None
    if args.key_file:
        text = Path(args.key_file).read_text()
        for word in text.split():
            if word.startswith("uaeg_"):
                secret = word
                break
    session = None
    client = None
    if secret:
        client = httpx.AsyncClient(verify=ctx, timeout=120)
        session = McpSession(client, port=int(args.base_url.rsplit(":", 1)[1]),
                             secret=secret)
        try:
            await session.initialize()
        except Exception as exc:  # noqa: BLE001
            print(f"warning: MCP initialize failed ({exc!r}); "
                  "requests will be recorded as errors", file=sys.stderr)
            session = None

    workload = Workload(mdir, session, args.base_url, ctx,
                        mdir / "errors.jsonl", state, Path(args.data_dir))
    proc_path = mdir / "process.jsonl"
    store_path = mdir / "storage.jsonl"
    day_path = mdir / "days.jsonl"
    restarts_path = mdir / "restarts.jsonl"

    # Health episode tracking continues across driver restarts from the
    # recorded tail (S2/S4).
    watch = ServerWatch(_health_tail(mdir))

    # A server restart that happened entirely while the driver was down
    # is detected by identity change (pid + start ticks); only when the
    # last recorded health state was GOOD (otherwise the episode path
    # below records it on recovery).
    prev_server = state.data.get("server")
    current = server_identity()
    if prev_server and current and prev_server != current:
        tail = _health_tail(mdir)
        if tail is not None and tail.get("status") == 200:
            cutoff = parse_ts(tail["ts"])
            evt = {
                "ts": utcnow(), "detected": "identity-change-during-gap",
                "gap_start": cutoff, "recovered_at": time.time(),
                **stale_counts(Path(args.data_dir), cutoff)}
            jline(restarts_path, evt)
            print(f"soak driver: server restart during driver downtime "
                  f"recorded (stale jobs={evt['stale_running_jobs']}, "
                  f"stale sessions={evt['stale_open_sessions']})", flush=True)
            watch = ServerWatch({"status": 200, "ts": tail["ts"]})

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover
            pass

    print(f"soak driver: started at {state.data['start_utc']}, "
          f"deadline {dt.datetime.fromtimestamp(deadline, dt.timezone.utc)}; "
          f"TLS anchor {ca} (sha256 {state.data['tls']['sha256'][:16]}...)",
          flush=True)

    pid = server_pid()
    last_metric = 0.0
    last_health = 0.0
    last_mcp = 0.0
    last_job = 0.0
    last_pty = 0.0
    last_doctor_day = -1

    # Workload periods from plan §2 (per-day rates -> seconds).
    mcp_period = 86400 / 6000
    job_period = 86400 / 200
    pty_period = 86400 / 40

    while not stop.is_set():
        now = time.monotonic()
        if time.time() >= deadline:
            print("soak driver: duration elapsed - workload complete "
                  "(evaluate with --evaluate)", flush=True)
            break
        try:
            if now - last_health >= HEALTH_INTERVAL_S:
                last_health = now
                ok = await workload.health_once()
                evt = watch.observe(ok, time.time())
                if evt:
                    rec = {
                        "ts": utcnow(), "detected": "health-episode-recovery",
                        "gap_start": evt["gap_start"],
                        "recovered_at": evt["recovered_at"],
                        "down_s": round(evt["recovered_at"] - evt["gap_start"], 1),
                        **stale_counts(Path(args.data_dir), evt["gap_start"])}
                    jline(restarts_path, rec)
                    print(f"soak driver: server restart observed "
                          f"(down {rec['down_s']}s, stale jobs="
                          f"{rec['stale_running_jobs']}, stale sessions="
                          f"{rec['stale_open_sessions']})", flush=True)
            if session and now - last_mcp >= mcp_period:
                last_mcp = now
                await workload.mcp_once()
            if session and now - last_job >= job_period:
                last_job = now
                await workload.job_once()
            if session and now - last_pty >= pty_period:
                last_pty = now
                await workload.pty_cycle()
                await workload.long_shell_ensure()
                await workload.long_shell_keepalive()
            if now - last_metric >= METRIC_INTERVAL_S:
                last_metric = now
                if random.random() < 0.5 or pid is None:
                    pid = server_pid() or pid
                pm = proc_metric(pid)
                jline(proc_path, {"ts": utcnow(), "pid": pid, **pm})
                jline(store_path, {"ts": utcnow(),
                                   **storage_metric(Path(args.data_dir))})
                workload.poll_long_shells()
                state.data["server"] = list(server_identity() or (None, None))
                day = dt.datetime.now(dt.timezone.utc).day
                if day != last_doctor_day:
                    last_doctor_day = day
                    try:
                        out = subprocess.run(
                            ["uaeg", "doctor", "--json"],
                            capture_output=True, text=True, timeout=60,
                        )
                        jline(day_path, {"ts": utcnow(),
                                         "rc": out.returncode,
                                         "doctor": out.stdout[:20000]})
                    except OSError:
                        pass
                state.data["last_seen_epoch"] = time.time()
                state.save()
        except Exception as exc:  # noqa: BLE001 - the driver survives everything
            jline(mdir / "errors.jsonl", {"ts": utcnow(), "kind": "driver",
                                          "exc": repr(exc)[:300]})
        await asyncio.sleep(1)

    state.data["last_seen_epoch"] = time.time()
    state.data.setdefault("interruptions", [])
    state.save()
    if client is not None:
        await client.aclose()
    return 0


# ----------------------------------------------------------------------
# Evaluation (plan §4) - PASS only after the FULL duration elapsed.
# ----------------------------------------------------------------------
def _series(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def evaluate(args) -> int:
    mdir = Path(args.metrics_dir)
    state = SoakState(Path(args.state_file))
    start = state.data.get("start_epoch")
    if not start:
        print("IN PROGRESS: no soak state found (run the driver first)")
        return 2
    elapsed_days = (time.time() - start) / 86400
    if elapsed_days < args.duration_days:
        print(f"IN PROGRESS: {elapsed_days:.2f} of {args.duration_days} days "
              "elapsed - a soak can only PASS after the full 14 days")
        return 2

    failures: list[str] = []
    proc = _series(mdir / "process.jsonl")
    store = _series(mdir / "storage.jsonl")
    health = _series(mdir / "health.jsonl")
    errors = _series(mdir / "errors.jsonl")
    restarts = _series(mdir / "restarts.jsonl")
    shell_events = _series(mdir / "sessions.jsonl")
    counts = state.data.get("counts") or {}

    # 1. RSS drift <= 20% from the day-1 baseline (after warm-up).
    day1 = [r["rss_kb"] for r in proc
            if r.get("rss_kb") and parse_ts(r["ts"]) - start <= 86400]
    last = [r["rss_kb"] for r in proc[-96:] if r.get("rss_kb")]
    if day1 and last:
        base = sorted(day1)[len(day1) // 2]
        worst = max(last)
        if base and worst > base * 1.20:
            failures.append(f"RSS grew {100 * (worst / base - 1):.0f}% "
                            f"(baseline {base} KiB, last-day max {worst} KiB; "
                            "budget 20%)")
    else:
        failures.append("insufficient RSS samples")

    # 2. fd count: no monotonic growth over the final 72 h.
    recent = [r["fds"] for r in proc
              if r.get("fds") is not None
              and parse_ts(r["ts"]) - start >= elapsed_days * 86400 - 3 * 86400]
    if len(recent) >= 24:
        half = len(recent) // 2
        if max(recent[:half]) > 0 and min(recent[half:]) > max(recent[:half]) * 1.5:
            failures.append(f"fd count grew over the final 72h "
                            f"(first-half max {max(recent[:half])}, "
                            f"second-half min {min(recent[half:])})")
    else:
        failures.append("insufficient fd samples for the 72h window")

    # 3. DB size bounded by retention (last 7 days).
    db = [(parse_ts(r["ts"]), r["db_bytes"]) for r in store if r.get("db_bytes")]
    if db:
        cutoff = time.time() - 7 * 86400
        window = [v for t, v in db if t >= cutoff]
        if window and max(window) > min(window) * 1.5 and min(window) > 10_000_000:
            failures.append(f"DB size trend is monotonically growing over the "
                            f"last 7 days ({min(window)} -> {max(window)} bytes)")
    else:
        failures.append("insufficient storage samples")

    # 4a. Job storage within caps (plan §4.4); .truncated markers are
    # evidence the per-stream cap engaged (reported, not a failure).
    jobs_bytes = [r.get("jobs_bytes") for r in store if r.get("jobs_bytes")]
    if jobs_bytes and max(jobs_bytes) > args.jobs_cap_bytes:
        failures.append(f"job artifact storage exceeded the cap "
                        f"(max {max(jobs_bytes)} > {args.jobs_cap_bytes} bytes)")
    # the marker count is a point-in-time gauge: report its PEAK over the
    # run (the number of .truncated files present at any one moment)
    markers = max((r.get("jobs_truncated_markers") or 0 for r in store),
                  default=0)

    # 4b. Error budget <= 0.1% excluding intentional error-path probes.
    # Denominator (closure fix S3): the driver's per-kind ATTEMPT counts,
    # not the health-sample count. Numerator (fix S4): health failures
    # (status != 200 samples) + every recorded request-level/driver error.
    total_attempts = sum(counts.values())
    bad_health = sum(1 for r in health if r.get("status") != 200)
    request_errors = sum(1 for r in errors
                         if r.get("kind") in ("mcp", "job", "pty",
                                              "pty-long", "driver"))
    if total_attempts > 0:
        rate = (bad_health + request_errors) / total_attempts
        if rate > 0.001:
            failures.append(f"error rate above 0.1% "
                            f"({bad_health} health failures + "
                            f"{request_errors} MCP/driver errors over "
                            f"{total_attempts} recorded attempts)")
    else:
        failures.append("insufficient request-count evidence "
                        "(driver state lacks per-kind attempt counts)")

    # 5. Restart recovery <= 30 s: server-down EPISODES in the health
    # series (consecutive non-200 samples - every attempt wrote a sample,
    # including transport failures). Driver downtime appears as sample
    # gaps, never as an episode (fix S2/S4: no fabricated outages).
    last_good = None
    in_episode = False
    worst_episode = 0.0
    for r in health:
        ts = parse_ts(r["ts"])
        ok = r.get("status") == 200
        if ok:
            if in_episode:
                worst_episode = max(worst_episode, ts - last_good)
                in_episode = False
            last_good = ts
        elif last_good is not None:
            in_episode = True
    if health and health[-1].get("status") != 200:
        failures.append("the health series ends in an UNRECOVERED episode "
                        "- the server was down when the soak stopped")
    if worst_episode > EPISODE_RECOVERY_BUDGET_S:
        failures.append(f"restart recovery exceeded the 30s budget "
                        f"(worst episode {worst_episode:.0f}s from last "
                        f"healthy to recovered; budget "
                        f"{EPISODE_RECOVERY_BUDGET_S}s incl. sampling slack)")

    # 6. Interrupted jobs/sessions reconciled after every restart: every
    # recorded restart event must show zero stale rows.
    if restarts:
        for i, evt in enumerate(restarts):
            if evt.get("stale_running_jobs") or evt.get("stale_open_sessions"):
                failures.append(
                    f"restart #{i + 1} left unreconciled rows "
                    f"(stale running jobs={evt.get('stale_running_jobs')}, "
                    f"stale open sessions={evt.get('stale_open_sessions')})")
    else:
        failures.append("no restart evidence recorded - plan §2 requires "
                        "daily restarts and a day-7 reboot")

    # 7. Idle PTY sessions gone within 24 h + 1 h; active ones never closed
    # while the server was healthy. The closer is attributed from the
    # restart evidence: closures inside a restart window (graceful shutdown
    # closes every session at stop time) belong to that restart; closures
    # outside any window while the server was up are the idle sweep's work
    # (or a child exit) and must never hit an ACTIVE shell.
    restart_windows = [
        (e.get("gap_start") or 0, e.get("recovered_at") or 0)
        for e in restarts]

    def _in_restart_window(t: float) -> bool:
        return any(g - 120 <= t <= r + 120 for g, r in restart_windows)

    idle_closures = [e for e in shell_events if e.get("kind") == "idle"]
    for e in shell_events:
        closed_t = parse_db_ts(e["closed_at"]) if e.get("closed_at") else None
        if e.get("kind") == "active" and closed_t and not _in_restart_window(closed_t):
            failures.append(
                f"an ACTIVE shell ({e.get('sid')}) was closed while the "
                "server was healthy - the idle sweep (or a child exit) must "
                "never close an active session")
        if e.get("kind") == "idle" and closed_t and e.get("opened_epoch"):
            took = closed_t - e["opened_epoch"]
            if took > SWEEP_BUDGET_S:
                failures.append(f"idle session {e.get('sid')} was closed only "
                                f"after {took / 3600:.1f} h (budget 25 h)")
    mcp_attempts = (counts.get("mcp", 0) + counts.get("job", 0)
                    + counts.get("pty", 0) + counts.get("pty_long", 0))
    if mcp_attempts > 0 and not idle_closures:
        failures.append("no idle-session closure evidence recorded - the "
                        "long-lived idle shell population never produced a "
                        "closure event (driver state or workload defect)")

    inter = state.data.get("interruptions", [])
    print(f"duration          : {elapsed_days:.2f} days "
          f"({len(inter)} driver interruption(s))")
    print(f"samples           : {len(proc)} process, {len(store)} storage, "
          f"{len(health)} health")
    print(f"attempts          : {dict(sorted(counts.items()))} "
          f"(total {total_attempts})")
    print(f"restarts          : {len(restarts)} event(s), "
          f"worst episode {worst_episode:.0f}s")
    print(f"idle closures    : {len(idle_closures)} event(s); "
          f".truncated markers observed: {markers}")
    if failures:
        print("RESULT: FAIL")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("RESULT: PASS - all acceptance criteria met over the full duration")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base-url", default="https://127.0.0.1:3902")
    ap.add_argument("--key-file", help="file containing a uaeg_... agent secret")
    ap.add_argument("--data-dir", default="/var/lib/uaeg")
    ap.add_argument("--metrics-dir", default="/var/lib/uaeg-soak")
    ap.add_argument("--state-file", default="/var/lib/uaeg-soak/state.json")
    ap.add_argument("--duration-days", type=float, default=14.0)
    ap.add_argument("--tls-ca",
                    help="trust anchor for TLS verification (default: "
                         "<data-dir>/tls/self-signed.crt; the driver refuses "
                         "to run with verification disabled)")
    ap.add_argument("--jobs-cap-bytes", type=int, default=4_294_967_296,
                    help="expected exec.max_total_job_bytes on the staging "
                         "host (plan §4.4 job-storage cap)")
    ap.add_argument("--evaluate", action="store_true",
                    help="evaluate recorded metrics instead of running")
    args = ap.parse_args()
    if args.evaluate:
        return evaluate(args)
    try:
        return asyncio.run(run_driver(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
