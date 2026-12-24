"""Persistent interactive terminal sessions over a native PTY (PRD FR-008).

Each session is a real pseudo-terminal (``pty.openpty``) with a session-leader
shell attached, so agents get genuine interactive behavior: line editing,
control characters (e.g. "\\x03" for Ctrl-C), job control, SIGWINCH resizing.

Design points:
- Output is accumulated in a bounded in-memory ring buffer (default 256 KiB)
  with a monotonically increasing byte sequence number. Clients poll with
  ``shell_output(session_id, since_seq=N)`` and receive everything after N;
  the response carries the next cursor. This makes reconnection trivial and
  keeps memory bounded (PRD section 14).
- When the session's process exits, the session stays readable for a short
  grace window (default 60 s): the final output chunk and the child's exit
  code remain available to ``shell_output`` (``alive=false``), instead of
  the buffer being orphaned the moment the process dies (v0.3.4 fix).
- Sessions live in the server process. If the server restarts, the PTY master
  closes, the shell receives SIGHUP, and sessions are marked interrupted.
- Session IDs are UUID4 hex (collision-safe).
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import pty
import signal
import struct
import termios
import threading
import time
import uuid
import warnings
from pathlib import Path
from typing import Any

from .. import security as _security
from ..db import Store
from .textpage import decode_page

log = logging.getLogger("uaeg.pty")

_READ_CHUNK = 65536


def _proc_start_time(pid: int | None) -> int | None:
    """Kernel start time (clock ticks) of a live process, or None.

    P1-1 (enterprise re-audit 2026-12-13): mirrors executor.jobs so the PTY
    layer can stamp and later prove process identity ((boot_id, pid,
    starttime) is unique per process incarnation; liveness alone is
    untrustworthy because pids recycle within the same boot).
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
        return int(fields[19])
    except (OSError, IndexError, ValueError):
        return None


# Grace window during which a session whose process has EXITED stays readable
# (final output chunk + exit code) before it is dropped for good. Without it
# the session is removed from the manager the instant the child dies and the
# agent can never collect the tail of its output nor the exit status (v0.3.4
# fix for the v0.3.3 PTY lifecycle defect).
_EXITED_GRACE_S = 60.0

# Hard cap on queued (undelivered) input bytes per session. When a session's
# foreground process is suspended (Ctrl-Z) or simply never reads its tty, the
# kernel tty buffer fills; writes to the master then return EAGAIN. Queued
# input beyond this cap is rejected so a stalled session cannot grow without
# bound (mirrors the sync-exec output cap of 1 MiB).
_MAX_PENDING_INPUT = 1 << 20

# Upper bound on the final output drain. A surviving background child that
# keeps writing to the terminal could otherwise feed the drain loop forever -
# on the event loop. Far above the kernel's own pty buffering.
_MAX_FINAL_DRAIN = 1 << 20

#: R-07 (re-audit 2026-12-13): internal session variable injected by the
#: session manager. A caller-provided value would be an override of an
#: internal identifier - refused (applied after caller values, like the
#: job shim's reserved variables).
RESERVED_SESSION_ENV = frozenset({"UAEG_SESSION_ID"})


class SessionError(Exception):
    pass


