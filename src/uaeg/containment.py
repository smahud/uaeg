"""Process containment helpers (revocation completeness, PRD FR-012).

Revoking a key must not leave that key's running work behind: an agent whose
key was revoked because of compromise must not keep interactive shells or
background jobs running on the host. These helpers terminate:

- live PTY sessions belonging to the key,
- running background jobs belonging to the key, and
- in-flight synchronous commands belonging to the key,

either from INSIDE the server process (dashboard: graceful, closes PTY
master fds via SessionManager/JobManager) or from OUTSIDE (CLI: direct
process-group signals against the pids persisted in the database).

Rotation is deliberately NOT containment: rotation is routine credential
hygiene where the same agent continues with a new secret.
"""

from __future__ import annotations

import logging
import os
import signal
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import Store

log = logging.getLogger("uaeg.containment")


def _boot_id() -> str:
    """The current kernel boot id, or '' when /proc is unavailable."""
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _proc_start_time(pid: int | None) -> int | None:
    """Kernel start time (clock ticks) of a live process, or None
    (mirrors executor.jobs._proc_start_time)."""
    if not pid:
        return None
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as fh:
            stat = fh.read()
        tail = stat.rsplit(")", 1)
        if len(tail) != 2:
            return None
        fields = tail[1].split()
        return int(fields[19])
    except (OSError, IndexError, ValueError):
        return None


def _read_stamp(stamp_dir: Path, name: str) -> str | None:
    try:
        return (stamp_dir / name).read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return None


def _identity_proven(stamp_dir: Path, pid: int | None) -> bool:
    """P1-1 (enterprise re-audit 2026-12-13): prove that the persisted pid
    still refers to the process UAEG spawned BEFORE signalling it.

    The in-server managers have enforced this since C3/R-05 ((boot_id,
    pid, /proc starttime) identity proofs, 'an unprovable pid is NEVER
    signalled'); the CLI containment path used to signal any pid whose row
    merely postdated the current boot - a same-boot pid recycling (server
    crash, unreaped shim, recycled pid) made `uaeg keys revoke` kill an
    UNRELATED, possibly root-owned process group.

    Strict, mirroring the in-server rule: missing stamps (legacy rows,
    pre-stamping installs), a boot-id mismatch or a starttime mismatch all
    count as UNPROVEN -> the row is reconciled without signalling.
    """
    if not pid:
        return False
    stamped_boot = _read_stamp(stamp_dir, "boot_id") or ""
    current_boot = _boot_id()
    if stamped_boot and current_boot and stamped_boot != current_boot:
        return False  # different kernel boot: the pid was recycled
    expected_start = _read_stamp(stamp_dir, "pid_start")
    if expected_start is None:
        return False  # unstamped (legacy) - identity cannot be established
    try:
        expected = int(expected_start)
    except ValueError:
        return False
    return _proc_start_time(pid) == expected


