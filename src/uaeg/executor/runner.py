"""Synchronous shell execution (PRD FR-007).

``run_command`` executes a shell command on the VPS host with:

- configurable working directory and environment overrides,
- an execution timeout (process group is killed on expiry),
- bounded stdout/stderr capture (per-stream cap; the remainder is counted,
  never accumulated in memory, and reported as truncated).

Background/asynchronous execution is handled by executor.jobs.
"""

from __future__ import annotations

import asyncio
import os
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass
class ExecResult:
    exit_code: int | None
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False
    stdout_bytes: int = 0
    stderr_bytes: int = 0
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    error: str | None = None
    extra: dict = field(default_factory=dict)


class _CappedBuffer:
    """Accumulates at most ``cap`` bytes; counts the true total."""

    __slots__ = ("cap", "chunks", "held", "total")

    def __init__(self, cap: int):
        self.cap = cap
        self.chunks: list[bytes] = []
        self.held = 0
        self.total = 0

    def feed(self, data: bytes) -> None:
        self.total += len(data)
        if self.held < self.cap:
            room = self.cap - self.held
            self.chunks.append(data[:room])
            self.held += min(len(data), room)

    def text(self) -> str:
        return b"".join(self.chunks).decode("utf-8", errors="replace")

    @property
    def truncated(self) -> bool:
        return self.total > self.held


#: Readers of pipes still held open by daemonized children (strong references:
#: the event loop itself only keeps weak ones).
_BACKGROUND_PUMPS: set[asyncio.Task] = set()


async def _pump(stream: asyncio.StreamReader, buf: _CappedBuffer) -> None:
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return
        buf.feed(chunk)


async def _wait_exit(proc: asyncio.subprocess.Process, timeout: float) -> bool:
    """Wait for the PROCESS to exit; False on timeout.

    On several CPython 3.11/3.12 releases ``proc.wait()`` also waits for the
    pipes to close, so `server &` (a child inheriting stdout) blocked until
    the full timeout and was then killed with its process group. The
    returncode is set the moment the process itself exits - check it too.
    """
    waiter = asyncio.ensure_future(proc.wait())
    deadline = time.monotonic() + timeout
    try:
        while proc.returncode is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.wait({waiter}, timeout=min(0.1, remaining))
        return True
    finally:
        waiter.cancel()


async def run_command(
    command: str,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    timeout_s: float = 120,
    max_output_bytes: int = 1_048_576,
    shell: str = "/bin/bash",
    on_spawn: Callable[[int], None] | None = None,
) -> ExecResult:
    """Run ``command`` and wait for completion (with timeout).

    ``on_spawn`` (N4, final audit 2026-12-13) is invoked synchronously with
    the child pid right after a successful spawn, so callers can register
    the process for revocation containment; it is best-effort and never
    fails the execution.
    """
    started = time.monotonic()

    full_env = os.environ.copy()
    if env:
        for k, v in env.items():
            full_env[k] = str(v)

    try:
        proc = await asyncio.create_subprocess_exec(
            shell,
            "-c",
            command,
            cwd=cwd or None,
            env=full_env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except (OSError, ValueError) as exc:
        # ValueError: NUL byte in the command/env or an illegal env name.
        return ExecResult(
            exit_code=None,
            stdout="",
            stderr=str(exc),
            duration_ms=int((time.monotonic() - started) * 1000),
            error=f"failed to start command: {exc}",
        )

    if on_spawn is not None:
        try:
            on_spawn(proc.pid)
        except Exception:  # noqa: BLE001 - registration is best-effort
            pass

    out_buf = _CappedBuffer(max_output_bytes)
    err_buf = _CappedBuffer(max_output_bytes)
    pumps = [
        asyncio.create_task(_pump(proc.stdout, out_buf)),
        asyncio.create_task(_pump(proc.stderr, err_buf)),
    ]

    async def _drain(timeout: float = 5.0) -> None:
        """Wait for the pumps to hit EOF so no buffered output is lost.

        The process exiting does NOT mean its output was read yet - data can
        still sit in the pipe buffer. Only if inherited writers (e.g. daemonized
        children) keep the pipe open do we stop waiting after `timeout` seconds.

        The pumps are then left running as DISCARDING readers until EOF.
        Cancelling them stopped all reading: a daemon started with `cmd &`
        blocked forever once the pipe filled, and its two descriptors stayed
        open in the server even after the daemon had exited.
        """
        try:
            await asyncio.wait(pumps, timeout=timeout)
        finally:
            for pump in pumps:
                if not pump.done():
                    _BACKGROUND_PUMPS.add(pump)
                    pump.add_done_callback(_BACKGROUND_PUMPS.discard)
        for buf in (out_buf, err_buf):
            buf.cap = buf.held  # result is final: retain nothing more

    timed_out = False
    try:
        if not await _wait_exit(proc, timeout_s):
            timed_out = True
            _kill_process_group(proc.pid)
            # Bounded even after SIGKILL: a child stuck in D-state must not
            # pin the request forever (report no exit code instead).
            await _wait_exit(proc, 15)
    except asyncio.CancelledError:
        # N1 (final audit 2026-12-13): the request task is being torn down
        # (MCP client disconnect, service shutdown grace period). The
        # wait_for timeout NEVER fires in this path, so without an explicit
        # kill the root command - detached via start_new_session - would
        # outlive the request with no timeout and no audit row. Kill the
        # process group, reap it bounded, then re-raise so the caller
        # unwinds (the tool layer records the audit row on the way out).
        _kill_process_group(proc.pid)
        try:
            await _wait_exit(proc, 5)
        except asyncio.CancelledError:
            pass
        raise
    finally:
        # Bounded drain; a re-entrant cancellation during shutdown must not
        # mask the exception we are propagating (N1).
        try:
            await _drain()
        except asyncio.CancelledError:
            pass

    duration_ms = int((time.monotonic() - started) * 1000)
    exit_code = None if timed_out else proc.returncode

    result = ExecResult(
        exit_code=exit_code,
        stdout=out_buf.text(),
        stderr=err_buf.text(),
        duration_ms=duration_ms,
        timed_out=timed_out,
        stdout_bytes=out_buf.total,
        stderr_bytes=err_buf.total,
        stdout_truncated=out_buf.truncated,
        stderr_truncated=err_buf.truncated,
    )
    if timed_out:
        result.error = (
            f"command timed out after {timeout_s:.0f}s; process group was killed; "
            "use background execution for long-running commands"
        )
    return result


def _kill_process_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def result_to_dict(res: ExecResult) -> dict:
    return {
        "exit_code": res.exit_code,
        "stdout": res.stdout,
        "stderr": res.stderr,
        "duration_ms": res.duration_ms,
        "timed_out": res.timed_out,
        "stdout_bytes": res.stdout_bytes,
        "stderr_bytes": res.stderr_bytes,
        "stdout_truncated": res.stdout_truncated,
        "stderr_truncated": res.stderr_truncated,
        **({"error": res.error} if res.error else {}),
        **res.extra,
    }
