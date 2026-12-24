"""Background job wrapper (internal helper; not part of the public API).

The JobManager spawns this shim as the session leader of a detached process
group. The shim forks the real command as its child and relays its output
into the job directory:

    <data_dir>/jobs/<job_id>/stdout      captured stdout (capped, see below)
    <data_dir>/jobs/<job_id>/stderr      captured stderr (capped)
    <data_dir>/jobs/<job_id>/pid         pid of the actual command (shim-written)
    <data_dir>/jobs/<job_id>/exit        exit code, written by the shim on finish
    <data_dir>/jobs/<job_id>/{stdout,stderr}.truncated
                                          marker files when a stream hit the cap

Because the shim is independent of the UAEG server process:

- the job survives UAEG restarts (AT-11) and HTTP client disconnects,
- the exit code is recorded even if UAEG was down when the command finished,
- after a VPS reboot the missing ``exit`` file lets the server distinguish
  "interrupted" from "completed" (PRD FR-009).

Bounded output (C4, audit 2026-12-13): the shim relays the child's
stdout/stderr through pipes and stops APPENDING to the files once a stream
reaches UAEG_JOB_OUTPUT_CAP bytes (default 64 MiB); it keeps DRAINING the
pipes (counting the discarded bytes, recorded in the .truncated marker) so
the child never blocks on a full pipe - a runaway ``yes`` job can no longer
fill the disk, and the command still runs to completion and gets its real
exit code recorded.

Lifecycle contract (unchanged from the pre-1.1.1 shim): the shim stays
alive until the DIRECT child is reaped; its exit code is always written to
the ``exit`` file. After the child exits, inherited pipe writers
(daemonized grandchildren) get a bounded drain window and are then closed
off (they receive EPIPE on their next write - previously they could append
to the output files forever, unbounded).

Usage (internal):
    python -m uaeg._jobwrap <job_dir> -- <command...>
"""

from __future__ import annotations

import os
import select
import signal
import sys
import time
from pathlib import Path

#: Default per-stream output cap; the JobManager overrides it via the
#: UAEG_JOB_OUTPUT_CAP environment variable (exec.max_job_output_bytes).
DEFAULT_OUTPUT_CAP = 64 * 1024 * 1024

_READ_CHUNK = 65536
#: select() timeout (seconds) - the granularity of the WNOHANG child poll.
_SELECT_TIMEOUT = 0.5
#: After the child exits, how long the shim keeps draining pipes still held
#: open by inherited writers before closing them and recording the exit.
_DRAIN_GRACE_S = 5.0


def _cap_from_env() -> int:
    try:
        value = int(os.environ.get("UAEG_JOB_OUTPUT_CAP", "") or DEFAULT_OUTPUT_CAP)
    except ValueError:
        return DEFAULT_OUTPUT_CAP
    return max(1, value)


