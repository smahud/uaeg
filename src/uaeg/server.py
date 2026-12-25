"""Server entrypoint: ``uaeg serve``.

Runs ONE process with TWO listeners (PRD section 4, FR-018):

- MCP listener: public HTTPS (TLS required; explicit UAEG_DEV_INSECURE_HTTP=1
  escape hatch for local development only).
- Dashboard listener: private LAN/loopback by default; can be exposed
  publicly (0.0.0.0) ONLY with dashboard.tls=true AND a dashboard
  password created via ``uaeg pass`` (fail-closed startup otherwise).

Both share the same Runtime (config, store, jobs, sessions).

Shutdown semantics: SIGTERM/SIGINT stop both listeners and all watchers;
detached background jobs are intentionally left running (PRD FR-009).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import signal
import sqlite3
import ssl
import sys

import uvicorn

from . import __version__, paths
from .app import build_mcp_asgi_app
from .config import Config, ConfigError
from .dashboard import build_dashboard_asgi_app
from .db import Store
from .logging_util import setup_logging
from .netinfo import start_background_refresher, stop_background_refresher
from .runtime import Runtime
from .tlsutil import (
    ensure_self_signed,
    expiry_warning_if_due,
    is_loopback_bind,
)

log = logging.getLogger("uaeg.server")


#: R-06 (re-audit 2026-12-13): retention must run PERIODICALLY while the
#: server is up, not only at startup - a long-running service would
#: otherwise grow unbounded storage between restarts. One hour is far
#: finer-grained than any of the retention windows themselves.
RETENTION_INTERVAL_S = 3600.0


def run_retention_pass(runtime: Runtime) -> dict[str, int]:
    """One bounded retention pass: audit-log trim + job-artifact cleanup
    + finalized-row pruning + idle-session sweep + TLS expiry check +
    disk-space guard. Safe to run at any time: running jobs and their
    output are never touched. Errors are logged, never fatal (the server
    keeps serving); the pass is also invoked from the periodic loop and
    from startup. Returns the job-artifact removal counters.

    P2-1/P2-3/P3-1 (enterprise re-audit 2026-12-13): a long-running server
    previously only checked certificate expiry at STARTUP (a certbot
    renewal or a self-signed rotation never took effect until restart, and
    the served certificate could silently expire under an uptime longer
    than its validity), never closed abandoned PTY sessions (16 abandoned
    shells exhaust max_sessions for every key) and never pruned finalized
    jobs/sessions rows. All three now ride the hourly pass.
    """
    removed: dict[str, int] = {"expired": 0, "over_count": 0, "orphans": 0, "over_size": 0}
    try:
        trimmed = runtime.store.trim_exec_logs(keep=20_000)
        if trimmed:
            log.info("audit log retention: removed %d old exec_logs row(s)", trimmed)
    except sqlite3.DatabaseError:
        log.exception("audit log retention failed (non-fatal)")
    try:
        pruned = runtime.store.prune_finalized_rows(
            days=runtime.config.exec.row_retention_days
        )
        if pruned:
            log.info(
                "row retention: pruned %d finalized job row(s), %d session row(s)",
                pruned[0], pruned[1],
            )
    except sqlite3.DatabaseError:
        log.exception("finalized-row pruning failed (non-fatal)")
    try:
        removed = runtime.jobs.cleanup_job_artifacts() or removed
    except Exception:  # noqa: BLE001 - retention is best-effort, never fatal
        log.exception("job artifact retention failed (non-fatal)")
    # P2-3: close abandoned interactive sessions. close_idle_sessions is
    # thread-safe: it schedules the graceful close() back onto the
    # manager's event loop (the periodic pass runs this function on a
    # worker thread via asyncio.to_thread).
    idle_timeout = runtime.config.exec.session_idle_timeout_s
    if idle_timeout > 0:
        try:
            runtime.sessions.close_idle_sessions(idle_timeout)
        except Exception:  # noqa: BLE001
            log.exception("idle session sweep failed (non-fatal)")
    # P2-1: certificate expiry must also be monitored WHILE RUNNING, not
    # only at startup: certbot renews on disk and the loaded context keeps
    # serving the OLD certificate until a restart.
    try:
        cert = getattr(runtime, "active_cert_path", None)
        # Self-signed pairs only rotate at STARTUP, so a long uptime can
        # outlive them just the same: every mode is checked.
        if cert is not None:
            expiry = expiry_warning_if_due(str(cert))
            if expiry:
                log.warning("TLS certificate expiring soon: %s (reload/restart "
                            "the service to serve the renewed certificate; a "
                            "self-signed pair is renewed by that restart)", expiry)
    except Exception:  # noqa: BLE001
        log.exception("TLS expiry check failed (non-fatal)")
    try:
        free = shutil.disk_usage(paths.data_dir()).free
        if free < 256 * 1024 * 1024:
            log.warning(
                "LOW DISK: only %.0f MiB free under %s - free space to "
                "protect the database and job output from corruption",
                free / (1024 * 1024), paths.data_dir(),
            )
    except OSError:
        pass
    return removed


async def _retention_loop(runtime: Runtime) -> None:
    """Periodic retention (R-06): bounded passes until the server stops.

    Cancelling (graceful shutdown) interrupts the sleep immediately -
    ``asyncio.CancelledError`` propagates out and the loop ends without
    running a final pass against a shutting-down store.
    """
    try:
        while True:
            await asyncio.sleep(RETENTION_INTERVAL_S)
            # Off-loop: the passes do synchronous filesystem + DB work; run
            # them in a worker so the event loop keeps serving requests.
            await asyncio.to_thread(run_retention_pass, runtime)
    except asyncio.CancelledError:
        pass


class _NoSignalServer(uvicorn.Server):
    """uvicorn Server that does not install its own signal handlers, so a
    single top-level handler can drive both listeners."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


