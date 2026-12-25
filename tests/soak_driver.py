#!/usr/bin/env python3
"""UAEG 14-day soak test driver (closure round 2, 2026-12-14).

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

Preflight (follow-up audit fixes F1/F2): NOTHING is persisted and the
soak clock is never started until (1) the TLS trust anchor resolves,
(2) the SSL context validates it, (3) a valid ``uaeg_`` agent key is
read from --key-file, and (4) the authenticated MCP session
initializes successfully. A failed preflight exits non-zero WITHOUT
creating start_epoch, appending interruption history or otherwise
consuming soak duration, and a health-only run (session=None) is never
possible: an authenticated MCP workload is mandatory.

Residual closure round (2026-12-15, findings A1-A7): explained
    downtime intervals are MERGED before coverage arithmetic and every
    monitoring gap is judged by its UNEXPLAINED residual; restart
    classification is identity-based (an outage with an unchanged
    identity is recorded as an outage, never as a restart); an incomplete
    server identity is UNKNOWN, never fabricated zeros; idle PTY
    closure evidence must cover the FULL tracked population and the
    persisted registry; daily doctor snapshots are validated against the
    real uaeg.doctor/v1 contract; storage samples must carry their
    mandatory metrics; and job reconciliation treats unreadable /proc
    entries and missing identity stamps as UNKNOWN, never as dead
    processes.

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
elapsed - never before - and (F3) only when the recorded evidence
demonstrates the PLANNED workload rates, metric coverage, daily doctor
snapshots and the restart schedule; elapsed wall-clock time alone has
never been sufficient.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import math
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

# ----------------------------------------------------------------------
# F3: expected workload volumes, derived from report/V3_SOAK_TEST_PLAN.md
# §2. The evaluator's minimum per-kind ATTEMPT counts are derived from
# these rates and the actual PERSISTED driver counters (state.counts) -
# the counters are per WORKLOAD ATTEMPT (one mcp_once/job_once/pty_cycle
# execution), never per protocol subcall: a PTY cycle legitimately issues
# shell_open/input/output/close as ONE recorded attempt.
# ----------------------------------------------------------------------
PLAN_RATES_PER_DAY = {
    "health": 86400 // HEALTH_INTERVAL_S,  # 8,640 (every 10 s)
    "mcp": 6000,                            # plan §2
    "job": 200,                             # plan §2
    "pty": 40,                              # plan §2
}

# Documented coverage tolerance (F3): planned daily service restarts,
# the day-7 OS reboot and short, RECORDED driver interruptions are
# legitimate downtime; the floors below absorb their aggregate effect
# (a daily restart is ~1 min = 0.07% of a day). Anything beyond that
# shows up as an explicit coverage failure - it is never silently
# accepted.
WORKLOAD_COVERAGE_FLOOR = 0.95
METRIC_COVERAGE_FLOOR = 0.95
# A monitoring gap may not exceed 3x the planned sampling interval
# unless a recorded driver interruption or restart window explains it.
MAX_GAP_INTERVALS = 3
# A restart window explains at most 15 minutes of monitoring gap (an
# ordinary restart recovers in <= 30 s; a VPS reboot takes minutes) -
# downtime beyond that is unexplained by any single restart event.
RESTART_WINDOW_EXPLAIN_CAP_S = 900
# A UTC calendar day needs a doctor snapshot when it covers at least
# this much soak time (sub-minute slivers at the window edges excluded).
DOCTOR_DAY_MIN_OVERLAP_S = 60
# A6: the metrics a storage.jsonl row must carry to count as a VALID
# storage sample: database size, audit row count, active-job count, open
# session count and the disk-free measurement. A missing (None) field
# is UNAVAILABLE evidence - distinct from a legitimate zero value,
# which is complete evidence.
STORAGE_REQUIRED_FIELDS = (
    "db_bytes", "audit_rows", "active_jobs", "open_sessions",
    "disk_free_kb",
)


def utcnow() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_db_ts(ts: str) -> float:
    """Parse the store's ISO timestamps (millisecond precision, UTC)."""
    return dt.datetime.fromisoformat(ts).timestamp()


def parse_ts(ts: str) -> float:
    return dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=dt.timezone.utc).timestamp()


def _merge_intervals(intervals: list[tuple[float, float]]) \
        -> list[tuple[float, float]]:
    """A1: the UNION of downtime intervals - overlapping or ADJACENT
    intervals collapse into one, so the same second of downtime is never
    counted twice in coverage arithmetic."""
    out: list[tuple[float, float]] = []
    for g, r in sorted(intervals):
        if g > r:
            continue  # defensive: a reversed pair is not an interval
        if out and g <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], r))
        else:
            out.append((g, r))
    return out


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


# ----------------------------------------------------------------------
# F2: the authenticated workload is mandatory - the key file is
# validated BEFORE any client is created or any state is touched, and
# the error messages never contain the secret itself.
# ----------------------------------------------------------------------
def read_key_file(path: str | None) -> tuple[str | None, str]:
    """Validate --key-file (F2). Returns (secret, error); exactly one is
    non-empty. A missing file, an unreadable file, an empty file or a
    file without a ``uaeg_`` token is a fatal preflight error - a soak
    may never degrade into a health-only run."""
    if not path:
        return None, "no --key-file given"
    try:
        text = Path(path).read_text()
    except OSError as exc:
        return None, f"key file {path} cannot be read ({exc.strerror})"
    for word in text.split():
        if word.startswith("uaeg_"):
            return word, ""
    return None, f"key file {path} contains no uaeg_ agent key"


# ----------------------------------------------------------------------
# Linux process identity (F4/F5/F6)
# ----------------------------------------------------------------------
def _boot_id() -> str:
    """The current kernel boot id, or '' when /proc is unavailable."""
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def parse_stat_fields(stat: str) -> list[str] | None:
    """Whitespace-split fields AFTER the comm of a /proc/<pid>/stat line:
    index 0 = state, 1 = PPID, 2 = pgrp, 3 = session, ..., 19 = starttime
    (field 22 of stat(5)). F6: the old parser read index 3 (session) and
    called it the parent PID. Process names containing spaces and
    parentheses are safe: comm is everything between the first '(' and
    the LAST ')' (the trailing numeric fields never contain ')'), so
    rsplit(')', 1) is the correct parse."""
    if ")" not in stat:
        return None
    fields = stat.rsplit(")", 1)[1].split()
    return fields or None


