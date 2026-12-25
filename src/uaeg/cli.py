"""UAEG command-line interface (PRD FR-011, FR-012, FR-020).

Subcommands:
    uaeg serve                       run the server in the foreground
    uaeg init                        write a default configuration file
    uaeg pass                        set or change the dashboard login password
    uaeg generate [--name N]         create an agent key (secret shown once;
                                      without --name the server hostname is used)
    uaeg keys list|revoke|rotate     key administration
    uaeg jobs list|status|output|cancel
    uaeg sessions list|kill
    uaeg status                      service + endpoint status
    uaeg doctor                      full diagnostics
    uaeg config show|get|set         configuration management
    uaeg version

All commands honor UAEG_CONFIG / UAEG_DATA_DIR environment overrides.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sqlite3
import ssl
import sys
import urllib.error
import urllib.request
from typing import TYPE_CHECKING, Any

from . import __version__, paths, security
from .config import Config, ConfigError, PERMISSION_MODES, is_wildcard_bind

if TYPE_CHECKING:  # pragma: no cover - import-time typing only
    from .netinfo import NetInfo

OK = "\u2713"   # check mark
FAIL = "\u2717"  # cross mark
WARN = "!"


def _load_config() -> Config:
    return Config.load()


def _store():
    from .db import Store

    return Store(paths.database_path())


# ----------------------------------------------------------------------
# serve / init / pass
# ----------------------------------------------------------------------
def cmd_serve(args: argparse.Namespace) -> int:
    from .server import serve

    return serve()


def cmd_pass(args: argparse.Namespace) -> int:
    """Set or replace the dashboard login password (interactive).

    - Input is hidden (getpass); the password is entered twice and must
      match; empty and too-short passwords are rejected with a retry.
    - Stored as a salted scrypt hash in an atomically written file; the
      plaintext never touches disk, logs or output.
    - No old password is required: the command runs with local admin
      privilege (root) on the VPS by design.
    - Cancelling (Ctrl+C / EOF) keeps the previous password active.
    - Takes effect immediately (no service restart); all existing
      dashboard sessions are revoked.
    """
    import getpass

    from . import dashauth

    print("UAEG Dashboard Password Setup")
    print()

    password = ""
    try:
        while True:
            try:
                first = getpass.getpass("Enter new password: ")
            except EOFError:
                raise
            if not first:
                print("error: the password must not be empty - try again")
                continue
            if len(first) < dashauth.MIN_PASSWORD_LEN:
                print(
                    f"error: the password must be at least "
                    f"{dashauth.MIN_PASSWORD_LEN} characters - try again"
                )
                continue
            if len(first) > dashauth.MAX_PASSWORD_LEN:
                print(
                    f"error: the password must be at most "
                    f"{dashauth.MAX_PASSWORD_LEN} characters - try again"
                )
                continue
            second = getpass.getpass("Confirm new password: ")
            if first != second:
                print("error: passwords do not match - try again")
                continue
            password = first
            break
    except (KeyboardInterrupt, EOFError):
        print()
        print("cancelled - the previous password (if any) remains active")
        return 130

    try:
        existing = dashauth.load_password()
    except dashauth.PasswordFileError as exc:
        print(f"warning: existing password file is unreadable and will be replaced ({exc})")
        existing = None

    record = dashauth.hash_password(password)
    if existing is not None:
        record.created_at = existing.created_at
    try:
        dashauth.save_password(record)
    except OSError as exc:
        print(f"error: could not write the password file: {exc}")
        if os.geteuid() != 0:
            print("hint: run it as root: sudo uaeg pass")
        return 1

    # Scrub the plaintext references; the value itself is immutable, but
    # we make sure nothing below can accidentally log it.
    del password, first, second

    print()
    print("Password updated successfully.")
    print("  - it takes effect immediately (no service restart needed)")
    print("  - all existing dashboard sessions have been revoked")
    print("  - the MCP agent keys are NOT affected (separate credential)")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    path = paths.config_path()
    if path.exists() and not getattr(args, "force", False):
        print(f"config already exists: {path} (use --force to overwrite)")
        return 1
    cfg = Config()
    cfg.public_host = getattr(args, "host", None) or cfg.public_host
    cfg.save(path)
    print(f"wrote default configuration: {path}")
    print("edit it (dashboard bind, TLS mode, ports) and then run: uaeg doctor")
    return 0


# ----------------------------------------------------------------------
# generate / keys
# ----------------------------------------------------------------------
def _address_block(cfg: "Config | None", info: "NetInfo | None") -> tuple[list[str], str]:
    """Address lines + endpoint URL for every freshly minted secret.

    2026-12-18: the three families (local IPv4, public IPv4, public IPv6)
    come from the service's pre-detected snapshot - refreshed every minute
    by the background netinfo thread while ``uaeg serve`` runs - so the
    operator can point the client at the right listener immediately. When
    the service is down a one-shot live detection fills in instead, and
    when detection itself is impossible the lines degrade to explicit
    ``unavailable (...)`` placeholders (never blank, never guessed).

    Endpoint preference: an operator-pinned ``public_host`` (a real domain
    or address, i.e. anything but the ``localhost`` default) always wins -
    the certificate is issued for it; otherwise the best DETECTED address
    is used (public IPv4, then public IPv6, then local IPv4) so a default
    install shows a usable URL instead of ``https://localhost:3902/mcp``.
    """
    from . import netinfo as _netinfo
    from .tlsutil import url_host

    scheme = (
        "http" if os.environ.get("UAEG_DEV_INSECURE_HTTP") == "1" else "https"
    )
    pinned = (cfg.public_host or "").strip() if cfg is not None else ""
    if cfg is not None:
        port = cfg.mcp.port
    else:
        from .config import DEFAULT_MCP_PORT

        port = DEFAULT_MCP_PORT

    lines = [
        f"  Local IPv4  : {info.local_ipv4 if info and info.local_ipv4 else 'unavailable (no local IPv4 route)'}",
        f"  Public IPv4 : {info.public_ipv4 if info and info.public_ipv4 else 'unavailable (no outbound HTTPS)'}",
        f"  Public IPv6 : {info.public_ipv6 if info and info.public_ipv6 else 'unavailable (no IPv6 connectivity)'}",
    ]

    if pinned and pinned != "localhost":
        url = f"{scheme}://{url_host(pinned)}:{port}/mcp"
    else:
        ip = _netinfo.best_endpoint_ip(info)
        if ip is not None:
            url = f"{scheme}://{url_host(ip)}:{port}/mcp"
        elif cfg is not None:
            url = cfg.mcp_url()
        else:
            url = (
                f"{scheme}://<Server_IP_Address>:{port}/mcp "
                "(config not found - run uaeg init or install.sh)"
            )
    return lines, url


def _current_netinfo() -> "NetInfo | None":
    """Best-effort snapshot for CLI display (never raises)."""
    from . import netinfo as _netinfo

    try:
        return _netinfo.effective_netinfo()
    except Exception:  # noqa: BLE001 - display must never break key creation
        return None


def cmd_generate(args: argparse.Namespace) -> int:
    store = _store()
    name = (args.name or "").strip() or security.default_agent_name()
    material = security.new_key(name)
    store.create_key(
        key_id=material.key_id,
        name=material.name,
        prefix=material.prefix,
        verifier_hex=material.verifier,
        permission_mode=args.permissions,
    )
    try:
        cfg = _load_config()
    except ConfigError:
        cfg = None
    lines, url = _address_block(cfg, _current_netinfo())
    print(f"Agent key created: {material.name}  ({material.key_id})")
    print()
    print("  Secret (shown ONCE, store it now):")
    print(f"    {material.secret}")
    print()
    for line in lines:
        print(line)
    print(f"  MCP endpoint : {url}")
    print("  Header       : Authorization: Bearer <secret>")
    print(f"  Permissions  : {args.permissions}")
    return 0


def cmd_keys(args: argparse.Namespace) -> int:
    store = _store()
    action = args.keys_action
    if action == "list":
        keys = store.list_keys()
        if not keys:
            print("no keys yet - create one with: uaeg generate --name \"Claude\"")
            return 0
        print(f"{'KEY ID':<16} {'NAME':<18} {'PREFIX':<20} {'STATUS':<9} {'MODE':<11} {'CREATED (UTC)':<24} {'LAST USED'}")
        for k in keys:
            print(
                f"{k['key_id']:<16} {(k['name'] or '')[:18]:<18} {k['prefix']+'...':<20} "
                f"{k['status']:<9} {k['permission_mode']:<11} "
                f"{(k['created_at'] or '')[:19]:<24} {(k['last_used_at'] or 'never')[:19]}"
            )
        return 0
    if action == "revoke":
        from . import containment as _containment

        existing = store.get_key(args.key_id)
        if not existing:
            print(f"error: unknown key_id: {args.key_id}")
            return 1
        key = store.revoke_key(args.key_id)
        print(f"revoked {key['key_id']} ({key['name']}) - it can no longer authenticate")
        if getattr(args, "keep_processes", False):
            print("  (--keep-processes: its live sessions/jobs were left running)")
        else:
            result = _containment.terminate_key_processes(store, args.key_id)
            print(
                f"  containment: terminated {result['terminated_sessions']} "
                f"session(s), {result['terminated_jobs']} background job(s), "
                f"{result['terminated_sync_execs']} in-flight command(s)"
            )
        return 0
    if action == "rotate":
        existing = store.get_key(args.key_id)
        if not existing:
            print(f"error: unknown key_id: {args.key_id}")
            return 1
        name = getattr(args, "name", None) or existing["name"]
        material = security.new_key(name)
        # Create the replacement BEFORE revoking the old key (B-12): the old
        # ordering (revoke -> create) left the operator with NO working key
        # when the second commit failed. A crash in the new order instead
        # leaves both keys briefly active - the safer failure direction for
        # rotation, and revocation stays one command away.
        store.create_key(
            key_id=material.key_id,
            name=material.name,
            prefix=material.prefix,
            verifier_hex=material.verifier,
            permission_mode=existing.get("permission_mode", "all"),
        )
        store.revoke_key(args.key_id)
        print(f"rotated {args.key_id} -> {material.key_id} ({material.name})")
        print(f"  new secret (shown ONCE): {material.secret}")
        try:
            cfg = _load_config()
        except ConfigError:
            cfg = None
        lines, url = _address_block(cfg, _current_netinfo())
        for line in lines:
            print(line)
        print(f"  MCP endpoint : {url}")
        return 0
    print(f"error: unknown keys action: {action}")
    return 2


# ----------------------------------------------------------------------
# jobs / sessions
# ----------------------------------------------------------------------
def cmd_jobs(args: argparse.Namespace) -> int:
    store = _store()
    action = args.jobs_action
    if action == "list":
        jobs = store.list_jobs(limit=args.limit)
        if not jobs:
            print("no jobs recorded")
            return 0
        print(f"{'JOB ID':<38} {'STATUS':<12} {'EXIT':<6} {'STARTED (UTC)':<24} COMMAND")
        for j in jobs:
            print(
                f"{j['job_id']:<38} {j['status']:<12} {str(j['exit_code'] if j['exit_code'] is not None else '-'):<6} "
                f"{(j['started_at'] or '')[:19]:<24} {(j['command'] or '')[:60]}"
            )
        return 0
    if action == "status":
        job = store.get_job(args.job_id)
        if not job:
            print(f"error: unknown job_id: {args.job_id}")
            return 1
        for k, v in job.items():
            print(f"  {k:<12} {v}")
        return 0
    if action == "output":
        # C5 (audit 2026-12-12): the job_id MUST resolve to a known job.
        # Previously it was joined into a filesystem path unchecked, so
        # `uaeg jobs output ../../../../etc/shadow stdout` read arbitrary
        # files (the MCP path always gated through the DB first).
        job = store.get_job(args.job_id)
        if not job:
            print(f"error: unknown job_id: {args.job_id}")
            return 1
        path = paths.jobs_dir() / args.job_id / args.stream
        if not path.exists():
            print(f"no {args.stream} recorded for job {args.job_id}")
            return 1
        data = path.read_bytes()
        offset = max(0, args.offset)
        data = data[offset:]
        if args.limit:
            data = data[: args.limit]
        sys.stdout.write(data.decode("utf-8", errors="replace"))
        if data and not data.endswith(b"\n"):
            print()
        return 0
    if action == "cancel":
        from . import containment as _containment

        job = _containment.cancel_job_standalone(store, args.job_id)
        if not job:
            print(f"error: unknown job_id: {args.job_id}")
            return 1
        if job["status"] in ("completed", "failed", "cancelled", "interrupted"):
            print(
                f"job {args.job_id}: status={job['status']} "
                f"exit={job.get('exit_code')}"
            )
            if job["status"] == "cancelled":
                print("  process group terminated (SIGTERM then SIGKILL)")
            return 0
        print(f"job {args.job_id}: status={job['status']} (not in a final state)")
        return 1
    print(f"error: unknown jobs action: {action}")
    return 2


def cmd_sessions(args: argparse.Namespace) -> int:
    store = _store()
    if args.sessions_action == "list":
        sessions = store.list_sessions(limit=args.limit)
        if not sessions:
            print("no sessions recorded")
            return 0
        print(f"{'SESSION ID':<34} {'STATUS':<12} {'KEY':<14} {'CREATED (UTC)':<24} COMMAND")
        for s in sessions:
            print(
                f"{s['session_id']:<34} {s['status']:<12} {(s['key_name'] or '-')[:14]:<14} "
                f"{(s['created_at'] or '')[:19]:<24} {(s['command'] or '')[:50]}"
            )
        return 0
    if args.sessions_action == "kill":
        from . import containment as _containment

        session = _containment.kill_session_standalone(store, args.session_id)
        if not session:
            print(f"error: unknown session_id: {args.session_id}")
            return 1
        print(
            f"session {args.session_id}: status={session['status']} "
            "(process group signalled SIGHUP/SIGKILL)"
        )
        return 0
    return 2


# ----------------------------------------------------------------------
# status / doctor
# ----------------------------------------------------------------------
def _detect_init_system() -> str:
    """The host's init system: 'systemd' | 'openrc' | 'none' (F3).

    Mirrors install.sh's detection so `uaeg status` / `uaeg doctor` manage
    and report the service correctly on ALL supported platforms (Alpine
    OpenRC hosts previously got 'unavailable' / a failing check).
    """
    if os.path.isdir("/run/systemd/system"):
        return "systemd"
    if shutil.which("openrc-run") or shutil.which("rc-service"):
        return "openrc"
    return "none"


def _service_state() -> str:
    """Service liveness, init-system aware (F3, audit 2026-12-13)."""
    import subprocess

    init = _detect_init_system()
    # F7 (enterprise re-audit 2026-12-13): honor the custom service name on
    # every query path - `uaeg service` already did; `uaeg status` and
    # `uaeg doctor` used to hardcode 'uaeg' and report a custom-named unit
    # (updater --service-name) as stopped.
    service = os.environ.get("UAEG_SERVICE_NAME", "uaeg")
    try:
        if init == "systemd":
            out = subprocess.run(
                ["systemctl", "is-active", service],
                capture_output=True, text=True, timeout=5,
            )
            return out.stdout.strip() or "unknown"
        if init == "openrc":
            out = subprocess.run(
                ["rc-service", service, "status"],
                capture_output=True, text=True, timeout=5,
            )
            text = (out.stdout + out.stderr).strip()
            if out.returncode == 0:
                return "active"
            if "stopped" in text.lower():
                return "stopped"
            return text.splitlines()[0] if text else "unknown"
        return "unavailable (no systemd/OpenRC on this host)"
    except Exception:  # noqa: BLE001 - no init system / not installed
        return "unavailable (init system not reachable)"


def _http_get_json(url: str, timeout: float = 4.0) -> dict | None:
    # A1: the URL is ALWAYS built by Config.health_url() (single source of
    # truth). The probe deliberately does not verify the certificate: it
    # tests REACHABILITY of the health endpoint, not server identity -
    # self-signed material cannot be CA-verified, and the TLS material
    # itself is validated separately by the doctor certificate checks.
    # Plain-HTTP URLs (the explicit development escape hatch only) need no
    # TLS context at all.
    ctx = ssl._create_unverified_context() if url.startswith("https://") else None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": f"uaeg/{__version__}"})
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _port_listening(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


def cmd_status(args: argparse.Namespace) -> int:
    try:
        cfg = _load_config()
    except ConfigError as exc:
        print(f"error: {exc}")
        return 2

    from .tlsutil import url_host as _url_host

    print(f"UAEG v{__version__}")
    print(f"  service      : {_service_state()}")
    # A1: display the configured bind (the real exposure), but probe with
    # the concrete loopback/wildcard-aware host and the health URL from the
    # single source of truth (correct scheme, IPv6 bracketing).
    probe = cfg.health_probe_host()
    listening = _port_listening(probe, cfg.mcp.port)
    # A8: bracket IPv6 literals in displayed host:port endpoints.
    print(
        f"  MCP          : {_url_host(cfg.mcp.bind)}:{cfg.mcp.port} "
        f"({'listening' if listening else 'NOT listening'})"
    )
    dash_listening = _port_listening(cfg.dashboard.bind, cfg.dashboard.port)
    print(
        f"  dashboard    : {_url_host(cfg.dashboard.bind)}:{cfg.dashboard.port} "
        f"({'listening' if dash_listening else 'NOT listening'})"
    )
    try:
        from . import dashauth

        dash_auth = (
            "password login"
            if dashauth.password_is_configured()
            else "no password (legacy mode on private bind)"
        )
    except Exception:  # noqa: BLE001 - status must never crash
        dash_auth = "unknown"
    print(f"  dash auth    : {dash_auth}")
    health = _http_get_json(cfg.health_url())
    if health:
        print(
            f"  health       : {health.get('status')} (v{health.get('version')}, "
            f"uptime {round(health.get('uptime_seconds', 0))}s)"
        )
    else:
        print("  health       : unreachable")
    if paths.database_path().exists():
        # F9 (enterprise re-audit 2026-12-13): a corrupt database must not
        # crash the status command with a raw traceback - the rest of the
        # snapshot is still useful to an operator during an incident.
        try:
            store = _store()
            try:
                s = store.summary()
                print(
                    f"  keys         : {s['keys_active']} active, {s['keys_revoked']} revoked"
                )
                print(
                    f"  jobs/sessions: {s['jobs_running']} running jobs, {s['sessions_open']} open sessions"
                )
            finally:
                store.close()
        except Exception:  # noqa: BLE001 - status must never crash
            print(f"  database     : unreadable ({paths.database_path()}) - see 'uaeg doctor'")
    else:
        print(f"  database     : not initialized ({paths.database_path()})")
    print(f"  MCP URL      : {cfg.mcp_url()}")
    return 0 if (listening and health) else 1


def _restart_hint() -> str:
    """Init-system-aware service restart advice (A4).

    The CLI previously printed 'sudo systemctl restart uaeg' on every host -
    misleading on Alpine/OpenRC systems (and on hosts with no service manager
    at all). The advice now matches the DETECTED init system, mirroring
    install.sh's own abstraction.
    """
    init = _detect_init_system()
    if init == "systemd":
        return "sudo systemctl restart uaeg"
    if init == "openrc":
        return "sudo rc-service uaeg restart"
    return "restart your 'uaeg serve' process (no systemd/OpenRC on this host)"


def _tls_fix_hint(cfg) -> str:
    """Actionable remediation per TLS mode (R-03: failures must say how to fix)."""
    if cfg.tls.mode == "self-signed":
        return (
            "the server validates and ROTATES a broken self-signed pair at "
            f"startup - restart the service ({_restart_hint()}) or "
            "re-run install.sh; verify public_host afterwards"
        )
    if cfg.tls.mode == "certbot":
        return "run 'certbot renew' (or re-run install.sh --domain), then restart"
    return (
        "provide a valid, matching certificate pair (tls.cert/tls.key) "
        "or re-run install.sh; a hostname mismatch means public_host must "
        "match the certificate SAN"
)


def cmd_doctor(args: argparse.Namespace) -> int:
    # B3/B5 (enterprise program 2026-12-13): doctor supports a documented,
    # versioned JSON schema (--json) for automation. In JSON mode stdout
    # carries ONLY the JSON document (progress goes to stderr) so the output
    # is pipeable; the human rendering is unchanged.
    json_mode = bool(getattr(args, "json", False))
    checks: list[dict] = []
    notes: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "status": "PASS" if ok else "FAIL", "detail": detail})
        if json_mode:
            return
        mark = OK if ok else FAIL
        line = f"  [{mark}] {name}"
        if detail:
            line += f": {detail}"
        print(line)

    def note(msg: str) -> None:
        notes.append(msg)
        if not json_mode:
            print(f"        ! {msg}")

    def _emit_json(exit_code: int, extra: dict | None = None) -> int:
        from datetime import datetime, timezone

        payload: dict = {
            "schema": "uaeg.doctor",
            "schema_version": 1,
            "version": __version__,
            "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "host": os.uname().nodename,
            "checks": checks,
            "notes": notes,
            "summary": {
                "pass": sum(1 for c in checks if c["status"] == "PASS"),
                "fail": sum(1 for c in checks if c["status"] == "FAIL"),
                "warnings": len(notes),
            },
            "exit_code": exit_code,
        }
        if extra:
            payload.update(extra)
        # Machine-readable output contract: JSON on stdout, NOTHING else.
        print(json.dumps(payload, indent=2))
        return exit_code

    if not json_mode:
        print(f"UAEG doctor v{__version__}")
        print("  host:", os.uname().nodename, "| user:", os.environ.get("USER") or os.getuid())

    # config
    try:
        cfg = _load_config()
        check("config", True, str(paths.config_path()))
        warnings = cfg.validate()
        for w in warnings:
            note(w)
    except ConfigError as exc:
        check("config", False, str(exc).splitlines()[0])
        if json_mode:
            return _emit_json(1)
        print("\nfix the configuration (uaeg config set / reinstall) and re-run uaeg doctor")
        return 1

    # data dir & database
    check("data dir", paths.data_dir().is_dir(), str(paths.data_dir()))
    db_ok = False
    if paths.database_path().exists():
        try:
            store = _store()
            s = store.summary()
            integrity = store.quick_check()
            db_ok = integrity == "ok"
            check(
                "database",
                db_ok,
                f"{s['keys_active']} active keys, {s['log_entries']} log entries"
                + ("" if db_ok else f" - INTEGRITY CHECK FAILED: {integrity}"),
            )
            store.close()
        except Exception as exc:  # noqa: BLE001
            check("database", False, f"unreadable or corrupt: {exc}")
    else:
        check("database", False, f"not initialized ({paths.database_path()})")

    # service & listeners (F3: init-system aware - OpenRC hosts report
    # rc-service status instead of a bogus systemctl failure)
    state = _service_state()
    init = _detect_init_system()
    service_ok = (
        state == "active"
        if init in ("systemd", "openrc")
        else True  # no service manager: not an error, informational only
    )
    if init in ("systemd", "openrc"):
        check(f"service ({init})", service_ok, state)
    else:
        check("service", True, "not managed by systemd/OpenRC on this host")
    # Probe via loopback when the listener is wildcard-bound (a connection
    # test needs a concrete address), but DISPLAY the configured bind so the
    # operator sees the real exposure - 0.0.0.0 means every bearer key
    # holder on the network can reach full shell execution (audit
    # 2026-11-10, finding F2: doctor used to print the probe address
    # 127.0.0.1 even for public wildcard binds, hiding the exposure).
    # A1: probe host + health URL come from Config (wildcard-aware, IPv6
    # bracketed, correct development-HTTP scheme).
    probe = cfg.health_probe_host()
    mcp_detail = f"{cfg.mcp.bind}:{cfg.mcp.port}"
    if probe != cfg.mcp.bind:
        mcp_detail += f" (probed via {probe})"
    check("MCP listener", _port_listening(probe, cfg.mcp.port), mcp_detail)
    if is_wildcard_bind(cfg.mcp.bind):
        note(
            "MCP listener is bound to ALL interfaces (public): any holder "
            "of a valid agent key can reach shell execution. Keep keys "
            "secret and revoked keys are refused per request."
        )
    check("dashboard listener", _port_listening(cfg.dashboard.bind, cfg.dashboard.port),
          f"{cfg.dashboard.bind}:{cfg.dashboard.port}")

    health = _http_get_json(cfg.health_url())
    check("health endpoint", bool(health),
          f"status={health.get('status') if health else 'unreachable'}")

    # TLS certificate (R-03 re-audit 2026-12-13): the old check reported
    # SUCCESS for any existing file - OpenSSL parse failures, expired,
    # mismatched and wrong-SAN certificates all passed. A failed validation
    # must NEVER be reported as successful: every outcome below is
    # validated through the SAME tlsutil helpers the server uses at
    # startup, and each failure carries actionable remediation.
    cert_path = None
    key_path = None
    if cfg.tls.mode == "manual" and cfg.tls.cert:
        cert_path = cfg.tls.cert
        key_path = cfg.tls.key
    elif cfg.tls.mode == "certbot":
        cert_path = f"/etc/letsencrypt/live/{cfg.public_host}/fullchain.pem"
        key_path = f"/etc/letsencrypt/live/{cfg.public_host}/privkey.pem"
    else:
        cert_path = str(paths.tls_dir() / "self-signed.crt")
        key_path = str(paths.tls_dir() / "self-signed.key")

    def _tls_fail(msg: str, fix: str) -> None:
        check("TLS certificate", False, f"{msg} - fix: {fix}")

    if not cert_path or not os.path.isfile(cert_path):
        _tls_fail(
            f"certificate file missing: {cert_path}",
            "re-run install.sh (self-signed provisions it), or point tls.cert "
            "at your certificate",
        )
    elif key_path and not os.path.isfile(key_path):
        _tls_fail(
            f"private key file missing: {key_path}",
            "restore the key (re-run install.sh / certbot renew) and restart",
        )
    else:
        from . import tlsutil

        try:
            summary = tlsutil.certificate_summary(cert_path)
        except tlsutil.TlsProvisionError as exc:
            _tls_fail(
                f"certificate cannot be parsed: {str(exc).splitlines()[0]}",
                "the file is not a valid PEM certificate - replace it "
                "(re-run install.sh for self-signed, or check tls.cert)",
            )
        else:
            tls_problems: list[str] = []
            tls_notes: list[str] = []
            if key_path and os.path.isfile(key_path):
                if not tlsutil.key_matches_cert(cert_path, key_path):
                    tls_problems.append("the private key does not match the certificate")
            if not tlsutil.certificate_covers_host(summary, cfg.public_host):
                tls_problems.append(
                    f"the certificate does not cover the configured host "
                    f"{cfg.public_host!r} (SAN: "
                    f"{', '.join(summary.get('san') or []) or 'none'})"
                )
            if tlsutil.expires_within(cert_path, 0):
                tls_problems.append(
                    f"the certificate has EXPIRED "
                    f"(notAfter={summary.get('not_after')})"
                )
            elif tlsutil.expires_within(cert_path, tlsutil.RENEWAL_WINDOW_DAYS * 86400):
                tls_notes.append(
                    f"certificate expires within {tlsutil.RENEWAL_WINDOW_DAYS} "
                    f"days (notAfter={summary.get('not_after')}) - renew it"
                )
            # Key file readable by others (invalid permissions).
            if key_path and os.path.isfile(key_path):
                mode = os.stat(key_path).st_mode & 0o777
                if mode & 0o044:
                    tls_problems.append(
                        f"private key is readable beyond its owner "
                        f"(mode {oct(mode)[2:]}): {key_path}"
                    )
            subject = summary.get("subject", "?")
            detail = (
                f"mode={cfg.tls.mode}; {subject}; expires "
                f"{summary.get('not_after')}; SAN "
                f"{', '.join(summary.get('san') or []) or 'none'}"
            )
            if tls_problems:
                _tls_fail("; ".join(tls_problems), _tls_fix_hint(cfg))
            else:
                check("TLS certificate", True, detail)
                if cfg.tls.mode == "self-signed":
                    note(
                        "self-signed: hosted MCP clients will NOT trust "
                        "this certificate"
                    )
                for tls_note in tls_notes:
                    note(tls_note)

    # execution context
    if os.geteuid() == 0:
        check("execution user", True, "root (full OS control per PRD FR-010)")
    else:
        check("execution user", False,
              f"not root (uid={os.geteuid()}); agents will NOT get root execution - "
              "run the service as root for the intended behavior")

    # dashboard authentication
    from . import dashauth
    try:
        pw_ok = dashauth.password_is_configured()
    except Exception:  # noqa: BLE001
        pw_ok = False
    try:
        dashauth.load_password()
        pw_readable = True
    except dashauth.PasswordFileError as exc:
        pw_readable = False
        note(f"stored password file is unreadable: {exc}")
    except Exception:  # noqa: BLE001
        pw_readable = pw_ok
    if is_wildcard_bind(cfg.dashboard.bind):
        check(
            "dashboard auth",
            pw_ok and pw_readable and cfg.dashboard.tls,
            "public bind: password + TLS required"
            + (
                " (password configured, login enforced)"
                if pw_ok and pw_readable
                else " - NO VALID PASSWORD: run 'sudo uaeg pass' (the service refuses to start)"
            ),
        )
    elif pw_ok:
        check(
            "dashboard auth",
            pw_readable,
            "password configured - login enforced on every interface"
            if pw_readable
            else "password file unreadable - run 'sudo uaeg pass' to repair",
        )
    else:
        check("dashboard auth", True, "no password set - legacy unauthenticated mode "
              "(private bind only); run 'sudo uaeg pass' to enable login")

    shell = cfg.exec.shell
    check("exec shell", os.path.exists(shell), shell)

    # Disk space (D4, audit 2026-12-13): a nearly-full data filesystem is
    # the precondition for database corruption and lost writes.
    try:
        free = shutil.disk_usage(paths.data_dir()).free
        check(
            "disk space",
            free >= 200 * 1024 * 1024,
            f"{free / (1024 * 1024):.0f} MiB free under {paths.data_dir()}",
        )
    except OSError as exc:
        check("disk space", False, f"cannot stat {paths.data_dir()}: {exc}")

    if json_mode:
        # B3: machine-readable diagnostics - the summary carries the
        # self-signed advisory as a note rather than a check.
        if db_ok and cfg.tls.mode == "self-signed":
            note(
                "functional, but agent connections from hosted platforms "
                "will fail TLS validation. Install with a domain (certbot) "
                "or trusted certificates."
            )
        return _emit_json(0 if not any(c["status"] == "FAIL" for c in checks) else 1)

    if db_ok and cfg.tls.mode == "self-signed":
        print()
        print("  summary: functional, but agent connections from hosted platforms will")
        print("  fail TLS validation. Install with a domain (certbot) or trusted certs.")
    failed = [c for c in checks if c["status"] == "FAIL"]
    print()
    if failed:
        print(f"  {len(failed)} check(s) failed" + ("" if db_ok else " - see above"))
        return 1
    print("  all checks passed")
    return 0


# ----------------------------------------------------------------------
# config
# ----------------------------------------------------------------------
def cmd_config(args: argparse.Namespace) -> int:
    try:
        cfg = _load_config()
    except ConfigError as exc:
        print(f"error: {exc}")
        return 2

    action = args.config_action
    if action == "show":
        print(json.dumps(cfg.to_dict(), indent=2))
        return 0
    if action == "get":
        # Distinguish an existing-but-null key (tls.cert by default) from an
        # unknown key (B-10): the old _dig(missing_ok=...) branch returned
        # None for both and misreported valid null keys as unknown.
        if not _key_exists(cfg.to_dict(), args.key):
            print(f"error: unknown config key: {args.key}")
            return 1
        value = _dig(cfg.to_dict(), args.key)
        print(json.dumps(value) if isinstance(value, (dict, list)) else value)
        return 0
    if action == "set":
        data = cfg.to_dict()
        if not _set_dotted(data, args.key, _coerce(args.value)):
            print(f"error: unknown config key: {args.key}")
            return 1
        try:
            new_cfg = Config.from_dict(data)
            warnings = new_cfg.validate()
        except ConfigError as exc:
            print(f"error: {exc}")
            return 1
        new_cfg.save()
        for w in warnings:
            print(f"warning: {w}")
        print(f"saved {args.key} = {args.value}")
        print(f"note: restart the service to apply: {_restart_hint()}")
        return 0
    return 2


def _dig(data: dict, dotted: str):
    node: Any = data
    for part in dotted.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return None
    return node


def _key_exists(data: dict, dotted: str) -> bool:
    """True when every component of the dotted path is present (B-10).

    A present key whose value is None (e.g. tls.cert in a default config)
    must not be reported as 'unknown config key'.
    """
    node: Any = data
    for part in dotted.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return False
    return True


def _set_dotted(data: dict, dotted: str, value: Any) -> bool:
    parts = dotted.split(".")
    node = data
    for part in parts[:-1]:
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    last = parts[-1]
    if not isinstance(node, dict) or last not in node:
        return False
    node[last] = value
    return True


def _coerce(raw: str) -> Any:
    low = raw.strip().lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("null", "none"):
        return None
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    if raw.startswith("[") or raw.startswith("{"):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            pass
    return raw


# ----------------------------------------------------------------------
# db (backup / verify)
# ----------------------------------------------------------------------
def cmd_db(args: argparse.Namespace) -> int:
    """Database maintenance: consistent online backups (D3).

    `uaeg db backup` writes a transactionally consistent snapshot via the
    SQLite online backup API - safe while the service is running. The
    backup contains key verifiers and audit history and is written 0600.
    `uaeg db check` runs a quick integrity check.
    """
    from datetime import datetime, timezone

    action = args.db_action
    if action == "backup":
        if not paths.database_path().exists():
            print(f"error: no database at {paths.database_path()}")
            return 1
        if getattr(args, "out", None):
            dest = args.out
        else:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            dest = paths.data_dir() / f"uaeg-backup-{stamp}.db"
        store = _store()
        try:
            written = store.backup(dest)
            # Verify the backup immediately (a corrupt backup is worse than
            # none: it gives false confidence).
            verify = store.quick_check_on(written)
            size = written.stat().st_size
        finally:
            store.close()
        if verify != "ok":
            print(f"error: backup written but FAILED verification: {verify}")
            return 1
        print(f"backup OK: {written} ({size} bytes, integrity verified)")
        return 0
    if action == "check":
        if not paths.database_path().exists():
            print(f"error: no database at {paths.database_path()}")
            return 1
        store = _store()
        try:
            result = store.quick_check()
        finally:
            store.close()
        print(f"quick_check: {result}")
        return 0 if result == "ok" else 1
    print(f"error: unknown db action: {action}")
    return 2


# ----------------------------------------------------------------------
# parser
# ----------------------------------------------------------------------
#: Shared argparse formatter: keep the hand-laid-out epilog texts intact.
formatter = argparse.RawDescriptionHelpFormatter


def build_parser() -> argparse.ArgumentParser:
    from . import opscli
    from .exitcodes import EXIT_CODE_TABLE

    exit_table = "\n".join(f"  {code:<3} {label}" for code, label in EXIT_CODE_TABLE)

    parser = argparse.ArgumentParser(
        prog="uaeg",
        description=(
            "UAEG - Universal Agent Execution Gateway\n"
            "MCP-over-HTTPS bridge from a hosted AI agent to native shell\n"
            "execution, background jobs and persistent terminals on a Linux VPS.\n\n"
            "Security posture: an authenticated agent receives unrestricted\n"
            "root execution BY DESIGN (docs/SECURITY.md - the documented threat\n"
            "model; advisory restricted paths are usage rules, NOT isolation).\n\n"
            "Commands are documented in two layers: `uaeg --help` (this list)\n"
            "and `uaeg <command> --help` (purpose, arguments, defaults, side\n"
            "effects, permissions, exit codes, examples)."
        ),
        epilog=(
            "quick reference:\n"
            "  uaeg serve                    run the server in the foreground\n"
            "  uaeg doctor [--json]          full diagnostics (PASS/FAIL + fixes)\n"
            "  uaeg status                   service + endpoint status\n"
            "  uaeg update [--check|--dry-run|--version V] [--yes]\n"
            "                                verified safe upgrade (trusted chain)\n"
            "  uaeg repair [--dry-run]       verified re-install of the current version\n"
            "  uaeg rollback [--backup ID]   list recovery points / restore one\n"
            "  uaeg service <action>         start|stop|restart|status|enable|disable\n"
            "  uaeg generate / keys          create + administer agent keys\n"
            "  uaeg jobs / sessions          inspect and control execution\n"
            "  uaeg db backup|check         database maintenance\n"
            "  uaeg config show|get|set     configuration management\n\n"
            f"exit codes (operations commands; legacy commands keep 0/1/2):\n{exit_table}\n\n"
            "documentation: docs/USAGE.md (CLI reference), docs/TLS.md\n"
            "(certificates & keys), docs/TROUBLESHOOTING.md, docs/OS_SUPPORT.md\n"
            "(Alpine/OpenRC), docs/SECURITY.md (threat model)."
        ),
        formatter_class=formatter,
    )
    parser.add_argument("--version", action="version", version=f"uaeg {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "serve",
        help="run the server in the foreground (used by the service manager)",
        description=(
            "Run BOTH listeners in the foreground: the public HTTPS MCP endpoint\n"
            "and the dashboard. This is the process the systemd/OpenRC unit\n"
            "starts."
        ),
        epilog=(
            "preconditions : a valid configuration exists (uaeg init / install.sh)\n"
            "side effects  : opens the configured listeners; validates and (for\n"
            "                self-signed) rotates TLS material at startup\n"
            "permissions   : root for the intended full-execution behavior\n"
            "exit codes    : 0 clean shutdown | 2 configuration error |\n"
            "                1 a listener failed (supervised stop)\n"
            "example       : sudo uaeg serve\n"
            "dev note      : UAEG_DEV_INSECURE_HTTP=1 serves plain HTTP on\n"
            "                loopback-only binds ONLY (local development)"
        ),
        formatter_class=formatter,
    )
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser(
        "init",
        help="write a default configuration file",
        description=(
            "Write a default configuration file when none exists. Use the\n"
            "installer (install.sh) for a real installation; this is for\n"
            "manual/dev setups."
        ),
        epilog=(
            "arguments      : --host HOST   public host/IP stored in the config\n"
            "                 --force       overwrite an existing file\n"
            "defaults       : loopback dashboard, self-signed TLS, port 3902/3903\n"
            "preconditions  : none\n"
            "side effects   : writes the config file (UAEG_CONFIG overrides)\n"
            "exit codes     : 0 written | 1 exists (use --force)\n"
            "example        : uaeg init --host gw.example.com\n"
            "next           : edit the file, then run: uaeg doctor"
        ),
        formatter_class=formatter,
    )
    p.add_argument("--host", help="public host or IP for the default config")
    p.add_argument("--force", action="store_true", help="overwrite an existing config")
    p.set_defaults(func=cmd_init)

    sub.add_parser(
        "pass",
        help="set or change the dashboard login password (interactive)",
        description=(
            "Set or replace the dashboard login password. Stored as a salted\n"
            "scrypt hash; takes effect immediately (no restart) and revokes\n"
            "all existing dashboard sessions. The MCP agent keys are a\n"
            "SEPARATE credential and are not affected."
        ),
        epilog=(
            "preconditions  : run as root on the server (writes the password file)\n"
            "side effects   : all dashboard sessions are revoked immediately\n"
            "exit codes     : 0 set | 1 write failure | 130 cancelled\n"
            "example        : sudo uaeg pass\n"
            "public dashboards REQUIRE a password before they may start."
        ),
        formatter_class=formatter,
    ).set_defaults(func=cmd_pass)

    p = sub.add_parser(
        "generate",
        help="generate a new agent API key",
        description=(
            "Create a new agent API key. The secret is shown ONCE - store it\n"
            "immediately (only a SHA-256 verifier is persisted)."
        ),
        epilog=(
            "arguments      : --name NAME          display name (default: hostname)\n"
            "                 --permissions MODE   all|restricted (default: all)\n"
            "preconditions  : an initialized database (service or install)\n"
            "side effects   : a new key authenticates IMMEDIATELY against /mcp;\n"
            "                 'restricted' paths are ADVISORY rules, not isolation\n"
            "permissions     : root (writes the database)\n"
            "exit codes     : 0 (a missing/unreadable config only degrades the\n"
            "                 printed MCP endpoint URL - the key is still created)\n"
            "example        : sudo uaeg generate --name \"Claude\"\n"
            "connection     : Authorization: Bearer <secret> against\n"
            "                 https://<host>:3902/mcp (uaeg status prints the URL)\n"
            "see also       : uaeg keys revoke <KEY_ID> for immediate revocation"
        ),
        formatter_class=formatter,
    )
    p.add_argument("--name", help="display name for the key (default: this server's hostname)")
    p.add_argument("--permissions", choices=PERMISSION_MODES, default="all",
                   help="permission mode (default: all)")
    p.set_defaults(func=cmd_generate)

    p = sub.add_parser(
        "keys",
        help="key administration",
        description=(
            "Administer agent API keys. Revocation is immediate (per-request\n"
            "verification) and terminates the key's live sessions/jobs\n"
            "unless --keep-processes is given."
        ),
        epilog=(
            "subcommands : list | revoke KEY_ID | rotate KEY_ID\n"
            "exit codes   : 0 ok | 1 unknown key | 2 unknown action\n"
            "examples    : uaeg keys list\n"
            "               sudo uaeg keys revoke 3f9c...\n"
            "               sudo uaeg keys rotate 3f9c... --name \"Claude-2\"\n"
            "rotation     : issues the replacement BEFORE revoking the old key\n"
            "               (never leaves the operator keyless)"
        ),
        formatter_class=formatter,
    )
    keys_sub = p.add_subparsers(dest="keys_action", required=True)
    keys_sub.add_parser("list", help="list all keys")
    pr = keys_sub.add_parser("revoke", help="revoke a key immediately")
    pr.add_argument("key_id")
    pr.add_argument("--keep-processes", action="store_true",
                    help="do not terminate the key's live sessions/jobs")
    pr = keys_sub.add_parser("rotate", help="revoke a key and issue a replacement")
    pr.add_argument("key_id")
    pr.add_argument("--name", help="new display name (default: keep current)")
    p.set_defaults(func=cmd_keys)

    p = sub.add_parser(
        "jobs",
        help="background job inspection",
        description=(
            "Inspect background jobs: list, status, captured output and\n"
            "cancellation (SIGTERM then SIGKILL to the whole process group)."
        ),
        epilog=(
            "subcommands : list | status JOB_ID | output JOB_ID | cancel JOB_ID\n"
            "output args : --stream stdout|stderr | --offset N | --limit N (0=all)\n"
            "exit codes   : 0 ok | 1 unknown job | 2 unknown action\n"
            "examples    : uaeg jobs list --limit 10\n"
            "               uaeg jobs output <id> --stream stderr --limit 4096\n"
            "               sudo uaeg jobs cancel <id>"
        ),
        formatter_class=formatter,
    )
    jobs_sub = p.add_subparsers(dest="jobs_action", required=True)
    pj = jobs_sub.add_parser("list", help="list recent jobs")
    pj.add_argument("--limit", type=int, default=50)
    pj = jobs_sub.add_parser("status", help="show job metadata")
    pj.add_argument("job_id")
    pj = jobs_sub.add_parser("output", help="print captured job output")
    pj.add_argument("job_id")
    pj.add_argument("--stream", choices=["stdout", "stderr"], default="stdout")
    pj.add_argument("--offset", type=int, default=0)
    pj.add_argument("--limit", type=int, default=0, help="max bytes (0 = all)")
    pj = jobs_sub.add_parser("cancel", help="terminate a running job (SIGTERM/SIGKILL)")
    pj.add_argument("job_id")
    p.set_defaults(func=cmd_jobs)

    p = sub.add_parser(
        "sessions",
        help="terminal session inspection",
        description=(
            "Inspect persistent terminal (PTY) sessions and terminate them\n"
            "(SIGHUP then SIGKILL to the process group)."
        ),
        epilog=(
            "subcommands : list | kill SESSION_ID\n"
            "exit codes   : 0 ok | 1 unknown session | 2 unknown action\n"
            "examples    : uaeg sessions list\n"
            "               sudo uaeg sessions kill <session_id>"
        ),
        formatter_class=formatter,
    )
    s_sub = p.add_subparsers(dest="sessions_action", required=True)
    ps = s_sub.add_parser("list", help="list recent sessions")
    ps.add_argument("--limit", type=int, default=100)
    ps = s_sub.add_parser("kill", help="terminate a live session (SIGHUP/SIGKILL)")
    ps.add_argument("session_id")
    p.set_defaults(func=cmd_sessions)

    sub.add_parser(
        "status",
        help="service and endpoint status",
        description=(
            "One-screen operational snapshot: service state (init-system\n"
            "aware), listeners, dashboard auth mode, health endpoint, key/job\n"
            "counts and the advertised MCP URL."
        ),
        epilog=(
            "preconditions : none (works even when the service is down)\n"
            "side effects  : none (read-only; probes the health endpoint)\n"
            "exit codes    : 0 listeners listening + health ok | 1 otherwise\n"
            "               | 2 configuration unreadable\n"
            "examples      : uaeg status\n"
            "machine form  : uaeg doctor --json (structured diagnostics)"
        ),
        formatter_class=formatter,
    ).set_defaults(func=cmd_status)

    p = sub.add_parser(
        "doctor",
        help="run full diagnostics",
        description=(
            "Full non-mutating diagnostics with actionable remediation:\n"
            "configuration, data dir, database integrity, service (init-system\n"
            "aware), listeners, health endpoint, TLS certificate (parse,\n"
            "key match, SAN coverage, expiry, key permissions), execution\n"
            "user, dashboard auth, exec shell and disk space."
        ),
        epilog=(
            "arguments     : --json   machine-readable, versioned schema\n"
            "                (uaeg.doctor/v1: checks[] with PASS|FAIL, notes[],\n"
            "                 summary, exit_code; stdout carries ONLY the JSON)\n"
            "preconditions : none (works uninstalled - reports everything down)\n"
            "side effects  : none by design (doctor never repairs; use\n"
            "                uaeg repair / uaeg update / uaeg rollback)\n"
            "secrets       : never revealed (no key material, no verifiers,\n"
            "                no passwords in any output mode)\n"
            "exit codes    : 0 all checks passed | 1 at least one check failed\n"
            "examples      : uaeg doctor\n"
            "                 uaeg doctor --json | jq .summary\n"
            "see also      : docs/TLS.md for the certificate tutorial"
        ),
        formatter_class=formatter,
    )
    p.add_argument("--json", action="store_true",
                   help="emit machine-readable diagnostics (uaeg.doctor/v1)")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser(
        "db",
        help="database maintenance (backup / integrity check)",
        description=(
            "Database maintenance. `backup` writes a transactionally\n"
            "consistent snapshot via the SQLite online-backup API (safe\n"
            "while the service runs) and verifies it immediately; `check`\n"
            "runs a quick_check integrity pass."
        ),
        epilog=(
            "subcommands : backup [--out FILE] | check\n"
            "defaults     : <data_dir>/uaeg-backup-<timestamp>.db, mode 0600\n"
            "preconditions: an initialized database\n"
            "side effects : backup writes (and verifies) a snapshot file\n"
            "exit codes   : 0 ok | 1 no database / failed verification | 2 usage\n"
            "examples    : sudo uaeg db backup\n"
            "               sudo uaeg db backup --out /root/uaeg-before-upgrade.db\n"
            "               uaeg db check"
        ),
        formatter_class=formatter,
    )
    db_sub = p.add_subparsers(dest="db_action", required=True)
    pb = db_sub.add_parser("backup", help="write a consistent snapshot (online backup API)")
    pb.add_argument("--out", help="destination file (default: <data_dir>/uaeg-backup-<ts>.db)")
    db_sub.add_parser("check", help="run a SQLite quick_check integrity pass")
    p.set_defaults(func=cmd_db)

    def _cmd_version(args: argparse.Namespace) -> int:
        print(f"uaeg {__version__}")
        return 0

    sub.add_parser("version", help="print the UAEG version").set_defaults(func=_cmd_version)

    p = sub.add_parser(
        "config",
        help="configuration management",
        description=(
            "Read and modify the persistent configuration. Every `set`\n"
            "re-validates the WHOLE configuration before saving (an invalid\n"
            "value is refused; the file is never left broken)."
        ),
        epilog=(
            "subcommands : show | get KEY | set KEY VALUE\n"
            "dotted keys  : mcp.bind, mcp.port, dashboard.bind, tls.mode,\n"
            "               tls.cert, tls.key, exec.shell, exec.max_sessions, ...\n"
            "values       : auto-typed (true/false, numbers, JSON arrays, strings)\n"
            "exit codes   : 0 ok | 1 unknown key / invalid value | 2 usage\n"
            "examples    : uaeg config get mcp.port\n"
            "               sudo uaeg config set dashboard.tls true\n"
            "               sudo uaeg config set network.allowed_dashboard_cidrs '[\"192.168.1.0/24\"]'\n"
            "apply        : restart the service afterwards (the printed hint\n"
            "               matches your init system: systemctl or rc-service)"
        ),
        formatter_class=formatter,
    )
    c_sub = p.add_subparsers(dest="config_action", required=True)
    c_sub.add_parser("show", help="print the effective configuration")
    pg = c_sub.add_parser("get", help="get a dotted config value")
    pg.add_argument("key")
    ps = c_sub.add_parser("set", help="set a dotted config value and save")
    ps.add_argument("key")
    ps.add_argument("value")
    p.set_defaults(func=cmd_config)

    # ------------------------------------------------------------------
    # Operations commands (B3/B4): update / repair / rollback / service.
    # These delegate to the TRUSTED installation/update chain - there is
    # no second updater implementation in Python.
    # ------------------------------------------------------------------
    p = sub.add_parser(
        "update",
        help="verified safe upgrade through the trusted release channel",
        description=(
            "Upgrade UAEG through the VERIFIED release channel: the trusted\n"
            "bootstrap (/usr/local/sbin/uaeg-upgrade, installed by install.sh\n"
            "and refreshed by the updater) resolves the latest stable release,\n"
            "verifies the Ed25519-signed manifest, verifies and runs the\n"
            "versioned updater, which snapshots the pre-upgrade state, stages\n"
            "the release, verifies zero data loss and rolls back automatically\n"
            "on ANY failure. Nothing unverified is ever executed."
        ),
        epilog=(
            "syntax       : uaeg update [--check | --dry-run] [--version X.Y.Z] [--yes]\n"
            "flags        : --check      read-only: current vs latest version\n"
            "               --dry-run    preview the upgrade plan, change nothing\n"
            "               --version V pin the target release (default: latest)\n"
            "               --yes        non-interactive (otherwise confirmed)\n"
            "defaults     : latest published stable release, interactive\n"
            "preconditions: an installation + the system bootstrap; root (the\n"
            "               bootstrap elevates itself via sudo if needed)\n"
            "side effects : application replaced; keys, database, dashboard\n"
            "               password, TLS material and configuration PRESERVED;\n"
            "               a recovery point is created first\n"
            "exit codes   : propagated from the trusted chain: 0 ok | 1 error |\n"
            "               2 rolled back (automatic rollback happened) |\n"
            "               3 not installed | 5 downgrade refused;\n"
            "               CLI-level: 4 bootstrap missing\n"
            "examples     : uaeg update --check\n"
            "               sudo uaeg update --dry-run\n"
            "               sudo uaeg update --version 1.2.0\n"
            "               sudo uaeg update --yes\n"
            "see also     : docs/UPGRADE_CONTRACT.md, docs/BOOTSTRAP.md\n"
            "interactive  : the updater shows the plan and asks before the\n"
            "               service is stopped; no background upgrades ever run\n"
            "               from read-only commands (doctor/status)"
        ),
        formatter_class=formatter,
    )
    p.add_argument("--check", action="store_true", help="read-only: report available update")
    p.add_argument("--dry-run", action="store_true", help="preview the upgrade plan only")
    p.add_argument("--version", help="pin the target release (default: latest stable)")
    p.add_argument("--yes", "-y", action="store_true", help="non-interactive")
    p.set_defaults(func=opscli.cmd_update)

    p = sub.add_parser(
        "repair",
        help="verified re-installation of the current version",
        description=(
            "Repair through the VERIFIED release channel pinned at the version\n"
            "already installed: the updater redeploys the application, rebuilds\n"
            "the venv and re-registers the service while PRESERVING keys, the\n"
            "database, the dashboard password, the TLS material and the\n"
            "configuration, and rolling back on any failure. No credential is\n"
            "reset or regenerated."
        ),
        epilog=(
            "syntax       : uaeg repair [--dry-run] [--yes]\n"
            "flags        : --dry-run   preview the repair plan, change nothing\n"
            "               --yes       non-interactive\n"
            "defaults     : the installed version (verified by tag)\n"
            "preconditions: a published release tag matching the installed\n"
            "               version + the system bootstrap; root\n"
            "side effects : application/venv/service re-registered; data and\n"
            "               configuration PRESERVED; recovery point created\n"
            "exit codes   : propagated from the trusted chain (0 ok, 1 error,\n"
            "               2 rolled back, 3 not installed); CLI-level: 4 bootstrap\n"
            "               missing\n"
            "examples     : uaeg repair --dry-run\n"
            "               sudo uaeg repair\n"
            "source installs (unpublished version): run the installer from\n"
            "               the source checkout instead: sudo bash install.sh --repair\n"
            "see also     : docs/TROUBLESHOOTING.md (canonical recovery flow)"
        ),
        formatter_class=formatter,
    )
    p.add_argument("--dry-run", action="store_true", help="preview the repair plan only")
    p.add_argument("--yes", "-y", action="store_true", help="non-interactive")
    p.set_defaults(func=opscli.cmd_repair)

    p = sub.add_parser(
        "rollback",
        help="list recovery points; restore one with --backup",
        description=(
            "Read-only by default: lists the recovery points recorded by the\n"
            "updater under the backups root (/var/backups/uaeg). Restoring is\n"
            "the explicit, DESTRUCTIVE operation `uaeg rollback --backup ID`:\n"
            "it delegates to the trusted bootstrap, and the updater asks for a\n"
            "final confirmation before replacing data and configuration with\n"
            "the pre-upgrade state (changes made after that backup are LOST)."
        ),
        epilog=(
            "syntax       : uaeg rollback [--backup ID] [--yes]\n"
            "flags        : --backup ID  restore that recovery point (without\n"
            "                            it: LIST the points, read-only; a bare\n"
            "                            'uaeg rollback' never restores)\n"
            "               --yes       skip the final confirmation (dangerous)\n"
            "defaults     : none - restoring always names an explicit backup id\n"
            "               (the updater's own 'latest' shorthand is NOT exposed\n"
            "               here; pick an id from the listing)\n"
            "preconditions: existing recovery points (created by every verified\n"
            "               upgrade); root for restoring\n"
            "side effects : LIST = none; RESTORE = data + configuration replaced\n"
            "               with the pre-upgrade state (the full backup stays on\n"
            "               disk as evidence + manual recovery)\n"
            "exit codes   : list: 0; restore: propagated from the trusted chain\n"
            "               (0 ok, 1 -> 10 recovery failure, 2 rolled back,\n"
            "               3 not installed); CLI-level: 4 bootstrap missing\n"
            "examples     : uaeg rollback\n"
            "               sudo uaeg rollback --backup upgrade-20261212-1015\n"
            "               sudo uaeg rollback --backup upgrade-20261212-1015 --yes\n"
            "see also     : docs/UPGRADE_CONTRACT.md (contract U-6/U-7)"
        ),
        formatter_class=formatter,
    )
    p.add_argument("--backup", help="restore this recovery point (default: list them)")
    p.add_argument("--yes", "-y", action="store_true", help="non-interactive")
    p.set_defaults(func=opscli.cmd_rollback)

    p = sub.add_parser(
        "service",
        help="service management (init-system aware)",
        description=(
            "Manage the UAEG service through the DETECTED init system: systemd\n"
            "(systemctl) on Debian/RHEL families, OpenRC (rc-service/rc-update)\n"
            "on Alpine. Only operations the init system actually supports are\n"
            "executed; on hosts with no service manager the command refuses\n"
            "with guidance instead of running misleading commands."
        ),
        epilog=(
            "syntax       : uaeg service start|stop|restart|status|enable|disable\n"
            "defaults     : service name 'uaeg' (UAEG_SERVICE_NAME overrides)\n"
            "preconditions: a service manager (systemd/OpenRC) and a registered\n"
            "               unit (install.sh registers it)\n"
            "permissions  : root for start/stop/restart/enable/disable\n"
            "exit codes   : 0 ok | 8 service failure | 4 no supported init system\n"
            "examples     : sudo uaeg service restart\n"
            "               uaeg service status\n"
            "               sudo uaeg service enable   # start at boot\n"
            "equivalents  : systemctl restart uaeg / rc-service uaeg restart"
        ),
        formatter_class=formatter,
    )
    s_sub = p.add_subparsers(dest="service_action", required=True)
    for action in ("start", "stop", "restart", "status", "enable", "disable"):
        s_sub.add_parser(action, help=f"{action} the UAEG service")
    p.set_defaults(func=opscli.cmd_service)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (sqlite3.Error, PermissionError) as exc:
        print(f"error: {exc} (data directory: {paths.data_dir()})", file=sys.stderr)
        if os.geteuid() != 0:
            print("hint: run it as root (sudo uaeg ...)", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