class ListenerFailed(Exception):
    """A listener could not start or died unexpectedly."""


def _resolve_tls_files(config: Config) -> tuple[str, str]:
    """Validated certificate/key paths for the configured TLS mode.

    Self-signed material is validated on EVERY startup (R-01 re-audit
    2026-12-13): the shared tlsutil manager reuses a pair only when it
    parses, the key matches, a SAN covers the configured host and it is not
    near expiry - and ROTATES it otherwise. The previous code validated only
    when the files were missing, so a mismatched/expired/wrong-SAN pair
    silently kept serving. Manual/certbot material must parse, LOAD and be
    unexpired (fail closed); a SAN mismatch warns loudly. Raises ConfigError
    for unusable material - the server never starts silently insecure.
    """
    cert_path, key_path = _resolve_tls_paths(config)

    if config.tls.mode == "self-signed":
        # Validation + reuse/rotate decision on every startup (not only when
        # the files are missing). Rotation is crash-safe and loud.
        _ensure_self_signed(config)
    elif config.tls.mode in ("manual", "certbot"):
        _validate_external_tls(config, cert_path, key_path)

    if not os.path.isfile(cert_path) or not os.path.isfile(key_path):
        raise ConfigError(
            f"TLS certificate files missing (mode={config.tls.mode}, cert={cert_path}). "
            "The public MCP endpoint requires HTTPS; refusing to start insecure. "
            "Re-run install.sh or fix tls.* in the config."
        )

    # Pre-validate that the pair actually loads, so a broken certificate
    # fails loudly at startup with a clear error instead of as a listener
    # crash later.
    probe = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    probe.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        probe.load_cert_chain(cert_path, key_path)
    except (ssl.SSLError, OSError) as exc:
        raise ConfigError(
            f"cannot load the TLS certificate/key (cert={cert_path}, key={key_path}): "
            f"{exc}. Provide a valid, matching certificate pair (check expiry, "
            "format and file permissions) and restart."
        ) from exc
    return cert_path, key_path


def _validate_external_tls(
    config: Config, cert_path: str | None, key_path: str | None
) -> None:
    """R-01 (re-audit 2026-12-13): validate manual/certbot material.

    - unparseable or EXPIRED certificate -> ConfigError (fail closed: never
      silently start with invalid TLS material);
    - certificate SAN not covering the configured public host -> loud
      warning (operators may deliberately pin a differently-named cert, but
      hosted clients will fail hostname verification - it must not be
      silent);
    - near-expiry is surfaced by the caller's expiry warning.
    """
    from .tlsutil import (
        TlsProvisionError,
        certificate_covers_host,
        certificate_summary,
        expires_within,
    )

    if not cert_path or not os.path.isfile(cert_path):
        return  # missing-file handling is the caller's job (fail closed there)
    try:
        summary = certificate_summary(cert_path)
    except TlsProvisionError as exc:
        raise ConfigError(
            f"cannot parse the TLS certificate {cert_path}: {exc}. Provide a "
            "valid PEM certificate and restart."
        ) from exc
    if expires_within(cert_path, 0):
        raise ConfigError(
            f"the TLS certificate {cert_path} has EXPIRED "
            f"(notAfter={summary.get('not_after')}). Renew it "
            "(`certbot renew` or replace the manual pair) and restart the "
            "service - refusing to start with invalid TLS material."
        )
    if not certificate_covers_host(summary, config.public_host):
        log.warning(
            "TLS certificate %s does not cover the configured public host "
            "%r (SAN: %s). Hosted MCP clients will fail hostname "
            "verification. Fix public_host or provide a matching "
            "certificate.",
            cert_path,
            config.public_host,
            ", ".join(summary.get("san") or []) or "none",
        )