def _proc_start_time(pid: int | None) -> int | None:
    """Kernel start time (clock ticks) of a live process, or None
    (mirrors uaeg.containment._proc_start_time)."""
    if not pid:
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    fields = parse_stat_fields(stat)
    if fields is None or len(fields) < 20:
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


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


def server_identity() -> tuple[int, int, str] | None:
    """(pid, kernel start ticks, boot id) - F4: detects a server restart
    even between two health probes and even across a driver restart, and
    distinguishes an ordinary service restart (pid/start change, same
    boot) from an OS reboot (boot id change). A3: an identity whose
    process start time cannot be read, or whose boot id is unavailable,
    is UNKNOWN (None) - a zero start time or an empty boot id would be
    fabricated identity evidence, never valid components."""
    pid = server_pid()
    if pid is None:
        return None
    start = _proc_start_time(pid)
    boot = _boot_id()
    if start is None or not boot:
        return None
    return (pid, start, boot)


def _identity_complete(ident) -> bool:
    """A usable process identity (A3): a positive pid, a NON-ZERO process
    start time and a non-empty boot id. Zero or empty components are
    fabricated placeholders, not identity evidence."""
    try:
        pid, start, boot = ident[0], ident[1], ident[2]
    except (TypeError, IndexError):
        return False
    return (isinstance(pid, int) and pid > 0
            and isinstance(start, int) and start > 0
            and isinstance(boot, str) and bool(boot.strip()))


def identity_changed(prev: list, cur: list) -> bool:
    """True when the persisted and observed identities PROVE a restart:
    a PID change, a process start-time change (same boot, PID reuse) or a
    boot-id change (OS reboot). A3: an incomplete identity on either
    side is inconclusive - an empty-to-valid identity transition is
    never a confirmed restart."""
    if not _identity_complete(prev) or not _identity_complete(cur):
        return False
    if prev[:2] != cur[:2]:
        return True
    return prev[2] != cur[2]


def page_size() -> int:
    """The kernel's page size in bytes (F6): os.sysconf replaces the
    hardcoded 4-KiB assumption - 64-KiB-page hosts would otherwise
    report RSS 16x too small."""
    try:
        return os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError):
        return 4096


def _proc_entries() -> list[Path] | None:
    try:
        return list(Path("/proc").iterdir())
    except OSError:
        return None


def proc_metric(pid: int | None) -> dict:
    """F6: RSS (statm pages x ACTUAL page size), fd count and the number
    of direct children (PPID match - index 1 after the comm, previously
    misread as index 3 = session id). Disappearing processes yield None
    fields; malformed /proc entries are skipped, never fatal."""
    if pid is None:
        return {"rss_kb": None, "fds": None, "children": None}
    rss = fds = None
    try:
        with open(f"/proc/{pid}/statm", encoding="ascii") as fh:
            rss = int(fh.read().split()[1]) * page_size() // 1024
    except (OSError, IndexError, ValueError):
        pass
    try:
        fds = len(os.listdir(f"/proc/{pid}/fd"))
    except OSError:
        pass
    children = None
    entries = _proc_entries()
    if entries is not None:
        children = 0
        for p in entries:
            if not p.name.isdigit():
                continue
            try:
                fields = parse_stat_fields((p / "stat").read_text())
            except OSError:
                continue  # process disappeared mid-scan
            if not fields:
                continue  # malformed stat: skip this entry, keep counting
            try:
                if int(fields[1]) == pid:  # index 1 = PPID (F6)
                    children += 1
            except ValueError:
                continue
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


# ----------------------------------------------------------------------
# F5: restart reconciliation FAILS CLOSED. stale_counts() used to return
# ZERO stale rows whenever the database was missing, unreadable or the
# query failed - evidence errors were silently converted into "clean".
# reconcile() returns an explicit status instead, and the evaluator
# treats every non-'ok' status as UNKNOWN (never as zero stale rows).
# ----------------------------------------------------------------------
def _read_stamp_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return None


def _job_survival(data_dir: Path, job_id: str, pid: int | None) -> str:
    """Classify a 'running' job row observed after a restart:
    'alive' (the persisted (boot_id, pid_start) stamps prove the SAME
    process is still running - legitimately survived), 'dead' (the pid
    is gone, or provably not our process), 'recycled' (a DIFFERENT
    process now owns the pid - boot-id or start-time mismatch), or
    'unknown' (F5C PID-reuse protection + A7: the identity cannot be
    established for a live pid - legacy unstamped rows, a missing boot
    or start stamp, an unavailable current boot id, or an UNREADABLE
    /proc entry - so survival must never be claimed, and death must
    never be confirmed either). Mirrors uaeg's own strict identity rule
    (boot_id + pid + start time), never /proc/<pid> existence alone."""
    if not pid:
        return "dead"
    stamp_dir = Path(data_dir) / "jobs" / str(job_id)
    stamped_boot = _read_stamp_text(stamp_dir / "boot_id") or None
    stamped_start = _read_stamp_text(stamp_dir / "pid_start")
    if not Path(f"/proc/{pid}").exists():
        return "dead"  # the pid is gone: a confirmed death
    if stamped_start is None or stamped_boot is None:
        # Unstamped/legacy row with a live pid: /proc existence proves
        # nothing (the pid may be reused) - UNKNOWN, not survived. A7: a
        # missing boot-id stamp is just as inconclusive as a missing
        # start stamp; neither proves survival.
        return "unknown"
    current_boot = _boot_id()
    if not current_boot:
        return "unknown"  # no boot identity available: inconclusive (A7)
    if stamped_boot != current_boot:
        return "recycled"  # different kernel boot: the pid was reused
    try:
        expected = int(stamped_start)
    except ValueError:
        return "unknown"
    live_start = _proc_start_time(pid)
    if live_start is None:
        return "unknown"  # pid alive, stat unreadable: NOT dead (A7)
    return "alive" if live_start == expected else "recycled"


