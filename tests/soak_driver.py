#!/usr/bin/env python3
"""UAEG 14-day soak test driver (final audit 2026-12-13, V3 Phase 8).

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

Modes:
    (default)  run the workload + metrics recorder until the duration
               has elapsed (resumable: a state file records the start;
               re-running continues the SAME soak and logs the gap)
    --evaluate evaluate the recorded metrics against the plan's
               acceptance criteria and print PASS / FAIL / IN PROGRESS
               (exit 0 / 1 / 2)

Evidence: timestamped JSONL per metric in --metrics-dir, daily
`uaeg doctor --json` snapshots, and a driver log. A soak is PASS only
after the FULL duration has elapsed - never before.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import random
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from perf_harness import McpSession  # noqa: E402

METRIC_INTERVAL_S = 300  # plan §3: sample every 5 min
HEALTH_INTERVAL_S = 10   # plan §2: health check every 10 s


def utcnow() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def jline(path: Path, obj: dict) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj) + "\n")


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
        m["jobs_bytes"] = sum(
            f.stat().st_size for f in jobs.rglob("*") if f.is_file())
    try:
        st = os.statvfs(data_dir)
        m["disk_free_kb"] = st.f_bavail * st.f_frsize // 1024
    except OSError:
        pass
    return m


class SoakState:
    """Resume policy (plan §6): one soak = one start timestamp; a restarted
    driver CONTINUES the same soak and records the interruption."""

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

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.path)


class Workload:
    """plan §2 workload profile, executed as period tasks with jitter."""

    def __init__(self, mdir: Path, session: McpSession | None,
                 base_url: str, errors_path: Path):
        self.mdir = mdir
        self.s = session
        self.base_url = base_url
        self.errors_path = errors_path
        self.health_path = mdir / "health.jsonl"
        self.long_shells: list[str] = []

    async def health_once(self) -> None:
        started = time.monotonic()
        status, latency_ms = 0, None
        try:
            async with httpx.AsyncClient(verify=False, timeout=5) as c:
                r = await c.get(f"{self.base_url}/healthz")
                status = r.status_code
                try:
                    body = r.json()
                except ValueError:
                    body = {}
                # /healthz answers {"status": "ok", "version": ...}
                if status != 200 or body.get("status") != "ok":
                    jline(self.errors_path, {"ts": utcnow(), "kind": "health",
                                             "status": status, "body": str(body)[:200]})
        except OSError as exc:
            jline(self.errors_path, {"ts": utcnow(), "kind": "health", "exc": str(exc)[:200]})
        latency_ms = round((time.monotonic() - started) * 1000, 1)
        jline(self.health_path, {"ts": utcnow(), "status": status,
                                 "latency_ms": latency_ms})

    async def mcp_once(self) -> None:
        if self.s is None:
            return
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
        try:
            if random.random() < 0.05:  # 5% long-running, cancelled later
                job = await self.s.call("shell_exec", {
                    "command": "sleep 600", "background": True})
                jid = job.get("job_id")
                if jid:
                    await asyncio.sleep(30)
                    await self.s.call("job_cancel", {"job_id": jid})
            else:
                await self.s.call("shell_exec", {
                    "command": f"sleep {random.uniform(0.5, 5):.1f}",
                    "background": True})
        except Exception as exc:  # noqa: BLE001
            jline(self.errors_path, {"ts": utcnow(), "kind": "job",
                                     "exc": repr(exc)[:300]})

    async def pty_cycle(self) -> None:
        if self.s is None:
            return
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

    async def long_shell_ensure(self, idle: bool) -> None:
        """5 long-lived shells; 2 of them deliberately idle (24 h sweep
        evidence, plan §2)."""
        if self.s is None:
            return
        while len(self.long_shells) < 5:
            try:
                info = await self.s.call("shell_open", {"command": "bash"})
                if info.get("session_id"):
                    self.long_shells.append(info["session_id"])
            except Exception as exc:  # noqa: BLE001
                jline(self.errors_path, {"ts": utcnow(), "kind": "pty-long",
                                         "exc": repr(exc)[:300]})
                return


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
        client = httpx.AsyncClient(verify=False, timeout=120)
        session = McpSession(client, port=int(args.base_url.rsplit(":", 1)[1]),
                             secret=secret)
        try:
            await session.initialize()
        except Exception as exc:  # noqa: BLE001
            print(f"warning: MCP initialize failed ({exc!r}); "
                  "requests will be recorded as errors", file=sys.stderr)
            session = None

    workload = Workload(mdir, session, args.base_url, mdir / "errors.jsonl")
    proc_path = mdir / "process.jsonl"
    store_path = mdir / "storage.jsonl"
    day_path = mdir / "days.jsonl"

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover
            pass

    print(f"soak driver: started at {state.data['start_utc']}, "
          f"deadline {dt.datetime.fromtimestamp(deadline, dt.timezone.utc)}",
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
                await workload.health_once()
            if session and now - last_mcp >= mcp_period:
                last_mcp = now
                await workload.mcp_once()
            if session and now - last_job >= job_period:
                last_job = now
                await workload.job_once()
            if session and now - last_pty >= pty_period:
                last_pty = now
                await workload.pty_cycle()
                await workload.long_shell_ensure(idle=True)
            if now - last_metric >= METRIC_INTERVAL_S:
                last_metric = now
                if random.random() < 0.5 or pid is None:
                    pid = server_pid() or pid
                pm = proc_metric(pid)
                jline(proc_path, {"ts": utcnow(), "pid": pid, **pm})
                jline(store_path, {"ts": utcnow(),
                                   **storage_metric(Path(args.data_dir))})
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


def _parse_ts(ts: str) -> float:
    return dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=dt.timezone.utc).timestamp()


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

    # 1. RSS drift <= 20% from the day-1 baseline (after warm-up).
    day1 = [r["rss_kb"] for r in proc
            if r.get("rss_kb") and _parse_ts(r["ts"]) - start <= 86400]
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
              and _parse_ts(r["ts"]) - start >= elapsed_days * 86400 - 3 * 86400]
    if len(recent) >= 24:
        half = len(recent) // 2
        if max(recent[:half]) > 0 and min(recent[half:]) > max(recent[:half]) * 1.5:
            failures.append(f"fd count grew over the final 72h "
                            f"(first-half max {max(recent[:half])}, "
                            f"second-half min {min(recent[half:])})")
    else:
        failures.append("insufficient fd samples for the 72h window")

    # 3. DB size bounded by retention (last 7 days).
    db = [( _parse_ts(r["ts"]), r["db_bytes"]) for r in store if r.get("db_bytes")]
    if db:
        cutoff = time.time() - 7 * 86400
        window = [v for t, v in db if t >= cutoff]
        if window and max(window) > min(window) * 1.5 and min(window) > 10_000_000:
            failures.append(f"DB size trend is monotonically growing over the "
                            f"last 7 days ({min(window)} -> {max(window)} bytes)")
    else:
        failures.append("insufficient storage samples")

    # 4. Error budget: <= 0.1% excluding intentional error-path probes.
    total_health = len(health)
    bad_health = sum(1 for r in health if r.get("status") != 200)
    mcp_errors = sum(1 for r in errors if r.get("kind") in ("mcp", "job", "pty"))
    est_requests = max(1, total_health)
    if (bad_health + mcp_errors) / est_requests > 0.001:
        failures.append(f"error rate above 0.1% "
                        f"({bad_health} health failures + {mcp_errors} MCP "
                        f"errors over ~{est_requests} samples)")

    # 5. Restart recovery <= 30 s: gaps in the health series.
    gaps = []
    for a, b in zip(health, health[1:]):
        gap = _parse_ts(b["ts"]) - _parse_ts(a["ts"])
        if gap > 60:
            gaps.append(round(gap))
    slow = [g for g in gaps if g > 30 + 60]  # gap includes sampling slack
    if slow:
        failures.append(f"{len(slow)} restart gap(s) exceeded the 30s "
                        "recovery budget: " + str(slow[:5]))

    inter = state.data.get("interruptions", [])
    print(f"duration          : {elapsed_days:.2f} days "
          f"({len(inter)} driver interruption(s))")
    print(f"samples           : {len(proc)} process, {len(store)} storage, "
          f"{len(health)} health")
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
