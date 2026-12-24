"""UAEG persistent configuration (PRD FR-003).

The configuration lives in a JSON file (default /etc/uaeg/config.json) and
persists across restarts and upgrades. All listeners, TLS behavior and
execution defaults are defined here. The installer writes the initial file;
the dashboard Permissions section and ``uaeg config set`` mutate it.
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any

DEFAULT_MCP_PORT = 3902
DEFAULT_DASHBOARD_PORT = 3903

TLS_MODES = ("certbot", "manual", "self-signed")
PERMISSION_MODES = ("all", "restricted")

WILDCARD_BINDS = ("0.0.0.0", "::", "*")


def is_wildcard_bind(bind: str) -> bool:
    """True when a listener bind reaches ALL interfaces, in ANY spelling.

    Comparing against the three usual literals let equivalent spellings
    (``""``, ``"::0"``, ``"0"``) slip past the public-dashboard guards.
    """
    if not bind or bind in WILDCARD_BINDS:
        return True
    try:
        return ipaddress.ip_address(bind).is_unspecified
    except ValueError:
        pass
    try:  # legacy numeric IPv4 forms the resolver still accepts: "0", "0x0"
        return socket.inet_aton(bind) == b"\0\0\0\0"
    except OSError:
        return False


def _is_loopback_bind(bind: str) -> bool:
    """True when a listener bind only reaches the local machine.

    Local mirror of tlsutil.is_loopback_bind (config must not import the
    TLS layer; same semantics, both stdlib ipaddress).
    """
    if bind == "localhost":
        return True
    try:
        return ipaddress.ip_address(bind).is_loopback
    except ValueError:
        return False


class ConfigError(Exception):
    """Raised when configuration is missing, unreadable or invalid."""


@dataclass
class McpConfig:
    bind: str = "0.0.0.0"
    port: int = DEFAULT_MCP_PORT


@dataclass
class DashboardConfig:
    bind: str = "127.0.0.1"
    port: int = DEFAULT_DASHBOARD_PORT
    # Explicit, loud opt-in required before the dashboard may bind publicly.
    # A public bind additionally requires dashboard.tls=true and a dashboard
    # password created with `uaeg pass` (enforced at serve time, fail closed).
    allow_public: bool = False
    # Serve the dashboard listener over HTTPS using the same certificate
    # material as the MCP listener (tls.mode/cert/key). Required for public
    # binds; optional (but recommended) for LAN access.
    tls: bool = False
    # Session lifetime limits for the dashboard login (seconds).
    session_idle_timeout_s: int = 1800       # 30 min without a request
    session_absolute_timeout_s: int = 43200  # 12 h hard cap per session
    # F1 (final audit 2026-12-13): explicit, loud opt-in for the LEGACY
    # passwordless dashboard on a non-loopback (LAN) bind. Without this
    # flag, any non-loopback bind requires a dashboard password at serve
    # time (fail closed) - a specific LAN address is exactly as exposed
    # as a wildcard bind. Loopback binds are always exempt.
    # (Declared LAST: the v0.4.1 incident regression suite asserts the
    # pre-v0.3.0 schema rejects the production shape on `tls` - field
    # order decides which unexpected kwarg the TypeError names first.)
    allow_lan_no_password: bool = False


@dataclass
class TlsConfig:
    mode: str = "self-signed"  # certbot | manual | self-signed
    cert: str | None = None
    key: str | None = None


@dataclass
class ExecConfig:
    shell: str = "/bin/bash"
    default_cwd: str = "~"
    default_timeout_s: int = 120
    max_output_bytes: int = 1_048_576  # per stream, sync shell_exec
    max_sessions: int = 16
    pty_buffer_bytes: int = 262_144  # bounded in-memory PTY ring buffer
    #: Per-stream on-disk cap for BACKGROUND job output (C4, audit
    #: 2026-12-13). The job shim stops appending (and records truncation)
    #: once a stream exceeds this, so `yes > /dev/null` as a background job
    #: can no longer fill the disk. Backward compatible: older configs
    #: without the field get the default.
    max_job_output_bytes: int = 67_108_864  # 64 MiB per stream
    #: R-06 (re-audit 2026-12-13): long-running retention + concurrency
    #: limits. Retention now runs PERIODICALLY (not only at startup) and
    #: the storage caps below are enforced on every pass; max_concurrent_jobs
    #: bounds how many background jobs may be live at once.
    #: All fields are backward compatible: older configs get the defaults.
    max_concurrent_jobs: int = 16
    job_retention_days: int = 14
    job_retention_count: int = 400
    max_total_job_bytes: int = 4_294_967_296  # 4 GiB total job artifact storage
    #: P2-3 (enterprise re-audit 2026-12-13): PTY sessions abandoned by
    #: their agent (opened, never closed) previously consumed a live-session
    #: slot FOREVER - 16 abandoned shells exhaust max_sessions for every
    #: key until a service restart. The hourly retention pass now closes
    #: sessions idle beyond this many seconds (0 disables the sweep).
    #: Backward compatible: older configs without the field get the default.
    session_idle_timeout_s: int = 86_400  # 24 h
    #: P3-1 (enterprise re-audit 2026-12-13): finalized jobs/sessions DB
    #: rows were never pruned (only their artifacts were), growing the
    #: database monotonically. Rows in a final state older than this many
    #: days are deleted by the hourly pass (0 disables row pruning).
    row_retention_days: int = 90
    restricted_paths: list[str] = field(default_factory=list)


@dataclass
class NetworkConfig:
    # Optional additional source-IP allowlist (CIDR) for dashboard requests.
    allowed_dashboard_cidrs: list[str] | None = None


@dataclass
class Config:
    public_host: str = "localhost"
    mcp: McpConfig = field(default_factory=McpConfig)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    tls: TlsConfig = field(default_factory=TlsConfig)
    exec: ExecConfig = field(default_factory=ExecConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig)

    # ------------------------------------------------------------------
    # Serialization
    # ------------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Config":
        cfg = cls()
        try:
            cfg.public_host = str(data.get("public_host", cfg.public_host))
            cfg.mcp = _merge_section(McpConfig, data, "mcp")
            cfg.dashboard = _merge_section(DashboardConfig, data, "dashboard")
            cfg.tls = _merge_section(TlsConfig, data, "tls")
            cfg.exec = _merge_section(ExecConfig, data, "exec")
            cfg.network = _merge_section(NetworkConfig, data, "network")
        except TypeError as exc:
            raise ConfigError(
                f"configuration contains an unknown or mistyped field: {exc}. "
                "Remove fields that do not belong to this UAEG version."
            ) from exc
        return cfg

    def save(self, path: Path | str | None = None) -> None:
        from . import paths

        target = Path(path) if path else paths.config_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        # fsync before the rename: after a power loss the service must find
        # the old or the new configuration, never an empty file.
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(self.to_dict(), indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        # F3 (final audit 2026-12-13): restrict permissions on the TEMP file
        # BEFORE the atomic rename - previously the config was briefly
        # published with the umask default (typically 0644) on every save,
        # and a failed post-rename chmod was silently swallowed.
        try:
            os.chmod(tmp, 0o600)
        except OSError as exc:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise ConfigError(
                f"could not restrict permissions on {tmp} (0600): {exc}"
            ) from exc
        tmp.replace(target)

    @classmethod
    def load(cls, path: Path | str | None = None) -> "Config":
        from . import paths

        target = Path(path) if path is not None else paths.config_path()
        try:
            raw = target.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise ConfigError(
                f"Configuration file not found: {target}\n"
                "Run the installer (sudo ./install.sh) or create one with: "
                "uaeg init"
            ) from None
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"Configuration file {target} cannot be read: {exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"Configuration file {target} is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError(f"Configuration file {target} must contain a JSON object")
        cfg = cls.from_dict(data)
        cfg.validate()
        return cfg

    # ------------------------------------------------------------------
    # Validation & derived values
    # ------------------------------------------------------------------
    def validate(self) -> list[str]:
        """Validate the configuration; raise ConfigError on fatal problems.

        Returns a list of human-readable warnings (non-fatal).
        """
        warnings: list[str] = []

        def _port_ok(value: Any) -> bool:
            # bool is an int subclass in Python; True must not pass as port 1.
            return (
                isinstance(value, int)
                and not isinstance(value, bool)
                and 1 <= value <= 65535
            )

        if not _port_ok(self.mcp.port):
            raise ConfigError(f"mcp.port must be an integer in 1..65535 (got {self.mcp.port!r})")
        if not _port_ok(self.dashboard.port):
            raise ConfigError(
                f"dashboard.port must be an integer in 1..65535 (got {self.dashboard.port!r})"
            )
        if self.mcp.port == self.dashboard.port:
            raise ConfigError(
                f"mcp.port and dashboard.port must differ (both are {self.mcp.port})"
            )
        if not self.public_host or not isinstance(self.public_host, str):
            raise ConfigError("public_host must be a non-empty string (domain or public IP)")

        self._check_types()

        if self.tls.mode not in TLS_MODES:
            raise ConfigError(f"tls.mode must be one of {TLS_MODES} (got {self.tls.mode!r})")
        if self.tls.mode == "manual":
            if not self.tls.cert or not self.tls.key:
                raise ConfigError("tls.mode 'manual' requires tls.cert and tls.key paths")
            if not Path(self.tls.cert).is_file():
                raise ConfigError(f"tls.cert file not found: {self.tls.cert}")
            if not Path(self.tls.key).is_file():
                raise ConfigError(f"tls.key file not found: {self.tls.key}")
        if self.tls.mode == "certbot" and self.public_host in ("localhost",):
            raise ConfigError("tls.mode 'certbot' requires a real public_host domain")

        public_dashboard = is_wildcard_bind(self.dashboard.bind)
        if public_dashboard and not self.dashboard.allow_public:
            raise ConfigError(
                "Refusing to bind the dashboard to all interfaces without an "
                "explicit opt-in. Bind it to a LAN IP or 127.0.0.1, or set "
                "dashboard.allow_public=true (a dashboard password via "
                "'sudo uaeg pass' and dashboard.tls=true are required as well)."
            )
        if public_dashboard and not self.dashboard.tls:
            raise ConfigError(
                "A public dashboard bind requires dashboard.tls=true: external "
                "dashboard access must go through HTTPS. Enable TLS (the same "
                "certificate as the MCP listener is used) and try again."
            )
        if public_dashboard:
            warnings.append(
                "Dashboard is bound to ALL interfaces (public). Login with the "
                "dashboard password is enforced; a password must exist or the "
                "service refuses to start (run 'sudo uaeg pass')."
            )
        elif not _is_loopback_bind(self.dashboard.bind):
            # F1: non-loopback binds now REQUIRE a password at serve time
            # unless the operator explicitly accepts the legacy mode.
            if self.dashboard.allow_lan_no_password:
                warnings.append(
                    f"Dashboard bind {self.dashboard.bind} runs in the LEGACY "
                    "passwordless mode (dashboard.allow_lan_no_password=true): "
                    "every host that can reach this address has full operator "
                    "access. Strongly consider 'sudo uaeg pass'."
                )
            else:
                warnings.append(
                    f"Dashboard bind {self.dashboard.bind} is reachable from the "
                    "network: a dashboard password is REQUIRED at startup (run "
                    "'sudo uaeg pass') unless the legacy mode is explicitly "
                    "enabled with dashboard.allow_lan_no_password=true."
                )
        if self.dashboard.session_idle_timeout_s < 60:
            raise ConfigError("dashboard.session_idle_timeout_s must be at least 60 seconds")
        if (
            self.dashboard.session_absolute_timeout_s
            < self.dashboard.session_idle_timeout_s
        ):
            raise ConfigError(
                "dashboard.session_absolute_timeout_s must be greater than or "
                "equal to dashboard.session_idle_timeout_s"
            )

        if self.exec.default_timeout_s <= 0:
            raise ConfigError("exec.default_timeout_s must be positive")
        if self.exec.max_output_bytes < 1024:
            raise ConfigError("exec.max_output_bytes must be at least 1024")
        if self.exec.max_sessions < 1:
            raise ConfigError("exec.max_sessions must be at least 1")
        if self.exec.pty_buffer_bytes < 4096:
            raise ConfigError("exec.pty_buffer_bytes must be at least 4096")
        if self.exec.max_job_output_bytes < 1024 * 1024:
            raise ConfigError(
                "exec.max_job_output_bytes must be at least 1048576 (1 MiB)"
            )
        # R-06 (re-audit 2026-12-13): retention/concurrency bounds must be
        # sane, or a typo'd config silently disables the storage ceiling.
        if self.exec.max_concurrent_jobs < 1:
            raise ConfigError("exec.max_concurrent_jobs must be at least 1")
        if self.exec.job_retention_days < 1:
            raise ConfigError("exec.job_retention_days must be at least 1")
        if self.exec.job_retention_count < 1:
            raise ConfigError("exec.job_retention_count must be at least 1")
        if self.exec.max_total_job_bytes < 1024 * 1024:
            raise ConfigError(
                "exec.max_total_job_bytes must be at least 1048576 (1 MiB)"
            )
        # P2-3/P3-1 (enterprise re-audit 2026-12-13): sane bounds for the
        # new retention sweeps so a typo'd config cannot disable them
        # silently or close every session instantly.
        if self.exec.session_idle_timeout_s < 0:
            raise ConfigError("exec.session_idle_timeout_s must be >= 0 (0 = disabled)")
        if self.exec.row_retention_days < 0:
            raise ConfigError("exec.row_retention_days must be >= 0 (0 = disabled)")
        # C8 (audit 2026-12-12): a missing exec.shell is the first breakage
        # on distributions without bash (Alpine ships BusyBox ash; /bin/bash
        # only exists after `apk add bash`). Warn loudly at validation time
        # instead of failing at the first shell_exec with a raw error.
        if self.exec.shell and not Path(self.exec.shell).is_file():
            warnings.append(
                f"exec.shell '{self.exec.shell}' does not exist on this host - "
                "shell_exec/shell_open will fail until it is installed "
                "(on Alpine: apk add bash, or set exec.shell to /bin/sh)"
            )
        if self.exec.restricted_paths:
            warnings.append(
                "Advisory restricted paths are configured. These are usage rules "
                "communicated to agents - they are NOT a security boundary "
                "(PRD FR-014)."
            )
        if self.tls.mode == "self-signed":
            warnings.append(
                "TLS mode is self-signed: hosted MCP clients will likely reject "
                "this certificate. Use a domain + Let's Encrypt (certbot) or "
                "provide trusted certificates for real agent connections."
            )

        # Dashboard CIDR allowlist: an unparseable entry must never silently
        # weaken the access control (audit finding: if every entry fails to
        # parse, the allowlist used to disappear entirely - fail closed
        # instead, at configuration load time).
        cidrs = self.network.allowed_dashboard_cidrs
        if cidrs is not None:
            if not isinstance(cidrs, list) or not all(
                isinstance(c, str) for c in cidrs
            ):
                raise ConfigError(
                    "network.allowed_dashboard_cidrs must be a list of CIDR "
                    "strings (e.g. [\"192.168.1.0/24\"], or null to disable)"
                )
            bad = [c for c in cidrs if not _valid_cidr(c)]
            if bad:
                raise ConfigError(
                    "network.allowed_dashboard_cidrs contains invalid CIDR "
                    "entries: "
                    + ", ".join(repr(c) for c in bad)
                    + ". Refusing to start: an unparseable dashboard allowlist "
                    "must not silently disable access control. Fix or remove "
                    "the entries, or set the value to null."
                )
        return warnings

    def _check_types(self) -> None:
        """Reject mistyped values with a ConfigError.

        They used to surface as a raw TypeError traceback - or not at all:
        ``"allow_public": "false"`` is a truthy string and enabled the flag.
        """
        for section in ("mcp", "dashboard", "tls", "exec"):
            values = getattr(self, section)
            defaults = type(values)()
            for item in fields(values):
                default = getattr(defaults, item.name)
                value = getattr(values, item.name)
                if isinstance(default, bool):
                    ok, want = isinstance(value, bool), "true or false"
                elif isinstance(default, int):
                    # Durations may be fractional; counts and sizes may not.
                    duration = item.name.endswith("_s")
                    ok = isinstance(
                        value, (int, float) if duration else int
                    ) and not isinstance(value, bool)
                    want = "a number" if duration else "an integer"
                elif isinstance(default, str):
                    ok, want = isinstance(value, str), "a string"
                elif isinstance(default, list):
                    ok = isinstance(value, list) and all(
                        isinstance(entry, str) for entry in value
                    )
                    want = "a list of strings"
                else:  # optional path (tls.cert / tls.key)
                    ok = value is None or isinstance(value, str)
                    want = "a string or null"
                if not ok:
                    raise ConfigError(
                        f"{section}.{item.name} must be {want} (got {value!r})"
                    )

    def mcp_url(self) -> str:
        # Plain HTTP ONLY behind the explicit development escape hatch; the
        # advertised URL must match what the listener actually serves.
        # IPv6 literals are bracketed (A8): https://[2001:db8::1]:3902/mcp.
        from .tlsutil import url_host

        scheme = (
            "http" if os.environ.get("UAEG_DEV_INSECURE_HTTP") == "1" else "https"
        )
        return f"{scheme}://{url_host(self.public_host)}:{self.mcp.port}/mcp"

    def health_probe_host(self) -> str:
        """A CONCRETE host for probing the MCP listener (A1).

        A connection test needs a concrete address, so wildcard binds are
        probed over loopback: the IPv4 wildcard via 127.0.0.1, the IPv6
        wildcard via ::1 (dual-stack `::` sockets accept v6 loopback, and
        IPv6-only hosts have no 127.0.0.1). Status/doctor still DISPLAY the
        configured bind - the probe host is never shown as the exposure.
        """
        bind = self.mcp.bind
        if not is_wildcard_bind(bind):
            return bind
        return "::1" if ":" in bind else "127.0.0.1"

    def health_url(self, host: str | None = None) -> str:
        """Single source of truth for the /healthz URL (A1).

        `uaeg status` and `uaeg doctor` both construct the health-check
        URL here - never inline - so IPv6 literals are bracketed, the
        effective scheme follows the explicit UAEG_DEV_INSECURE_HTTP=1
        development escape hatch (plain HTTP is otherwise never assumed)
        and the port always comes from the effective runtime configuration.
        Callers may pass an explicit probe ``host``; by default the
        concrete probe host for the configured bind is used.
        """
        from .tlsutil import url_host

        target = self.health_probe_host() if host is None else host
        scheme = (
            "http" if os.environ.get("UAEG_DEV_INSECURE_HTTP") == "1" else "https"
        )
        return f"{scheme}://{url_host(target)}:{self.mcp.port}/healthz"

    def with_updates(self, **changes: Any) -> "Config":
        return replace(self, **changes)


def _sub(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key, {})
    if value is None:
        # An explicit null section means "use the defaults" (same as absent).
        return {}
    if not isinstance(value, dict):
        # Fail closed (v0.3.4): a scalar where a section object belongs
        # (e.g. "tls": "certbot") used to silently revert the WHOLE section
        # to its defaults - self-signed TLS, default timeouts - with no
        # error. Reject it loudly instead.
        raise ConfigError(
            f"configuration section '{key}' must be a JSON object "
            f"(got {type(value).__name__}); a scalar here would silently "
            "revert the whole section to defaults"
        )
    return value


def _merge_section(section_cls: type, data: dict[str, Any], key: str):
    """Construct a config section from defaults + the file's overrides."""
    defaults = asdict(section_cls())
    return section_cls(**{**defaults, **_sub(data, key)})


def _valid_cidr(raw: str) -> bool:
    try:
        ipaddress.ip_network(raw, strict=False)
        return True
    except ValueError:
        return False