def reconcile(data_dir: Path, cutoff_epoch: float) -> dict:
    """Restart-reconciliation evidence (plan §4.6, F5), computed against
    the live database with an EXPLICIT status:

      ok                - counts are valid (PASS requires this and zero
                          stale rows)
      db-unavailable    - no database file at all
      db-unreadable     - the file cannot be opened (permissions/IO)
      db-corrupt        - opened but not a usable SQLite database
      query-failed      - the query failed (missing tables/columns, ...)
      identity-unproven - a 'running' job's process identity cannot be
                          established (PID reuse protection)

    After a restart, no job that was running before the cut-off may
    still be reported 'running' without a PROVEN live process, and no
    session opened before the cut-off may still be 'open'. Jobs that
    legitimately survive a restart (reattached, identity proven) stay
    'running' and are excluded. Unavailable evidence is UNKNOWN - it is
    never zero.
    Blind spot (documented): the cut-off is the last successful health
    check before the outage, so jobs spawned in the final sampling
    interval (<= 10 s) before the crash escape the count."""
    data_dir = Path(data_dir)
    db = data_dir / "uaeg.db"
    out: dict = {"status": "ok", "stale_running_jobs": None,
                 "stale_open_sessions": None}
    if not db.is_file():
        out["status"] = "db-unavailable"
        out["detail"] = f"{db} not found - reconciliation evidence is " \
                        "UNKNOWN, not clean"
        return out
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        out["status"] = "db-unreadable"
        out["detail"] = f"cannot open {db}: {exc}"
        return out
    try:
        cutoff = dt.datetime.fromtimestamp(
            cutoff_epoch, dt.timezone.utc).isoformat(timespec="milliseconds")
        out["running_jobs_at_check"] = con.execute(
            "SELECT COUNT(*) FROM jobs WHERE status='running'").fetchone()[0]
        rows = con.execute(
            "SELECT job_id, pid FROM jobs WHERE status='running' "
            "AND started_at < ?", (cutoff,)).fetchall()
        stale: list[str] = []
        unproven: list[str] = []
        for job_id, pid in rows:
            verdict = _job_survival(data_dir, job_id, pid)
            if verdict in ("dead", "recycled"):
                stale.append(str(job_id))
            elif verdict == "unknown":
                unproven.append(str(job_id))
        out["unproven_running_jobs"] = unproven
        if unproven:
            out["status"] = "identity-unproven"
            out["detail"] = ("process identity cannot be established for "
                             "running job(s): " + ", ".join(unproven))
        out["stale_running_jobs"] = len(stale)
        out["stale_open_sessions"] = con.execute(
            "SELECT COUNT(*) FROM sessions WHERE status='open' "
            "AND created_at < ?", (cutoff,)).fetchone()[0]
    except sqlite3.DatabaseError as exc:
        msg = str(exc).lower()
        if ("not a database" in msg or "malformed" in msg
                or "encrypted" in msg):
            out["status"] = "db-corrupt"
            out["detail"] = f"database is not readable as SQLite: {exc}"
        else:  # e.g. "no such table", "no such column", I/O errors
            out["status"] = "query-failed"
            out["detail"] = f"reconciliation query failed: {exc}"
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


# ----------------------------------------------------------------------
# F4: restart events carry an explicit type and reconciliation evidence
# ----------------------------------------------------------------------
def _classify_restart(old, new) -> tuple[str, bool]:
    """A2: classify an observed recovery from PROCESS IDENTITY evidence -
    health-check recovery alone never proves a restart. Returns
    (type, confirmed):

      os-reboot         boot id changed between the two identities
      service-restart   pid or process start time changed, same boot
      outage            both identities are complete and UNCHANGED - the
                        health check failed for another reason (network,
                        proxy, health endpoint); preserved as a separate
                        event type, never counted as a restart
      unknown           identity evidence missing or incomplete on
                        either side - inconclusive

    Only the confirmed types are restart evidence for the evaluator."""
    if old and new and _identity_complete(old) and _identity_complete(new):
        if old[2] != new[2]:
            return "os-reboot", True
        if old[:2] != new[:2]:
            return "service-restart", True
        return "outage", False
    return "unknown", False


def build_restart_event(detected: str, gap_start: float, recovered_at: float,
                        data_dir: Path, prev_identity=None,
                        new_identity=None) -> dict:
    """Build one restart/outage event. 'type' comes from the identity
    evidence (A2): an OS reboot (boot id change), an ordinary service
    restart (pid/start-time change), an OUTAGE (identity unchanged - the
    server never restarted) or UNKNOWN (incomplete identity, A3) - and
    the reconciliation evidence is the structured F5 result (never a
    bare zero)."""
    evt: dict = {
        "ts": utcnow(),
        "detected": detected,
        "gap_start": gap_start,
        "recovered_at": recovered_at,
        "down_s": round(recovered_at - gap_start, 1),
    }
    old = list(prev_identity) if prev_identity else None
    new = list(new_identity) if new_identity else None
    if old:
        evt["server_before"] = old
    if new:
        evt["server_after"] = new
    evt["type"], evt["confirmed"] = _classify_restart(old, new)
    evt.update(reconcile(Path(data_dir), gap_start))
    return evt


class ServerRestartTracker:
    """F4: a server restart that completes ENTIRELY between two health
    probes (every sampled check HTTP 200) is still detected. Every probe
    also observes the server's (boot id, pid, start ticks) identity and
    compares it with the PERSISTED identity BEFORE overwriting it, so
    restart events are recorded even when the health polling interval
    missed the outage. Events and identities survive driver
    interruptions (state.json + restarts.jsonl)."""

    def __init__(self, state: SoakState, restarts_path: Path, data_dir: Path,
                 last_health: dict | None):
        self.state = state
        self.restarts_path = Path(restarts_path)
        self.data_dir = Path(data_dir)
        self.episode = ServerWatch(last_health)
        self._prev: list | None = state.data.get("server")

    def _adopt(self, identity: list, *, save: bool = True) -> None:
        """Persist the new identity - only AFTER the previous identity
        was fully processed (compared, and any restart event recorded)."""
        self._prev = identity
        self.state.data["server"] = identity
        if save:
            self.state.save()

    def observe_health(self, ok: bool, ts: float) -> dict | None:
        """Process one health result plus one identity observation.
        Returns the restart event dict when one was recorded, else
        None. Identity None (server identity unavailable) keeps the
        previous identity - it never fabricates a restart nor hides one."""
        evt = self.episode.observe(ok, ts)
        identity = server_identity()
        if evt is not None:
            rec = build_restart_event(
                "health-episode-recovery", evt["gap_start"],
                evt["recovered_at"], self.data_dir,
                prev_identity=self._prev, new_identity=identity)
            jline(self.restarts_path, rec)
            if identity is not None:
                self._adopt(list(identity))
            return rec
        # No bad->good transition: check whether the server restarted
        # entirely BETWEEN two probes (F4) - invisible to the health
        # series because every sample returned HTTP 200.
        if identity is None:
            return None
        cur = list(identity)
        if self._prev is None or not _identity_complete(self._prev):
            # A3: an unavailable or incomplete persisted identity
            # (legacy 2-field state, a fabricated zero start) proves
            # nothing - the first COMPLETE observation replaces it
            # WITHOUT recording a restart: an empty-to-valid identity
            # transition is evidence of nothing.
            self._adopt(cur)
            return None
        if identity_changed(self._prev, cur):
            gap_start = (self.episode.last_ok
                         if self.episode.last_ok is not None
                         else ts - HEALTH_INTERVAL_S)
            rec = build_restart_event(
                "identity-change-between-probes", gap_start, ts,
                self.data_dir, prev_identity=self._prev, new_identity=cur)
            jline(self.restarts_path, rec)
            self._adopt(cur)
            return rec
        return None