def _build_ssl_context(
    config: Config,
) -> tuple[str | None, str | None, ssl.SSLContext | None]:
    """Resolve TLS material for the public MCP listener.

    Returns ``(cert_path, key_path, ssl_ctx)``. The context is ``None`` ONLY
    when the explicit UAEG_DEV_INSECURE_HTTP=1 development escape hatch is
    set AND both listeners are loopback-bound (enforced by
    ``_check_dev_http_guard``; never for production - PRD FR-017).
    """
    # A7: the dev escape hatch must be validated BEFORE it is honored, so a
    # non-loopback bind fails closed instead of serving plaintext HTTP.
    _check_dev_http_guard(config)
    if os.environ.get("UAEG_DEV_INSECURE_HTTP") == "1":
        log.warning(
            "UAEG_DEV_INSECURE_HTTP=1 set: serving MCP over plain HTTP "
            "(isolated local development ONLY - never expose this to a network)"
        )
        return None, None, None

    cert_path, key_path = _resolve_tls_files(config)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert_path, key_path)
    return cert_path, key_path, ctx


def _check_dashboard_public_guard(config: Config) -> None:
    """Fail-closed guard: a NON-LOOPBACK dashboard bind REQUIRES a password.

    ``Config.validate()`` already enforces allow_public=true and
    dashboard.tls=true for wildcard binds; this checks the remaining piece
    (an actual dashboard password) at serve time, so the service never
    exposes an unauthenticated dashboard to the network - not even for a
    moment.

    F1 (final audit 2026-12-13): a specific LAN address is exactly as
    network-reachable as 0.0.0.0, but the previous guard only checked
    wildcard binds - a passwordless dashboard bound to e.g. 192.168.1.10
    handed every LAN host the full operator API (create root-execution
    keys, revoke keys, read session previews) with no login. The guard
    now covers every non-loopback bind. Loopback stays exempt (local
    only). The legacy passwordless LAN mode remains available only as an
    explicit, documented opt-out (dashboard.allow_lan_no_password=true).
    """
    from . import dashauth
    from .config import is_wildcard_bind

    if is_wildcard_bind(config.dashboard.bind):
        if not dashauth.password_is_configured():
            raise ConfigError(
                "the dashboard is configured to bind all interfaces (public), but "
                "no dashboard password is set. Refusing to start. Create one "
                "interactively with: sudo uaeg pass - then restart the service."
            )
        return
    if is_loopback_bind(config.dashboard.bind):
        return
    if config.dashboard.allow_lan_no_password:
        return
    if not dashauth.password_is_configured():
        raise ConfigError(
            f"the dashboard is bound to {config.dashboard.bind} (reachable from "
            "the network) but no dashboard password is set. Refusing to start: "
            "an unauthenticated dashboard exposes the operator API (agent-key "
            "creation = root execution) to every host that can reach this "
            "address. Create one with: sudo uaeg pass. If you deliberately "
            "want the legacy passwordless LAN mode, set "
            "dashboard.allow_lan_no_password=true in the configuration and "
            "re-read docs/SECURITY.md first."
        )


def _resolve_tls_paths(config: Config) -> tuple[str | None, str | None]:
    tls = config.tls
    if tls.mode == "manual":
        return tls.cert, tls.key
    if tls.mode == "certbot":
        base = f"/etc/letsencrypt/live/{config.public_host}"
        return f"{base}/fullchain.pem", f"{base}/privkey.pem"
    # self-signed: provisioned through uaeg.tlsutil - the SAME single
    # source of truth the installer uses (previously two diverging openssl
    # invocations produced mismatched/invalid certificates; audit
    # 2026-12-13, A1).
    return str(paths.tls_dir() / "self-signed.crt"), str(paths.tls_dir() / "self-signed.key")