def _boot_time() -> float | None:
    """Kernel boot time (epoch seconds) from /proc/stat, or None."""
    try:
        with open("/proc/stat", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("btime "):
                    return float(line.split()[1])
    except (OSError, IndexError, ValueError):
        return None
    return None


def _row_predates_current_boot(row: dict[str, Any]) -> bool:
    """True when a DB row was written BEFORE the current kernel boot.

    C2 (audit 2026-12-12): the in-server JobManager stamps a kernel boot id
    per job precisely because PIDs are recycled across reboots. The CLI
    containment path used to signal whatever PID the stale row carried -
    after a reboot (or a crashed server whose rows were never reconciled),
    `uaeg keys revoke` / `uaeg jobs cancel` could SIGTERM/SIGKILL an
    UNRELATED, possibly root-owned process group. Rows whose timestamp
    predates the current boot must never be signalled - they are marked
    closed/interrupted instead (the server's own startup reconciliation
    would reach the same state). When /proc is unavailable (or the row
    carries no timestamp) the legacy behaviour is kept.

    P1-1 (enterprise re-audit 2026-12-13): this timestamp heuristic is no
    longer the operative guard - `_identity_proven` (boot_id + pid start
    time stamps, mirroring the in-server C3/R-05 rule) is. The helper is
    retained as a secondary diagnostic and for the v1.1.0 regression
    suite (tests/test_unit_regression_v110.py) that locks the C2 contract.
    """
    btime = _boot_time()
    if btime is None:
        return False
    created = row.get("created_at") or row.get("started_at") or ""
    if not created:
        return False
    try:
        ts = datetime.fromisoformat(created)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.timestamp() < btime
    except ValueError:
        return False


def _kill_group(pid: int, grace_s: float = 1.5) -> None:
    """SIGTERM the process group, then SIGKILL if it survives the grace."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError, OSError):
                return
        if sig == signal.SIGTERM and grace_s > 0:
            time.sleep(grace_s)


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as fh:
            stat = fh.read()
        tail = stat.rsplit(")", 1)
        if len(tail) == 2:
            state = tail[1].split()[0] if tail[1].split() else "?"
            return state not in ("Z", "X", "x")
        return True
    except (OSError, IndexError):
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False


def key_resources(store: Store, key_id: str) -> dict[str, list[dict[str, Any]]]:
    """Live resources belonging to a key: open sessions + running jobs."""
    # B-2: query OPEN sessions directly. The previous list_sessions(limit=1000)
    # only saw the newest 1000 session rows - once a busy deployment crossed
    # that boundary, a revoked key's older-but-still-open PTY session silently
    # survived CLI revocation (FR-012 regression).
    sessions = [
        s for s in store.open_sessions() if s.get("key_id") == key_id
    ]
    jobs = [j for j in store.running_jobs() if j.get("key_id") == key_id]
    return {"sessions": sessions, "jobs": jobs}


def _job_stamp_dir(job_id: str) -> Path:
    from . import paths

    return paths.jobs_dir() / job_id


def _session_stamp_dir(session_id: str) -> Path:
    from . import paths

    return paths.sessions_dir() / session_id


def exec_marker(key_id: str, pid: int, pid_start: int) -> Path:
    """Marker path of one in-flight synchronous command (written by the
    server while the command runs; see runtime._SyncExec)."""
    from . import paths

    return paths.execs_dir() / key_id / f"{pid}.{pid_start}.{_boot_id()}"


def _kill_sync_execs(key_id: str) -> int:
    """SIGKILL the key's in-flight synchronous commands (out of process).

    Same strict rule as everywhere: the marker must match the current boot
    AND the live process's start time, otherwise nothing is signalled.
    """
    from . import paths

    killed = 0
    try:
        markers = list((paths.execs_dir() / key_id).iterdir())
    except OSError:
        return 0
    for marker in markers:
        pid_s, _, rest = marker.name.partition(".")
        start_s, _, boot = rest.partition(".")
        if not (pid_s.isdigit() and start_s.isdigit()) or boot != _boot_id():
            continue
        pid = int(pid_s)
        if _proc_start_time(pid) != int(start_s):
            continue
        try:
            os.killpg(pid, signal.SIGKILL)
            killed += 1
        except OSError:
            pass
    return killed


def terminate_key_processes(store: Store, key_id: str) -> dict[str, Any]:
    """Out-of-server containment (CLI path): signal the process groups of
    every live session/job owned by the key and persist final statuses.

    Safe to run while the UAEG server is up: the server's own reapers notice
    the dying processes and update state consistently; the watcher for a job
    marked 'cancelled' here stops immediately (final state).

    P1-1 (enterprise re-audit 2026-12-13): a pid is only signalled when its
    persisted (boot_id, pid_start) stamps PROVE it still belongs to the
    recorded process. Unprovable identities (legacy rows without stamps,
    cross-boot rows, recycled pids) are reconciled WITHOUT signalling -
    mirroring the in-server rule that an unprovable pid is never trusted.
    """
    res = key_resources(store, key_id)
    terminated_sessions = 0
    terminated_jobs = 0

    for session in res["sessions"]:
        pid = session.get("pid")
        proven = _identity_proven(_session_stamp_dir(session["session_id"]), pid)
        if not proven:
            # stale or unprovable row - never signal a possibly-recycled pid
            log.warning(
                "containment: session %s identity unproven (pid %s) - "
                "marking closed WITHOUT signalling (pid recycling guard)",
                session.get("session_id"), pid,
            )
            store.update_session(session["session_id"], status="closed", closed=True)
            terminated_sessions += 1
            continue
        if pid:
            try:
                # SIGHUP first: the PTY session leader dies like on a
                # disconnect; escalate to SIGKILL if it lingers.
                try:
                    os.killpg(pid, signal.SIGHUP)
                except (ProcessLookupError, PermissionError, OSError):
                    os.kill(pid, signal.SIGHUP)
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline and _pid_alive(pid):
                    time.sleep(0.05)
                if _pid_alive(pid):
                    _kill_group(pid, grace_s=0.5)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        store.update_session(session["session_id"], status="closed", closed=True)
        terminated_sessions += 1

    for job in res["jobs"]:
        job_id = job["job_id"]
        # N6 (final audit 2026-12-13): ``res`` was read BEFORE signalling; the
        # server watcher can finalize the job in between. Never overwrite a
        # final state with 'cancelled' (a completed job previously flipped
        # back to cancelled with its exit code NULLed) - re-read and skip.
        current = store.get_job(job_id)
        if current is None or current.get("status") in (
            "completed", "failed", "cancelled", "interrupted",
        ):
            continue
        # Mark cancelled BEFORE killing so the server watcher cannot race
        # the kill into 'interrupted'.
        store.update_job(job_id, "cancelled", exit_code=None, finished=True)
        pid = job.get("pid")
        if not _identity_proven(_job_stamp_dir(job_id), pid):
            # stale or unprovable row - never signal a possibly-recycled pid
            log.warning(
                "containment: job %s identity unproven (pid %s) - status "
                "set to cancelled WITHOUT signalling (pid recycling guard)",
                job_id, pid,
            )
            terminated_jobs += 1
            continue
        if pid:
            _kill_group(pid, grace_s=0.6)
            # N6: prefer the shim's own exit record when it managed to write
            # one before dying (mirrors cancel_job_standalone / in-server
            # cancel): the real outcome beats the pessimistic 'cancelled'.
            code = _read_exit_code(job_id)
            if code is not None:
                status = "completed" if code == 0 else "failed"
                store.update_job(job_id, status, exit_code=code, finished=True)
        terminated_jobs += 1

    sync_killed = _kill_sync_execs(key_id)

    if terminated_sessions or terminated_jobs or sync_killed:
        log.warning(
            "containment for key %s: terminated %d session(s), %d job(s), "
            "%d in-flight command(s)",
            key_id, terminated_sessions, terminated_jobs, sync_killed,
        )
    return {
        "terminated_sessions": terminated_sessions,
        "terminated_jobs": terminated_jobs,
        "terminated_sync_execs": sync_killed,
    }


def _read_exit_code(job_id: str) -> int | None:
    """The shim's exit code, when its exit file exists (containment N6)."""
    try:
        from . import paths

        return int(
            (paths.jobs_dir() / job_id / "exit").read_text(encoding="ascii").strip()
        )
    except (OSError, ValueError):
        return None


def cancel_job_standalone(store: Store, job_id: str) -> dict[str, Any] | None:
    """Cancel a background job from outside the server process (CLI path).

    Returns the final job row, or None when the job_id is unknown.
    """
    job = store.get_job(job_id)
    if not job:
        return None
    if job["status"] in ("completed", "failed", "cancelled", "interrupted"):
        return job
    store.update_job(job_id, "cancelled", exit_code=None, finished=True)
    pid = job.get("pid")
    if not _identity_proven(_job_stamp_dir(job_id), pid):
        # stale or unprovable row - never signal a possibly-recycled pid
        log.warning(
            "containment: job %s identity unproven (pid %s) - status set to "
            "cancelled WITHOUT signalling (pid recycling guard)",
            job_id, pid,
        )
        return store.get_job(job_id) or job
    if pid:
        _kill_group(pid, grace_s=0.8)
        # If the shim managed to write its exit file before dying, prefer
        # the real outcome (mirrors the in-server JobManager.cancel).
        exit_path = None
        try:
            from . import paths

            exit_path = paths.jobs_dir() / job_id / "exit"
            code = int(exit_path.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            code = None
        if code is not None:
            status = "completed" if code == 0 else "failed"
            store.update_job(job_id, status, exit_code=code, finished=True)
    return store.get_job(job_id) or job


def kill_session_standalone(store: Store, session_id: str) -> dict[str, Any] | None:
    """Terminate a PTY session from outside the server process (CLI path).

    Sends SIGHUP (then SIGKILL) to the session leader's process group and
    records the closed status. The server (if running) observes the exit and
    releases its master fd. Returns the session row, or None if unknown.
    """
    session = store.get_session(session_id)
    if not session:
        return None
    if session["status"] != "open":
        return session
    pid = session.get("pid")
    if not _identity_proven(_session_stamp_dir(session_id), pid):
        # stale or unprovable row - never signal a possibly-recycled pid
        log.warning(
            "containment: session %s identity unproven (pid %s) - status set "
            "to closed WITHOUT signalling (pid recycling guard)",
            session_id, pid,
        )
        store.update_session(session_id, status="closed", closed=True)
        return store.get_session(session_id) or session
    if pid:
        try:
            try:
                os.killpg(pid, signal.SIGHUP)
            except (ProcessLookupError, PermissionError, OSError):
                os.kill(pid, signal.SIGHUP)
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and _pid_alive(pid):
                time.sleep(0.05)
            if _pid_alive(pid):
                _kill_group(pid, grace_s=0.5)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    store.update_session(session_id, status="closed", closed=True)
    return store.get_session(session_id) or session