def note_restart_during_downtime(state: SoakState, mdir: Path,
                                data_dir: Path) -> dict | None:
    """F4: a server restart that happened entirely while the DRIVER was
    down is detected by identity change (boot id / pid / start ticks)
    against the identity persisted in the soak state, and recorded with
    reconciliation evidence that survives the interruption. Recorded
    only when the last recorded health state was GOOD - otherwise the
    episode-recovery path records the restart (with this pre-restart
    identity) as soon as the server recovers."""
    prev = state.data.get("server")
    current = server_identity()
    if not prev or current is None:
        return None
    cur = list(current)
    if not identity_changed(prev, cur):
        return None
    tail = _health_tail(mdir)
    if tail is None or tail.get("status") != 200:
        return None
    cutoff = parse_ts(tail["ts"])
    rec = build_restart_event(
        "identity-change-during-gap", cutoff, time.time(), data_dir,
        prev_identity=prev, new_identity=cur)
    jline(mdir / "restarts.jsonl", rec)
    state.data["server"] = cur
    state.save()
    return rec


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

    # ------------------------------------------------------------------
    # PREFLIGHT (F1/F2): NOTHING is persisted and the soak clock is NEVER
    # started until every mandatory check below has succeeded. A failed
    # preflight must not create or advance start_epoch, append
    # interruption history, or otherwise consume soak duration - a
    # previously recorded valid soak state is left byte-identical.
    # ------------------------------------------------------------------
    # 1. TLS trust anchor (closure fix S1): fail closed, never off.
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
    # 2. the anchor must actually validate as a certificate (F1: a
    #    garbage/corrupt anchor is a preflight failure, not a runtime one)
    try:
        ctx = tls_context(ca)
    except (ssl.SSLError, OSError) as exc:
        print(f"soak driver: TLS trust anchor {ca} is not a loadable "
              f"certificate ({exc!r}) - refusing to run.",
              file=sys.stderr)
        return 2
    # 3. authenticated MCP workload is MANDATORY (F2): a health-only run
    #    is NOT a UAEG soak and may never be reported as one.
    secret, key_error = read_key_file(args.key_file)
    if secret is None:
        print(f"soak driver: {key_error} - an authenticated MCP workload is "
              "mandatory; refusing to run a health-only soak.",
              file=sys.stderr)
        return 2
    # 4. MCP initialization must succeed (a rejected key fails here)
    client = httpx.AsyncClient(verify=ctx, timeout=120)
    session = McpSession(client, port=int(args.base_url.rsplit(":", 1)[1]),
                         secret=secret)
    try:
        await session.initialize()
    except Exception as exc:  # noqa: BLE001 - fatal preflight error (F2)
        await client.aclose()
        print(f"soak driver: MCP initialization failed ({exc!r}) - an "
              "authenticated workload is mandatory; refusing to run a "
              "health-only soak.", file=sys.stderr)
        return 2

    # ------------------------------------------------------------------
    # PREFLIGHT COMPLETE - the soak clock starts/resumes only here (F1).
    # Resumability is preserved: an existing start_epoch is NEVER reset;
    # the driver gap since last_seen is recorded as an interruption.
    # ------------------------------------------------------------------
    now = time.time()
    last_seen = state.data.get("last_seen_epoch")
    state.start(now)
    if last_seen is not None:
        state.note_interruption(max(0.0, now - last_seen))
    state.data["tls"] = {
        "ca": str(ca),
        "sha256": hashlib.sha256(ca.read_bytes()).hexdigest(),
        "model": "pinned-cert (CERT_REQUIRED, chain verified; hostname check "
                 "off - the anchor is the pinned server identity)",
    }
    state.save()
    deadline = state.data["start_epoch"] + args.duration_days * 86400

    workload = Workload(mdir, session, args.base_url, ctx,
                        mdir / "errors.jsonl", state, Path(args.data_dir))
    proc_path = mdir / "process.jsonl"
    store_path = mdir / "storage.jsonl"
    day_path = mdir / "days.jsonl"
    restarts_path = mdir / "restarts.jsonl"

    # F4: a restart that happened entirely while the driver was down is
    # detected from the persisted identity before the tracker takes over.
    down_evt = note_restart_during_downtime(state, mdir, Path(args.data_dir))
    if down_evt is not None:
        print(f"soak driver: server restart during driver downtime recorded "
              f"(type {down_evt.get('type')}, reconciliation "
              f"{down_evt.get('status')}, stale jobs="
              f"{down_evt.get('stale_running_jobs')}, stale sessions="
              f"{down_evt.get('stale_open_sessions')})", flush=True)

    # Health episodes (S2/S4) + between-probe identity checks (F4).
    tracker = ServerRestartTracker(state, restarts_path, Path(args.data_dir),
                                    _health_tail(mdir))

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
    # Fire EVERY workload branch on the first loop pass regardless of host
    # uptime. Seeding the markers with 0.0 made `now - last_X >= period`
    # false on freshly booted hosts (monotonic clock below the job period
    # of 432 s / pty period of 2160 s, e.g. CI runners, a VPS right after
    # a reboot), silently skipping the first job/pty/metric samples.
    last_metric = last_health = last_mcp = last_job = last_pty = float("-inf")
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
                rec = tracker.observe_health(ok, time.time())
                if rec is not None:
                    print(f"soak driver: server restart observed "
                          f"(detected {rec['detected']}, type "
                          f"{rec.get('type')}, down {rec['down_s']}s, "
                          f"reconciliation {rec.get('status')}, stale jobs="
                          f"{rec.get('stale_running_jobs')}, stale sessions="
                          f"{rec.get('stale_open_sessions')})", flush=True)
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
            # daily `uaeg doctor --json` snapshot, taken at the FIRST loop
            # pass of each new UTC day (not only at a 5-min metric tick, so
            # a short final day still leaves doctor evidence) and run in a
            # worker thread so the 10 s health cadence never stalls.
            day = dt.datetime.now(dt.timezone.utc).day
            if day != last_doctor_day:
                last_doctor_day = day
                try:
                    out = await asyncio.to_thread(
                        subprocess.run,
                        ["uaeg", "doctor", "--json"],
                        capture_output=True, text=True, timeout=60,
                    )
                    jline(day_path, {"ts": utcnow(),
                                     "rc": out.returncode,
                                     "doctor": out.stdout[:20000]})
                except OSError:
                    pass
            if now - last_metric >= METRIC_INTERVAL_S:
                last_metric = now
                if random.random() < 0.5 or pid is None:
                    pid = server_pid() or pid
                pm = proc_metric(pid)
                jline(proc_path, {"ts": utcnow(), "pid": pid, **pm})
                jline(store_path, {"ts": utcnow(),
                                   **storage_metric(Path(args.data_dir))})
                workload.poll_long_shells()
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
# Evaluation (plan §4) - PASS only after the FULL duration has elapsed
# AND the recorded evidence demonstrates the PLANNED workload (F3):
# elapsed wall-clock time alone was never sufficient.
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