class TerminalSession:
    def __init__(
        self,
        session_id: str,
        master_fd: int,
        pid: int,
        command: str,
        cwd: str | None,
        buffer_bytes: int,
        key_id: str | None = None,
    ):
        self.session_id = session_id
        self.master_fd = master_fd
        self.pid = pid
        # N7 (final audit 2026-12-13): kernel start time captured at open;
        # every signal to this session's process group re-proves the pid
        # identity first (a reaped pid may have been recycled).
        self.pid_start: int | None = None
        self.command = command
        self.cwd = cwd
        self.key_id = key_id
        self.created_at = time.time()
        self.last_activity = time.time()
        # N2 (final audit 2026-12-13): idle metric in the MONOTONIC clock
        # domain, refreshed ONLY by agent interaction (input write / output
        # read). Child output (feed) must NOT keep an abandoned session
        # alive: `top`/`tail -f` style children used to refresh the sweep
        # clock forever, pinning live-session slots. (The previous code also
        # mixed time.time() stamps with a time.monotonic() sweep - the sweep
        # could never fire on real sessions at all.)
        self.last_client_activity = time.monotonic()
        self.closed = False
        self.closed_at: float | None = None
        self.exit_code: int | None = None

        self._buffer = bytearray()
        self._buffer_cap = buffer_bytes
        self._total_bytes = 0  # monotonic sequence of output bytes
        self._reaper: asyncio.Task | None = None

        # B-1: the master fd is kept O_NONBLOCK; input that cannot be delivered
        # immediately (suspended foreground process, full tty buffer) is queued
        # here and drained by the event loop when the tty becomes writable.
        self._pending = bytearray()
        # R-04 (re-audit 2026-12-13): the pending queue is mutated from the
        # event loop (write/drain) AND from termination workers (clears);
        # all mutations happen under this lock. The SIZE CHECK in write()
        # happens BEFORE any mutation, so a rejected write leaves the queue
        # exactly as it was (the old code appended first and asked later,
        # letting rejected writes grow the backlog past the cap).
        self._pending_lock = threading.Lock()
        self._drain_armed = False
        # Serializes the closed check-then-set + fd swap across the event-loop
        # thread and to_thread termination workers (B-7).
        self._close_lock = threading.Lock()
        # C2 (audit 2026-12-13): feed() is called from BOTH the event-loop
        # reader and the to_thread termination drain (_terminate ->
        # _drain_and_close); an interleaved += on the shared ring buffer
        # could scramble output ordering across threads. GIL-atomic per op,
        # but the pair (append, trim) must be atomic together.
        self._feed_lock = threading.Lock()

    # ------------------------------------------------------------------
    @property
    def base_seq(self) -> int:
        """Oldest sequence number still retained in the ring buffer."""
        return self._total_bytes - len(self._buffer)

    @property
    def alive(self) -> bool:
        return not self.closed

    def feed(self, data: bytes) -> None:
        with self._feed_lock:
            self._total_bytes += len(data)
            self._buffer += data
            if len(self._buffer) > self._buffer_cap:
                del self._buffer[: len(self._buffer) - self._buffer_cap]
        self.last_activity = time.time()

    def read_since(self, since_seq: int, limit: int = 262_144) -> tuple[str, int, bool]:
        """Return (data, next_seq, truncated)."""
        # N2: the agent polling output counts as client activity for the
        # idle sweep.
        self.last_client_activity = time.monotonic()
        start = max(since_seq, self.base_seq)
        if start > self._total_bytes:
            start = self._total_bytes
        # A non-positive limit reads nothing but keeps the cursor consistent
        # (B-8): previously a negative limit produced a backwards cursor and
        # re-delivered old bytes on the next poll.
        if limit is None or limit <= 0:
            return "", start, since_seq < self.base_seq
        end = min(start + limit, self._total_bytes)
        chunk = bytes(self._buffer[start - self.base_seq : end - self.base_seq])
        truncated = since_seq < self.base_seq
        text, consumed = decode_page(
            chunk, limit,
            more_expected=end < self._total_bytes or not self.closed,
        )
        return text, start + consumed, truncated

    def _set_exit_code(self, status: int) -> None:
        """Record the child's exit status from a waitpid() result."""
        try:
            self.exit_code = os.waitstatus_to_exitcode(status)
        except ValueError:
            self.exit_code = None

    def write(self, data: bytes) -> int:
        """Queue input for delivery to the session's tty.

        The master fd is non-blocking (B-1): a suspended foreground process
        or a full tty buffer makes os.write return EAGAIN or a short count.
        The remainder is queued and flushed by the SessionManager's write
        drain when the tty becomes writable, so the event loop is never
        blocked. Returns the number of bytes accepted for delivery.

        R-04 (re-audit 2026-12-13): the backlog cap is enforced BEFORE any
        mutation - a rejected write never changes the queue (the previous
        append-then-check let repeated rejected writes grow the backlog
        without bound while still returning errors). A single write larger
        than the whole cap is rejected outright: it could never be delivered
        in full if the tty stalls, and rejecting it up front is the only way
        to keep the ordering guarantee (queue stays FIFO, untouched).
        """
        if self.closed or self.master_fd < 0:
            raise SessionError("session is closed")
        if not data:
            return 0
        with self._pending_lock:
            if len(data) > _MAX_PENDING_INPUT:
                raise self._input_backlog_error(len(self._pending), len(data))
            if self._pending:
                # Previous input has not been consumed by the tty yet; keep
                # order. Reject when the PROJECTED size would exceed the cap
                # - without mutating the queue.
                if len(self._pending) + len(data) > _MAX_PENDING_INPUT:
                    raise self._input_backlog_error(len(self._pending), len(data))
                self._pending += data
                accepted = len(data)
            else:
                try:
                    accepted = os.write(self.master_fd, data)
                except BlockingIOError:
                    accepted = 0
                except OSError as exc:
                    # EIO/EBADF when the child just exited and the master fd was
                    # closed concurrently: report a closed session to the caller
                    # instead of leaking a raw OSError as an internal tool error.
                    raise SessionError("session is closed") from exc
                if accepted < len(data):
                    # Only the undelivered remainder is queued; it is <= len(data)
                    # <= the cap (checked above), so the invariant holds.
                    self._pending += data[accepted:]
                    accepted = len(data)
        self.last_activity = time.time()
        # N2: agent input counts as client activity for the idle sweep.
        self.last_client_activity = time.monotonic()
        return accepted

    @staticmethod
    def _input_backlog_error(queued: int, incoming: int) -> SessionError:
        return SessionError(
            f"session input backlog cap exceeded (queued {queued} bytes, "
            f"incoming {incoming} bytes, cap {_MAX_PENDING_INPUT}): the "
            "session's foreground process is not reading its terminal "
            "(suspended with Ctrl-Z, or stalled). Resume the process, or "
            "close the session."
        )

    def resize(self, cols: int, rows: int) -> None:
        if self.closed or self.master_fd < 0:
            raise SessionError("session is closed")
        # Same range contract as shell_open: a 0/1/negative/huge winsize is
        # nonsense input, not something to push into TIOCSWINSZ.
        if not (2 <= cols <= 1000 and 2 <= rows <= 1000):
            raise SessionError("cols and rows must be between 2 and 1000")
        winsize = struct.pack("HHHH", rows, cols, 0, 0)
        try:
            fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ, winsize)
        except OSError as exc:
            raise SessionError("session is closed") from exc
        try:
            os.killpg(self.pid, signal.SIGWINCH)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def info(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "command": self.command,
            "cwd": self.cwd,
            "pid": self.pid,
            "key_id": self.key_id,
            "alive": self.alive,
            "created_at": self.created_at,
            "last_activity": self.last_activity,
            "seq_total": self._total_bytes,
            "buffered_bytes": len(self._buffer),
            "buffer_base_seq": self.base_seq,
            "exit_code": self.exit_code,
        }

    def preview_tail(self, n: int = 512) -> str:
        return bytes(self._buffer[-n:]).decode("utf-8", errors="replace")


