"""Operator lifecycle commands: update / repair / rollback / service.

B3/B4 (enterprise program 2026-12-13). These commands DO NOT implement a
second updater in Python. They delegate to the EXISTING, verified
installation/update/repair/rollback architecture:

  /usr/local/sbin/uaeg-upgrade   the SYSTEM COPY of the permanent upgrade
                                 bootstrap (upgrade.sh), written by
                                 install.sh at installation time and
                                 refreshed by the verified updater after
                                 every successful upgrade. The bootstrap
                                 resolves the latest release, verifies the
                                 Ed25519-signed manifest, verifies and
                                 runs the versioned updater, which
                                 snapshots, stages, verifies and - on any
                                 failure - rolls back automatically.
  <data_dir>/upgrade/            the verified-updater cache
                                 (last-updater.sh + last-manifest.json),
                                 used by the bootstrap for offline
                                 --rollback/--check.

Delegation rules enforced here:

- NEVER download a script and execute it from Python - the only executed
  file is the locally installed, installer-managed system bootstrap.
- The trusted chain (manifest signature -> updater hash -> staged asset
  pins) stays in the bootstrap/updater where it is tested today
  (tests/test_upgrade_contract.sh, 291 checks).
- Exit codes of the delegated tool are propagated unchanged (their
  contract: 0 ok, 1 error, 2 rolled back, 3 not installed, 5 downgrade
  refused); CLI-level failures use the uaeg.exitcodes table.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import __version__
from .exitcodes import (
    EXIT_MISSING_DEP,
    EXIT_OK,
    EXIT_RECOVERY,
    EXIT_SERVICE,
)

#: The system bootstrap installed by install.sh and refreshed by the
#: updater (docs/BOOTSTRAP.md). The environment override exists for
#: isolated installations/test environments - it is never downloaded.
SYSTEM_BOOTSTRAP = Path("/usr/local/sbin/uaeg-upgrade")
BOOTSTRAP_ENV_OVERRIDE = "UAEG_SYSTEM_BOOTSTRAP"

#: Where the updater records its recovery points (docs/UPGRADE_CONTRACT.md
#: contract U-6/U-7). Overridable via UAEG_BACKUPS_DIR exactly like the
#: updater/bootstrap.
def _backups_root() -> Path:
    return Path(os.environ.get("UAEG_BACKUPS_DIR", "/var/backups/uaeg"))


def _system_bootstrap() -> Path:
    override = os.environ.get(BOOTSTRAP_ENV_OVERRIDE)
    if override:
        return Path(override)
    return SYSTEM_BOOTSTRAP


def _bootstrap_recovery_hint(bootstrap: Path) -> str:
    return (
        f"the verified upgrade bootstrap is not installed at {bootstrap}.\n"
        "  Re-run the installer from a current checkout to restore it:\n"
        "      sudo bash install.sh --repair\n"
        "  or download the permanent bootstrap once (checksum-verified):\n"
        "      curl -fsSLO https://github.com/smahud/uaeg/releases/latest/download/upgrade.sh\n"
        "      curl -fsSLO https://github.com/smahud/uaeg/releases/latest/download/upgrade.sh.sha256\n"
        "      sha256sum -c upgrade.sh.sha256 && sudo bash upgrade.sh"
    )


def _run_bootstrap(args: list[str]) -> int:
    """Execute the system bootstrap with ``args``; propagate its exit code.

    The bootstrap re-execs itself through sudo when invoked unprivileged,
    so elevation is handled by the trusted tool itself (interactively).
    Output is streamed, never captured: the operator must see the upgrade
    plan, the verification steps and the rollback log of the real tool.
    """
    bootstrap = _system_bootstrap()
    if not bootstrap.is_file():
        print(
            f"error: {_bootstrap_recovery_hint(bootstrap)}",
            file=sys.stderr,
        )
        return EXIT_MISSING_DEP
    cmd = ["bash", str(bootstrap), *args]
    if os.geteuid() != 0:
        print("note: re-executing through the trusted bootstrap (it elevates via sudo)")
    return subprocess.run(cmd).returncode


# ----------------------------------------------------------------------
# uaeg update
# ----------------------------------------------------------------------
def cmd_update(args) -> int:
    """`uaeg update` - verified safe upgrade through the trusted chain."""
    forwarded: list[str] = []
    if args.check:
        forwarded.append("--check")
    elif args.dry_run:
        forwarded.append("--dry-run")
    if args.version:
        forwarded += ["--version", args.version]
    if args.yes:
        forwarded.append("--yes")

    print(f"uaeg update: delegating to the verified release channel ({__version__} installed)")
    print(f"  bootstrap : {_system_bootstrap()}")
    print(f"  operation : {'check' if args.check else 'dry-run' if args.dry_run else 'upgrade'}"
          f"{f' to v{args.version}' if args.version else ''}"
          f"{' (non-interactive)' if args.yes else ''}")
    print("  the trusted chain: signed manifest -> verified updater -> snapshot ->")
    print("                     staged release -> zero-data-loss verification -> auto-rollback")
    return _run_bootstrap(forwarded)


# ----------------------------------------------------------------------
# uaeg repair
# ----------------------------------------------------------------------
def cmd_repair(args) -> int:
    """`uaeg repair` - verified re-installation of the CURRENT version.

    Delegates to the trusted release channel pinned at the version that is
    ALREADY installed: the updater explicitly continues when the target
    equals the installed version ("re-install/repair") - redeploying the
    application, rebuilding the venv and re-registering the service while
    the installer preserves keys, the database, the dashboard password, the
    TLS material and the existing configuration, and rolling back on any
    failure. Nothing is reset and no secret is regenerated.

    For a development/source installation whose version has no published
    release tag, this refuses (the tag cannot be verified) - use
    `sudo bash install.sh --repair` from that source checkout instead.
    """
    forwarded = ["--version", __version__]
    if args.dry_run:
        forwarded.append("--dry-run")
    if args.yes:
        forwarded.append("--yes")

    print(f"uaeg repair: verified re-installation of the installed version v{__version__}")
    print(f"  bootstrap : {_system_bootstrap()}")
    print("  preserves : keys, database, dashboard password, TLS material, configuration")
    print("  redeploys : application, venv, service registration (rollback on failure)")
    if not args.dry_run:
        print("  note      : credentials and secrets are never reset or regenerated")
    return _run_bootstrap(forwarded)


# ----------------------------------------------------------------------
# uaeg rollback
# ----------------------------------------------------------------------
def _recovery_points() -> list[dict]:
    """Enumerate the updater's recovery points from the backups root.

    Each entry comes from the backup's RECORD.json (written by the updater
    after the pre-upgrade snapshot): from_version, to_version, result and
    the backup id. Read-only, never mutating.
    """
    root = _backups_root()
    points: list[dict] = []
    if not root.is_dir():
        return points
    for entry in sorted(root.glob("upgrade-*"), reverse=True):
        record = entry / "RECORD.json"
        info: dict = {
            "backup": entry.name,
            "path": str(entry),
            "from_version": "?",
            "to_version": "?",
            "result": "?",
            "has_app": (entry / "app").is_dir(),
        }
        try:
            data = json.loads(record.read_text(encoding="utf-8"))
            info.update(
                {
                    "from_version": data.get("from_version", "?"),
                    "to_version": data.get("to_version", "?"),
                    "result": data.get("result", "?"),
                }
            )
        except (OSError, ValueError):
            info["result"] = "unreadable record"
        points.append(info)
    return points


def cmd_rollback(args) -> int:
    """`uaeg rollback` - list recovery points; restore only with intent.

    Without --backup the command is READ-ONLY: it lists the recovery
    points recorded by the updater under the backups root. Restoring is
    the explicitly confirmed operation `uaeg rollback --backup ID [--yes]`
    which delegates to the trusted bootstrap (`--rollback`), and the
    updater itself asks for a final confirmation before replacing data
    and configuration with the pre-upgrade state (unless --yes).
    """
    if not args.backup:
        points = _recovery_points()
        root = _backups_root()
        print(f"recovery points under {root}:")
        if not points:
            print("  none recorded yet (a recovery point is created by every")
            print("  verified upgrade; see docs/UPGRADE_CONTRACT.md, contract U-6)")
            return EXIT_OK
        print(f"{'BACKUP':<28} {'FROM':<8} {'TO':<8} {'RESULT':<12} APP COPY")
        for p in points:
            print(
                f"{p['backup']:<28} {str(p['from_version']):<8} "
                f"{str(p['to_version']):<8} {str(p['result'])[:12]:<12} "
                f"{'yes' if p['has_app'] else 'data+config only'}"
            )
        print()
        print("restore one (DESTRUCTIVE - replaces data & configuration with the")
        print("pre-upgrade state; the updater asks for confirmation):")
        print(f"  sudo uaeg rollback --backup {points[0]['backup']}")
        print("restoring always names an explicit backup id - a bare")
        print("'uaeg rollback' only lists (this output) and restores nothing")
        return EXIT_OK

    forwarded = ["--rollback", "--backup", args.backup]
    if args.yes:
        forwarded.append("--yes")
    print(f"uaeg rollback: restoring recovery point {args.backup} through the")
    print("verified bootstrap (data & configuration are replaced with the")
    print("pre-upgrade state - the updater asks for final confirmation)")
    rc = _run_bootstrap(forwarded)
    # The "backup remains on disk" note is only truthful when a restore was
    # actually attempted: exit 4 means the bootstrap itself was missing and
    # nothing ran (F5, CLI audit 2026-12-13).
    if rc not in (0, EXIT_MISSING_DEP):
        print(
            "note: if the restore failed, the full backup remains stored under "
            f"{_backups_root()} (evidence + manual recovery)",
            file=sys.stderr,
        )
        if rc == 1:
            return EXIT_RECOVERY
    return rc


# ----------------------------------------------------------------------
# uaeg service
# ----------------------------------------------------------------------
_INIT_HELP = {
    "systemd": "systemd (systemctl)",
    "openrc": "OpenRC (rc-service / rc-update)",
    "none": "no supported init system (systemd/OpenRC)",
}


def _service_action(action: str) -> int:
    """Init-system-aware service operation (A4: the CLI previously only
    advised systemctl; the operations themselves now dispatch correctly
    on Alpine/OpenRC hosts as well). Only operations the detected init
    system actually supports are executed; everything else refuses
    cleanly with guidance instead of failing misleadingly."""
    init = _detect_init_system()
    service = os.environ.get("UAEG_SERVICE_NAME", "uaeg")

    def run(cmd: list[str]) -> int:
        """Execute one init-system tool; return the CLASS exit code
        (ok / missing dependency / service failure), reporting the precise
        cause on stderr."""
        try:
            proc = subprocess.run(cmd, timeout=30)
        except FileNotFoundError:
            print(f"error: required tool not found: {cmd[0]}", file=sys.stderr)
            return EXIT_MISSING_DEP
        except subprocess.TimeoutExpired:
            joined = " ".join(cmd)
            print(f"error: command timed out: {joined}", file=sys.stderr)
            return EXIT_SERVICE
        if proc.returncode != 0:
            joined = " ".join(cmd)
            print(
                f"error: service operation failed: {joined} "
                f"(exit {proc.returncode})",
                file=sys.stderr,
            )
            return EXIT_SERVICE
        return EXIT_OK

    if init == "systemd":
        mapping = {
            "start": ["systemctl", "start", service],
            "stop": ["systemctl", "stop", service],
            "restart": ["systemctl", "restart", service],
            "status": ["systemctl", "is-active", service],
            "enable": ["systemctl", "enable", service],
            "disable": ["systemctl", "disable", service],
        }
    elif init == "openrc":
        mapping = {
            "start": ["rc-service", service, "start"],
            "stop": ["rc-service", service, "stop"],
            "restart": ["rc-service", service, "restart"],
            "status": ["rc-service", service, "status"],
            "enable": ["rc-update", "add", service, "default"],
            "disable": ["rc-update", "del", service, "default"],
        }
    else:
        print(
            "error: no supported init system (systemd/OpenRC) on this host -",
            file=sys.stderr,
        )
        print(
            "  manage the process directly (uaeg serve) or install a service",
            file=sys.stderr,
        )
        print("  manager first (re-run install.sh after installing one).", file=sys.stderr)
        return EXIT_MISSING_DEP

    cmd = mapping[action]
    joined = " ".join(cmd)
    print(f"uaeg service {action} ({_INIT_HELP[init]}): {joined}")
    rc = run(cmd)
    # NOTE: 'status' never reaches this point - cmd_service() routes the
    # read-only status query through its own state-normalizing branch on
    # BOTH init systems (F1, enterprise re-audit 2026-12-13); the previous
    # systemd-only enrichment block here was unreachable dead code (F8).
    if rc != 0:
        # run() already reported the precise cause (missing tool or
        # timeout); the exit code it chose is final - a missing systemctl is
        # a MISSING DEPENDENCY, not a service failure.
        return rc
    print("  ok")
    return EXIT_OK


def _detect_init_system() -> str:
    # Local import keeps the ops module self-contained; mirrors cli.py's
    # detection (the installer's own logic) - systemd cgroup presence,
    # then OpenRC binaries, else none.
    if os.path.isdir("/run/systemd/system"):
        return "systemd"
    if shutil.which("openrc-run") or shutil.which("rc-service"):
        return "openrc"
    return "none"


def _openrc_service_state(service: str) -> tuple[str, subprocess.CompletedProcess | None]:
    """Normalize OpenRC's rc-service status output into a uaeg state.

    F1 (enterprise re-audit 2026-12-13): rc-service exits 3 for a merely
    STOPPED service and non-zero for crashed ones - a STATE, not a tool
    failure. Returning the mapped state lets `uaeg service status` behave
    identically on Alpine and on systemd hosts (exit 0, the state printed).
    Returns (state, completed_process); state 'unknown' with proc None when
    the tool itself could not be executed.
    """
    try:
        proc = subprocess.run(
            ["rc-service", service, "status"],
            capture_output=True, text=True, timeout=10,
        )
    except FileNotFoundError:
        return "unknown (rc-service not found)", None
    except subprocess.TimeoutExpired:
        return "unknown (rc-service timed out)", None
    text = (proc.stdout + proc.stderr).strip()
    if proc.returncode == 0:
        return "active" if "stopped" not in text.lower() else "stopped", proc
    lowered = text.lower()
    if "stopped" in lowered:
        return "stopped", proc
    if "crashed" in lowered:
        return "crashed", proc
    if "not exist" in lowered or "unknown" in lowered:
        return "unregistered", proc
    if text:
        return text.splitlines()[0], proc
    return "stopped", proc


def cmd_service(args) -> int:
    action = args.service_action
    if action == "status":
        # Read-only status never fails the command hard when the service is
        # merely inactive: report it, exit non-zero only when the manager
        # itself could not be queried. Both init systems normalize their
        # tool's non-zero 'inactive/stopped' exits into a printed STATE
        # (F1/F3, enterprise re-audit 2026-12-13: the OpenRC branch used to
        # delegate to the raw rc-service exit code, reporting a healthy
        # stopped service as an execution failure on Alpine while systemd
        # hosts exited 0 for the same state).
        init = _detect_init_system()
        service = os.environ.get("UAEG_SERVICE_NAME", "uaeg")
        if init == "systemd":
            try:
                proc = subprocess.run(
                    ["systemctl", "is-active", service],
                    capture_output=True, text=True, timeout=10,
                )
                state = proc.stdout.strip() or "unknown"
            except FileNotFoundError:
                # F4: a missing systemctl is a MISSING DEPENDENCY, not a
                # service failure - the module's own rule for every other
                # action must hold for the status query too.
                print(
                    "error: required tool not found: systemctl "
                    "(systemd detected on this host)",
                    file=sys.stderr,
                )
                return EXIT_MISSING_DEP
            except subprocess.TimeoutExpired:
                print("error: systemctl is-active timed out", file=sys.stderr)
                return EXIT_SERVICE
            except subprocess.SubprocessError as exc:
                print(f"error: cannot query the service state: {exc}", file=sys.stderr)
                return EXIT_SERVICE
            try:
                enabled = subprocess.run(
                    ["systemctl", "is-enabled", service],
                    capture_output=True, text=True, timeout=10,
                )
                enabled_state = enabled.stdout.strip() or "unknown"
            except (subprocess.SubprocessError, OSError):
                enabled_state = "unknown"
            print(f"uaeg service status ({_INIT_HELP[init]}):")
            print(f"  active   : {state}")
            print(f"  boot     : {enabled_state}")
            print(f"  init     : {init}")
            return EXIT_OK
        if init == "openrc":
            state, proc = _openrc_service_state(service)
            if proc is None and "not found" in state:
                print(
                    "error: required tool not found: rc-service "
                    "(OpenRC detected on this host)",
                    file=sys.stderr,
                )
                return EXIT_MISSING_DEP
            # Boot enablement parity with the systemd branch (rc-update).
            enabled_state = "unknown"
            try:
                enabled = subprocess.run(
                    ["rc-update", "show", "default"],
                    capture_output=True, text=True, timeout=10,
                )
                for line in (enabled.stdout or "").splitlines():
                    parts = line.split()
                    if parts and parts[0] == service:
                        enabled_state = "enabled"
                        break
                else:
                    if (enabled.returncode) == 0:
                        enabled_state = "disabled"
            except (subprocess.SubprocessError, OSError):
                pass
            print(f"uaeg service status ({_INIT_HELP[init]}):")
            print(f"  active   : {state}")
            print(f"  boot     : {enabled_state}")
            print(f"  init     : {init}")
            return EXIT_OK
        print(
            "error: no supported init system (systemd/OpenRC) on this host",
            file=sys.stderr,
        )
        return EXIT_MISSING_DEP
    return _service_action(action)