def _malformed(path: Path) -> int:
    """Count non-empty lines that are not valid JSON (F3B: malformed
    evidence is rejected explicitly, never silently skipped)."""
    if not path.is_file():
        return 0
    bad = 0
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        try:
            json.loads(line)
        except ValueError:
            bad += 1
    return bad


def _row_ts(row: dict) -> float | None:
    try:
        return parse_ts(row["ts"])
    except (KeyError, TypeError, ValueError):
        return None


def _doctor_evidence_problem(doc) -> str:
    """A5: validate one recorded `uaeg doctor --json` snapshot against
    the production contract (src/uaeg/cli.py, uaeg.doctor/v1: checks[]
    with PASS|FAIL, notes[], summary, exit_code). An empty object,
    malformed JSON, missing mandatory fields or failing checks is NOT
    doctor evidence. Returns '' when the snapshot is complete
    successful doctor output, else the reason."""
    if not isinstance(doc, str) or not doc.strip():
        return "no doctor JSON output recorded"
    try:
        payload = json.loads(doc)
    except ValueError:
        return "malformed JSON"
    if not isinstance(payload, dict) or not payload:
        return "empty JSON document"
    if payload.get("schema") != "uaeg.doctor":
        return "not a uaeg.doctor/v1 document (schema missing or wrong)"
    if payload.get("schema_version") != 1:
        return "unsupported schema_version"
    checks = payload.get("checks")
    if not isinstance(checks, list) or not checks:
        return "no checks recorded"
    if any(not isinstance(c, dict) or c.get("status") not in ("PASS", "FAIL")
           for c in checks):
        return "check entries without a PASS/FAIL status"
    summary = payload.get("summary")
    if not isinstance(summary, dict) \
            or not isinstance(summary.get("pass"), int) \
            or not isinstance(summary.get("fail"), int):
        return "no pass/fail summary counts"
    failed = [c for c in checks if c.get("status") == "FAIL"]
    if failed:
        return f"{len(failed)} check(s) FAILED ({failed[0].get('name')})"
    if summary.get("fail"):
        return "summary reports failed checks"
    return ""


