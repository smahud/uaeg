"""Shared runtime state: configuration, store, job and session managers.

One Runtime instance is created by ``uaeg serve`` and shared by the MCP app
and the dashboard app (PRD section 4: "The server and dashboard share the
same backend and configuration")."""

from __future__ import annotations

import logging
import os
import signal
import time
from pathlib import Path
from typing import Any

from . import containment
from .config import Config
from .db import Store
from .executor.jobs import JobManager
from .executor.pty import SessionManager, _proc_start_time

log = logging.getLogger("uaeg.runtime")


class _SyncExec:
    """N4 (final audit 2026-12-13): one in-flight synchronous shell_exec.

    Registered with the Runtime while the command runs so revocation
    containment can terminate it: previously only PTY sessions and
    background jobs were contained, so a root command started just before
    revocation kept running (up to the 3600 s server-side clamp) with the
    revoked - i.e. presumably compromised - key.

    ``attach(pid)`` is called (via run_command's on_spawn) with the child
    pid and records the kernel start time; ``release()`` must run in a
    finally when the execution ends.
    """

    __slots__ = ("runtime", "key_id", "pid", "pid_start", "active", "marker")

    def __init__(self, runtime: "Runtime", key_id: str | None):
        self.runtime = runtime
        self.key_id = key_id
        self.pid: int | None = None
        self.pid_start: int | None = None
        self.active = False
        self.marker: Path | None = None

    def attach(self, pid: int) -> None:
        self.pid = pid
        self.pid_start = _proc_start_time(pid)
        self.active = True
        # On-disk twin of this registration: `uaeg keys revoke` runs in
        # ANOTHER process and can only contain what it can see. The file name
        # carries the whole identity proof (pid, start time, boot id).
        if self.key_id and self.pid_start is not None:
            marker = containment.exec_marker(self.key_id, pid, self.pid_start)
            try:
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
                self.marker = marker
            except OSError as exc:
                log.warning("in-flight command marker not written: %s", exc)

    def release(self) -> None:
        """Remove the registration (call in a finally once the exec ends)."""
        self.active = False
        if self.marker is not None:
            try:
                self.marker.unlink(missing_ok=True)
            except OSError:
                pass  # harmless: a stale marker never proves an identity
        self.runtime._sync_execs.discard(self)