class SessionManager:
    def __init__(
        self,
        store: Store,
        shell: str = "/bin/bash",
        buffer_bytes: int = 262_144,
        max_sessions: int = 16,
    ):
        self.store = store
        self.shell = shell
        self.buffer_bytes = buffer_bytes
        self.max_sessions = max_sessions
        self.sessions: dict[str, TerminalSession] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    # ------------------------------------------------------------------
    def open(
        self,
        command: str | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        cols: int = 120,
        rows: int = 30,
        key_id: str | None = None,
        key_name: str | None = None,
    ) -> dict[str, Any]:
        # Count only LIVE sessions against the limit: a burst of recently
        # exited sessions (still readable during their grace window) must not
        # block the agent from opening a new terminal.
        live = sum(1 for s in self.sessions.values() if not s.closed)
        if live >= self.max_sessions:
            raise SessionError(
                f"session limit reached ({self.max_sessions}); close unused "
                "sessions with shell_close first"
            )
        if not (2 <= cols <= 1000 and 2 <= rows <= 1000):
            raise SessionError("cols and rows must be between 2 and 1000")
        if not os.path.exists(self.shell):
            raise SessionError(f"configured shell not found: {self.shell}")
        if cwd and not os.path.isdir(cwd):
            raise SessionError(f"cwd is not a directory: {cwd}")

        shell = self.shell
        argv = [shell]
        if command:
            argv += ["-c", command]

        session_id = uuid.uuid4().hex
        child_env = os.environ.copy()
        child_env.setdefault("TERM", "xterm-256color")
        for k, v in (env or {}).items():
            if k in RESERVED_SESSION_ENV:
                # R-07 (re-audit 2026-12-13): internal identifiers cannot be
                # overridden by callers (see jobs.build_job_env).
                log.warning(
                    "session env: refusing caller override of reserved "
                    "internal variable %s", k,
                )
                continue
            child_env[k] = str(v)
        # Applied AFTER caller values: the session id is the one UAEG mints.
        child_env["UAEG_SESSION_ID"] = session_id

        loop = self._loop or asyncio.get_running_loop()
        self._loop = loop

        # P3-6 (enterprise re-audit 2026-12-13): an exception between
        # openpty() and fork() (ioctl/set_inheritable/fcntl failure) used
        # to leak BOTH descriptors; close them on any early failure.
        master_fd = slave_fd = None
        try:
            master_fd, slave_fd = pty.openpty()
            winsize = struct.pack("HHHH", rows, cols, 0, 0)
            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, winsize)
            os.set_inheritable(master_fd, False)
            # B-1: never let a write to the master block the event loop. A session
            # whose foreground process is suspended (agent sends Ctrl-Z) stops
            # draining its tty; with a blocking master, os.write would freeze the
            # whole service. Non-blocking + a write drain keeps the loop live.
            fcntl.fcntl(
                master_fd,
                fcntl.F_SETFL,
                fcntl.fcntl(master_fd, fcntl.F_GETFL) | os.O_NONBLOCK,
            )
        except BaseException:
            for leaky in (master_fd, slave_fd):
                if leaky is not None:
                    try:
                        os.close(leaky)
                    except OSError:
                        pass
            raise

        # fork+immediate-exec is the standard PTY pattern (same as pexpect /
        # subprocess with preexec_fn). The child only calls raw syscalls before
        # exec, so the multithreaded-fork deprecation warning is safe to ignore.
        # N3 (final audit 2026-12-13): fork failure itself (EAGAIN under
        # pids.max / RLIMIT_NPROC, ENOMEM on a loaded VPS) previously leaked
        # BOTH descriptors and escaped as a raw OSError (surfacing as an
        # internal error to the agent; retries leaked 2 more fds each).
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                pid = os.fork()
        except OSError as exc:
            for leaky in (master_fd, slave_fd):
                if leaky is not None:
                    try:
                        os.close(leaky)
                    except OSError:
                        pass
            raise SessionError(
                f"could not create the session process (fork failed: {exc})"
            ) from exc
        if pid == 0:
            # ---- child: become the session-leader shell on this PTY ----
            try:
                os.close(master_fd)
                os.setsid()
                fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
                os.dup2(slave_fd, 0)
                os.dup2(slave_fd, 1)
                os.dup2(slave_fd, 2)
                if slave_fd > 2:
                    os.close(slave_fd)
                if cwd:
                    os.chdir(cwd)
                # Python ignores SIGPIPE/SIGXFSZ and ignored signals survive
                # exec: restore the defaults (see _jobwrap).
                signal.signal(signal.SIGPIPE, signal.SIG_DFL)
                signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
                os.execve(argv[0], argv, child_env)
            except BaseException:  # noqa: BLE001 - never propagate from child
                os._exit(127)
            os._exit(127)  # pragma: no cover

        # ---- parent ----
        os.close(slave_fd)
        # P1-1/N7: capture the process start time next to the session so
        # in-server termination can PROVE pid identity before signalling.
        pid_start = _proc_start_time(pid)
        session = TerminalSession(
            session_id=session_id,
            master_fd=master_fd,
            pid=pid,
            command=command or f"{shell} (interactive)",
            cwd=cwd,
            buffer_bytes=self.buffer_bytes,
            key_id=key_id,
        )
        session.pid_start = pid_start
        self.sessions[session_id] = session

        # P1-1 (enterprise re-audit 2026-12-13): stamp (boot_id, pid start
        # time) next to the session exactly like the job shim does, so the
        # CLI containment path can PROVE the pid still belongs to this
        # session before signalling it (pid recycling within the same boot
        # made liveness alone untrustworthy). Best-effort: without /proc
        # the stamps are simply absent and containment stays conservative.
        self._write_identity_stamps(session_id, pid, pid_start)

        # N3 (final audit 2026-12-13): arming the reader/reaper can fail
        # (loop closed, fd limit). Without an unwind this would leave a
        # live session-leader child with NO reader, NO reaper and NO DB row
        # (mirrors the C2 handling for the un-recordable session below).
        try:
            loop.add_reader(master_fd, self._on_readable, session)
            session._reaper = loop.create_task(
                self._reap_loop(session), name=f"uaeg-pty-reap-{session_id[:8]}"
            )
        except (RuntimeError, ValueError, NotImplementedError, OSError) as exc:
            log.error("session %s could not be armed: %s", session_id, exc)
            self.sessions.pop(session_id, None)
            self._remove_identity_stamps(session_id)
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(pid, sig)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            # Bounded reap so the failure path cannot leak a zombie (there
            # is no reaper task to collect it).
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                try:
                    done_pid, _ = os.waitpid(pid, os.WNOHANG)
                except (ChildProcessError, OSError):
                    break
                if done_pid == pid:
                    break
                time.sleep(0.05)
            with session._close_lock:
                session.closed = True
                session.closed_at = time.monotonic()
                session.master_fd = -1
            try:
                os.close(master_fd)
            except OSError:
                pass
            raise SessionError(f"could not arm the session reader: {exc}") from exc

        # C2 (audit 2026-12-13): if the DB row cannot be persisted (locked
        # database, full disk), do NOT leave an orphaned shell behind. The
        # session was already registered, reader armed and reaper started,
        # and the agent would NEVER learn the session_id (the error replaces
        # the response) - the shell would linger unmanaged until it exits
        # on its own. Terminate the child, unwind every registration, then
        # surface a clean SessionError (mirrors the V-3 job-shim fix).
        try:
            self.store.insert_session(
                session_id=session_id,
                command=command or f"{shell} (interactive)",
                cwd=cwd,
                pid=pid,
                key_id=key_id,
                key_name=key_name,
            )
        except Exception as exc:
            log.error(
                "session %s could not be recorded; killing child pid %d: %s",
                session_id, pid, exc,
            )
            self.sessions.pop(session_id, None)
            try:
                loop.remove_reader(master_fd)
            except (RuntimeError, ValueError, NotImplementedError, OSError):
                pass
            try:
                os.killpg(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            try:
                os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            # Mark closed with the same fd-swap semantics as _mark_exited
            # (the _close_lock guard prevents the reader/reaper double-closing
            # the fd). The reaper task is deliberately KEPT alive: it reaps
            # the dying child on its next WNOHANG poll (no zombie leak).
            with session._close_lock:
                session.closed = True
                session.closed_at = time.monotonic()
                session.master_fd = -1
            try:
                os.close(master_fd)
            except OSError:
                pass
            raise SessionError(
                f"the session could not be recorded (database error): {exc}"
            ) from exc
        # Same revocation TOCTOU guard as the job path (N8): a key revoked
        # between authentication and this insert must not get a live shell.
        if key_id is not None:
            try:
                key_row = self.store.get_key(key_id)
            except Exception:  # noqa: BLE001 - the session is managed already
                log.exception("session %s: revocation re-check failed", session_id[:12])
                key_row = None
            if key_row is not None and key_row.get("status") != "active":
                self._signal_if_proven(session, signal.SIGKILL)
                self._mark_exited(session)
                raise SessionError(
                    "the key was revoked while the session was being created; "
                    "the session was terminated"
                )
        log.info(
            "session %s opened (pid %d, %s)",
            session_id[:12],
            pid,
            _security.redact_secrets(command or "interactive shell"),
        )
        return {
            "session_id": session_id,
            "pid": pid,
            "command": session.command,
            "cols": cols,
            "rows": rows,
            "note": "poll output with shell_output(session_id, since_seq=0); "
            "send input with shell_input(session_id, data)",
        }

    # ------------------------------------------------------------------
    def _stamp_dir(self, session_id: str) -> Path:
        from .. import paths

        return paths.sessions_dir() / session_id

    def _write_identity_stamps(
        self, session_id: str, pid: int, pid_start: int | None = None
    ) -> None:
        """Best-effort (boot_id, pid_start) stamps for CLI containment."""
        try:
            d = self._stamp_dir(session_id)
            d.mkdir(parents=True, exist_ok=True)
            with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as fh:
                (d / "boot_id").write_text(fh.read().strip() + "\n", encoding="ascii")
            if pid_start is None:
                pid_start = _proc_start_time(pid)
            if pid_start is not None:
                (d / "pid_start").write_text(f"{pid_start}\n", encoding="ascii")
        except (OSError, ValueError):
            pass

    def _remove_identity_stamps(self, session_id: str) -> None:
        """Best-effort stamp cleanup once the session is finalized."""
        import shutil as _shutil

        try:
            _shutil.rmtree(self._stamp_dir(session_id), ignore_errors=True)
        except OSError:
            pass

    def identity_proven(self, session_id: str, pid: int | None) -> bool:
        """True when the persisted (boot_id, pid_start) stamps prove the
        pid still belongs to this session's process (P1-1). Strict: an
        unprovable identity (missing stamps, different boot, recycled pid)
        is NEVER treated as proven."""
        if not pid:
            return False
        try:
            stamped_boot = (self._stamp_dir(session_id) / "boot_id").read_text(
                encoding="ascii"
            ).strip()
        except OSError:
            stamped_boot = ""
        if not stamped_boot:
            return False
        try:
            with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as fh:
                current_boot = fh.read().strip()
        except OSError:
            return False
        if stamped_boot != current_boot:
            return False  # different kernel boot: the pid was recycled
        try:
            expected = int(
                (self._stamp_dir(session_id) / "pid_start").read_text(encoding="ascii").strip()
            )
        except (OSError, ValueError):
            return False
        return _proc_start_time(pid) == expected

    def close_idle_sessions(self, max_idle_s: float) -> int:
        """P2-3/N2: close live sessions with no CLIENT interaction for
        ``max_idle_s`` seconds.

        Abandoned interactive shells previously consumed a live-session
        slot forever (16 of them exhaust max_sessions for every key until a
        service restart). The hourly retention pass calls this. The metric
        is ``last_client_activity`` (monotonic domain, refreshed by agent
        input/output ONLY): a session whose CHILD keeps producing output
        (top, tail -f, watch, daemonized children) is NOT "in use" and is
        still swept.

        Thread-safe by design: the retention pass may run on a worker
        thread (asyncio.to_thread), so the actual close() is scheduled back
        onto the manager's event loop via call_soon_threadsafe. Returns the
        number of sessions scheduled for close.
        """
        if max_idle_s <= 0:
            return 0
        now = time.monotonic()
        closed = 0
        loop = self._loop
        for session in list(self.sessions.values()):
            if session.closed:
                continue
            if now - (session.last_client_activity or 0) < max_idle_s:
                continue

            def _schedule_close(sid: str = session.session_id) -> None:
                try:
                    asyncio.ensure_future(self.close(sid))
                except (RuntimeError, SessionError):
                    pass  # loop closed concurrently - next pass retries

            try:
                if loop is not None and loop.is_running():
                    loop.call_soon_threadsafe(_schedule_close)
                else:
                    _schedule_close()
                closed += 1
                log.warning(
                    "session %s idle for %.0f s (limit %d s) - closing",
                    session.session_id[:12],
                    now - session.last_client_activity,
                    max_idle_s,
                )
            except RuntimeError:
                continue
        return closed

    def get(
        self, session_id: str, owner_key_id: str | None = None
    ) -> TerminalSession:
        """Fetch a session by id.

        - ``owner_key_id`` (when given) enforces key-scoped ownership: a
          session created by agent key A is not readable, drivable or
          closable through key B (the dashboard and CLI pass None and see
          everything - operator level).
        - A session whose process EXITED stays readable for
          ``_EXITED_GRACE_S`` seconds (final output + exit code); after that
          it is expired and unknown.
        """
        session = self.sessions.get(session_id)
        if not session:
            raise SessionError(
                f"unknown or expired session_id: {session_id}; list live "
                "sessions with shell_sessions()"
            )
        if (
            owner_key_id is not None
            and session.key_id is not None
            and session.key_id != owner_key_id
        ):
            # P3-4 (enterprise re-audit 2026-12-13): same message as an
            # unknown session - a probing key must not learn whether the
            # session_id exists (defense in depth; ids are unguessable).
            raise SessionError(
                f"unknown or expired session_id: {session_id}; list live "
                "sessions with shell_sessions()"
            )
        if session.closed:
            age = time.monotonic() - (session.closed_at or time.monotonic())
            if age > _EXITED_GRACE_S:
                self.sessions.pop(session_id, None)
                raise SessionError(
                    f"session {session_id} has exited and expired (final output "
                    f"is readable for {_EXITED_GRACE_S:.0f}s after exit)"
                )
        return session

    def output(
        self,
        session_id: str,
        since_seq: int = 0,
        limit: int = 262_144,
        owner_key_id: str | None = None,
    ) -> dict[str, Any]:
        session = self.get(session_id, owner_key_id)
        data, next_seq, truncated = session.read_since(since_seq, limit)
        return {
            "session_id": session_id,
            "data": data,
            "seq": next_seq,
            "truncated": truncated,
            "alive": session.alive,
            "pid": session.pid,
            "exit_code": session.exit_code,
        }

    def input(
        self,
        session_id: str,
        data: str,
        add_newline: bool = False,
        owner_key_id: str | None = None,
    ) -> dict[str, Any]:
        session = self.get(session_id, owner_key_id)
        payload = data + ("\n" if add_newline else "")
        written = session.write(payload.encode("utf-8"))
        if session._pending:
            self._arm_input_drain(session)
        try:
            self.store.update_session(session_id, touch=True)
        except Exception:  # noqa: BLE001 - the input WAS delivered; an error
            # here would make the agent retry and run the command twice.
            log.exception("session %s: activity stamp failed", session_id[:12])
        return {
            "session_id": session_id,
            "bytes_written": written,
            "bytes_queued": len(session._pending),
            "ok": True,
        }

    def resize(
        self,
        session_id: str,
        cols: int,
        rows: int,
        owner_key_id: str | None = None,
    ) -> dict[str, Any]:
        session = self.get(session_id, owner_key_id)
        session.resize(cols, rows)
        return {"session_id": session_id, "cols": cols, "rows": rows, "ok": True}

    def list(self) -> list[dict[str, Any]]:
        # Snapshot: termination workers mutate self.sessions from other
        # threads; iterating the live dict can raise RuntimeError (B-6).
        # Includes sessions that exited within the grace window (alive=false,
        # exit_code set) so agents can observe how their terminals ended.
        return [s.info() for s in list(self.sessions.values())]

    # ------------------------------------------------------------------
    # Input drain (B-1): flush queued input when the tty becomes writable.
    # ------------------------------------------------------------------
    def _arm_input_drain(self, session: TerminalSession) -> None:
        if session._drain_armed or session.closed:
            return
        loop = self._loop
        fd = session.master_fd
        if loop is None or fd < 0:
            return
        session._drain_armed = True
        try:
            loop.add_writer(fd, self._drain_input, session)
        except (RuntimeError, ValueError, NotImplementedError, OSError) as exc:
            session._drain_armed = False
            log.warning("could not arm input drain for %s: %s", session.session_id[:12], exc)

    def _drain_input(self, session: TerminalSession) -> None:
        fd = session.master_fd
        if session.closed or fd < 0:
            self._disarm_input_drain(session)
            return
        try:
            with session._pending_lock:
                chunk = bytes(session._pending)
            n = os.write(fd, chunk)
        except BlockingIOError:
            return  # still stalled; the writer stays armed
        except OSError:
            self._disarm_input_drain(session)
            return
        with session._pending_lock:
            if n > 0:
                del session._pending[:n]
            drained = not session._pending
        if drained:
            self._disarm_input_drain(session)

    def _disarm_input_drain(self, session: TerminalSession) -> None:
        with session._pending_lock:
            session._pending.clear()
            if not session._drain_armed:
                return
            session._drain_armed = False
        loop = self._loop
        fd = session.master_fd
        if loop is not None and fd >= 0:
            try:
                loop.remove_writer(fd)
            except (RuntimeError, ValueError, NotImplementedError, OSError):
                pass

    async def close(
        self, session_id: str, owner_key_id: str | None = None
    ) -> dict[str, Any]:
        session = self.get(session_id, owner_key_id)
        await asyncio.to_thread(self._terminate, session)
        return {
            "session_id": session_id,
            "ok": True,
            "status": "closed",
            "exit_code": session.exit_code,
        }

    async def close_by_key(self, key_id: str) -> int:
        """Revocation containment: terminate every live session owned by a
        key. Returns the number of sessions terminated."""
        count = 0
        for session in list(self.sessions.values()):
            if session.key_id != key_id or session.closed:
                continue
            try:
                await self.close(session.session_id)
                count += 1
            except Exception:  # noqa: BLE001 - containment must reach EVERY one
                log.exception(
                    "containment: could not close session %s", session.session_id[:12]
                )
        return count

    async def terminate_by_id(self, session_id: str) -> dict[str, Any]:
        return await self.close(session_id)

    # ------------------------------------------------------------------
    def _on_readable(self, session: TerminalSession) -> None:
        try:
            data = os.read(session.master_fd, _READ_CHUNK)
        except BlockingIOError:
            # Master is O_NONBLOCK (B-1): a spurious readability event with
            # no data left is a no-op, not an exit.
            return
        except OSError:
            self._mark_exited(session)
            return
        if not data:
            self._mark_exited(session)
            return
        session.feed(data)

    async def _reap_loop(self, session: TerminalSession) -> None:
        try:
            while True:
                await asyncio.sleep(0.4)
                try:
                    pid, status = os.waitpid(session.pid, os.WNOHANG)
                except ChildProcessError:
                    return
                if pid == session.pid:
                    try:
                        session.exit_code = os.waitstatus_to_exitcode(status)
                    except ValueError:
                        session.exit_code = None
                    # Drain any final output, then close.
                    await asyncio.sleep(0.15)
                    self._drain_and_close(session)
                    return
                if session.closed:
                    # The PTY master is gone, so the child received SIGHUP.
                    # Give it a short grace period, then force-kill so it can
                    # neither linger nor become an unreaped zombie.
                    closed_for = time.monotonic() - (session.closed_at or time.monotonic())
                    if closed_for > 5.0:
                        self._signal_if_proven(session, signal.SIGKILL)
        except asyncio.CancelledError:
            pass

    def _drain_and_close(self, session: TerminalSession) -> None:
        drained = 0
        while drained < _MAX_FINAL_DRAIN:
            try:
                data = os.read(session.master_fd, _READ_CHUNK)
            except OSError:
                break
            if not data:
                break
            session.feed(data)
            drained += len(data)
        self._mark_exited(session)

    def _mark_exited(self, session: TerminalSession) -> None:
        # Atomic closed check-then-set + fd swap (B-7): the event-loop reader
        # callback and the to_thread termination worker can both observe
        # closed=False; without the lock both would close the same fd, and a
        # recycled fd number would kill an unrelated descriptor.
        with session._close_lock:
            if session.closed:
                return
            session.closed = True
            session.closed_at = time.monotonic()
            fd = session.master_fd
            session.master_fd = -1
            session._drain_armed = False

        # Capture the child's exit status NOW (v0.3.4): this waitpid used to
        # discard the status, so exit_code stayed None forever.
        reaped = False
        try:
            pid, status = os.waitpid(session.pid, os.WNOHANG)
            reaped = pid == session.pid
            if reaped:
                session._set_exit_code(status)
        except (ChildProcessError, OSError):
            reaped = True  # already collected elsewhere

        loop = self._loop

        def _close_fd() -> None:
            if loop is not None and fd >= 0:
                try:
                    loop.remove_reader(fd)
                except (RuntimeError, ValueError, NotImplementedError, OSError):
                    pass
                try:
                    loop.remove_writer(fd)
                except (RuntimeError, ValueError, NotImplementedError, OSError):
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
            with session._pending_lock:
                session._pending.clear()
            # Task.cancel() is not thread-safe: run it on the loop thread
            # (this closure is dispatched there when called from a worker).
            if session._reaper and not session._reaper.done() and reaped:
                try:
                    session._reaper.cancel()
                except RuntimeError:  # event loop already closed
                    pass
            # v0.3.4: the closed session STAYS in self.sessions for a grace
            # window so the agent can read the final output chunk and the
            # exit code (get() also drops expired entries lazily). Armed
            # HERE because loop.call_later is not thread-safe and
            # _mark_exited also runs on termination worker threads.
            if loop is not None and loop.is_running():
                loop.call_later(
                    _EXITED_GRACE_S, self.sessions.pop, session.session_id, None
                )
            else:
                self.sessions.pop(session.session_id, None)

        # remove_reader/os.close must happen on the loop thread (or when the
        # loop is already gone, e.g. during test teardown).
        if loop is not None and loop.is_running():
            in_loop = False
            try:
                in_loop = asyncio.get_running_loop() is loop
            except RuntimeError:
                in_loop = False
            if in_loop:
                _close_fd()
            else:
                loop.call_soon_threadsafe(_close_fd)
        else:
            _close_fd()

        try:
            self.store.update_session(session.session_id, status="closed", closed=True)
        except Exception:  # noqa: BLE001 - the process IS gone; finish cleanup
            log.exception("session %s: closed state not recorded", session.session_id[:12])
        # P1-1: the identity stamps are only needed while the process may
        # still be signalled; the session is finalized now.
        self._remove_identity_stamps(session.session_id)
        log.info(
            "session %s closed (exit %s)", session.session_id[:12], session.exit_code
        )

    def _signal_if_proven(self, session: TerminalSession, sig: int) -> bool:
        """N7 (final audit 2026-12-13): signal the session's process group
        only while the pid's kernel start time still matches the value
        captured at open.

        The reaper can collect the exited child a moment before a
        concurrent close()/close_by_key() reaches _terminate; in that
        window session.closed is still False but the pid is already reaped
        and may be recycled - signalling it would hit an UNRELATED process
        group. When the identity cannot be proven (missing stamps, mismatch,
        reaped pid) the signal is skipped entirely: closing the master fd
        still delivers SIGHUP to any surviving session members, so guarded
        termination is complete termination. Mirrors the jobs-layer rule
        (C3/R-05) that an unprovable pid is never signalled.
        """
        if session.pid_start is None:
            return False
        if _proc_start_time(session.pid) != session.pid_start:
            return False
        try:
            os.killpg(session.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        return True

    def _terminate(self, session: TerminalSession) -> None:
        """Synchronous, potentially blocking termination (run in a thread)."""
        if session.closed:
            return
        # N7: identity proof before every signal (SIGHUP, then SIGKILL).
        self._signal_if_proven(session, signal.SIGHUP)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and not session.closed:
            try:
                pid, status = os.waitpid(session.pid, os.WNOHANG)
                if pid == session.pid:
                    session._set_exit_code(status)
                    break
            except ChildProcessError:
                break
            time.sleep(0.05)
        self._signal_if_proven(session, signal.SIGKILL)
        # C2 (audit 2026-12-13): the final reap is BOUNDED. A plain
        # blocking waitpid(pid, 0) could pin this worker thread forever on
        # a child stuck in uninterruptible sleep (D-state); the SIGKILL was
        # already sent, the session is already closed, and the _reap_loop
        # task (WNOHANG) collects the status as soon as the kernel releases
        # it - no waitpid here may block without a deadline.
        reap_deadline = time.monotonic() + 2.0
        while time.monotonic() < reap_deadline:
            try:
                pid, status = os.waitpid(session.pid, os.WNOHANG)
            except ChildProcessError:
                break
            if pid == session.pid:
                session._set_exit_code(status)
                break
            time.sleep(0.05)
        self._drain_and_close(session)

    # ------------------------------------------------------------------
    def startup_reconcile(self) -> int:
        """After a server restart, previous PTYs are gone (SIGHUP'd)."""
        count = len(self.store.open_sessions())
        if count:
            self.store.mark_open_sessions("interrupted")
            log.warning(
                "%d session(s) from a previous server run marked interrupted", count
            )
        # P1-1: sweep identity-stamp dirs left behind by an unclean shutdown
        # (the sessions they describe are all finalized now).
        try:
            import shutil as _shutil

            from .. import paths as _paths

            stamps_root = _paths.sessions_dir()
            if stamps_root.is_dir():
                for entry in stamps_root.iterdir():
                    if entry.is_dir():
                        _shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            pass
        return count

    async def shutdown(self) -> None:
        sessions = list(self.sessions.values())
        # In parallel: one stubborn session takes up to ~3.5 s, and a serial
        # walk over max_sessions would outlast the unit's TimeoutStopSec.
        await asyncio.gather(
            *(asyncio.to_thread(self._terminate, s) for s in sessions),
            return_exceptions=True,
        )
        # _terminate reaps the children; cancel any reapers still pending so
        # the event loop is not left with dangling tasks.
        for session in sessions:
            if session._reaper and not session._reaper.done():
                session._reaper.cancel()
