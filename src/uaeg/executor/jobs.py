"""Background job management (PRD FR-009).

A background job is a detached process tree that outlives HTTP requests,
client disconnects and UAEG restarts. State on disk per job:

    <data_dir>/jobs/<job_id>/stdout   captured stdout (append)
    <data_dir>/jobs/<job_id>/stderr   captured stderr (append)
    <data_dir>/jobs/<job_id>/pid      pid of the actual command (written by shim)
    <data_dir>/jobs/<job_id>/exit     exit code, written by the shim on finish

In-memory watchers poll each running job's shim so the database reflects
status/exit code promptly. On startup, ``reattach()`` reconciles persisted
metadata with reality: dead pid + exit file  -> final state; dead pid + no
exit file (e.g. reboot or SIGKILL) -> 'interrupted'; live pid with a
PROVABLE (pid_start stamp) identity -> still running and a watcher is
re-attached (R-05: legacy unstamped rows and cross-boot rows are marked
interrupted instead - an unprovable pid is never trusted).
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .. import paths, security as _security
from ..db import Store
from .textpage import decode_page

log = logging.getLogger("uaeg.jobs")

FINAL_STATES = {"completed", "failed", "cancelled", "interrupted"}

_BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
_CGROUP_FILE = "/proc/self/cgroup"
_SYSTEMD_RUN = shutil.which("systemd-run")


def _in_systemd_service() -> bool:
    """True when THIS process runs inside a systemd service unit cgroup.

    Under the shipped unit (KillMode=control-group, the systemd default),
    ``systemctl stop/restart uaeg`` sends SIGTERM/SIGKILL to EVERY process in
    the unit's cgroup. ``start_new_session`` (setsid) does NOT change cgroup
    membership, so background jobs spawned plain would be killed together
    with the service - contradicting PRD FR-009/AT-11 ("jobs survive service
    restarts"). Detection lets spawn() move each job into its own transient
    systemd scope instead (live audit 2026-11-10, finding F5).
    """
    try:
        with open(_CGROUP_FILE, encoding="ascii") as fh:
            return ".service" in fh.read()
    except OSError:
        return False


def _boot_id() -> str:
    """Current kernel boot id (empty when /proc is unavailable)."""
    try:
        with open(_BOOT_ID_PATH, encoding="ascii") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _proc_start_time(pid: int | None) -> int | None:
    """The kernel start time (clock ticks) of a live process, or None.

    C3 (audit 2026-12-13): pid liveness ALONE - even within the same boot -
    cannot prove a persisted pid still refers to the process UAEG spawned:
    pids are recycled within minutes on a busy host. The 22nd field of
    /proc/<pid>/stat (starttime) is unique per process incarnation, so
    (boot_id, pid, starttime) together prove identity. /proc is required
    for this guarantee; without it we conservatively return None and the
    caller keeps the boot-id-only guard.
    """
    if not pid:
        return None
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as fh:
            stat = fh.read()
        tail = stat.rsplit(")", 1)
        if len(tail) != 2:
            return None
        fields = tail[1].split()
        # fields[0] is 'state' (3rd stat field); starttime is the 22nd ->
        # offset 19 from the state field.
        return int(fields[19])
    except (OSError, IndexError, ValueError):
        return None


def _pid_identity_matches(pid: int | None, expected_start: int | None) -> bool:
    """True when the pid is alive AND provably started at expected_start.

    R-05 (re-audit 2026-12-13): liveness alone - even within the same boot
    - cannot prove a persisted pid still refers to the process UAEG spawned:
    pids are recycled within minutes on a busy host. The 22nd field of
    /proc/<pid>/stat (starttime) is unique per process incarnation, so
    (boot_id, pid, starttime) together prove identity.

    Legacy rows WITHOUT a stamped start time (pre-1.1.1) can no longer be
    treated as proven: an unprovable pid is NEVER signalled or re-attached
    (the previous lenient fallback returned True for them). Such jobs are
    marked interrupted at startup reconciliation instead.
    """
    if not pid:
        return False
    if expected_start is None:
        return False  # identity cannot be established - unproven, not trusted
    if not _pid_alive(pid):
        return False
    return _proc_start_time(pid) == expected_start


def _rmtree_quiet(path: Path) -> bool:
    """Best-effort rmtree; True when the tree was removed."""
    try:
        shutil.rmtree(path)
        return True
    except OSError as exc:
        log.warning("job retention: could not remove %s: %s", path, exc)
        return False


def _dir_size(path: Path) -> int:
    """Best-effort recursive size of a directory (0 on any error/absence)."""
    total = 0
    try:
        for entry in path.rglob("*"):
            try:
                if entry.is_file():
                    total += entry.stat().st_size
            except OSError:
                continue
    except OSError:
        return total
    return total


def _dir_stamp(path: Path, row: dict[str, Any] | None) -> float:
    """Sort key for retention: DB started_at when known, else dir mtime."""
    if row and row.get("started_at"):
        try:
            return datetime.fromisoformat(str(row["started_at"])).timestamp()
        except ValueError:
            pass
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _group_alive(pgid: int) -> bool:
    """True while the process group has at least one LIVE (non-zombie) member.

    Used for cancellation escalation (B-3): the DB status was already set to
    'cancelled' before the signals are sent, so only actual process-group
    liveness can decide whether SIGKILL is still needed. Zombies keep their
    pgid after death, so a killpg(pid, 0) probe would over-count them and
    trigger pointless extra SIGKILL rounds; scanning /proc distinguishes
    live members from reaped-pending zombies.
    """
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        # /proc unavailable: fall back to the signal probe (may over-count
        # zombies - a harmless extra SIGKILL to a dead group at worst).
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            with open(f"/proc/{entry.name}/stat", encoding="ascii") as fh:
                stat = fh.read()
        except OSError:
            continue
        tail = stat.rsplit(")", 1)
        if len(tail) != 2:
            continue
        fields = tail[1].split()
        if not fields:
            continue
        state = fields[0]
        if state in ("Z", "X", "x"):
            continue  # dead, awaiting reaping - not a live member
        try:
            if int(fields[2]) == pgid:  # fields: state, ppid, pgrp, ...
                return True
        except (IndexError, ValueError):
            continue
    return False


class JobError(Exception):
    pass


@dataclass
class JobRuntime:
    job_id: str
    shim_pid: int
    task: asyncio.Task | None = None
    # R-05: the /proc start time stamped when the shim was spawned (or read
    # from the pid_start file for re-attached jobs). The watcher verifies
    # identity against it on EVERY poll; a mismatch means pid recycling.
    pid_start: int | None = None
    # The Popen handle of the shim (None for jobs re-attached after a
    # restart - those shims are children of the PREVIOUS server process
    # and are reaped by init, not by us). Keeping the handle lets the
    # watcher reap the shim deterministically instead of leaving a zombie
    # until the next unrelated subprocess call (v0.3.4).
    proc: subprocess.Popen | None = None


# R-07 (re-audit 2026-12-13): reserved INTERNAL environment variables set by
# the job manager for the shim. Caller-provided values for these names are
# refused (dropped with a warning) and the internal value is applied AFTER
# the caller's environment, so an agent can never raise its own output cap
# or otherwise override resource limits / process control.
RESERVED_JOB_ENV = frozenset({"UAEG_JOB_OUTPUT_CAP"})


def build_job_env(
    caller_env: dict[str, str] | None, output_cap: int
) -> dict[str, str]:
    """Compose the shim environment: caller values first (minus reserved
    names), internal settings LAST (R-07: callers cannot override them).

    Extracted as a pure function so the override-rejection contract is
    directly unit-testable.
    """
    full_env = os.environ.copy()
    if caller_env:
        for k, v in caller_env.items():
            if k in RESERVED_JOB_ENV:
                log.warning(
                    "job env: refusing caller override of reserved internal "
                    "variable %s (internal settings cannot be overridden)",
                    k,
                )
                continue
            full_env[k] = str(v)
    # C4/R-07: bounded background-job output. The shim stops appending to
    # stdout/stderr once a stream reaches this many bytes (truncation is
    # recorded in <stream>.truncated) - a runaway `yes` background job can
    # no longer fill the disk. Applied AFTER caller values so the cap is
    # always the operator-configured one.
    full_env["UAEG_JOB_OUTPUT_CAP"] = str(output_cap)
    return full_env


class JobManager:
    def __init__(
        self,
        store: Store,
        shell: str = "/bin/bash",
        poll_interval: float = 0.5,
        max_output_bytes: int = 67_108_864,
        max_concurrent_jobs: int = 16,
        retention_days: int = 14,
        retention_count: int = 400,
        max_total_bytes: int = 4_294_967_296,
    ):
        self.store = store
        self.shell = shell
        self.poll_interval = poll_interval
        # C4: per-stream on-disk job output cap (from exec.max_job_output_bytes).
        self.max_output_bytes = max_output_bytes
        # R-06 (re-audit 2026-12-13): live-job concurrency ceiling and the
        # retention knobs applied by every (startup AND periodic) pass.
        self.max_concurrent_jobs = max_concurrent_jobs
        self.retention_days = retention_days
        self.retention_count = retention_count
        self.max_total_bytes = max_total_bytes
        self._runtime: dict[str, JobRuntime] = {}
        self._started_at = time.monotonic()
        # Lazy, cached probe result for transient-scope support (None = not
        # probed yet). False also covers "not running under systemd at all"
        # (tests, --no-service, containers): jobs then spawn exactly as before.
        self._scope_mode: bool | None = None

    # ------------------------------------------------------------------
    # Transient-scope support (F5): keep background jobs alive across
    # ``systemctl stop/restart uaeg``.
    # ------------------------------------------------------------------
    def _scope_supported(self) -> bool:
        if self._scope_mode is None:
            self._scope_mode = self._probe_scope_support()
        return self._scope_mode

    def ensure_scope_probe(self) -> None:
        """N10 (final audit 2026-12-13): resolve the capability eagerly.

        The server calls this at STARTUP inside a worker thread
        (asyncio.to_thread): the probe runs ``systemd-run --scope true``
        with a 10 s timeout, and previously it ran lazily - synchronously
        on the event loop - inside the first background spawn(), where a
        stalled systemd bus could freeze ALL request handling.
        """
        self._scope_supported()

    def _probe_scope_support(self) -> bool:
        """One-shot capability probe: can we create transient systemd scopes?

        Runs ``systemd-run --scope true`` once (a few ms); on any failure we
        stay on the legacy spawn path and say so loudly, because silently
        broken job spawning would be far worse than jobs that die with the
        service (the documented pre-0.4.2 behavior under systemd).
        """
        if not _in_systemd_service():
            return False
        if not _SYSTEMD_RUN:
            log.warning(
                "background jobs will NOT survive service restarts on this "
                "host: no systemd-run binary (inside a systemd service cgroup)"
            )
            return False
        try:
            proc = subprocess.run(
                [_SYSTEMD_RUN, "--scope", "--quiet", "--unit=uaeg-job-scope-probe", "true"],
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.warning(
                "background jobs will NOT survive service restarts on this "
                "host: systemd-run scope probe failed (%s)", exc
            )
            return False
        if proc.returncode != 0:
            log.warning(
                "background jobs will NOT survive service restarts on this "
                "host: systemd-run scope probe exited %d: %s",
                proc.returncode,
                proc.stderr.decode(errors="replace")[:200],
            )
            return False
        log.info(
            "background jobs run in transient systemd scopes "
            "(they survive 'systemctl stop/restart uaeg')"
        )
        return True

    # ------------------------------------------------------------------
    # spawn
    # ------------------------------------------------------------------
    def spawn(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        key_id: str | None = None,
        key_name: str | None = None,
    ) -> dict[str, Any]:
        # R-06: live-job concurrency ceiling. Unbounded job growth is a
        # reliability defect (fork bombs / agent loops) even with per-stream
        # output caps; reject with an actionable message instead.
        try:
            running_now = len(self.store.running_jobs())
        except Exception:  # noqa: BLE001 - DB errors must not spawn jobs
            raise JobError("cannot read the job table to enforce the job limit")
        if running_now >= self.max_concurrent_jobs:
            raise JobError(
                f"concurrent background job limit reached "
                f"({self.max_concurrent_jobs}); wait for running jobs to "
                "finish (job_list), cancel them (job_cancel), or raise "
                "exec.max_concurrent_jobs in the configuration"
            )
        job_id = "job-" + uuid.uuid4().hex
        job_dir = paths.jobs_dir() / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(job_dir, 0o700)
        except OSError:
            pass

        full_env = build_job_env(env, self.max_output_bytes)

        # N5 (final audit 2026-12-13): both output files are opened under a
        # guard - a failure of the SECOND open (EMFILE/ENOSPC) previously
        # leaked the first fd and escaped as a raw OSError instead of a
        # clean JobError.
        out_f = None
        try:
            out_f = open(job_dir / "stdout", "ab", buffering=0)
            err_f = open(job_dir / "stderr", "ab", buffering=0)
        except OSError as exc:
            if out_f is not None:
                out_f.close()
            raise JobError(f"failed to spawn background job: {exc}") from exc
        # Stamp the kernel boot id (B-4): after a reboot, pids are recycled and
        # pid-liveness alone could keep a dead job 'running' (or even aim
        # containment signals at an unrelated process). reattach() compares
        # the stamp against the CURRENT boot id and marks such jobs
        # 'interrupted' unconditionally.
        try:
            (job_dir / "boot_id").write_text(_boot_id() + "\n", encoding="ascii")
        except OSError:
            pass
        try:
            shim_cmd = [
                sys.executable,
                "-I",
                "-m",
                "uaeg._jobwrap",
                str(job_dir),
                "--",
                self.shell,
                "-c",
                command,
            ]
            # F5: when running under systemd, move the job into its own
            # transient scope so a service stop/restart cannot kill it
            # (KillMode=control-group kills the whole service cgroup).
            # systemd-run --scope execs the command in the SAME process, so
            # proc.pid is still the shim pid and killpg/reap semantics are
            # unchanged.
            use_scope = self._scope_supported()
            try:
                proc = subprocess.Popen(
                    ([_SYSTEMD_RUN, "--scope", "--quiet", f"--unit=uaeg-{job_id}"] if use_scope else [])
                    + shim_cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=out_f,
                    stderr=err_f,
                    cwd=cwd or None,
                    env=full_env,
                    start_new_session=True,
                    close_fds=True,
                )
            except FileNotFoundError:
                # Lost a race with the probe result (binary vanished): fall
                # back to the legacy direct spawn rather than failing the job.
                if not use_scope:
                    raise
                log.warning(
                    "systemd-run disappeared; spawning job %s without a scope "
                    "(it will NOT survive a service restart)", job_id
                )
                proc = subprocess.Popen(
                    shim_cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=out_f,
                    stderr=err_f,
                    cwd=cwd or None,
                    env=full_env,
                    start_new_session=True,
                    close_fds=True,
                )
        except (OSError, ValueError) as exc:
            # ValueError: NUL byte in the command/env or an illegal env name.
            _rmtree_quiet(job_dir)  # nothing ran - leave no debris behind
            raise JobError(f"failed to spawn background job: {exc}") from exc
        finally:
            # The child inherited its own descriptors; drop ours.
            out_f.close()
            err_f.close()

        try:
            self.store.insert_job(
                job_id=job_id,
                command=command,
                cwd=cwd,
                pid=proc.pid,
                key_id=key_id,
                key_name=key_name,
            )
        except Exception as exc:
            # v0.3.4: NEVER leave an unmanaged live process behind. If the
            # job row cannot be recorded (disk full, db locked), kill the
            # shim we just spawned and surface a clean JobError (the MCP
            # tool layer maps JobError to an agent-visible error response;
            # previously a raw sqlite3 exception escaped and the process ran
            # on with no job_id, no watcher and no cancel path).
            log.error(
                "job %s could not be recorded; killing shim pid %d: %s",
                job_id, proc.pid, exc,
            )
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass
            raise JobError(f"job could not be recorded (database error): {exc}") from exc
        # N8 (final audit 2026-12-13): close the revocation TOCTOU window.
        # A key REVOKED between request authentication and this row insert
        # must not get a new running job; re-check the status AFTER the row
        # exists and unwind the spawn if the key is no longer active. A
        # missing row is not treated as revocation (UAEG never deletes key
        # rows; revocation sets status='revoked') - synthetic/operator-level
        # ids therefore keep the historical behavior.
        if key_id is not None:
            try:
                row = self.store.get_key(key_id)
            except Exception:  # noqa: BLE001 - the job is recorded and MUST
                # get its watcher below; raising here would orphan it.
                log.exception("job %s: revocation re-check failed", job_id)
                row = None
            if row is not None and row.get("status") != "active":
                log.warning(
                    "job %s: key %s was revoked during job creation - "
                    "unwinding the spawn",
                    job_id, key_id,
                )
                self.store.update_job(job_id, "cancelled", finished=True)
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
                try:
                    proc.wait(timeout=5)
                except Exception:  # noqa: BLE001 - best-effort cleanup
                    pass
                raise JobError(
                    "the key was revoked while the job was being created; "
                    "the job was not started"
                )
        # C3: stamp the shim's process start time next to the boot id so a
        # later restart can PROVE the pid still belongs to our shim (pid
        # recycling within the same boot makes liveness alone untrustworthy).
        start_time = _proc_start_time(proc.pid)
        if start_time is not None:
            try:
                (job_dir / "pid_start").write_text(
                    f"{start_time}\n", encoding="ascii"
                )
            except OSError:
                pass
        runtime = JobRuntime(
            job_id=job_id, shim_pid=proc.pid, proc=proc, pid_start=start_time
        )
        self._runtime[job_id] = runtime
        runtime.task = asyncio.get_running_loop().create_task(
            self._watch(runtime), name=f"uaeg-job-{job_id}"
        )
        log.info(
            "job %s started (shim pid %d): %s",
            job_id, proc.pid, _security.redact_secrets(command)[:200],
        )
        return self.status(job_id) or {"job_id": job_id, "status": "running"}

    # ------------------------------------------------------------------
    # status / output
    # ------------------------------------------------------------------
    def _gate(
        self, job_id: str, owner_key_id: str | None = None
    ) -> dict[str, Any]:
        """Fetch a job row, enforcing key-scoped ownership when requested.

        ``owner_key_id`` is given by the MCP tool layer (the calling agent
        key): a job started by key A is invisible to key B. The dashboard,
        the CLI and revocation containment pass None (operator level) and
        see everything. Rows with a NULL key_id are operator-level
        artifacts and stay visible to everyone.
        """
        job = self.store.get_job(job_id)
        if not job:
            raise JobError(f"unknown job_id: {job_id}")
        if (
            owner_key_id is not None
            and job.get("key_id") is not None
            and job.get("key_id") != owner_key_id
        ):
            # P3-4 (enterprise re-audit 2026-12-13): return the SAME message
            # as an unknown job - a probing key must not learn whether a
            # job_id exists at all (ids are unguessable uuid4, so this is
            # defense in depth, not a leak fix).
            raise JobError(f"unknown job_id: {job_id}")
        return job

    def status(
        self, job_id: str, owner_key_id: str | None = None
    ) -> dict[str, Any] | None:
        return self._gate(job_id, owner_key_id)

    def list(
        self, limit: int = 50, owner_key_id: str | None = None
    ) -> list[dict[str, Any]]:
        return self.store.list_jobs(limit=limit, owner_key_id=owner_key_id)

    def output(
        self,
        job_id: str,
        stream: str = "stdout",
        offset: int = 0,
        limit: int = 65536,
        owner_key_id: str | None = None,
    ) -> dict[str, Any]:
        job = self._gate(job_id, owner_key_id)
        if stream not in ("stdout", "stderr"):
            raise JobError("stream must be 'stdout' or 'stderr'")
        path = paths.jobs_dir() / job_id / stream
        if not path.exists():
            return {
                "job_id": job_id,
                "stream": stream,
                "data": "",
                "offset": 0,
                "available": 0,
                "status": job["status"],
                "exit_code": job.get("exit_code"),
            }
        size = path.stat().st_size
        offset = max(0, min(offset, size))
        limit = max(0, min(limit, 1_048_576))
        with open(path, "rb") as fh:
            fh.seek(offset)
            data = fh.read(limit)
        text, consumed = decode_page(
            data, limit,
            more_expected=offset + len(data) < size or job["status"] == "running",
        )
        # C4: surface on-disk truncation recorded by the shim (a runaway
        # command had its output capped at exec.max_job_output_bytes).
        truncated = False
        try:
            truncated = (paths.jobs_dir() / job_id / f"{stream}.truncated").is_file()
        except OSError:
            pass
        return {
            "job_id": job_id,
            "stream": stream,
            "data": text,
            "offset": offset + consumed,
            "available": size,
            "truncated_on_disk": truncated,
            "status": job["status"],
            "exit_code": job.get("exit_code"),
        }

    async def wait(
        self,
        job_id: str,
        timeout_s: float | None = 30.0,
        owner_key_id: str | None = None,
    ) -> dict[str, Any]:
        job = self._gate(job_id, owner_key_id)
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        while True:
            job = self.store.get_job(job_id)
            if not job or job["status"] in FINAL_STATES:
                return job or {"job_id": job_id, "status": "unknown"}
            if deadline is not None and time.monotonic() >= deadline:
                return job
            await asyncio.sleep(0.25)

    # ------------------------------------------------------------------
    # cancel
    # ------------------------------------------------------------------
    async def cancel(
        self, job_id: str, owner_key_id: str | None = None
    ) -> dict[str, Any]:
        job = self._gate(job_id, owner_key_id)
        if job["status"] in FINAL_STATES:
            return job

        # Mark cancelled BEFORE killing so the watcher cannot race us into
        # 'interrupted' (the kill produces no exit file by design).
        self.store.update_job(job_id, "cancelled", exit_code=None, finished=True)

        pid = job.get("pid")
        identity_ok = self._job_identity_proven(job, job_id)
        if pid and identity_ok:
            # Kill the whole process group (shim + command tree). Escalation
            # to SIGKILL is decided by ACTUAL process-group liveness (B-3):
            # the status row was already set to 'cancelled' above, so checking
            # the DB here (as v0.3.2 did) always broke early and left
            # TERM-ignoring commands (nohup, `trap '' TERM`, daemons) running.
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(pid, sig)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        os.kill(pid, sig)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
                await asyncio.sleep(0.4)
                if not _group_alive(pid):
                    break
        elif pid and not identity_ok:
            # C3 (audit 2026-12-13): the persisted pid no longer provably
            # belongs to our shim (recycled within the same boot, or a stale
            # pre-stamp row on a long-running host). NEVER signal it - an
            # unproven kill would target an unrelated, possibly root-owned
            # process group. The DB row is already 'cancelled'; the orphaned
            # process, if any, is left to the operator.
            log.warning(
                "job %s: pid %s identity could not be proven (boot_id/start"
                "-time mismatch) - NOT signalling it; it is NOT our process",
                job_id, pid,
            )

        # If the process actually finished concurrently, prefer its exit code.
        exit_code = self._read_exit_file(job_id)
        if exit_code is not None:
            status = "completed" if exit_code == 0 else "failed"
            self.store.update_job(job_id, status, exit_code=exit_code, finished=True)

        runtime = self._runtime.pop(job_id, None)
        if runtime and runtime.task:
            runtime.task.cancel()
        if runtime is not None:
            # Deterministic shim reap (v0.3.4): a killed shim must not linger
            # as a zombie until the next unrelated subprocess call.
            await self._reap_shim(runtime)
        log.info("job %s cancelled", job_id)
        return self.store.get_job(job_id) or job

    async def cancel_by_key(self, key_id: str) -> int:
        """Revocation containment: cancel every running job owned by a key.
        Returns the number of jobs cancelled."""
        count = 0
        for job in self.store.running_jobs():
            if job.get("key_id") != key_id:
                continue
            try:
                await self.cancel(job["job_id"])
                count += 1
            except Exception:  # noqa: BLE001 - containment must reach EVERY job
                log.exception("containment: could not cancel job %s", job["job_id"])
        return count

    # ------------------------------------------------------------------
    # watcher & startup reconciliation
    # ------------------------------------------------------------------
    async def _watch(self, runtime: JobRuntime) -> None:
        try:
            while True:
                await asyncio.sleep(self.poll_interval)
                try:
                    if self._check_once(
                        runtime.job_id, runtime.shim_pid, runtime.pid_start
                    ):
                        await self._reap_shim(runtime)
                        return
                except Exception:  # noqa: BLE001 - a transient DB error must
                    # not kill the watcher and leave the job 'running' forever
                    # with no reconciliation (B-5).
                    log.exception(
                        "job %s watcher check failed; will retry next poll",
                        runtime.job_id,
                    )
        except asyncio.CancelledError:
            pass

    async def _reap_shim(self, runtime: JobRuntime) -> None:
        """Reap the shim process of a finished/killed job (v0.3.4).

        The dropped Popen reference used to leave the dead shim in zombie
        state until some LATER subprocess call happened to reap it. Bounded
        wait: the shim has either written its exit file (it is exiting) or
        was just signalled by cancel().
        """
        proc = runtime.proc
        if proc is None:
            return
        try:
            await asyncio.to_thread(proc.wait, 10)
        except Exception:  # noqa: BLE001 - reaping is best-effort
            pass

    def _check_once(
        self, job_id: str, shim_pid: int | None, pid_start: int | None = None
    ) -> bool:
        """Return True when the job reached a final state.

        R-05 (re-audit 2026-12-13): when the stamped start time is known, the
        watcher verifies the shim's identity on EVERY poll. A pid that is
        alive but no longer provably ours (pid recycling after the shim died
        and was reaped) finalizes the job as interrupted - it is NEVER
        signalled and never treated as the original job. For shims spawned
        by THIS process (an unreaped Popen handle exists), liveness alone is
        sufficient identity: the kernel cannot recycle a pid of a child the
        parent has not reaped yet.
        """
        job = self.store.get_job(job_id)
        if not job or job["status"] in FINAL_STATES:
            self._runtime.pop(job_id, None)
            return True
        exit_code = self._read_exit_file(job_id)
        if exit_code is not None:
            status = "completed" if exit_code == 0 else "failed"
            self.store.update_job(job_id, status, exit_code=exit_code, finished=True)
            self._runtime.pop(job_id, None)
            log.info("job %s finished: %s (exit %s)", job_id, status, exit_code)
            return True
        pid_alive = shim_pid is not None and _pid_alive(shim_pid)
        if not pid_alive:
            # Shim died without writing an exit file (reboot or SIGKILL).
            self.store.update_job(job_id, "interrupted", exit_code=None, finished=True)
            self._runtime.pop(job_id, None)
            log.warning("job %s interrupted (process gone, no exit recorded)", job_id)
            return True
        if pid_start is not None and _proc_start_time(shim_pid) != pid_start:
            # The pid exists but is a DIFFERENT process now (ours exited and
            # was reaped, the number got recycled). Never signal it.
            self.store.update_job(job_id, "interrupted", exit_code=None, finished=True)
            self._runtime.pop(job_id, None)
            log.warning(
                "job %s interrupted (pid %s was recycled - identity no longer "
                "provable; not signalling the unrelated process)",
                job_id, shim_pid,
            )
            return True
        return False

    def _read_exit_file(self, job_id: str) -> int | None:
        path = paths.jobs_dir() / job_id / "exit"
        try:
            return int(path.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            return None

    def _read_pid_start(self, job_id: str) -> int | None:
        """The stamped process start time for a job dir (None when absent)."""
        try:
            return int(
                (paths.jobs_dir() / job_id / "pid_start")
                .read_text(encoding="ascii")
                .strip()
            )
        except (OSError, ValueError):
            return None

    def _job_identity_proven(self, job: dict[str, Any], job_id: str) -> bool:
        """C3/R-05: prove (boot_id, pid, start time) all refer to OUR shim.

        A pid is only signalled when the stamped boot id matches the current
        boot AND the live process's start time matches the stamped one.
        STRICT (R-05): an unstamped/legacy row or any mismatch is UNPROVEN
        and is never signalled or re-attached - there is no lenient
        "cannot be disproven" fallback.
        """
        pid = job.get("pid")
        if not pid:
            return False
        job_dir = paths.jobs_dir() / job_id
        stamped_boot = ""
        try:
            stamped_boot = (job_dir / "boot_id").read_text(encoding="ascii").strip()
        except OSError:
            pass
        current_boot = _boot_id()
        if stamped_boot and current_boot and stamped_boot != current_boot:
            return False  # different kernel boot: pid was recycled
        return _pid_identity_matches(pid, self._read_pid_start(job_id))

    # ------------------------------------------------------------------
    # Retention (C4): bounded job artifact storage
    # ------------------------------------------------------------------
    def cleanup_job_artifacts(
        self,
        keep_days: int | None = None,
        keep_count: int | None = None,
        max_total_bytes: int | None = None,
    ) -> dict[str, int]:
        """Delete job output directories beyond the retention policy.

        Only FINALIZED jobs (completed/failed/cancelled/interrupted) are ever
        removed - a running job's dir is never touched. Deletes, in order:
        (1) finalized jobs older than ``keep_days`` (by DB started_at), then
        (2) the oldest finalized dirs beyond ``keep_count``, then
        (3) oldest-first until the total size of retained job artifacts is
        under ``max_total_bytes`` (R-06 re-audit 2026-12-13: a size ceiling
        protects hosts whose jobs write large-but-not-old output). Orphan
        dirs with no DB row at all are treated as finalized debris and
        removed after the same keep_days window (mtime-based). Called at
        server startup AND periodically while the server runs, so a
        long-lived VPS cannot accumulate unbounded job output.
        """
        keep_days = self.retention_days if keep_days is None else keep_days
        keep_count = self.retention_count if keep_count is None else keep_count
        max_total_bytes = (
            self.max_total_bytes if max_total_bytes is None else max_total_bytes
        )
        removed = {"expired": 0, "over_count": 0, "orphans": 0, "over_size": 0}
        jobs_dir = paths.jobs_dir()
        if not jobs_dir.is_dir():
            return removed
        try:
            cutoff = (
                datetime.now(timezone.utc) - timedelta(days=keep_days)
            ).isoformat(timespec="milliseconds")
            rows = self.store.list_jobs(limit=100_000)
        except Exception:  # noqa: BLE001 - retention is best-effort
            log.exception("job retention: could not read the jobs table")
            return removed
        by_id = {r["job_id"]: r for r in rows}
        now = time.time()
        for entry in list(jobs_dir.iterdir()):
            if not entry.is_dir():
                continue
            row = by_id.get(entry.name)
            if row is None:
                # No DB row: debris from a crash/failed spawn. Keep the same
                # grace window via mtime, then remove.
                try:
                    age_days = (now - entry.stat().st_mtime) / 86400
                except OSError:
                    continue
                if age_days > keep_days:
                    if _rmtree_quiet(entry):
                        removed["orphans"] += 1
                continue
            if row["status"] == "running":
                continue  # never touch a running job's artifacts
            if (row.get("started_at") or "") < cutoff:
                if _rmtree_quiet(entry):
                    removed["expired"] += 1
        # Enforce the count cap over the remaining finalized dirs (oldest
        # first). Running jobs are exempt.
        finalized = sorted(
            (
                (r.get("started_at") or "", name)
                for name, r in by_id.items()
                if r["status"] != "running" and (jobs_dir / name).is_dir()
            ),
        )
        excess = len(finalized) - keep_count
        for _, name in finalized[: max(0, excess)]:
            if _rmtree_quiet(jobs_dir / name):
                removed["over_count"] += 1
        # R-06: total-size ceiling. Oldest-first removal (running jobs are
        # exempt and never deleted; if the RUNNING jobs alone exceed the
        # cap, that is surfaced loudly instead of silently ignored).
        if max_total_bytes and max_total_bytes > 0:
            candidates = sorted(
                (
                    (_dir_stamp(entry, by_id.get(entry.name)), entry)
                    for entry in jobs_dir.iterdir()
                    if entry.is_dir()
                    and (
                        row["status"] != "running"
                        if (row := by_id.get(entry.name)) is not None
                        # Unknown to the row snapshot: old debris - or a job
                        # spawned while this pass runs. Never delete the
                        # latter's live output.
                        else now - _dir_stamp(entry, None) > 3600
                    )
                ),
            )
            total = 0
            sizes: dict[str, int] = {}
            for _, entry in candidates:
                size = _dir_size(entry)
                sizes[entry.name] = size
                total += size
            if total > max_total_bytes:
                for _, entry in candidates:
                    if total <= max_total_bytes:
                        break
                    size = sizes.get(entry.name, 0)
                    if _rmtree_quiet(entry):
                        removed["over_size"] += 1
                        total -= size
                running_size = sum(
                    _dir_size(jobs_dir / name)
                    for name, r in by_id.items()
                    if r["status"] == "running" and (jobs_dir / name).is_dir()
                )
                if total > max_total_bytes:
                    log.warning(
                        "job artifact retention: finalized artifacts are now "
                        "%d bytes but running jobs alone hold %d bytes "
                        "(cap %d) - the cap cannot be met while they run",
                        total, running_size, max_total_bytes,
                    )
        if any(removed.values()):
            log.info(
                "job artifact retention: removed %d expired, %d over-count, "
                "%d orphan, %d over-size dir(s)",
                removed["expired"], removed["over_count"], removed["orphans"],
                removed["over_size"],
            )
        return removed

    def reattach(self) -> dict[str, int]:
        """Reconcile persisted job metadata with actual process state."""
        counts = {"running": 0, "finalized": 0, "interrupted": 0}
        current_boot = _boot_id()
        for job in self.store.running_jobs():
            job_id = job["job_id"]
            pid = job.get("pid")
            job_dir = paths.jobs_dir() / job_id
            # Boot-id guard (B-4): a job spawned under a PREVIOUS boot cannot
            # still have a live pid in this boot - a pid that exists now is a
            # recycled, unrelated process. Mark it interrupted instead of
            # trusting pid liveness (and never signal that pid later).
            stamped_boot = ""
            try:
                stamped_boot = (job_dir / "boot_id").read_text(encoding="ascii").strip()
            except OSError:
                pass  # legacy job rows (pre-0.3.3): fall back to pid liveness
            if stamped_boot and current_boot and stamped_boot != current_boot:
                self.store.update_job(job_id, "interrupted", finished=True)
                counts["interrupted"] += 1
                log.warning(
                    "job %s marked interrupted (created in a previous boot; "
                    "pid %s may have been recycled)",
                    job_id,
                    pid,
                )
                continue
            if self._read_exit_file(job_id) is not None:
                self._check_once(job_id, pid)  # finalize from exit file
                counts["finalized"] += 1
                continue
            if pid and _pid_alive(pid):
                # C3 (audit 2026-12-13): prove the pid is still OUR shim
                # before re-attaching a watcher. Liveness alone is not
                # identity: a recycled pid (same boot, shim died earlier)
                # would make the watcher - and a later cancel() - target an
                # unrelated process.
                stamped_start = self._read_pid_start(job_id)
                if stamped_start is None:
                    # R-05 (re-audit 2026-12-13): legacy rows WITHOUT a
                    # stamped start time cannot be proven - the pid may
                    # belong to a recycled, unrelated process. Mark
                    # interrupted; do NOT re-attach a watcher and never
                    # signal an unproven process.
                    self.store.update_job(job_id, "interrupted", finished=True)
                    counts["interrupted"] += 1
                    log.warning(
                        "job %s marked interrupted (legacy row without "
                        "identity stamp: pid %s cannot be proven ours)",
                        job_id, pid,
                    )
                    continue
                if _proc_start_time(pid) != stamped_start:
                    self.store.update_job(job_id, "interrupted", finished=True)
                    counts["interrupted"] += 1
                    log.warning(
                        "job %s marked interrupted (pid %s is a DIFFERENT "
                        "process now - start-time mismatch; pid recycling)",
                        job_id, pid,
                    )
                    continue
                runtime = JobRuntime(
                    job_id=job_id, shim_pid=pid, pid_start=stamped_start
                )
                self._runtime[job_id] = runtime
                runtime.task = asyncio.get_running_loop().create_task(
                    self._watch(runtime), name=f"uaeg-job-{job_id}"
                )
                counts["running"] += 1
                log.info("job %s re-attached (pid %s still running)", job_id, pid)
            else:
                self.store.update_job(job_id, "interrupted", finished=True)
                counts["interrupted"] += 1
                log.warning(
                    "job %s marked interrupted (pid %s not alive, no exit file; "
                    "likely a reboot or external kill)",
                    job_id,
                    pid,
                )
        return counts

    async def shutdown(self) -> None:
        """Stop watchers WITHOUT killing the detached jobs themselves.

        N9 (final audit 2026-12-13): cancelled watcher tasks are awaited
        (gather, exceptions swallowed) so none of them is still executing
        when the caller closes the store a moment later - a watcher inside
        a DB call previously hit the closed connection as noise.
        """
        tasks = [r.task for r in list(self._runtime.values()) if r.task]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._runtime.clear()


def _pid_alive(pid: int | None) -> bool:
    """True only for live (non-zombie) processes.

    A SIGKILLed shim whose parent is still alive becomes a zombie; kill(pid,0)
    would wrongly report it as running. /proc/<pid>/stat state 'Z' = dead.
    """
    if not pid:
        return False
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as fh:
            stat = fh.read()
        # pid (comm) state ... - comm may contain spaces/parens; split after last ')'
        tail = stat.rsplit(")", 1)
        if len(tail) == 2:
            state = tail[1].split()[0] if tail[1].split() else "?"
            return state not in ("Z", "X", "x")
        return True
    except (OSError, IndexError):
        # /proc unavailable: fall back to the classic signal probe
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True  # exists, owned by someone else
        except OSError:
            return False