def main() -> int:
    if len(sys.argv) < 4 or sys.argv[2] != "--":
        print("usage: python -m uaeg._jobwrap <job_dir> -- <command...>", file=sys.stderr)
        return 125

    job_dir = Path(sys.argv[1])
    command = sys.argv[3:]
    if not command:
        print("jobwrap: empty command", file=sys.stderr)
        return 125

    cap = _cap_from_env()

    # Pipes: child stdout/stderr -> shim relay -> capped files.
    out_r, out_w = os.pipe()
    err_r, err_w = os.pipe()

    pid = os.fork()
    if pid == 0:
        # Child: become the command. Same process group as the shim, so
        # cancelling the job (killpg) reliably terminates the whole tree.
        try:
            os.close(out_r)
            os.close(err_r)
            devnull = os.open(os.devnull, os.O_RDONLY)
            os.dup2(devnull, 0)
            os.dup2(out_w, 1)
            os.dup2(err_w, 2)
            for fd in (devnull, out_w, err_w):
                if fd > 2:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            # Python ignores SIGPIPE/SIGXFSZ and ignored signals survive
            # exec: restore the defaults so pipelines (`yes | head`) end
            # exactly like in a normal shell (subprocess does the same).
            signal.signal(signal.SIGPIPE, signal.SIG_DFL)
            signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
            os.execvp(command[0], command)
        except Exception as exc:  # noqa: BLE001 - must never propagate
            sys.stderr.write(f"jobwrap: exec failed: {exc}\n")
            os._exit(127)

    # Parent (shim): relay with a per-stream cap.
    try:
        os.close(out_w)
        os.close(err_w)
    except OSError:
        pass

    cancelled = False

    def _forward_signal(signum, _frame):
        # We were signalled (job cancel / stop escalation): forward to the
        # child so its whole tree reacts, keep relaying so final output is
        # still captured - but mark the job CANCELLED: the kill produces NO
        # exit file by design (JobManager.cancel relies on that to keep the
        # status 'cancelled' instead of flipping it to 'failed').
        nonlocal cancelled
        cancelled = True
        try:
            os.kill(pid, signum)
        except OSError:
            pass

    signal.signal(signal.SIGTERM, _forward_signal)
    signal.signal(signal.SIGINT, _forward_signal)

    try:
        (job_dir / "pid").write_text(f"{pid}\n", encoding="ascii")
    except OSError:
        pass

    out_f = open(job_dir / "stdout", "ab", buffering=0)
    err_f = open(job_dir / "stderr", "ab", buffering=0)
    written = {"stdout": 0, "stderr": 0}
    discarded = {"stdout": 0, "stderr": 0}
    streams = {out_r: (out_f, "stdout"), err_r: (err_f, "stderr")}
    exit_code: int | None = None
    child_gone = False
    grace_deadline = 0.0

    def _absorb(fd: int) -> None:
        """Read what is available on fd and append it under the cap."""
        try:
            data = os.read(fd, _READ_CHUNK)
        except OSError:
            data = b""
        if not data:
            handle, stream = streams.pop(fd)
            handle.close()
            try:
                os.close(fd)
            except OSError:
                pass
            return
        handle, stream = streams[fd]
        if written[stream] < cap:
            room = cap - written[stream]
            try:
                stored = handle.write(data[:room]) or 0
            except OSError:
                stored = 0  # e.g. disk full: reported as truncated below
            written[stream] += stored
            discarded[stream] += len(data) - stored
        else:
            discarded[stream] += len(data)

    try:
        while True:
            if streams:
                if child_gone and time.monotonic() > grace_deadline:
                    # Drain grace expired: close the inherited writers off
                    # (they get EPIPE on their next write).
                    for fd in list(streams):
                        handle, _stream = streams.pop(fd)
                        handle.close()
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                    continue
                try:
                    ready, _, _ = select.select(list(streams), [], [], _SELECT_TIMEOUT)
                except (OSError, ValueError):
                    ready = []
                for fd in ready:
                    _absorb(fd)
            elif child_gone:
                break
            else:
                # The child closed its std streams but still runs: keep
                # waiting for it (same contract as the original shim), at
                # polling granularity - never a busy spin.
                time.sleep(_SELECT_TIMEOUT)
            if not child_gone:
                try:
                    waited, status = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    child_gone = True
                    grace_deadline = time.monotonic() + _DRAIN_GRACE_S
                    continue
                if waited == pid:
                    try:
                        exit_code = os.waitstatus_to_exitcode(status)
                    except ValueError:
                        exit_code = -1
                    child_gone = True
                    grace_deadline = time.monotonic() + _DRAIN_GRACE_S
    finally:
        for handle, _stream in list(streams.values()):
            handle.close()
        for fd in list(streams):
            try:
                os.close(fd)
            except OSError:
                pass
        if exit_code is None:
            # The relay loop exited without observing the child's status
            # (unexpected exception): final blocking reap so the exit code
            # is still recorded (never leave the child unaccounted).
            try:
                _, status = os.waitpid(pid, 0)
                exit_code = os.waitstatus_to_exitcode(status)
            except (ChildProcessError, OSError, ValueError):
                exit_code = -1

    for stream in ("stdout", "stderr"):
        if discarded[stream] > 0:
            try:
                (job_dir / f"{stream}.truncated").write_text(
                    f"cap={cap} written={written[stream]} discarded={discarded[stream]}\n",
                    encoding="ascii",
                )
            except OSError:
                pass

    if not cancelled:
        # Only a NATURAL completion writes the exit file. A cancelled job
        # deliberately writes none, so the server's reconciliation keeps the
        # 'cancelled' status (JobManager.cancel contract).
        try:
            (job_dir / "exit").write_text(f"{exit_code}\n", encoding="ascii")
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