def _ensure_self_signed(config: Config) -> None:
    """Provision the self-signed pair via uaeg.tlsutil (validate/reuse/rotate).

    Delegates to the shared module: the certificate is REUSED only when it
    parses, the key matches, a SAN covers the configured host and it is not
    close to expiry; otherwise it is rotated with a loud warning that the
    client-visible fingerprint changes (A3/A4 - never silently). An
    unprovisionable pair fails startup (fail closed).
    """
    cert = paths.tls_dir() / "self-signed.crt"
    key = paths.tls_dir() / "self-signed.key"
    host = config.public_host
    try:
        from .tlsutil import TlsProvisionError, certificate_summary

        result = ensure_self_signed(cert, key, host)
    except TlsProvisionError as exc:
        raise ConfigError(
            f"self-signed TLS provisioning failed for host {host!r}: {exc}. "
            "Install the openssl package and restart the service."
        ) from exc
    if result["action"] in ("generated", "rotated"):
        log.warning(
            "self-signed certificate %s for %s (fingerprint sha256:%s) - "
            "hosted MCP clients will NOT trust it; import the fingerprint or "
            "use a domain + certbot / manual certificates for production",
            result["action"], host, result.get("fingerprint"),
        )
    else:
        try:
            log.info(
                "self-signed certificate reused for %s (fingerprint sha256:%s)",
                host, certificate_summary(cert).get("fingerprint_sha256"),
            )
        except Exception:  # noqa: BLE001 - informational only
            pass


def _check_dev_http_guard(config: Config) -> None:
    """A7: UAEG_DEV_INSECURE_HTTP=1 is a LOCAL DEVELOPMENT escape hatch.

    Plain HTTP must never carry bearer tokens or dashboard credentials off
    the machine. Serving (or exposing the dashboard) on a non-loopback
    interface with the escape hatch set is refused at startup - previously
    only a log warning was emitted while 0.0.0.0 binds happily served
    bearer keys over plaintext HTTP (audit 2026-12-13, P1).
    """
    if os.environ.get("UAEG_DEV_INSECURE_HTTP") != "1":
        return
    exposed = []
    if not is_loopback_bind(config.mcp.bind):
        exposed.append(f"MCP listener bind {config.mcp.bind}")
    if not is_loopback_bind(config.dashboard.bind):
        exposed.append(f"dashboard bind {config.dashboard.bind}")
    if exposed:
        raise ConfigError(
            "UAEG_DEV_INSECURE_HTTP=1 (plain HTTP) is only permitted when "
            "BOTH listeners are bound to loopback. Refusing to start with: "
            + ", ".join(exposed)
            + " - plain HTTP must never expose bearer tokens or the "
            "dashboard to a network. Remove the escape hatch and configure "
            "TLS (tls.mode)."
        )