def evaluate(args) -> int:
    mdir = Path(args.metrics_dir)
    state = SoakState(Path(args.state_file))
    start = state.data.get("start_epoch")
    if not start:
        print("IN PROGRESS: no soak state found (run the driver first)")
        return 2
    end = start + args.duration_days * 86400
    now = time.time()
    if now < end:
        print(f"IN PROGRESS: {(now - start) / 86400:.2f} of "
              f"{args.duration_days} days elapsed - a soak can only PASS "
              "after the full duration")
        return 2
    elapsed_days = (now - start) / 86400

    failures: list[str] = []
    proc = _series(mdir / "process.jsonl")
    store = _series(mdir / "storage.jsonl")
    health = _series(mdir / "health.jsonl")
    errors = _series(mdir / "errors.jsonl")
    restarts = _series(mdir / "restarts.jsonl")
    shell_events = _series(mdir / "sessions.jsonl")
    days = _series(mdir / "days.jsonl")
    counts = state.data.get("counts") or {}

    # Malformed evidence is rejected (F3B).
    for name in ("process", "storage", "health", "errors", "restarts",
                 "sessions", "days"):
        bad = _malformed(mdir / f"{name}.jsonl")
        if bad:
            failures.append(f"{bad} malformed evidence line(s) in "
                            f"{name}.jsonl - evidence must be clean")

    # Explained downtime (F3B + A1): RECORDED driver interruptions and
    # recorded restart windows are legitimate coverage holes; anything
    # else is an unexplained monitoring gap. A restart window explains at
    # most RESTART_WINDOW_EXPLAIN_CAP_S of gap (see constant). The
    # intervals are MERGED into their union first (overlapping or
    # adjacent ones collapse) so no second of downtime is ever counted
    # twice, and every monitoring gap is judged by the UNEXPLAINED
    # RESIDUAL - the portion of the gap the explained intervals actually
    # cover - never by the mere existence of an overlap: a 60-minute gap
    # containing 30 seconds of restart time is 59.5 minutes UNEXPLAINED.
    explained_raw: list[tuple[float, float]] = []
    for iv in state.data.get("interruptions", []):
        try:
            ended = parse_ts(iv["ended_utc"])
            explained_raw.append((ended - float(iv["gap_seconds"]), ended))
        except (KeyError, TypeError, ValueError):
            pass
    for e in restarts:
        g, r = e.get("gap_start"), e.get("recovered_at")
        if isinstance(g, (int, float)) and isinstance(r, (int, float)) \
                and r > g:
            explained_raw.append((g, min(r, g + RESTART_WINDOW_EXPLAIN_CAP_S)))
    explained = _merge_intervals(explained_raw)

    def _explained_overlap(t0: float, t1: float) -> float:
        return sum(max(0.0, min(t1, r) - max(t0, g)) for g, r in explained)

    def _unexplained_gap(t0: float, t1: float) -> float:
        """A1: the portion of (t0, t1) NOT covered by explained downtime."""
        return (t1 - t0) - _explained_overlap(t0, t1)

    # ---- F3A: workload attempts against the plan §2 rates. The
    # persisted counters are per WORKLOAD ATTEMPT (health probe, MCP
    # request, background job, PTY cycle), never per internal MCP
    # subcall; anything below the floor means the planned workload did
    # not run, whatever the wall clock says.
    for kind, per_day in PLAN_RATES_PER_DAY.items():
        expected = per_day * args.duration_days
        required = math.ceil(expected * WORKLOAD_COVERAGE_FLOOR)
        got = counts.get(kind, 0)
        if got < required:
            failures.append(
                f"insufficient {kind} attempts: {got} recorded, {required} "
                f"required (plan §2 rate {per_day}/day over "
                f"{args.duration_days:.2f} days at a "
                f"{int(WORKLOAD_COVERAGE_FLOOR * 100)}% coverage floor)")
    if not counts.get("pty_long"):
        failures.append("no long-shell workload attempts recorded - the "
                        "plan §2 long-lived shell population never ran")

    # ---- F3B: timestamp-based metric coverage - across the complete
    # soak window, per UTC day, with bounded gaps. The samples planned by
    # §3 are health every 10 s and process/storage every 5 min.
    def _check_series_coverage(name: str, rows: list[dict],
                               interval_s: int) -> None:
        if not rows:
            failures.append(f"no {name} metric samples recorded - "
                            f"{name}.jsonl is missing or empty")
            return
        pts = sorted(t for t in (_row_ts(r) for r in rows)
                     if t is not None and start <= t <= end)
        if not pts:
            failures.append(f"no {name} metric samples inside the soak "
                            "window")
            return
        expected_total = ((end - start) - _explained_overlap(start, end)) \
            / interval_s
        required_total = math.ceil(expected_total * METRIC_COVERAGE_FLOOR)
        if len(pts) < required_total:
            failures.append(
                f"{name} metric coverage: {len(pts)} samples, "
                f"{required_total} required over the soak window "
                f"({int(METRIC_COVERAGE_FLOOR * 100)}% of the plan §3 "
                f"{interval_s}s rate, downtime-adjusted)")
        # per-UTC-day windows
        day_counts: dict[dt.date, int] = {}
        for t in pts:
            key = dt.datetime.fromtimestamp(t, dt.timezone.utc).date()
            day_counts[key] = day_counts.get(key, 0) + 1
        d = dt.datetime.fromtimestamp(start, dt.timezone.utc).date()
        last_d = dt.datetime.fromtimestamp(end, dt.timezone.utc).date()
        while d <= last_d:
            ds = dt.datetime(d.year, d.month, d.day,
                             tzinfo=dt.timezone.utc).timestamp()
            w0, w1 = max(ds, start), min(ds + 86400, end)
            if w1 > w0:
                exp_d = (w1 - w0 - _explained_overlap(w0, w1)) / interval_s
                # Short first/last-day windows: the percentage tolerance is
                # below ONE sample there, while second-truncated stamps and
                # the midnight cut can cost one. Perfect evidence was then
                # rejected depending on the time of day the soak started.
                # Real holes are still caught by the gap checks below.
                req_d = min(math.ceil(exp_d * METRIC_COVERAGE_FLOOR),
                            int(exp_d) - 1)
                got_d = day_counts.get(d, 0)
                if exp_d >= 1 and got_d < req_d:
                    failures.append(f"{name} metric coverage for {d}: "
                                    f"{got_d} samples, {req_d} required")
            d += dt.timedelta(days=1)
        # unexplained gaps (A1): a gap is judged by the UNEXPLAINED
        # RESIDUAL after subtracting the overlap with the merged
        # explained intervals - a 60-min gap holding 30 s of restart
        # time has a 3570 s residual and still fails, never by the mere
        # existence of an overlap.
        max_gap = MAX_GAP_INTERVALS * interval_s
        worst_gap, worst_at, worst_total = 0.0, None, 0.0
        prev_t = pts[0]
        for t in pts[1:]:
            if t - prev_t > max_gap:
                residual = _unexplained_gap(prev_t, t)
                if residual > max_gap and residual > worst_gap:
                    worst_gap, worst_at = residual, prev_t
                    worst_total = t - prev_t
            prev_t = t
        if worst_at is not None:
            failures.append(
                f"unexplained {name} metric gap of {worst_gap:.0f}s after "
                f"{dt.datetime.fromtimestamp(worst_at, dt.timezone.utc)}"
                f" (maximum tolerated {max_gap}s; total gap "
                f"{worst_total:.0f}s; only recorded driver interruptions "
                "and restart windows are excluded)")
        # the monitoring must start and end with the soak (A1: judged by
        # the unexplained residual of the lead/tail, same threshold)
        if _unexplained_gap(start, pts[0]) > max_gap:
            failures.append(f"{name} monitoring started {pts[0] - start:.0f}s "
                           "after the soak began")
        if _unexplained_gap(pts[-1], end) > max_gap:
            failures.append(f"{name} monitoring ended {end - pts[-1]:.0f}s "
                            "before the soak deadline")

    # ---- A6: storage metric completeness - a row missing any mandatory
    # metric is not a valid storage sample: unavailable data (None) is
    # evidence of a measurement failure, distinct from a legitimate
    # zero value. Incomplete rows do not count toward storage coverage.
    store_missing: dict[str, int] = {}
    incomplete_rows = 0
    for r in store:
        miss = [f for f in STORAGE_REQUIRED_FIELDS if r.get(f) is None]
        if miss:
            incomplete_rows += 1
            for f in miss:
                store_missing[f] = store_missing.get(f, 0) + 1
    if incomplete_rows:
        detail = ", ".join(f"{f} missing in {store_missing[f]} sample(s)"
                            for f in STORAGE_REQUIRED_FIELDS
                            if f in store_missing)
        failures.append(
            f"storage metric completeness: {incomplete_rows} of "
            f"{len(store)} sample(s) incomplete ({detail}) - incomplete "
            "rows are not valid storage evidence")
    store_complete = [r for r in store
                      if all(r.get(f) is not None
                             for f in STORAGE_REQUIRED_FIELDS)]

    _check_series_coverage("process", proc, METRIC_INTERVAL_S)
    _check_series_coverage("storage", store_complete, METRIC_INTERVAL_S)
    _check_series_coverage("health", health, HEALTH_INTERVAL_S)

    # ---- F3C: daily `uaeg doctor --json` snapshots - one per UTC
    # calendar day covered by the soak (sub-minute edge slivers aside).
    day_rows: dict[dt.date, list[dict]] = {}
    for r in days:
        t = _row_ts(r)
        if t is not None:
            day_rows.setdefault(dt.datetime.fromtimestamp(
                t, dt.timezone.utc).date(), []).append(r)
    expected_days: list[dt.date] = []
    d = dt.datetime.fromtimestamp(start, dt.timezone.utc).date()
    while d <= dt.datetime.fromtimestamp(end, dt.timezone.utc).date():
        ds = dt.datetime(d.year, d.month, d.day,
                         tzinfo=dt.timezone.utc).timestamp()
        if min(ds + 86400, end) - max(ds, start) >= DOCTOR_DAY_MIN_OVERLAP_S:
            expected_days.append(d)
        d += dt.timedelta(days=1)
    for d in expected_days:
        rows_d = day_rows.get(d, [])
        if not rows_d:
            failures.append(f"no doctor snapshot for {d} - daily "
                            "`uaeg doctor --json` evidence is mandatory "
                            "(plan §3)")
            continue
        for r in rows_d:
            if r.get("rc") != 0:
                failures.append(f"doctor snapshot for {d} exited "
                                f"rc={r.get('rc')}")
                continue
            problem = _doctor_evidence_problem(r.get("doctor"))
            if problem:
                # A5: rc=0 alone is not doctor evidence - the snapshot
                # must be a complete, all-PASS uaeg.doctor/v1 document.
                failures.append(f"doctor snapshot for {d} is not valid "
                                f"doctor evidence: {problem}")

    # 1. RSS drift <= 20% from the day-1 baseline, measured over the
    #    timestamp-defined FINAL 24 HOURS of the soak (F7: the old
    #    proc[-96:] slice was ~8 h of 5-minute samples mislabelled as the
    #    last day). The measurement window must be COMPLETE before the
    #    drift criterion applies.
    day1 = [r["rss_kb"] for r in proc
            if r.get("rss_kb") and start <= (_row_ts(r) or 0) <= start + 86400]
    rss_w0 = max(start, end - 86400)
    rss_pts = [r["rss_kb"] for r in proc
               if r.get("rss_kb") and rss_w0 <= (_row_ts(r) or -1) <= end]
    rss_expected = ((end - rss_w0)
                    - _explained_overlap(rss_w0, end)) / METRIC_INTERVAL_S
    rss_required = math.ceil(rss_expected * METRIC_COVERAGE_FLOOR)
    if not day1:
        failures.append("insufficient RSS samples for the day-1 baseline")
    elif len(rss_pts) < rss_required:
        failures.append(
            f"insufficient RSS coverage in the final 24h window "
            f"({len(rss_pts)}/{rss_required} samples) - the measurement "
            "window must be complete before the drift criterion applies")
    else:
        base = sorted(day1)[len(day1) // 2]
        worst = max(rss_pts)
        if base and worst > base * 1.20:
            failures.append(f"RSS grew {100 * (worst / base - 1):.0f}% "
                            f"(baseline {base} KiB, final-24h max {worst} "
                            "KiB; budget 20%)")

    # 2. fd count: no monotonic growth over the timestamp-defined FINAL
    #    72 HOURS (F3E: the old check accepted 24 samples - ~2 h of
    #    5-minute data - as "the final 72h"). Coverage of the window is
    #    validated before the growth criterion applies.
    fd_w0 = max(start, end - 3 * 86400)
    fd_pts = [r["fds"] for r in proc
              if r.get("fds") is not None
              and fd_w0 <= (_row_ts(r) or -1) <= end]
    fd_expected = ((end - fd_w0)
                   - _explained_overlap(fd_w0, end)) / METRIC_INTERVAL_S
    fd_required = math.ceil(fd_expected * METRIC_COVERAGE_FLOOR)
    if len(fd_pts) < fd_required:
        failures.append(
            f"insufficient fd coverage in the final 72h window "
            f"({len(fd_pts)}/{fd_required} samples) - the window must be "
            "complete before the growth criterion applies")
    else:
        half = len(fd_pts) // 2
        if half >= 1 and max(fd_pts[:half]) > 0 \
                and min(fd_pts[half:]) > max(fd_pts[:half]) * 1.5:
            failures.append(f"fd count grew over the final 72h "
                            f"(first-half max {max(fd_pts[:half])}, "
                            f"second-half min {min(fd_pts[half:])})")

    # 3. DB size bounded by retention (last 7 days of the window).
    # A6: only COMPLETE storage samples participate.
    db = [(t, r["db_bytes"]) for r in store_complete
          if r.get("db_bytes") and (t := _row_ts(r)) is not None]
    if db:
        cutoff = end - 7 * 86400
        window = [v for t, v in db if cutoff <= t <= end]
        if window and max(window) > min(window) * 1.5 and min(window) > 10_000_000:
            failures.append(f"DB size trend is monotonically growing over the "
                            f"last 7 days ({min(window)} -> {max(window)} bytes)")
    else:
        failures.append("insufficient storage samples")

    # 4a. Job storage within caps (plan §4.4); .truncated markers are
    # evidence the per-stream cap engaged (reported, not a failure).
    # A6: only COMPLETE storage samples participate.
    jobs_bytes = [r.get("jobs_bytes") for r in store_complete
                  if r.get("jobs_bytes")]
    if jobs_bytes and max(jobs_bytes) > args.jobs_cap_bytes:
        failures.append(f"job artifact storage exceeded the cap "
                        f"(max {max(jobs_bytes)} > {args.jobs_cap_bytes} bytes)")
    # the marker count is a point-in-time gauge: report its PEAK over the
    # run (the number of .truncated files present at any one moment)
    markers = max((r.get("jobs_truncated_markers") or 0
                   for r in store_complete), default=0)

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
        t = _row_ts(r)
        if t is None:
            continue
        ok = r.get("status") == 200
        if ok:
            if in_episode:
                worst_episode = max(worst_episode, t - last_good)
                in_episode = False
            last_good = t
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

    # 6. Restart evidence (F3D + F5B): not one lucky restart event - the
    # planned SCHEDULE must be evidenced (daily service restarts, the
    # day-7 OS reboot, active jobs during >= 2 restarts), every restart
    # must show SUCCESSFUL reconciliation (zero stale rows), and UNKNOWN
    # reconciliation evidence (missing/corrupt DB, unproven identity,
    # missing status) can never produce a PASS.
    if restarts:
        for i, evt in enumerate(restarts):
            status = evt.get("status")
            stale_jobs = evt.get("stale_running_jobs")
            stale_sessions = evt.get("stale_open_sessions")
            if status != "ok":
                failures.append(
                    f"restart #{i + 1} reconciliation evidence is UNKNOWN "
                    f"(status={status!r}) - unavailable evidence is not "
                    "clean reconciliation; a PASS requires successful "
                    "reconciliation for every recorded restart")
            elif stale_jobs or stale_sessions:
                failures.append(
                    f"restart #{i + 1} left unreconciled rows "
                    f"(stale running jobs={stale_jobs}, "
                    f"stale open sessions={stale_sessions})")
        # daily service restarts: one typed event per FULL UTC day
        evt_days = set()
        for evt in restarts:
            if evt.get("type") == "service-restart":
                t = _row_ts(evt)
                if t is not None:
                    evt_days.add(dt.datetime.fromtimestamp(
                        t, dt.timezone.utc).date())
        d = dt.datetime.fromtimestamp(start, dt.timezone.utc).date()
        while d <= dt.datetime.fromtimestamp(end, dt.timezone.utc).date():
            ds = dt.datetime(d.year, d.month, d.day,
                             tzinfo=dt.timezone.utc).timestamp()
            if ds >= start and ds + 86400 <= end and d not in evt_days:
                failures.append(f"no service-restart evidence for {d} "
                                "(plan §2: daily restarts; partial first/"
                                "last days are exempt)")
            d += dt.timedelta(days=1)
        # day-7 OS reboot: explicit boot-id evidence only - an ordinary
        # service restart is never inferred to be a reboot (F3D)
        if args.duration_days >= 7:
            w0, w1 = start + 6 * 86400, start + 8 * 86400
            reboot = any(
                evt.get("type") == "os-reboot"
                and (t := _row_ts(evt)) is not None and w0 <= t <= w1
                for evt in restarts)
            if not reboot:
                failures.append(
                    "no OS-reboot evidence in the day-7 window ("
                    f"{dt.datetime.fromtimestamp(w0, dt.timezone.utc)} .. "
                    f"{dt.datetime.fromtimestamp(w1, dt.timezone.utc)}) - "
                    "an ordinary service restart is not an OS reboot "
                    "(plan §2)")
        # active jobs present during >= 2 restart tests (plan §2); A2:
        # only CONFIRMED restarts (service-restart/os-reboot) are restart
        # tests - outages and inconclusive identity events are not.
        with_jobs = sum(1 for evt in restarts
                        if evt.get("type") in ("service-restart", "os-reboot")
                        and (evt.get("running_jobs_at_check") or 0) >= 1)
        if with_jobs < 2:
            failures.append(
                f"the restart tests exercised active jobs during only "
                f"{with_jobs} restart(s) - plan §2 requires active jobs "
                "present during >= 2 restarts")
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

    # A4: complete-population evidence - the closure records must cover
    # the plan §2 tracked idle population (LONG_IDLE_COUNT sessions), and
    # every idle session STILL in the persisted registry at the end of
    # the window must either be within its sweep budget (a recent
    # generation awaiting its first sweep) or carry a closure event. One
    # closure event for a single session is not complete evidence.
    registry = state.data.get("long_shells") or []
    closed_idle_sids = {e.get("sid") for e in idle_closures if e.get("sid")}
    tracked_idle = closed_idle_sids | {
        r.get("sid") for r in registry if r.get("kind") == "idle"}
    if mcp_attempts > 0 and len(tracked_idle) < LONG_IDLE_COUNT:
        failures.append(
            f"idle-sweep evidence covers only {len(tracked_idle)} tracked "
            f"idle session(s) - plan §2 requires the complete "
            f"{LONG_IDLE_COUNT}-session idle population to be swept")
    for r in registry:
        if r.get("kind") != "idle" or r.get("sid") in closed_idle_sids:
            continue
        opened = r.get("opened_epoch")
        if opened is None:
            failures.append(f"tracked idle session {r.get('sid')} has no "
                            "opened_epoch in the registry - incomplete "
                            "idle-sweep evidence")
            continue
        if end - opened > SWEEP_BUDGET_S:
            failures.append(
                f"tracked idle session {r.get('sid')} was never swept - "
                f"still open {(end - opened) / 3600:.1f} h after open "
                f"(budget {SWEEP_BUDGET_S / 3600:.0f} h) and no closure "
                "event exists")

    inter = state.data.get("interruptions", [])
    svc = sum(1 for e in restarts if e.get("type") == "service-restart")
    reboots = sum(1 for e in restarts if e.get("type") == "os-reboot")
    outages = sum(1 for e in restarts if e.get("type") == "outage")
    unknown_evts = sum(1 for e in restarts if e.get("type") == "unknown")
    print(f"duration          : {elapsed_days:.2f} days "
          f"({len(inter)} driver interruption(s))")
    print(f"samples           : {len(proc)} process, {len(store)} storage "
          f"({len(store_complete)} complete), {len(health)} health")
    print(f"attempts          : {dict(sorted(counts.items()))} "
          f"(total {total_attempts})")
    print(f"restarts          : {len(restarts)} event(s) "
          f"({svc} service, {reboots} os-reboot, {outages} outage, "
          f"{unknown_evts} unknown), "
          f"worst episode {worst_episode:.0f}s")
    print(f"doctor days       : {len(day_rows)} day(s) with snapshots, "
          f"{len(expected_days)} expected")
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