class Runtime:
    def __init__(self, config: Config, store: Store):
        self.config = config
        self.store = store
        self.jobs = JobManager(
            store,
            shell=config.exec.shell,
            max_output_bytes=config.exec.max_job_output_bytes,
            max_concurrent_jobs=config.exec.max_concurrent_jobs,
            retention_days=config.exec.job_retention_days,
            retention_count=config.exec.job_retention_count,
            max_total_bytes=config.exec.max_total_job_bytes,
        )
        self.sessions = SessionManager(
            store,
            shell=config.exec.shell,
            buffer_bytes=config.exec.pty_buffer_bytes,
            max_sessions=config.exec.max_sessions,
        )
        self.started_at = time.time()
        # N4: live synchronous shell_execs, for revocation containment.
        self._sync_execs: set[_SyncExec] = set()

    def register_sync_exec(self, key_id: str | None) -> _SyncExec:
        """Register an in-flight synchronous execution (N4). Call
        ``registration.attach(pid)`` when the child exists and
        ``registration.release()`` in a finally."""
        reg = _SyncExec(self, key_id)
        self._sync_execs.add(reg)
        return reg

    # ------------------------------------------------------------------
    @property
    def uptime_seconds(self) -> float:
        return time.time() - self.started_at

    def mcp_url(self) -> str:
        return self.config.mcp_url()

    def dashboard_url(self) -> str:
        bind = self.config.dashboard.bind
        host = "127.0.0.1" if bind in ("0.0.0.0", "::", "*") else bind
        from .tlsutil import url_host

        scheme = "https" if self.config.dashboard.tls else "http"
        return f"{scheme}://{url_host(host)}:{self.config.dashboard.port}"

    def exec_user(self) -> str:
        import getpass

        try:
            return getpass.getuser()
        except Exception:  # noqa: BLE001
            # C20 (audit 2026-12-12): the fallback itself must not raise on
            # non-POSIX hosts (os.getuid does not exist on Windows).
            return str(os.getuid()) if hasattr(os, "getuid") else "unknown"

    def usage_rules(self) -> list[str]:
        """Advisory usage rules communicated to agents (PRD FR-014).

        These are NOT a security boundary; see docs/LIMITATIONS.md.
        """
        rules = [
            "You are executing on a real Linux host with the privileges of the "
            f"UAEG service user ({self.exec_user()}). Commands have real, "
            "persistent effects.",
            "Prefer non-interactive commands via shell_exec; use PTY sessions "
            "(shell_open/shell_input/shell_output) only for genuinely "
            "interactive programs.",
            "For long-running commands, pass background=true and poll "
            "job_status/job_output instead of blocking.",
        ]
        if self.config.exec.restricted_paths:
            paths = ", ".join(self.config.exec.restricted_paths)
            rules.append(
                f"Advisory restriction (NOT enforced security): the operator asks "
                f"agents to avoid modifying these paths: {paths}."
            )
        return rules

    def check_restricted_cwd(self, cwd: str | None, key: dict[str, Any] | None) -> str | None:
        """Soft restriction check: refuse restricted-permission keys from
        running with a working directory inside an advisory-restricted path.

        Returns an error message when denied, else None. This is explicitly
        advisory (PRD FR-014): a key with mode 'all' is never restricted, and
        any root shell can bypass path checks.
        """
        if not cwd or not key:
            return None
        if key.get("permission_mode") != "restricted":
            return None
        import posixpath

        norm_cwd = posixpath.normpath(os.path.expanduser(cwd))
        for raw in self.config.exec.restricted_paths:
            norm_r = posixpath.normpath(os.path.expanduser(raw))
            if norm_cwd == norm_r or norm_cwd.startswith(norm_r.rstrip("/") + "/"):
                return (
                    f"denied: cwd '{cwd}' is inside an operator-configured "
                    f"advisory restricted path ('{raw}'); run from a different "
                    "working directory (this is a soft, advisory restriction, "
                    "not a security boundary)"
                )
        return None

    def tls_info(self) -> dict[str, Any]:
        """Best-effort certificate summary for doctor/dashboard."""
        info: dict[str, Any] = {"mode": self.config.tls.mode}
        cert = self._resolve_cert_path()
        info["cert_path"] = cert
        if cert:
            try:
                import subprocess

                out = subprocess.run(
                    [
                        "openssl", "x509", "-in", cert, "-noout",
                        "-subject", "-issuer", "-enddate",
                        "-ext", "subjectAltName",
                    ],
                    capture_output=True, text=True, timeout=10,
                )
                for line in out.stdout.splitlines():
                    if line.startswith("subject="):
                        info["subject"] = line.split("=", 1)[1]
                    elif line.startswith("issuer="):
                        info["issuer"] = line.split("=", 1)[1]
                    elif line.startswith("notAfter="):
                        info["expires"] = line.split("=", 1)[1]
                    elif line.strip() and not line.startswith("X509v3"):
                        info.setdefault("san", line.strip())
            except Exception as exc:  # noqa: BLE001
                info["error"] = str(exc)
        return info

    def _resolve_cert_path(self) -> str | None:
        tls = self.config.tls
        if tls.mode == "manual":
            return tls.cert
        if tls.mode == "certbot":
            return (
                f"/etc/letsencrypt/live/{self.config.public_host}/fullchain.pem"
            )
        from . import paths

        return str(paths.tls_dir() / "self-signed.crt")

    async def terminate_key_resources(self, key_id: str) -> dict[str, int]:
        """Revocation containment (PRD FR-012): terminate every live PTY
        session, running background job and in-flight synchronous execution
        owned by the key.

        Called by the dashboard when a key is revoked (unless the operator
        explicitly opts out with keep_processes). The CLI revocation path
        uses uaeg.containment (out-of-process signals) for the same effect.
        Rotation is intentionally NOT containment.
        """
        key = self.store.get_key(key_id)
        key_name = key.get("name") if key else None
        sessions = await self.sessions.close_by_key(key_id)
        jobs = await self.jobs.cancel_by_key(key_id)
        sync_killed = self._kill_sync_execs_for(key_id)
        if sessions or jobs or sync_killed:
            log.warning(
                "containment for key %s: terminated %d session(s), %d job(s), "
                "%d in-flight command(s)",
                key_id, sessions, jobs, sync_killed,
            )
            try:
                self.store.add_log(
                    key_id=key_id,
                    key_name=key_name,
                    tool="revocation",
                    status="contained",
                    meta={
                        "terminated_sessions": sessions,
                        "terminated_jobs": jobs,
                        "terminated_sync_execs": sync_killed,
                    },
                )
            except Exception:  # noqa: BLE001 - auditing must never break execution
                log.exception("containment audit write failed")
        return {
            "terminated_sessions": sessions,
            "terminated_jobs": jobs,
            "terminated_sync_execs": sync_killed,
        }

    def _kill_sync_execs_for(self, key_id: str) -> int:
        """N4: SIGKILL the process groups of in-flight sync shell_execs
        owned by ``key_id``. Mirrors the jobs rule: a pid is only signalled
        when its kernel start time still matches the recorded value (a
        finished+reaped pid must never be signalled - pid recycling)."""
        killed = 0
        for reg in [r for r in self._sync_execs if r.active and r.key_id == key_id]:
            reg.active = False
            pid = reg.pid
            if not pid:
                continue
            if reg.pid_start is None or _proc_start_time(pid) != reg.pid_start:
                log.warning(
                    "containment: in-flight command pid %s identity unproven "
                    "- NOT signalling (pid recycling guard)",
                    pid,
                )
                continue
            try:
                os.killpg(pid, signal.SIGKILL)
                killed += 1
            except (ProcessLookupError, PermissionError, OSError):
                pass
        return killed