async def _amain(config: Config) -> int:
    try:
        store = Store(paths.database_path())
    except sqlite3.DatabaseError as exc:
        raise ConfigError(
            f"the UAEG database is unreadable or corrupt "
            f"({paths.database_path()}): {exc}. Recovery: stop the service, move "
            "the file aside (it can be inspected later), restart - a fresh "
            "database is created (keys must be re-issued). See "
            "docs/TROUBLESHOOTING.md."
        ) from exc
    # P2-2 (enterprise re-audit 2026-12-13): page-level corruption outside
    # the schema pages previously passed startup and only surfaced as a
    # confusing per-request failure hours later. quick_check is fast (it
    # short-circuits on the first damaged page); fail loudly and EARLY with
    # the same recovery guidance instead of serving from a corrupt file.
    integrity = store.quick_check()
    if integrity != "ok":
        store.close()
        raise ConfigError(
            f"the UAEG database failed its integrity check "
            f"({paths.database_path()}: quick_check={integrity}). Recovery: "
            "stop the service, restore a recent backup (see "
            "docs/BACKUP_AND_RESTORE.md) or move the file aside and restart "
            "with a fresh database (keys must be re-issued). See "
            "docs/TROUBLESHOOTING.md."
        )
    runtime = Runtime(config, store)

    # N10 (final audit 2026-12-13): resolve the systemd-run scope
    # capability eagerly, in a worker thread. The lazy probe used to run
    # synchronously on the event loop inside the first background spawn();
    # a stalled systemd bus could then block EVERY request for up to 10 s.
    try:
        await asyncio.to_thread(runtime.jobs.ensure_scope_probe)
    except Exception:  # noqa: BLE001 - the probe logs its own failures
        pass

    # Network-address pre-detection (2026-12-18): the service learns its
    # local IPv4 / public IPv4 / public IPv6 immediately and re-checks
    # every minute on a daemon thread, persisting the snapshot under the
    # data directory. ``uaeg generate`` then renders the addresses the
    # SERVICE observed without probing anything itself. The thread runs
    # detached from the event loop: a slow provider timeout can never
    # delay a request or startup.
    start_background_refresher()

    # Retention (B-11/C4/R-06): ONE bounded pass at startup, then the
    # periodic loop below keeps a long-lived service storage-bounded
    # without requiring a restart. Never deletes active job output.
    run_retention_pass(runtime)

    # Reconcile persisted state with a possibly-restarted server.
    job_counts = runtime.jobs.reattach()
    session_count = runtime.sessions.startup_reconcile()
    # Markers of a previous run describe commands that ended with it.
    shutil.rmtree(paths.execs_dir(), ignore_errors=True)
    log.info(
        "startup reconciliation: %s jobs, %d sessions from previous run",
        job_counts, session_count,
    )

    mcp_app = build_mcp_asgi_app(runtime)
    dashboard_app = build_dashboard_asgi_app(runtime)

    # Public-dashboard guard (fail closed): password required for 0.0.0.0.
    _check_dashboard_public_guard(config)

    tls_result = _build_ssl_context(config)
    cert_path, key_path, ssl_ctx = tls_result
    # P2-1: remember the ACTIVE certificate path so the hourly retention
    # pass can re-check expiry while the server runs (the loaded context
    # keeps serving the old certificate after an on-disk renewal).
    runtime.active_cert_path = cert_path

    # A3: expiry must never be silent for operator-provided/certbot
    # certificates either - the self-signed path rotates itself via
    # tlsutil.ensure_self_signed; manual/certbot pairs only get a loud
    # warning at startup (renewal is the operator's / certbot's job).
    if ssl_ctx is not None and config.tls.mode in ("manual", "certbot"):
        expiry = expiry_warning_if_due(cert_path) if cert_path else None
        if expiry:
            log.warning("TLS certificate expiring soon: %s", expiry)

    # Dashboard TLS: same certificate material as the MCP listener.
    dash_cert = dash_key = None
    if config.dashboard.tls:
        if os.environ.get("UAEG_DEV_INSECURE_HTTP") == "1":
            log.warning(
                "UAEG_DEV_INSECURE_HTTP=1 set: keeping dashboard TLS disabled "
                "for this local development run"
            )
        else:
            dash_cert, dash_key = _resolve_tls_files(config)

    mcp_server = _NoSignalServer(
        uvicorn.Config(
            mcp_app,
            host=config.mcp.bind,
            port=config.mcp.port,
            ssl_certfile=cert_path,
            ssl_keyfile=key_path,
            log_level="warning",
            access_log=False,
            # Streamable HTTP: keep long-lived requests possible
            timeout_graceful_shutdown=5,
        )
    )
    dashboard_server = _NoSignalServer(
        uvicorn.Config(
            dashboard_app,
            host=config.dashboard.bind,
            port=config.dashboard.port,
            ssl_certfile=dash_cert,
            ssl_keyfile=dash_key,
            log_level="warning",
            access_log=False,
            timeout_graceful_shutdown=3,
        )
    )

    loop = asyncio.get_running_loop()
    stop = loop.create_future()

    def _request_stop() -> None:
        if not stop.done():
            stop.set_result(None)
        mcp_server.should_exit = True
        dashboard_server.should_exit = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _request_stop)

    log.info(
        "UAEG v%s starting: MCP %s (tls=%s) | dashboard %s://%s:%d | data=%s",
        __version__,
        runtime.mcp_url(),
        "on" if ssl_ctx else "OFF(dev)",
        "https" if config.dashboard.tls else "http",
        config.dashboard.bind,
        config.dashboard.port,
        paths.data_dir(),
    )

    # Dashboard security posture: say it loudly at startup.
    from . import dashauth as _dashauth
    from .config import is_wildcard_bind

    if _dashauth.password_is_configured():
        log.info(
            "dashboard authentication: password login enforced "
            "(sessions expire after %ds idle / %ds absolute)",
            config.dashboard.session_idle_timeout_s,
            config.dashboard.session_absolute_timeout_s,
        )
    elif not is_wildcard_bind(config.dashboard.bind):
        if config.dashboard.allow_lan_no_password:
            log.warning(
                "dashboard runs in the LEGACY passwordless mode on the "
                "non-loopback bind %s (dashboard.allow_lan_no_password=true): "
                "every host that can reach this address has full operator "
                "access. This is explicitly accepted; run 'sudo uaeg pass' to "
                "enable the login.",
                config.dashboard.bind,
            )
        else:
            log.warning(
                "dashboard has NO password (legacy unauthenticated mode). It is "
                "reachable only on the private bind %s. Run 'sudo uaeg pass' to "
                "enable the login.",
                config.dashboard.bind,
            )

    async def _supervised_serve(server: _NoSignalServer, name: str) -> None:
        # uvicorn calls sys.exit(1) when it cannot bind; convert that (and any
        # other failure) into a normal exception so the failure is handled by
        # supervision below instead of tearing through the event loop.
        try:
            await server.serve()
        except SystemExit as exc:
            raise ListenerFailed(f"{name} failed to start (uvicorn exit code {exc.code})") from exc

    mcp_task = asyncio.create_task(_supervised_serve(mcp_server, "MCP"), name="uaeg-mcp")
    dash_task = asyncio.create_task(
        _supervised_serve(dashboard_server, "dashboard"), name="uaeg-dashboard"
    )
    # R-06: periodic retention until shutdown (canceled in the finally
    # block below, together with the listeners).
    retention_task = asyncio.create_task(
        _retention_loop(runtime), name="uaeg-retention"
    )

    # Supervision: if EITHER listener dies for ANY reason (bind failure,
    # crash, unexpected return) while the service is supposed to run, stop
    # the other listener too and exit non-zero. A half-running service that
    # systemd considers healthy is unacceptable (P1 audit finding).
    listener_failures: list[str] = []

    def _listener_done(task: asyncio.Task) -> None:
        if stop.done():
            return  # normal signal-driven shutdown already in progress
        try:
            task.result()
        except asyncio.CancelledError:
            return
        except BaseException as exc:  # noqa: BLE001 - supervision catches all
            detail = f"{task.get_name()} listener failed: {exc!r}"
        else:
            detail = f"{task.get_name()} listener stopped unexpectedly"
        listener_failures.append(detail)
        log.critical("%s - stopping the whole service", detail)
        _request_stop()

    mcp_task.add_done_callback(_listener_done)
    dash_task.add_done_callback(_listener_done)

    try:
        await stop
    finally:
        # Netinfo refresher first: same immediate-cancel semantics as the
        # retention loop (its in-flight cycle is best-effort and must not
        # hold the shutdown), and a stopped service must stop rewriting
        # the snapshot the CLI would otherwise trust.
        stop_background_refresher()
        # Graceful shutdown: stop the periodic retention pass FIRST (R-06 -
        # its cancellation is immediate; a final pass against a closing
        # store would be a race), then the listeners. The bounded wait lets
        # an in-flight retention worker finish before the store closes (a
        # pass is seconds at most; the suppressed timeout keeps shutdown
        # bounded either way).
        retention_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
            await asyncio.wait_for(retention_task, timeout=5)
        for task in (mcp_task, dash_task):
            if not task.done():
                try:
                    await asyncio.wait_for(task, timeout=10)
                except asyncio.TimeoutError:
                    task.cancel()
                except BaseException:  # noqa: BLE001 - retrieved below
                    pass
        # Retrieve results so failed-listener exceptions are never left
        # unreported ("Task exception was never retrieved").
        for task in (mcp_task, dash_task):
            if task.cancelled():
                continue
            try:
                task.result()
            except asyncio.CancelledError:
                pass
            except BaseException as exc:  # noqa: BLE001
                detail = f"{task.get_name()} ended with {exc!r}"
                if detail not in listener_failures:
                    listener_failures.append(detail)
        await runtime.sessions.shutdown()
        await runtime.jobs.shutdown()
        store.close()

    if listener_failures:
        for detail in listener_failures:
            log.error("listener failure: %s", detail)
        log.error(
            "UAEG stopped with a failed listener; the service does not run "
            "half-alive (systemd Restart=on-failure will retry)"
        )
        return 1
    log.info("UAEG stopped cleanly (background jobs keep running detached)")
    return 0


def serve() -> int:
    setup_logging()
    try:
        config = Config.load()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    warnings = config.validate()
    for w in warnings:
        log.warning("config: %s", w)
    try:
        return asyncio.run(_amain(config))
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(serve())
