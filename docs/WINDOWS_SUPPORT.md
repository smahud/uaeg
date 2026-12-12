# Windows Support — Preparation Status (design, not yet implemented)

**Status: PREPARATION ONLY.** UAEG does not run on Windows today. This
document records the design so the port is planned, reviewable and
incremental. Until it ships, the supported paths on a Windows machine are:

- **WSL2** (recommended): run a Debian / RHEL-family / Alpine distribution
  inside WSL2 and install UAEG there with the normal `install.sh`. The
  agent talks to the WSL2 VM's network exactly like to a VPS.
- The installer **refuses** to run under Git Bash / MSYS / Cygwin with a
  clear message pointing here.

## Scope (target)

| Windows version | Support target | Notes |
|-----------------|-----------------|-------|
| Windows 11 | Full | ConPTY, Job Objects, native service |
| Windows 10 (1909+) | Full | identical APIs |
| Windows 7 | Best effort | no ConPTY (fallback below); security: out of support — operator risk |

## What breaks today (the honest list)

The application core is Python, but the execution subsystems are
POSIX-only. Porting requires a platform abstraction layer; nothing below
can be "fixed" by a small patch:

| Area | POSIX dependency | Windows requirement |
|------|------------------|--------------------|
| Interactive terminals | `pty`, `termios`, `fcntl`, `os.fork`, `TIOCSWINSZ`, `TIOCSCTTY`, `SIGWINCH` (`src/uaeg/executor/pty.py`) | ConPTY (`CreatePseudoConsole`) or named pipes |
| Process groups | `os.setsid`, `os.killpg`, `SIGHUP`, process-group semantics | Job Objects (kill-on-close) |
| Background job shim | `uaeg._jobwrap` (`os.fork`, `waitpid`, `execvp`, `O_APPEND` files) | Job Object + `subprocess` |
| Reboot-safety | `/proc/sys/kernel/random/boot_id`, `/proc/<pid>/stat` scans | no `/proc`; use process start times via the toolhelp API or drop the guard |
| Self-update guard | `/proc/self/cgroup`, `systemd-run --scope` | service control manager (SCM) semantics |
| Service | systemd unit | Windows service via SCM (wrapper: WinSW or NSSM initially; native `pythonservice` later) |
| Paths | `/opt/uaeg`, `/etc/uaeg`, `/var/lib/uaeg` | `%ProgramFiles%\uaeg`, `%ProgramData%\uaeg\config`, `%ProgramData%\uaeg\data` (env overrides `UAEG_CONFIG` / `UAEG_DATA_DIR` already exist and are honored) |
| CLI helpers | `os.geteuid`, `os.uname`, `systemctl` probing in `doctor` | Windows equivalents (already guarded with `hasattr` in v1.1.0) |
| Shell | `/bin/bash` + `bash -c` | `cmd.exe /c` or PowerShell `-Command`; `exec.shell` config field already exists and is validated (warning) when missing |

## Proposed architecture

1. **Platform layer, not if-windows-everywhere.** Introduce
   `src/uaeg/executor/_win/` and `_posix/` backends behind the existing
   `SessionManager` / `JobManager` interfaces. The MCP tool surface
   (`shell_exec`, `shell_open`, ...) and the dashboard stay identical.
2. **PTY backend (Windows)**: ConPTY via `ctypes` (no new pip dependency)
   for Windows 10 1809+; Windows 7 falls back to named-pipe "dumb terminal"
   sessions (no full-screen apps; the agent gets a clear capability note).
3. **Job containment**: every spawned process goes into a Job Object with
   `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`; revoking a key closes the job —
   the direct analogue of the POSIX process-group containment.
4. **Service**: a Windows service wrapper (WinSW initially — a single
   signed exe + XML config — or NSSM) pointing at the same
   `.venv\Scripts\uaeg.exe serve` entry point. `uaeg doctor` learns the SCM
   state.
5. **Installer**: `install.ps1` (PowerShell 5.1+, signed). Same flow as
   `install.sh`: detect (always Windows), install dependencies via
   `winget`/`choco` (python 3.11+, git, openssl), create the venv, register
   the service, health-check. The upgrade contract applies unchanged: the
   signed-manifest channel and `uaeg-updater` logic are shell-agnostic at
   the trust layer (same Ed25519 keys, same manifests) with a PowerShell
   updater implementation.
6. **Uninstall**: `uninstall.ps1 --purge` mirroring the Linux purge
   semantics (config + data + backups, with the same "backups contain the
   key DB" warning).

## What stays identical

- The MCP protocol surface, bearer-key auth, key lifecycle, revocation
  containment semantics, the dashboard, the audit log and the upgrade
  contract (one command, verified manifest, backup, zero-data-loss
  verification, automatic rollback).
- The release channel and signing keys: a Windows release adds
  `install.ps1` / `uaeg-updater-<v>.ps1` assets to the same signed
  manifests.

## Non-goals

- No Windows Server Core/nano-server guarantees until tested.
- No SSH server requirement — same "no inbound SSH" model as Linux (the MCP
  listener is the only public surface).
- No auto-elevation: the installer requires an elevated shell and says so.

## Milestones

1. `os-win32` platform layer with named-pipe terminals + Job Objects
   (no ConPTY yet) — enables `shell_exec` + background jobs on Windows.
2. ConPTY backend + `install.ps1` + service registration + CI
   (windows-latest runner, real ConPTY tests).
3. Windows 7 smoke matrix (documented limitations, best effort).
