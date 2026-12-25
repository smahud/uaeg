#!/usr/bin/env bash
#
# UAEG versioned safe-upgrade updater — docs/UPGRADE_CONTRACT.md (contract v3).
#
# This is the release-coupled half of the permanent upgrade architecture
# (docs/BOOTSTRAP.md): the operator's stable `upgrade.sh` bootstrap downloads
# THIS script from the selected GitHub release after verifying the signed
# manifest (Ed25519 publisher signature + SHA-256 artifact integrity), then
# executes it with:
#
#     UAEG_BOOTSTRAP=1 UAEG_TARGET_VERSION=X.Y.Z UAEG_RELEASE_TAG=vX.Y.Z
#     UAEG_MANIFEST=<verified manifest path> UAEG_UPDATER=<this file>
#     bash uaeg-updater-<version>.sh [forwarded operator args]
#
# It also remains runnable standalone (developer/CI convenience) with the
# v0.3.2-style target resolution.
#
# WHAT IT DOES (unchanged safe-upgrade contract, clauses U-1..U-12):
# auto-detect the installation (install dir, data dir, config, systemd
# service) -> snapshot the pre-upgrade state (consistent SQLite backup +
# config + app) -> fetch the target release into an ISOLATED STAGING CLONE
# (the operator's git working tree is NEVER read for content and NEVER
# mutated - contract v2 fix for the v0.3.1 incident) -> run the in-place
# upgrade -> verify zero data loss (keys identical, DB integrity, config
# preserved, dashboard password intact, service healthy) -> roll back
# automatically on ANY failure. On success it additionally:
#
#   - caches a verified copy of itself + the manifest under the upgrade
#     cache (default /var/lib/uaeg/upgrade) so `--rollback` and `--check`
#     keep working offline, and
#   - refreshes the SYSTEM bootstrap convenience copy at
#     /usr/local/sbin/uaeg-upgrade (best effort). The OPERATOR's own
#     bootstrap file is never touched.
#
# Usage (normally via the bootstrap; flags are identical to v0.3.2):
#   bash uaeg-updater-<v>.sh [--check | --dry-run | --rollback |
#        --version X.Y.Z | --main | --source DIR | --repo URL | --yes | ...]
#
# Exit codes:
#   0 success                 3 no existing installation found
#   1 error (refused/failed)  4 reserved
#   2 failure -> rolled back  5 downgrade refused (use --allow-downgrade)
#
set -euo pipefail

# ----------------------------------------------------------------------
# Interface handshake (docs/BOOTSTRAP.md, interface v1)
# ----------------------------------------------------------------------
UPDATER_INTERFACE="1"
if [[ "${UAEG_BOOTSTRAP:-0}" == "1" ]]; then
  # Invoked by the stable bootstrap: the target comes from the VERIFIED
  # manifest environment; never re-resolved from the network here.
  BOOTSTRAP_MODE=1
  BOOTSTRAP_FILE="${UAEG_BOOTSTRAP_FILE:-}"
else
  BOOTSTRAP_MODE=0
  BOOTSTRAP_FILE=""
fi
UPDATER_SELF="${UAEG_UPDATER:-$(readlink -f "${BASH_SOURCE[0]:-bash}" 2>/dev/null || echo "${BASH_SOURCE[0]:-bash}")}"
UPDATER_MANIFEST="${UAEG_MANIFEST:-}"

# ----------------------------------------------------------------------
# Defaults
# ----------------------------------------------------------------------
MODE="upgrade"               # upgrade | check | dry-run | rollback
INSTALL_DIR=""               # detected below (flag > systemd unit > symlink > default)
DATA_DIR=""
CONFIG_DIR=""
CONFIG_FILE=""
SERVICE_NAME="uaeg"
NO_SERVICE=0                 # 1 = do not manage systemd (containers/tests)
HAS_SERVICE=0
# Env overrides (mirrors, contract tests) alongside the --backups-dir and
# --repo flags; flag > env > default.
BACKUPS_DIR="${UAEG_BACKUPS_DIR:-}"
KEEP_BACKUPS=5
ASSUME_YES=0
ALLOW_DOWNGRADE=0
SKIP_SMOKE=0
OPT_VERSION=""
OPT_MAIN=0
OPT_SOURCE=""
OPT_INSTALLER=""
OPT_REPO="${UAEG_REPO_URL:-https://github.com/smahud/uaeg.git}"
REPO_GIVEN=0                 # 1 = --repo was passed explicitly
REPO_URL=""                  # resolved by resolve_repo_url()
ROLLBACK_TARGET=""
UPGRADE_CACHE_DIR="${UAEG_UPGRADE_CACHE_DIR:-/var/lib/uaeg/upgrade}"
SYSTEM_BOOTSTRAP="/usr/local/sbin/uaeg-upgrade"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-bash}")" && pwd)"

# Original command line, preserved verbatim (audit 2026-12-12, S1): the
# argument-parsing loop below consumes "$@", so the sudo and systemd-run
# re-execs MUST use this copy. Re-executing with an empty "$@" silently
# turned `updater.sh --check` (non-root) into a bare MUTATING upgrade.
ORIGINAL_ARGS=("$@")

# Runtime state (filled by detect_installation / during the run)
VENV_PYTHON=""
IS_INSTALLED=0
CUR_VERSION="0.0.0"
SOURCE_DIR=""
TARGET_VERSION=""
TARGET_REF=""
TARGET_SHA="n/a"
TMP_CLONE=""
BACKUP_ROOT=""
BACKUP_DIR=""
BACKUP_MADE=0
ROLLED_BACK=0
TS=""

# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
say()  { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARNING:\033[0m %s\n' "$*" >&2; }
die()  {  # die <message> [exit-code]
  local rc="${2:-1}"
  printf '\033[1;31mERROR:\033[0m %s\n' "$1" >&2
  exit "$rc"
}

# confirm_ask <prompt> — read the operator's y/N answer.
#
# v0.3.5 fix (incident 2026-11-08): the answer MUST come from the operator's
# KEYBOARD, never from the script's stdin. The updater can execute with stdin
# already consumed or detached — `curl ... | bash` (stdin IS the script),
# `bash upgrade.sh < /dev/null`, closed stdin under sudo/CI — and a plain
# `read` then returns EOF or leftover script text while the typed "y" never
# arrives: v0.3.4 misreported that as "cancelled by the operator" after the
# operator HAD answered y, or died silently under `set -e` (see
# report/ROOT_CAUSE_ANALYSIS.md, incident 2). Resolution order:
#   1. stdin is a terminal  -> read stdin (normal interactive run)
#   2. /dev/tty available   -> read the controlling terminal (curl|bash,
#                              detached stdin); this is the fix
#   3. neither              -> read one line from stdin (piped automation)
# Returns: 0 = explicit yes (y/yes, any case, CR/space trimmed);
#          1 = explicit no or empty line (the [y/N] default);
#          2 = NO answer at all (EOF / no terminal) — callers must report
#              that truthfully, never as "cancelled by the operator".
confirm_ask() {
  local prompt="$1" reply="" rrc=0
  if [[ -t 0 ]]; then
    read -r -p "$prompt" reply || rrc=2
  elif (exec 9<>/dev/tty) 2>/dev/null; then
    # Controlling terminal exists (curl|bash, detached stdin, sudo): read
    # the operator's keyboard from /dev/tty. The open was probed in a
    # subshell above, so this read needs no stderr suppression and `read
    # -p` displays the prompt normally on the real stderr.
    read -r -p "$prompt" reply < /dev/tty || rrc=2
  else
    # No controlling terminal (automation): accept one piped line, then
    # echo prompt+answer so the log records what was consumed.
    if read -r reply; then
      printf '%s%s\n' "$prompt" "$reply"
    else
      rrc=2
      printf '%s\n' "$prompt"
    fi
  fi
  [[ $rrc -ne 0 ]] && return 2
  reply="${reply//[[:space:]]/}"
  if [[ "$reply" =~ ^[Yy]([Ee][Ss])?$ ]]; then
    return 0
  fi
  return 1
}

usage() {
  cat <<'USAGE'
UAEG versioned safe-upgrade updater (docs/UPGRADE_CONTRACT.md, contract v3)

Normally invoked by the stable upgrade.sh bootstrap, which verifies this
file against the release's signed manifest before execution. Direct use is
supported for development and CI.

Modes:
  (default)              upgrade in place: detect -> backup -> fetch -> upgrade
                         -> verify zero data loss -> auto-rollback on failure
  --check                read-only: show installation status and target version
  --dry-run              show the full upgrade plan, change nothing
  --rollback [ID]        restore data + config (and app, if retained) from the
                         latest upgrade backup, or from backup "ID"
                         (timestamp prefix or full path, given via --backup)

Target selection (upgrade mode):
  --version X.Y.Z        upgrade to release tag vX.Y.Z (default: latest tag,
                         or the bootstrap-provided UAEG_TARGET_VERSION)
  --main                 target origin/main instead of a release tag
  --source DIR           upgrade from a local source tree (offline installs)
  --repo URL             git remote to fetch the release from
                         (default: the operator clone's origin, else the
                         public repo). The release source is ALWAYS fetched
                         into an isolated staging directory - the operator's
                         git working tree is never read or modified.

Options:
  --installer PATH       installer to invoke (default: <source>/install.sh)
  --yes, -y              non-interactive; assume yes
  --allow-downgrade      permit downgrading to an older version
  --skip-smoke           skip the post-upgrade serve smoke test (weakens U-4)
  --install-dir PATH     override auto-detection [/opt/uaeg]
  --data-dir PATH        override auto-detection [/var/lib/uaeg]
  --config-dir PATH      override auto-detection [/etc/uaeg]
  --backups-dir PATH     backup root [/var/backups/uaeg]
  --keep-backups N       retain the N newest upgrade backups [5]
  --service-name NAME    systemd unit name [uaeg]
  --no-service           never touch systemd (containers/tests)
  -h, --help             show this help

Exit codes: 0 ok | 1 error | 2 rolled back | 3 not installed |
            4 reserved | 5 downgrade refused

Environment (mirrors, contract tests; flags always win):
  UAEG_RELEASE_API_BASE / UAEG_RELEASE_DOWNLOAD_BASE  release channel
  UAEG_REPO_URL        default git remote for release staging
  UAEG_BACKUPS_DIR     default backup root [/var/backups/uaeg]
  UAEG_UPGRADE_CACHE_DIR  verified-updater cache dir
USAGE
}

# ----------------------------------------------------------------------
# Argument parsing
# ----------------------------------------------------------------------
need_value() {  # $1=option name, $2=remaining argc (incl. the option), $3=candidate
  # S6 (audit 2026-12-12): same guard class as install.sh/upgrade.sh. A
  # value-taking option that is last on the command line must fail with
  # an actionable message instead of bash's raw "unbound variable".
  if [[ "$2" -lt 2 || -z "${3:-}" || "$3" == -* ]]; then
    die "option $1 requires a value (see --help)"
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --check)             MODE="check"; shift ;;
    --dry-run)           MODE="dry-run"; shift ;;
    --rollback)          MODE="rollback"; shift ;;
    --backup)            need_value "$1" "$#" "${2:-}"; ROLLBACK_TARGET="$2"; shift 2 ;;
    --version)           need_value "$1" "$#" "${2:-}"; OPT_VERSION="$2"; shift 2 ;;
    --main)              OPT_MAIN=1; shift ;;
    --source)            need_value "$1" "$#" "${2:-}"; OPT_SOURCE="$2"; shift 2 ;;
    --installer)         need_value "$1" "$#" "${2:-}"; OPT_INSTALLER="$2"; shift 2 ;;
    --repo)              need_value "$1" "$#" "${2:-}"; OPT_REPO="$2"; REPO_GIVEN=1; shift 2 ;;
    --yes|-y)            ASSUME_YES=1; shift ;;
    --allow-downgrade)   ALLOW_DOWNGRADE=1; shift ;;
    --skip-smoke)        SKIP_SMOKE=1; shift ;;
    --install-dir)       need_value "$1" "$#" "${2:-}"; INSTALL_DIR="$2"; shift 2 ;;
    --data-dir)          need_value "$1" "$#" "${2:-}"; DATA_DIR="$2"; shift 2 ;;
    --config-dir)        need_value "$1" "$#" "${2:-}"; CONFIG_DIR="$2"; shift 2 ;;
    --backups-dir)       need_value "$1" "$#" "${2:-}"; BACKUPS_DIR="$2"; shift 2 ;;
    --keep-backups)      need_value "$1" "$#" "${2:-}"; KEEP_BACKUPS="$2"; [[ "$KEEP_BACKUPS" =~ ^[0-9]+$ ]] \
                           || die "--keep-backups must be a number >= 0"; shift 2 ;;
    --service-name)      need_value "$1" "$#" "${2:-}"; SERVICE_NAME="$2"; shift 2 ;;
    --no-service)        NO_SERVICE=1; shift ;;
    -h|--help)           usage; exit 0 ;;
    *)                   die "unknown option: $1 (see --help)" ;;
  esac
done

# P3 (audit 2026-12-13, F-13): the updater accepted --service-name but the
# installer it invokes always manages 'uaeg' - a custom name made the
# post-upgrade svc_active check fail and roll back a healthy upgrade.
# Refuse the unsupported combination up front instead of failing late.
if [[ "$SERVICE_NAME" != "uaeg" && $NO_SERVICE -eq 0 ]]; then
  die "--service-name '$SERVICE_NAME' is not supported for upgrades: the installer only manages the 'uaeg' unit (use --no-service and manage the unit yourself for custom names)"
fi

# ----------------------------------------------------------------------
# Root check (must run as root: reads 0600 config, writes /var/backups)
# ----------------------------------------------------------------------
if [[ $EUID -ne 0 ]]; then
  if command -v sudo >/dev/null 2>&1; then
    say "re-running as root via sudo..."
    exec sudo "$0" "${ORIGINAL_ARGS[@]}"
  fi
  die "this script must run as root (try: sudo bash upgrade.sh)"
fi

command -v python3 >/dev/null 2>&1 || die "python3 not found (required for verification)"

# ----------------------------------------------------------------------
# Self-update protection (audit 2026-11-10, finding F4)
# ----------------------------------------------------------------------
# When this updater is started from INSIDE the UAEG service itself (an agent
# ran it via shell_exec / a background job), we are inside the unit's systemd
# cgroup. `systemctl stop uaeg` below would then kill THIS updater too
# (KillMode=control-group kills every process in the cgroup; setsid /
# start_new_session does NOT change cgroup membership): the upgrade would die
# mid-flight and the service would stay down. Re-exec into a transient
# systemd scope first - a separate cgroup that survives the service stop -
# or refuse loudly when that is impossible. Read-only modes (check, dry-run)
# never stop the service and skip the guard.
selfupdate_guard() {
  [[ $NO_SERVICE -eq 1 ]] && return 0
  case "$MODE" in check|dry-run) return 0 ;; esac
  local cg=""
  cg="$(cat "${UAEG_CGROUP_FILE:-/proc/self/cgroup}" 2>/dev/null)" || return 0
  case "$cg" in
    *"/${SERVICE_NAME}.service"*)
      # Re-exec needs a REAL script file (UAEG_UPDATER or the resolved
      # BASH_SOURCE); a stdin/eval invocation cannot be re-executed safely.
      if command -v systemd-run >/dev/null 2>&1 \
         && [[ -n "${UAEG_UPDATER:-}" || -f "$UPDATER_SELF" ]]; then
        say "self-update: running inside the ${SERVICE_NAME}.service cgroup;"
        say "self-update: re-executing in a transient systemd scope so the upgrade survives the service stop"
        # S1 (audit 2026-12-12): the guard forwards ITS ARGUMENTS verbatim;
        # the caller passes ${ORIGINAL_ARGS[@]} because the parsing loop has
        # already consumed "$@" by the time the guard runs.
        exec systemd-run --scope --quiet --unit="uaeg-selfupdate-$$" bash "$UPDATER_SELF" "$@"
      fi
      die "refusing to run a mutating upgrade from inside the ${SERVICE_NAME}.service
cgroup: stopping the service would kill this updater mid-flight (systemd
KillMode=control-group; setsid does not escape the cgroup) and it cannot be
re-executed into a detached scope (no systemd-run, or the script is not
running from a file). Run the upgrade from an operator shell (SSH/console)
instead:  sudo bash install.sh    (nothing was changed)"
      ;;
  esac
  return 0
}
selfupdate_guard "${ORIGINAL_ARGS[@]}"

# ----------------------------------------------------------------------
# Service helpers - INIT-AWARE (P1-3, enterprise re-audit 2026-12-13)
# ----------------------------------------------------------------------
# The helpers were systemctl-only: on an OpenRC host (Alpine, "Full"
# support per docs/OS_SUPPORT.md) no systemd unit exists, detect_installation
# degraded to NO_SERVICE=1 and the upgrade replaced the application under
# the RUNNING daemon, never restarted it, then accepted the still-running
# OLD process's /healthz answer as verification - the upgrade was declared
# SUCCESSFUL without the new code ever having booted (a broken release only
# surfaced at the next manual restart, outside the automatic-rollback
# window). The helpers now dispatch to the DETECTED init system exactly like
# install.sh always did, and verify_upgrade additionally requires the
# /healthz VERSION to equal the target (an old-code listener can never
# authorize a new-code release again).
# ----------------------------------------------------------------------
INIT_SYSTEM="none"   # systemd | openrc | none (resolved in detect_installation)

detect_init_system() {
  # UAEG_OPENRC_INIT_DIR: test-harness override (default: the real path) -
  # the same escape hatch install.sh's write_openrc_unit provides.
  local orc_dir="${UAEG_OPENRC_INIT_DIR:-/etc/init.d}"
  local units=""
  # Captured first: with `| grep -q` under pipefail, grep's early exit can
  # SIGPIPE systemctl and turn a MATCH into "no service manager".
  if command -v systemctl >/dev/null 2>&1; then
    units="$(systemctl list-unit-files 2>/dev/null || true)"
  fi
  if grep -q "^${SERVICE_NAME}\\.service" <<<"$units"; then
    INIT_SYSTEM="systemd"
  elif command -v rc-service >/dev/null 2>&1 \
       && [[ -f "$orc_dir/${SERVICE_NAME}" ]]; then
    INIT_SYSTEM="openrc"
  else
    INIT_SYSTEM="none"
  fi
}

svc_active() {
  [[ $NO_SERVICE -eq 1 ]] && return 1
  case "$INIT_SYSTEM" in
    systemd) systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null ;;
    openrc)  rc-service "$SERVICE_NAME" status >/dev/null 2>&1 ;;
    *)       return 1 ;;
  esac
}
# NOTE: the svc_* mutators must ALWAYS return 0 - a bare `[[ ]] && { ...; }`
# would return 1 when NO_SERVICE=1 and kill the caller under `set -e`.
svc_stop() {
  if [[ $NO_SERVICE -eq 0 ]]; then
    case "$INIT_SYSTEM" in
      systemd) systemctl stop "$SERVICE_NAME" 2>/dev/null || true ;;
      openrc)  rc-service "$SERVICE_NAME" stop 2>/dev/null || true ;;
    esac
  fi
  return 0
}
# The rollback ignores HUP/INT/TERM/PIPE, and ignored signals survive exec: a
# daemon started by OpenRC from there would never react to them again.
svc_start() {
  if [[ $NO_SERVICE -eq 0 ]]; then
    case "$INIT_SYSTEM" in
      systemd) systemctl start "$SERVICE_NAME" 2>/dev/null || true ;;
      openrc)  ( trap - HUP INT TERM PIPE; rc-service "$SERVICE_NAME" start ) 2>/dev/null || true ;;
    esac
  fi
  return 0
}
svc_restart() {
  if [[ $NO_SERVICE -eq 0 ]]; then
    case "$INIT_SYSTEM" in
      systemd) systemctl restart "$SERVICE_NAME" 2>/dev/null || true ;;
      openrc)  ( trap - HUP INT TERM PIPE; rc-service "$SERVICE_NAME" restart ) 2>/dev/null || true ;;
    esac
  fi
  return 0
}

# Init-aware operator hint for the service-management commands.
svc_hint() {
  case "$INIT_SYSTEM" in
    systemd) echo "systemctl ${1:-status} $SERVICE_NAME" ;;
    openrc)  echo "rc-service $SERVICE_NAME ${1:-status}" ;;
    *)       echo "uaeg service ${1:-status} (no init system detected)" ;;
  esac
}

# ----------------------------------------------------------------------
# Detection: find the existing installation (contract U-2)
# Priority: explicit flags > systemd unit > /usr/local/bin symlink > defaults
# ----------------------------------------------------------------------
UNIT_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
[[ -f "$UNIT_FILE" ]] || UNIT_FILE="/lib/systemd/system/${SERVICE_NAME}.service"

detect_installation() {
  local unit_exec="" unit_cfg="" unit_data=""

  # P1-3: resolve the init system FIRST so OpenRC hosts get real service
  # management instead of silently degrading to NO_SERVICE=1.
  detect_init_system

  if [[ -f "$UNIT_FILE" ]]; then
    HAS_SERVICE=1
    unit_exec="$(sed -n 's/^ExecStart=//p' "$UNIT_FILE" | head -1)"
    unit_cfg="$(sed -n 's/^Environment=UAEG_CONFIG=//p' "$UNIT_FILE" | head -1)"
    unit_data="$(sed -n 's/^Environment=UAEG_DATA_DIR=//p' "$UNIT_FILE" | head -1)"
  elif [[ "$INIT_SYSTEM" == "openrc" ]]; then
    # OpenRC installation (install.sh write_openrc_unit): the init script
    # carries the same coordinates - command="<venv>/uaeg" and
    # supervise_daemon_args="--env UAEG_CONFIG=... --env UAEG_DATA_DIR=...".
    HAS_SERVICE=1
    local orc="${UAEG_OPENRC_INIT_DIR:-/etc/init.d}/${SERVICE_NAME}"
    unit_exec="$(sed -n 's/^command="\(.*\)"/\1/p' "$orc" | head -1)"
    # (strip a possible trailing quote: the args live inside one big "..." )
    unit_cfg="$(sed -n 's/.*--env UAEG_CONFIG=\([^ "\'']*\).*/\1/p' "$orc" | head -1)"
    unit_data="$(sed -n 's/.*--env UAEG_DATA_DIR=\([^ "\'']*\).*/\1/p' "$orc" | head -1)"
  fi

  # -- install dir ---------------------------------------------------
  if [[ -z "$INSTALL_DIR" ]]; then
    if [[ -n "$unit_exec" ]]; then
      # ExecStart=/opt/uaeg/.venv/bin/uaeg serve  ->  /opt/uaeg
      INSTALL_DIR="$(dirname "$(dirname "$(dirname "$unit_exec")")")"
    elif [[ -L /usr/local/bin/uaeg ]]; then
      local link_target
      link_target="$(readlink -f /usr/local/bin/uaeg 2>/dev/null || true)"
      # .../opt/uaeg/.venv/bin/uaeg  ->  /opt/uaeg
      if [[ "$link_target" == */.venv/bin/uaeg ]]; then
        INSTALL_DIR="$(dirname "$(dirname "$(dirname "$link_target")")")"
      fi
    fi
    [[ -n "$INSTALL_DIR" ]] || INSTALL_DIR="/opt/uaeg"
  fi

  # -- config dir / file ----------------------------------------------
  if [[ -z "$CONFIG_DIR" ]]; then
    if [[ -n "$unit_cfg" ]]; then
      CONFIG_DIR="$(dirname "$unit_cfg")"
      CONFIG_FILE="$unit_cfg"
    else
      CONFIG_DIR="/etc/uaeg"
    fi
  fi
  [[ -n "$CONFIG_FILE" ]] || CONFIG_FILE="$CONFIG_DIR/config.json"

  # -- data dir --------------------------------------------------------
  if [[ -z "$DATA_DIR" ]]; then
    if [[ -n "$unit_data" ]]; then
      DATA_DIR="$unit_data"
    else
      DATA_DIR="/var/lib/uaeg"
    fi
  fi

  # A symlinked directory (e.g. /opt/uaeg moved to a larger disk) must be
  # resolved: `cp -a <link>` stores only the LINK, so the "backup" would be
  # the live tree itself and a rollback would restore nothing.
  if [[ -L "$INSTALL_DIR" ]]; then INSTALL_DIR="$(readlink -f "$INSTALL_DIR")"; fi
  if [[ -L "$DATA_DIR" ]]; then DATA_DIR="$(readlink -f "$DATA_DIR")"; fi
  if [[ -L "$CONFIG_DIR" ]]; then CONFIG_DIR="$(readlink -f "$CONFIG_DIR")"; fi

  VENV_PYTHON="$INSTALL_DIR/.venv/bin/python"
  [[ -x "$VENV_PYTHON" ]] || VENV_PYTHON=""

  # -- installed? ------------------------------------------------------
  if [[ -f "$INSTALL_DIR/.uaeg-installed" ]] \
     || { [[ -f "$INSTALL_DIR/pyproject.toml" ]] && [[ -x "$INSTALL_DIR/.venv/bin/uaeg" ]]; }; then
    IS_INSTALLED=1
  fi

  if [[ $HAS_SERVICE -eq 0 && $NO_SERVICE -eq 0 ]]; then
    # detect_init_system already looked the unit up
    if [[ "$INIT_SYSTEM" == "systemd" ]]; then HAS_SERVICE=1; fi
  fi
  if [[ $HAS_SERVICE -eq 0 && $NO_SERVICE -eq 0 ]]; then
    warn "no systemd unit or OpenRC init script for '${SERVICE_NAME}' detected - continuing without service management"
    NO_SERVICE=1
  fi

  # -- current version ---------------------------------------------------
  if [[ $IS_INSTALLED -eq 1 ]]; then
    local v=""
    if [[ -x "$INSTALL_DIR/.venv/bin/uaeg" ]]; then
      v="$(UAEG_CONFIG="$CONFIG_FILE" UAEG_DATA_DIR="$DATA_DIR" \
            "$INSTALL_DIR/.venv/bin/uaeg" version 2>/dev/null | awk '{print $2}' || true)"
    fi
    if [[ -z "$v" ]] && [[ -f "$INSTALL_DIR/pyproject.toml" ]]; then
      v="$(sed -n 's/^version[[:space:]]*=[[:space:]]*"\(.*\)"/\1/p' "$INSTALL_DIR/pyproject.toml" | head -1)"
    fi
    if [[ -n "$v" ]]; then
      CUR_VERSION="$v"
    fi
  fi
  return 0
}

# ----------------------------------------------------------------------
# State reader: consistent, secret-free snapshot of data + config
# (writes JSON to stdout; never prints verifiers or password hashes)
# ----------------------------------------------------------------------
read_state() {  # $1 = output file
  python3 - "$DATA_DIR/uaeg.db" "$CONFIG_FILE" "$DATA_DIR/dashboard-pass.json" > "$1" <<'PY'
import hashlib, json, os, sqlite3, sys
from pathlib import Path

db_path, cfg_path, pass_path = sys.argv[1:4]
state = {
    "db_exists": os.path.exists(db_path),
    "quick_check": None, "schema_version": None,
    "keys": [], "counts": None,
    "config_exists": os.path.exists(cfg_path),
    "config_sha256": None, "effective": None,
    "password_configured": os.path.exists(pass_path),
}
if state["db_exists"]:
    try:
        # S24 (audit 2026-12-12): Path.as_uri() escapes '?'/'#' in the data
        # dir path (the previous f-string broke sqlite URI parsing on
        # custom --data-dir values containing those characters).
        con = sqlite3.connect(Path(db_path).as_uri() + "?mode=ro", uri=True)
        try:
            state["quick_check"] = str(con.execute("PRAGMA quick_check").fetchone()[0])
        except sqlite3.DatabaseError as exc:
            state["quick_check"] = f"failed: {exc}"
        try:
            row = con.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()
            state["schema_version"] = int(row[0]) if row else None
        except sqlite3.DatabaseError:
            pass
        try:
            state["keys"] = [
                {"key_id": r[0], "name": r[1], "prefix": r[2], "status": r[3]}
                for r in con.execute(
                    "SELECT key_id, name, prefix, status FROM keys ORDER BY key_id")
            ]
        except sqlite3.DatabaseError:
            pass
        counts = {}
        for t in ("keys", "jobs", "sessions", "exec_logs"):
            try:
                counts[t] = int(con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            except sqlite3.DatabaseError:
                counts[t] = None
        state["counts"] = counts
        con.close()
    except sqlite3.DatabaseError as exc:
        state["quick_check"] = f"failed: {exc}"
if state["config_exists"]:
    try:
        raw = open(cfg_path, encoding="utf-8").read()
        state["config_sha256"] = hashlib.sha256(raw.encode()).hexdigest()
        cfg = json.loads(raw)
        # absent key == application default (mirrors src/uaeg/config.py):
        # "effective configuration" must not false-positive when a version
        # adds an explicit default for a key an older config file lacks
        mcp = cfg.get("mcp") if isinstance(cfg.get("mcp"), dict) else {}
        dash = cfg.get("dashboard") if isinstance(cfg.get("dashboard"), dict) else {}
        tls = cfg.get("tls") if isinstance(cfg.get("tls"), dict) else {}
        state["effective"] = {
            "mcp_port": mcp.get("port", 3902),
            "dash_port": dash.get("port", 3903),
            "dash_bind": dash.get("bind", "127.0.0.1"),
            "dash_tls": dash.get("tls", False),
            "allow_public": dash.get("allow_public", False),
            "tls_mode": tls.get("mode", "self-signed"),
            "public_host": cfg.get("public_host"),
        }
    except (OSError, ValueError) as exc:
        state["config_error"] = str(exc)
print(json.dumps(state, indent=2, sort_keys=True))
PY
}

state_field() {  # $1 = state json file, $2 = python expression over 's'
  python3 - "$1" "$2" <<'PY' 2>/dev/null || echo ""
import json, re, sys
s = json.load(open(sys.argv[1]))
expr = sys.argv[2]
# N-11 (final audit 2026-12-13): this used to eval() the expression -
# safe with today's literal call sites, but any future caller passing
# config- or network-derived text would hand it root code execution.
# Only two fixed shapes are accepted; anything else resolves to the
# empty string (fail closed).
if re.fullmatch(r"s(\['[A-Za-z0-9_]+'\])+", expr):
    cur = s
    for k in expr[1:].split("']['"):
        k = k.strip("[]'")
        if not isinstance(cur, dict) or k not in cur:
            print("")
            break
        cur = cur[k]
    else:
        print(cur)
elif re.fullmatch(
    r"len\(\[k for k in s\['keys'\] if k\['status'\]=='[a-z]+'\]\)", expr
):
    status = re.search(r"'([a-z]+)'\]\)$", expr).group(1)
    print(len([k for k in s.get("keys", []) if k.get("status") == status]))
else:
    print("")
PY
}

# ----------------------------------------------------------------------
# Backup / restore (contract U-3, U-5, U-6)
# ----------------------------------------------------------------------
safe_rm() {
  case "$1" in
    ""|"/") die "refusing to remove dangerous path: '$1'" ;;
    /*) ;;   # normal absolute path
    *)  die "refusing to remove relative path: '$1' (must be absolute)" ;;
  esac
  rm -rf "$1"
}

make_backups() {
  BACKUP_ROOT="${BACKUPS_DIR:-/var/backups/uaeg}"
  mkdir -p "$BACKUP_ROOT"
  chmod 0700 "$BACKUP_ROOT"
}

create_backup() {  # requires: make_backups, TS
  BACKUP_DIR="$BACKUP_ROOT/upgrade-$TS"
  local n=0
  while [[ -e "$BACKUP_DIR" ]]; do
    n=$((n + 1))
    BACKUP_DIR="$BACKUP_ROOT/upgrade-$TS-$n"
  done
  mkdir -p "$BACKUP_DIR"
  chmod 0700 "$BACKUP_DIR"

  say "pre-upgrade backup (rollback safety): $BACKUP_DIR"

  # 1) consistent SQLite snapshot via the online backup API (service may
  #    keep running; the snapshot is transactionally consistent)
  mkdir -p "$BACKUP_DIR/data"
  if [[ -f "$DATA_DIR/uaeg.db" ]]; then
    python3 - "$DATA_DIR/uaeg.db" "$BACKUP_DIR/data/uaeg.db" <<'PY' \
      || die "database backup failed - upgrade aborted, NOTHING was changed"
import sqlite3, sys
from pathlib import Path
src = sqlite3.connect(Path(sys.argv[1]).as_uri() + "?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
src.close()
dst.close()
PY
  fi

  # 2) everything else in the data dir (jobs, sessions, tls, password hash);
  #    top-level entries only (cp -a recurses into dirs).
  #    The live db + its wal/shm are skipped (the snapshot above replaces them).
  if [[ -d "$DATA_DIR" ]]; then
    ( cd "$DATA_DIR" && find . -mindepth 1 -maxdepth 1 \
        ! -name uaeg.db ! -name uaeg.db-wal ! -name uaeg.db-shm \
        -exec cp -a --target-directory "$BACKUP_DIR/data/" {} + ) \
      || die "data dir backup failed - upgrade aborted, NOTHING was changed"
  fi

  # 3) configuration
  if [[ -d "$CONFIG_DIR" ]]; then
    cp -a "$CONFIG_DIR" "$BACKUP_DIR/config" \
      || die "configuration backup failed - upgrade aborted, NOTHING was changed"
  fi

  # 4) the application itself (source + venv) for full rollback
  if [[ -d "$INSTALL_DIR" ]]; then
    cp -a "$INSTALL_DIR" "$BACKUP_DIR/app" \
      || die "application backup failed - upgrade aborted, NOTHING was changed"
  fi

  # P2-6 (enterprise re-audit 2026-12-13): completeness marker. A SIGKILL
  # or power loss mid-cp leaves a PARTIAL backup dir that is byte-for-byte
  # indistinguishable from a valid one; latest_backup_dir (newest by name)
  # would later select it for --rollback and copy partial data over the
  # live GOOD state. install.sh fixed exactly this class with its own
  # .backup-complete marker (audit F-04); the updater backup never got the
  # same fix. Every consumer now ignores (and prune cleans up) dirs
  # without the marker - an interrupted backup can never be restored.
  touch "$BACKUP_DIR/.backup-complete" \
    || die "backup marker could not be written - upgrade aborted, NOTHING was changed"

  BACKUP_MADE=1
}

restore_item() {  # $1 = backup source, $2 = live destination; 0 = restored
  # S2 (audit 2026-12-12): the previous restore path did
  #   rm -rf $DEST && cp -a $SRC $DEST
  # A failed copy (ENOSPC - exactly the condition upgrades are prone to),
  # a SIGKILL or a power loss between the rm and the completed cp left
  # the live keys/TLS/password data GONE with the only copy in the backup.
  # Rename-aside instead: the destination is moved atomically out of the
  # way, the copy happens, and the aside copy is only removed after the
  # copy succeeded. On failure the pre-restore state is moved back.
  local bsrc="$1" dest="$2" aside=""
  [[ -d "$bsrc" ]] || return 0
  if [[ -e "$dest" ]]; then
    aside="${dest}.restore-aside.$$"
    if ! mv "$dest" "$aside" 2>/dev/null; then
      warn "could not move the existing $dest aside - leaving it in place"
      return 1
    fi
  fi
  if cp -a "$bsrc" "$dest"; then
    if [[ -n "$aside" ]]; then
      safe_rm "$aside"
    fi
    return 0
  fi
  warn "restoring $bsrc into $dest FAILED"
  safe_rm "$dest"
  if [[ -n "$aside" ]]; then
    if mv "$aside" "$dest"; then
      warn "the pre-restore $dest was preserved (recovered)"
    else
      warn "CRITICAL: could not move $aside back to $dest - recover manually from: $aside"
    fi
  fi
  return 1
}

restore_backup() {  # $1 = backup dir; restores data + config (+ app if present)
  local b="$1"
  [[ -n "$b" && -d "$b" ]] || die "backup not found: $b"

  say "restoring the pre-upgrade state from: $b"
  svc_stop
  # N-3 (final audit 2026-12-13): svc_stop deliberately swallows failures,
  # but the restore must not swap the data directory under a daemon that
  # is somehow still running (rare stop failure/hang): its post-swap
  # writes would land in the replaced tree and vanish on the next
  # restart. install.sh dies hard on an unstoppable service before
  # replacing files - the restore path now agrees (fail closed).
  if [[ $NO_SERVICE -eq 0 ]] && svc_active; then
    die "rollback ABORTED before touching any file: the service could not
be stopped ($SERVICE_NAME still active). A running daemon would keep
writing to the data being restored. Stop it manually:
  $(svc_hint stop)
then re-run the rollback. Nothing was modified yet."
  fi
  local data_ok=0 config_ok=0

  if [[ -d "$b/app" ]]; then
    if restore_item "$b/app" "$INSTALL_DIR"; then
      say "application restored"
    else
      warn "could not restore the application from $b/app - restore manually"
    fi
  else
    warn "no application backup stored in this backup (data+config only)"
  fi

  if [[ -d "$b/data" ]]; then
    if restore_item "$b/data" "$DATA_DIR"; then
      data_ok=1
      say "data restored ($DATA_DIR - keys, TLS material, password)"
    else
      warn "could not restore data from $b/data - recover from the
restore-aside copy if one was left behind, or from $b/data (do NOT start
the service until the data dir is complete)"
    fi
  else
    # No data backup was stored (empty data dir at upgrade time): nothing
    # to restore is fine - an empty data dir is the valid pre-state.
    data_ok=1
  fi

  if [[ -d "$b/config" ]]; then
    mkdir -p "$CONFIG_DIR"
    if cp -a "$b/config/." "$CONFIG_DIR/"; then
      config_ok=1
      say "configuration restored"
    else
      warn "could not restore the configuration from $b/config"
    fi
  else
    config_ok=1
  fi

  # P2 (audit 2026-12-13, F-06): NEVER restart the service when the data
  # restore failed - the old app would come up against a missing/partial
  # data dir and (CREATE TABLE IF NOT EXISTS) overwrite recovery evidence
  # with a fresh empty database. The warning above already told the
  # operator not to start the service; now the code agrees with it.
  if [[ $data_ok -eq 1 ]]; then
    svc_restart
    if [[ $config_ok -eq 0 ]]; then
      warn "the service was restarted but the CONFIGURATION could not be"
      warn "restored - fix $CONFIG_DIR manually (backup: $b/config)"
    fi
  else
    # N-18 (final audit 2026-12-13): return a failure instead of die() - a
    # die() here ran from the EXIT trap and bypassed the documented
    # rc=2 remap for rolled-back upgrades (exit 1 instead).
    warn "rollback incomplete: the DATA directory could not be restored."
    warn "The service was left STOPPED so no fresh empty database is created."
    warn "Recover manually from: $b/data (or the .restore-aside copy), then run:"
    warn "  $(svc_hint start)"
    warn "Recovery docs: docs/TROUBLESHOOTING.md"
    return 1
  fi
}

prune_backups() {  # keep the newest $KEEP_BACKUPS upgrade dirs (always >= 1:
                   # retention must never remove the only recovery point)
  local keep="$KEEP_BACKUPS"
  [[ "$keep" =~ ^[0-9]+$ ]] || keep=5
  [[ "$keep" -ge 1 ]] || keep=1
  # P2-6: markerless dirs are the debris of interrupted backups - they can
  # never be restored, so remove them first (they must not count against
  # the keep budget either).
  local junk
  while IFS= read -r junk; do
    [[ -n "$junk" ]] || continue
    warn "retention: removing INCOMPLETE backup $junk (no .backup-complete marker)"
    safe_rm "$junk"
  done < <(find "$BACKUP_ROOT" -maxdepth 1 -name 'upgrade-*' -type d 2>/dev/null \
             ! -exec test -f '{}/.backup-complete' \;)
  local old
  while IFS= read -r old; do
    warn "retention: removing old backup $old (keep=$keep)"
    safe_rm "$old"
  done < <(find "$BACKUP_ROOT" -maxdepth 1 -name 'upgrade-*' -type d 2>/dev/null | LC_ALL=C sort -r | tail -n +$((keep + 1)))
  # S7 (audit 2026-12-12): the full app/ copy is retained ONLY in the
  # NEWEST backup (a matched app+data+config pair for `--rollback`);
  # older backups are data+config only - keeping app/ in every backup
  # multiplied disk usage for no additional safety (an app is always
  # re-installable from its immutable release tag).
  local newest d
  newest="$(latest_backup_dir)"
  while IFS= read -r d; do
    [[ -n "$d" ]] || continue
    [[ "$d" == "$newest" ]] && continue
    if [[ -d "$d/app" ]]; then
      safe_rm "$d/app"
      if [[ -f "$d/RECORD.json" ]]; then
        record_set "$d/RECORD.json" "app_backup_retained=false" 2>/dev/null || true
      fi
    fi
  done < <(find "$BACKUP_ROOT" -maxdepth 1 -name 'upgrade-*' -type d 2>/dev/null)
}

# ----------------------------------------------------------------------
# RECORD.json helpers (never contains secrets: no verifiers, no hashes)
# ----------------------------------------------------------------------
record_set() {  # $1 = file, remaining: key=value pairs
  local f="$1"; shift
  python3 - "$f" "$@" <<'PY'
import json, os, sys
path, pairs = sys.argv[1], sys.argv[2:]
rec = {}
if os.path.exists(path):
    try:
        rec = json.load(open(path, encoding="utf-8"))
    except ValueError:
        rec = {}
for p in pairs:
    k, _, v = p.partition("=")
    if v == "true":
        v = True
    elif v == "false":
        v = False
    elif v.lstrip("-").isdigit():
        v = int(v)
    rec[k] = v
with open(path, "w", encoding="utf-8") as fh:
    json.dump(rec, fh, indent=2, sort_keys=True)
    fh.write("\n")
PY
}

record_event() {  # $1 = file, $2 = event text
  python3 - "$1" "$2" <<'PY'
import json, os, sys
path, text = sys.argv[1], sys.argv[2]
rec = {}
if os.path.exists(path):
    try:
        rec = json.load(open(path, encoding="utf-8"))
    except ValueError:
        rec = {}
rec.setdefault("events", []).append(text)
with open(path, "w", encoding="utf-8") as fh:
    json.dump(rec, fh, indent=2, sort_keys=True)
    fh.write("\n")
PY
}

latest_backup_dir() {
  # P2-6: only COMPLETE backups (marker present) are selectable; a
  # partial dir from an interrupted create_backup is never a restore
  # source - restoring it would destroy the newer live state.
  local d
  while IFS= read -r d; do
    [[ -n "$d" ]] || continue
    if [[ -f "$d/.backup-complete" ]]; then
      printf '%s\n' "$d"
      return 0
    fi
  done < <(find "$BACKUP_ROOT" -maxdepth 1 -name 'upgrade-*' -type d 2>/dev/null | LC_ALL=C sort -r)
  return 0
}

# ----------------------------------------------------------------------
# Version helpers
# ----------------------------------------------------------------------
# ver_gt — true when $1 > $2 (X.Y.Z semver-ish); equal is NOT greater.
#
# Portable pure-bash implementation (audit 2026-12-12, S8): `sort -V` is a
# GNU coreutils extension; BusyBox `sort` (Alpine) does not implement -V,
# and a failing `sort -V` silently DISABLES the downgrade guard exactly
# where it matters. This variant is prerelease-aware
# (1.0.0rc1 < 1.0.0, mirroring semver instead of GNU sort -V).
ver_gt() {
  [[ "$1" != "$2" ]] || return 1
  local a="$1" b="$2"
  # Fall back to a plain string compare for anything that is not
  # X.Y.Z[sep]extra - never silently report "not greater" for garbage.
  if [[ ! ( "$a" =~ ^[0-9]+\.[0-9]+\.[0-9]+([A-Za-z.~-]|$) ) \
     || ! ( "$b" =~ ^[0-9]+\.[0-9]+\.[0-9]+([A-Za-z.~-]|$) ) ]]; then
    [[ "$a" > "$b" ]]
    return
  fi
  local amaj amin apat apre bmaj bmin bpat bpre
  [[ "$a" =~ ^([0-9]+)\.([0-9]+)\.([0-9]+)([A-Za-z.~-].*)?$ ]]
  amaj="${BASH_REMATCH[1]}"; amin="${BASH_REMATCH[2]}"; apat="${BASH_REMATCH[3]}"; apre="${BASH_REMATCH[4]}"
  [[ "$b" =~ ^([0-9]+)\.([0-9]+)\.([0-9]+)([A-Za-z.~-].*)?$ ]]
  bmaj="${BASH_REMATCH[1]}"; bmin="${BASH_REMATCH[2]}"; bpat="${BASH_REMATCH[3]}"; bpre="${BASH_REMATCH[4]}"
  if [[ "$amaj" != "$bmaj" ]]; then (( amaj > bmaj )); return; fi
  if [[ "$amin" != "$bmin" ]]; then (( amin > bmin )); return; fi
  if [[ "$apat" != "$bpat" ]]; then (( apat > bpat )); return; fi
  # same release numbers: a prerelease sorts BELOW the plain release
  if [[ -z "$apre" && -n "$bpre" ]]; then return 0; fi
  if [[ -n "$apre" && -z "$bpre" ]]; then return 1; fi
  [[ -n "$apre" && "$apre" > "$bpre" ]]
}

# latest_version_tag: read vX.Y.Z tags on stdin, print the highest one
# (portable `sort -V | tail -1` replacement, S8).
latest_version_tag() {
  local best="" t
  while IFS= read -r t; do
    [[ -n "$t" ]] || continue
    if [[ -z "$best" ]] || ver_gt "${t#v}" "${best#v}"; then best="$t"; fi
  done
  [[ -n "$best" ]] && printf '%s\n' "$best"
  return 0
}

pyproject_version() {  # $1 = source dir
  sed -n 's/^version[[:space:]]*=[[:space:]]*"\(.*\)"/\1/p' "$1/pyproject.toml" 2>/dev/null | head -1
}

# ----------------------------------------------------------------------
# Install/upgrade lock (S11, audit 2026-12-12): two concurrent mutating
# operations (operator SSH + an agent-initiated upgrade, cron, ...) would
# interleave backups and fight over the venv. install.sh inherits the
# lock via UAEG_UPGRADE_LOCK_HELD=1 and skips re-locking (no deadlock).
# ----------------------------------------------------------------------
UPGRADE_LOCK_FILE="${UAEG_UPGRADE_LOCK:-/var/lock/uaeg-upgrade.lock}"
acquire_upgrade_lock() {
  command -v flock >/dev/null 2>&1 || return 0   # best-effort (busybox has flock)
  local lockdir
  lockdir="$(dirname "$UPGRADE_LOCK_FILE")"
  if ! mkdir -p "$lockdir" 2>/dev/null; then UPGRADE_LOCK_FILE="/tmp/uaeg-upgrade.lock"; fi
  # NOTE: the 2>/dev/null must be scoped to the GROUP. A bare
  # `exec 9>file 2>/dev/null` would redirect fd 2 to /dev/null
  # PERMANENTLY (exec redirections persist) - swallowing every later
  # stderr message including the interactive confirmation prompts.
  if ! { exec 9>"$UPGRADE_LOCK_FILE"; } 2>/dev/null; then return 0; fi
  if ! flock -n 9; then
    die "another UAEG install/upgrade is already running (lock: $UPGRADE_LOCK_FILE).
If you are certain that none is, remove the lock file and retry."
  fi
  say "acquired the install/upgrade lock ($UPGRADE_LOCK_FILE)"
}

# ----------------------------------------------------------------------
# Target source resolution (contract U-1, U-2) — CONTRACT v2/v3:
# the release source is ALWAYS fetched into an isolated staging clone.
# The operator's git working tree is never read for content and never
# mutated (v0.3.1 incident fix; see report/ROOT_CAUSE_ANALYSIS.md).
# ----------------------------------------------------------------------
resolve_repo_url() {
  # precedence: --repo flag > bootstrap-provided source > operator clone's
  # origin > public default. The URL actually used is always printed and
  # recorded.
  if [[ $REPO_GIVEN -eq 1 ]]; then
    REPO_URL="$OPT_REPO"
  elif [[ -d "$SCRIPT_DIR/.git" ]]; then
    local u=""
    u="$(git -C "$SCRIPT_DIR" remote get-url origin 2>/dev/null || true)" || true
    if [[ -n "$u" ]]; then
      REPO_URL="$u"
    else
      REPO_URL="$OPT_REPO"
    fi
  else
    REPO_URL="$OPT_REPO"
  fi
}

resolve_target_ref() {
  resolve_repo_url
  if [[ -n "$OPT_SOURCE" ]]; then return 0; fi   # --source decides the target, no ref needed
  # S5 (audit 2026-12-12): explicit operator flags WIN over the bootstrap
  # environment. Previously `upgrade.sh --main` was silently ignored (the
  # bootstrap had already resolved the LATEST RELEASE and exported
  # UAEG_RELEASE_TAG, which was honored before OPT_MAIN).
  if [[ -n "$OPT_VERSION" ]]; then
    TARGET_REF="v${OPT_VERSION#v}"
    return 0
  fi
  if [[ $OPT_MAIN -eq 1 ]]; then
    TARGET_REF="origin/main"
    return 0
  fi
  # Bootstrap-invoked: the target release was chosen and VERIFIED by the
  # bootstrap from the signed manifest - honor it exactly.
  if [[ $BOOTSTRAP_MODE -eq 1 && -n "${UAEG_RELEASE_TAG:-}" ]]; then
    TARGET_REF="${UAEG_RELEASE_TAG#v}"
    TARGET_REF="v$TARGET_REF"
    return 0
  fi
  # Latest tag straight from the REMOTE (network truth, read-only).
  # latest_version_tag is a portable replacement for `sort -V` (S8).
  TARGET_REF="$(timeout 30 git ls-remote --tags --refs "$REPO_URL" 'v*' 2>/dev/null \
                | awk -F/ '{print $NF}' | latest_version_tag || true)"
  if [[ -z "$TARGET_REF" && -d "$SCRIPT_DIR/.git" ]]; then
    # offline fallback: local tags may be stale - say so explicitly
    TARGET_REF="$(git -C "$SCRIPT_DIR" tag -l 'v[0-9]*' | latest_version_tag)"
    [[ -n "$TARGET_REF" ]] && warn "ls-remote failed - using the local tag (possibly stale): $TARGET_REF"
  fi
  if [[ -z "$TARGET_REF" ]]; then
    TARGET_REF="origin/main"
    warn "no release tag found - using origin/main"
  fi
}

tag_exists_on_remote() {  # is TARGET_REF present on $REPO_URL?
  local out="" rc=0
  out="$(timeout 30 git ls-remote --tags --refs "$REPO_URL" 2>/dev/null)" || rc=$?
  if [[ $rc -ne 0 ]]; then
    die "git ls-remote failed against $REPO_URL (offline? wrong remote?) - nothing was changed"
  fi
  printf '%s\n' "$out" | awk -v t="refs/tags/$TARGET_REF" '$2==t{f=1} END{exit !f}'
}

handle_stage_failure() {  # $1 = message, $2 = tolerance ("required"|"best-effort")
  if [[ -n "$TMP_CLONE" && -d "$TMP_CLONE" ]]; then rm -rf "$TMP_CLONE"; TMP_CLONE=""; fi
  if [[ "$2" == "best-effort" ]]; then
    warn "dry-run: $1"
    return 1
  fi
  die "$1"
}

materialize_source() {  # $1 = "required" | "best-effort" (dry-run tolerance)
  local tolerance="${1:-required}"
  resolve_repo_url

  if [[ -n "$OPT_SOURCE" ]]; then
    SOURCE_DIR="$OPT_SOURCE"
    [[ -f "$SOURCE_DIR/pyproject.toml" ]] \
      || die "--source invalid: pyproject.toml not found in $SOURCE_DIR"
    TARGET_REF="--source"
  else
    command -v git >/dev/null 2>&1 || die "git not found (required to fetch the release source)"

    TMP_CLONE="$(mktemp -d /tmp/uaeg-upgrade-src.XXXXXX)"   # mode 0700
    if [[ "$TARGET_REF" == "origin/main" ]]; then
      say "cloning the main branch from $REPO_URL into isolated staging"
      if ! git clone --quiet --depth 1 "$REPO_URL" "$TMP_CLONE/uaeg" 2>/dev/null; then
        handle_stage_failure "git clone failed from $REPO_URL (offline? wrong remote?) - nothing was changed" "$tolerance"
        return 1
      fi
    else
      # Verify the tag exists BEFORE cloning, so a missing tag is never
      # misreported as a clone/network failure (and vice versa).
      if ! tag_exists_on_remote; then
        handle_stage_failure "tag '$TARGET_REF' not found on remote $REPO_URL.
Available tags: git ls-remote --tags $REPO_URL" "$tolerance"
        return 1
      fi
      say "cloning tag $TARGET_REF from $REPO_URL into isolated staging"
      # depth 2: the two-commit release shape pins HEAD^ (the code commit
      # X behind the manifest-artifacts commit Y the tag points at) - a
      # depth-1 clone would leave the parent unavailable and the pin
      # unverifiable on real HTTPS remotes (local-path clones ignore depth,
      # which is why the contract suite alone did not catch this).
      if ! git clone --quiet --depth 2 --branch "$TARGET_REF" "$REPO_URL" "$TMP_CLONE/uaeg" 2>/dev/null; then
        handle_stage_failure "git clone of tag $TARGET_REF failed from $REPO_URL (offline? wrong remote?) - nothing was changed" "$tolerance"
        return 1
      fi
      # Prove the staging clone is EXACTLY at the requested tag's commit.
      local want="" got=""
      want="$(git -C "$TMP_CLONE/uaeg" rev-parse "refs/tags/${TARGET_REF}^{commit}" 2>/dev/null || true)"
      got="$(git -C "$TMP_CLONE/uaeg" rev-parse HEAD 2>/dev/null || true)"
      if [[ -z "$want" || "$want" != "$got" ]]; then
        handle_stage_failure "staging clone is not at tag $TARGET_REF's commit (HEAD=$got, tag=$want) - nothing was changed" "$tolerance"
        return 1
      fi
    fi
    SOURCE_DIR="$TMP_CLONE/uaeg"

    if [[ -d "$SCRIPT_DIR/.git" ]]; then
      say "operator clone at $SCRIPT_DIR NOT touched (remains as it was)"
    fi
  fi

  TARGET_VERSION="$(pyproject_version "$SOURCE_DIR")"
  [[ -n "$TARGET_VERSION" ]] || die "cannot read the target version from $SOURCE_DIR/pyproject.toml"
  TARGET_SHA="$(git -C "$SOURCE_DIR" rev-parse --short HEAD 2>/dev/null || echo n/a)"

  [[ -f "$SOURCE_DIR/install.sh" ]] || [[ -n "$OPT_INSTALLER" ]] \
    || die "install.sh not found in the source; use --installer PATH"
}

verify_staged_assets() {
  # P2 (audit 2026-12-13, F-02): the Ed25519-signed release manifest pins
  # the sha256 of install.sh and upgrade.sh. Verify the STAGED source
  # (the files that will run as root) against those pins before anything
  # is executed. The pin only applies when the manifest describes the
  # TARGET release: the upgrade cache also holds the manifest of the
  # PREVIOUS upgrade, which naturally does not pin the new files.
  local manifest="$UPDATER_MANIFEST"
  if [[ -z "$manifest" || ! -f "$manifest" ]]; then
    manifest="$UPGRADE_CACHE_DIR/last-manifest.json"
  fi
  if [[ -z "$manifest" || ! -f "$manifest" ]]; then
    say "source verification: no signed release manifest available for $TARGET_REF"
    say "(expected for --source, main-branch and testing flows) - pin not checked"
    return 0
  fi
  if [[ -n "$OPT_SOURCE" ]]; then
    say "source verification: --source is operator-local code - manifest pin skipped"
    return 0
  fi
  if [[ $OPT_MAIN -eq 1 ]]; then
    # The manifest signs a RELEASE commit; main is by definition past it, so
    # the pin could only ever fail with a false tampering message.
    warn "source verification: --main is UNSIGNED development code (explicit opt-in) - no release pin applies"
    return 0
  fi
  python3 - "$manifest" "$SOURCE_DIR" "$TARGET_VERSION" <<'PY' || die "source verification FAILED
The staged $TARGET_REF source does NOT match the signed release manifest.
The git tag may have been moved, the remote is not the official repository,
or the manifest belongs to a different release. NOTHING was changed."
import hashlib, json, sys
from pathlib import Path

manifest_path, source_dir, target_version = (
    Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
)
try:
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
except (OSError, ValueError) as exc:
    print(f"VERIFY_ERROR: cannot read manifest {manifest_path}: {exc}", file=sys.stderr)
    sys.exit(1)

# The pin only proves anything when the manifest describes THIS release.
if str(data.get("version", "")) != target_version:
    print(
        f"source verification: manifest is for v{data.get('version')}, "
        f"target is v{target_version} - pin does not apply, skipped"
    )
    sys.exit(0)

assets = data.get("assets") or {}
problems = []
for name in ("install.sh", "upgrade.sh"):
    pinned = assets.get(name) or {}
    want_sha = (pinned.get("sha256") or "").lower()
    staged = source_dir / name
    if not want_sha:
        # The manifest does not pin this file: nothing to verify (older
        # manifests pin only the updater itself).
        print(f"  (manifest has no sha256 pin for {name} - skipped)")
        continue
    if not staged.is_file():
        problems.append(f"{name} missing from the staged source")
        continue
    got = hashlib.sha256(staged.read_bytes()).hexdigest()
    if got != want_sha:
        problems.append(
            f"{name}: staged sha256 {got[:16]}... != manifest pin {want_sha[:16]}..."
        )
    else:
        print(f"  ok  {name} matches the signed manifest ({got[:16]}...)")

if problems:
    for p in problems:
        print(f"VERIFY_FAIL: {p}", file=sys.stderr)
    sys.exit(1)
print("source verification: staged install.sh/upgrade.sh match the signed release manifest")
PY
  # P1-1 (enterprise re-audit 2026-12-13): the signed manifest pins the
  # exact commit of the release. The staged clone's HEAD must equal it -
  # this covers the ENTIRE application source (src/uaeg/** that will run
  # as root), not only the two installer scripts hashed above. A moved
  # tag or a tampered tree cannot pass. Older manifests (pre-v1.1.0)
  # carry no source pin: warn and continue (documented compatibility).
  local pinned_sha=""
  pinned_sha="$(python3 - "$manifest" <<'PY' 2>/dev/null || true
import json, sys
try:
    m = json.load(open(sys.argv[1], encoding="utf-8"))
except (OSError, ValueError):
    raise SystemExit(0)
sha = ((m.get("source") or {}).get("git_sha") or "").strip()
if sha:
    print(sha)
PY
)"
  if [[ -n "$pinned_sha" ]]; then
    local staged_head="" staged_parent=""
    staged_head="$(git -C "$SOURCE_DIR" rev-parse HEAD 2>/dev/null || true)"
    if [[ -z "$staged_head" ]]; then
      die "staged source is not a git checkout but the manifest pins commit $pinned_sha - verification FAILED (nothing was changed)"
    fi
    # The release pipeline is TWO commits by design (P1-1, v1.1.4): commit X
    # carries the release code; the signed manifest built from X pins X, and
    # the manifest artifacts are then committed as X's CHILD (commit Y). The
    # tag points at Y, so the staged clone's HEAD is Y while the pin is X:
    # HEAD^ (the parent). A pin equal to either is the documented shape.
    staged_parent="$(git -C "$SOURCE_DIR" rev-parse HEAD^ 2>/dev/null || true)"
    if [[ "$staged_head" != "$pinned_sha" && "$staged_parent" != "$pinned_sha" ]]; then
      die "staged source HEAD ($staged_head) does NOT match the signed manifest pin ($pinned_sha).
The tag may have been moved or the remote tree tampered with - NOTHING was changed."
    fi
    # A matching sha alone is not enough (the same commit could later gain a
    # moved tag): prove the WORK TREE content equals the pinned commit's tree.
    # If it differs, the tag was moved onto an unrelated commit (or content
    # was rewritten) - refuse. This closes the moved-tag hole for BOTH the
    # one-commit and the two-commit release shapes.
    local pinned_ref="HEAD"
    if [[ "$staged_parent" == "$pinned_sha" ]]; then pinned_ref="HEAD^"; fi
    if ! git -C "$SOURCE_DIR" diff --quiet "$pinned_ref" HEAD -- . ':!release/manifests' 2>/dev/null; then
      die "staged source tree does NOT match the pinned commit's tree ($pinned_sha).
The tag may have been moved or the remote tree tampered with - NOTHING was changed."
    fi
    say "source verification: staged tree is the exact pinned commit ${pinned_sha:0:12} (+ manifest artifacts)"
  else
    say "source verification: manifest predates source pinning (no git_sha) - installer hashes only"
  fi
}

# ----------------------------------------------------------------------
# Post-upgrade verification (contract U-4)
# ----------------------------------------------------------------------
verify_upgrade() {  # $1 = before-state.json ; returns 0 when everything passes
  local before="$1" after="$BACKUP_DIR/after-state.json"

  # 1) the new version is actually installed and importable
  local new_version=""
  if [[ -x "$INSTALL_DIR/.venv/bin/uaeg" ]]; then
    new_version="$(UAEG_CONFIG="$CONFIG_FILE" UAEG_DATA_DIR="$DATA_DIR" \
      "$INSTALL_DIR/.venv/bin/uaeg" version 2>/dev/null | awk '{print $2}' || true)"
  fi
  if [[ "$new_version" == "$TARGET_VERSION" ]]; then
    say "verification: installed version = $new_version (matches the target)"
  else
    warn "verification: installed version '$new_version' != target '$TARGET_VERSION'"
    return 1
  fi

  # 2) service / process health
  read_state "$after"
  local mcp_port dash_port dash_tls
  mcp_port="$(state_field "$after" "s['effective']['mcp_port']")"
  dash_port="$(state_field "$after" "s['effective']['dash_port']")"
  dash_tls="$(state_field "$after" "s['effective']['dash_tls']")"

  if [[ $NO_SERVICE -eq 0 ]]; then
    if svc_active; then
      say "verification: service active ($INIT_SYSTEM)"
    else
      warn "verification: service NOT active"
      return 1
    fi
    # P1-3 (enterprise re-audit 2026-12-13): a bare '"ok"' answer proves
    # only that SOMETHING listens - after a failed restart it can be the
    # supervisor's leftover OLD process serving the previous code. The
    # health answer must also carry the TARGET version for the upgrade to
    # count as verified.
    local health_ver=""
    health_ver="$(curl -sk --max-time 3 "https://127.0.0.1:${mcp_port}/healthz" 2>/dev/null \
                  | python3 -c 'import json,sys; print(json.load(sys.stdin).get("version",""))' 2>/dev/null || true)"
    if [[ -n "$health_ver" && "$health_ver" == "$TARGET_VERSION" ]]; then
      say "verification: /healthz OK (port $mcp_port, version $health_ver)"
    elif [[ -n "$health_ver" ]]; then
      warn "verification: /healthz reports version $health_ver but the target is $TARGET_VERSION"
      warn "  (an OLD process is still serving - the new code never booted; rolling back)"
      return 1
    else
      warn "verification: /healthz not answering on port $mcp_port"
      return 1
    fi
  elif [[ $SKIP_SMOKE -eq 0 ]]; then
    # no service manager: prove the NEW code actually serves.
    local pre_ver=""
    pre_ver="$(curl -sk --max-time 2 "https://127.0.0.1:${mcp_port}/healthz" 2>/dev/null \
              | python3 -c 'import json,sys; print(json.load(sys.stdin).get("version",""))' 2>/dev/null || true)"
    if [[ -n "$pre_ver" && "$pre_ver" == "$TARGET_VERSION" ]]; then
      say "verification: the running instance already serves v$TARGET_VERSION"
    else
      if [[ -n "$pre_ver" ]]; then
        warn "verification: a listener answers but reports v$pre_ver (not the target $TARGET_VERSION)"
        warn "  - an operator-started OLD instance holds the port; the new code cannot be proven"
      fi
      say "verification: smoke test - briefly running the server (--no-service)"
      local smoke_log="$BACKUP_DIR/smoke-serve.log" smoke_pid=""
      UAEG_CONFIG="$CONFIG_FILE" UAEG_DATA_DIR="$DATA_DIR" \
        "$INSTALL_DIR/.venv/bin/uaeg" serve >"$smoke_log" 2>&1 &
      smoke_pid=$!
      local healthy=0 smoke_ver=""
      for _ in $(seq 1 25); do
        smoke_ver="$(curl -sk --max-time 2 "https://127.0.0.1:${mcp_port}/healthz" 2>/dev/null \
                    | python3 -c 'import json,sys; print(json.load(sys.stdin).get("version",""))' 2>/dev/null || true)"
        # N-1 (final audit 2026-12-13): a bare '"ok"' answer proves only that
        # SOMETHING listens. When an operator-started OLD instance still
        # holds the port, the smoke serve cannot bind and the OLD process
        # answers the probe - the upgrade would be declared verified
        # without the new code ever booting (the exact P1-3 class; the
        # systemd path was fixed, this --no-service path was not). The
        # answer must carry the TARGET version.
        if [[ -n "$smoke_ver" && "$smoke_ver" == "$TARGET_VERSION" ]]; then
          healthy=1; break
        fi
        sleep 1
      done
      kill "$smoke_pid" 2>/dev/null || true
      for _ in 1 2 3 4 5; do
        kill -0 "$smoke_pid" 2>/dev/null || break
        sleep 1
      done
      kill -9 "$smoke_pid" 2>/dev/null || true
      wait "$smoke_pid" 2>/dev/null || true
      if [[ $healthy -eq 1 ]]; then
        say "verification: smoke test /healthz OK (port $mcp_port, version $smoke_ver)"
      else
        warn "verification: smoke test FAILED (see $smoke_log)"
        return 1
      fi
    fi
  else
    warn "verification: smoke test skipped (--skip-smoke) - reduced health evidence"
  fi

  # 3) login page still enforced when a password is configured (soft check)
  if [[ "$(state_field "$after" "s['password_configured']")" == "True" ]]; then
    local scheme="http"; [[ "$dash_tls" == "True" ]] && scheme="https"
    # P2 (audit 2026-12-13, F-03): probe the dashboard's EFFECTIVE bind,
    # not a hardcoded 127.0.0.1 - a --dashboard-bind <lan-ip> installation
    # has no listener on loopback, so every upgrade "failed" this check
    # and was auto-rolled-back. Maps the wildcard binds to loopback and
    # brackets IPv6 literals like the installer's own probe does.
    local dash_bind
    dash_bind="$(state_field "$after" "s['effective']['dash_bind']")"
    case "$dash_bind" in
      ""|0.0.0.0) dash_bind="127.0.0.1" ;;
      "::")        dash_bind="[::1]" ;;
      *:*)         dash_bind="[${dash_bind}]" ;;   # IPv6 literal
    esac
    local code
    code="$(curl -sk -o /dev/null -w '%{http_code}' --max-time 3 "$scheme://${dash_bind}:${dash_port}/" 2>/dev/null || echo 000)"
    if [[ "$code" == "200" || "$code" == "302" ]]; then
      say "verification: the dashboard page answers ($code, ${scheme}://${dash_bind}:${dash_port})"
    else
      warn "verification: the dashboard page answers $code on ${scheme}://${dash_bind}:${dash_port} (expected 200/302)"
      return 1
    fi
  fi

  # 4) zero data loss: compare before/after states
  say "verification: zero-data-loss state comparison"
  python3 - "$before" "$after" <<'PY' || return 1
import json, sys

before, after = json.load(open(sys.argv[1])), json.load(open(sys.argv[2]))
failures = []

def check(name, cond, detail=""):
    if cond:
        print(f"  ok    {name}")
    else:
        failures.append(name)
        print(f"  FAIL  {name}  ({detail})")

b_keys = {(k["key_id"], k["status"]) for k in before.get("keys") or []}
a_keys = {(k["key_id"], k["status"]) for k in after.get("keys") or []}
# P3 (audit 2026-12-13, F-09): strict equality rolled back healthy upgrades
# whenever a key was created in the backup->stop window. What must NEVER
# happen is a key DISAPPEARING or changing status across the upgrade;
# additions are legitimate operator activity and only warn.
check("no agent key lost or altered",
      b_keys <= a_keys,
      f"before={sorted(b_keys)} after={sorted(a_keys)}")
if a_keys - b_keys:
    print(f"  note  {len(a_keys - b_keys)} key(s) created during the upgrade window (allowed)")

check("database integrity (quick_check)", after.get("quick_check") == "ok",
      f"result={after.get('quick_check')!r}")

bc, ac = before.get("counts") or {}, after.get("counts") or {}
check("key count not decreased",
      bc.get("keys") is None or (ac.get("keys") is not None and ac["keys"] >= bc["keys"]),
      f"before={bc.get('keys')} after={ac.get('keys')}")
# The new server applies its documented retention (20 000 audit rows, finalized
# jobs/sessions older than row_retention_days) while STARTING. Fewer history
# rows are therefore normal; treating them as data loss rolled back healthy
# upgrades on every busy installation. An unreadable table - or an emptied
# audit log, which retention never produces - is still a failure.
for t in ("jobs", "sessions", "exec_logs"):
    b, a = bc.get(t), ac.get(t)
    check(f"{t} table preserved",
          b is None or (a is not None and not (t == "exec_logs" and b > 0 and a == 0)),
          f"before={b} after={a}")
    if b is not None and a is not None and a < b:
        print(f"  note  {t}: {b} -> {a} rows (startup retention)")

b_eff, a_eff = before.get("effective") or {}, after.get("effective") or {}
for f in ("mcp_port", "dash_port", "dash_bind", "dash_tls", "allow_public",
          "tls_mode", "public_host"):
    check(f"config {f} unchanged", b_eff.get(f) == a_eff.get(f),
          f"before={b_eff.get(f)!r} after={a_eff.get(f)!r}")

if before.get("password_configured"):
    check("dashboard password still configured",
          after.get("password_configured") is True)

print()
if failures:
    print(f"VERIFICATION FAILED: {len(failures)} check(s) did not pass")
    sys.exit(1)
print("all zero-data-loss checks passed")
PY
  return 0
}

# ----------------------------------------------------------------------
# Rollback (contract U-5)
# ----------------------------------------------------------------------
perform_rollback() {
  [[ $ROLLED_BACK -eq 1 ]] && return 0
  ROLLED_BACK=1
  warn "UPGRADE FAILED - automatically restoring the entire pre-upgrade state"
  restore_backup "$BACKUP_DIR" || warn "(restore_backup reported failures - see above; the service was left stopped)"

  # prove the restored state actually works
  local check_json="$BACKUP_DIR/rollback-state.json"
  read_state "$check_json"
  local restored_ok=1
  if [[ -x "$INSTALL_DIR/.venv/bin/uaeg" ]]; then
    local v
    v="$(UAEG_CONFIG="$CONFIG_FILE" UAEG_DATA_DIR="$DATA_DIR" \
      "$INSTALL_DIR/.venv/bin/uaeg" version 2>/dev/null | awk '{print $2}' || true)"
    if [[ "$v" == "$CUR_VERSION" ]]; then
      say "rollback verified: application back at v$v"
    else
      warn "rollback: version reads '$v' (expected $CUR_VERSION)"
      restored_ok=0
    fi
  fi
  if [[ $NO_SERVICE -eq 0 ]]; then
    if svc_active; then
      say "rollback verified: service active again"
    else
      warn "rollback: service not active - start manually: $(svc_hint start)"
      restored_ok=0
    fi
  elif [[ $SKIP_SMOKE -eq 0 ]]; then
    # no systemd: prove the RESTORED app can actually serve
    local mcp_port_rb
    mcp_port_rb="$(state_field "$check_json" "s['effective']['mcp_port']")"
    if [[ "$mcp_port_rb" =~ ^[0-9]+$ ]]; then
      UAEG_CONFIG="$CONFIG_FILE" UAEG_DATA_DIR="$DATA_DIR" \
        "$INSTALL_DIR/.venv/bin/uaeg" serve >"$BACKUP_DIR/rollback-smoke.log" 2>&1 &
      local rsmoke_pid=$!
      local rhealthy=0 rsmoke_ver=""
      for _ in $(seq 1 20); do
        rsmoke_ver="$(curl -sk --max-time 2 "https://127.0.0.1:${mcp_port_rb}/healthz" 2>/dev/null \
                    | python3 -c 'import json,sys; print(json.load(sys.stdin).get("version",""))' 2>/dev/null || true)"
        # N-1 (final audit 2026-12-13): same version rule as the upgrade
        # smoke - the restored app must answer with the PRE-UPGRADE
        # version, not merely anything that says ok.
        if [[ -n "$rsmoke_ver" && "$rsmoke_ver" == "$CUR_VERSION" ]]; then
          rhealthy=1; break
        fi
        sleep 1
      done
      kill "$rsmoke_pid" 2>/dev/null || true
      for _ in 1 2 3 4 5; do kill -0 "$rsmoke_pid" 2>/dev/null || break; sleep 1; done
      kill -9 "$rsmoke_pid" 2>/dev/null || true
      wait "$rsmoke_pid" 2>/dev/null || true
      if [[ $rhealthy -eq 1 ]]; then
        say "rollback verified: the old application answers /healthz (version $rsmoke_ver)"
      else
        warn "rollback: the restored application does not answer /healthz (see $BACKUP_DIR/rollback-smoke.log)"
        restored_ok=0
      fi
    fi
  fi
  if [[ -f "$BACKUP_DIR/RECORD.json" ]]; then
    record_set "$BACKUP_DIR/RECORD.json" "result=rolled-back" \
      "reason=upgrade failed; pre-upgrade state restored automatically" \
      "rollback_verified=$( [[ $restored_ok -eq 1 ]] && echo true || echo false )"
  fi
  warn "the full backup remains stored at $BACKUP_DIR (evidence + manual recovery)"
}

on_exit() {
  local rc=$?
  # The rollback must run to completion: no second signal may cut it short,
  # and with the terminal/pipe gone (SSH dropped) its first message must not
  # kill it either - continue into a log file instead.
  trap - EXIT
  trap '' HUP INT TERM PIPE
  if [[ $BACKUP_MADE -eq 1 ]] && ! { { echo; } 2>/dev/null && echo >&2; }; then
    exec >>"$BACKUP_DIR/rollback.log" 2>&1 || true
  fi
  [[ -n "$TMP_CLONE" && -d "$TMP_CLONE" ]] && rm -rf "$TMP_CLONE"
  if [[ $rc -ne 0 && "$MODE" == "upgrade" && $BACKUP_MADE -eq 1 \
        && $ROLLED_BACK -eq 0 ]]; then
    perform_rollback
    rc=2
  fi
  exit "$rc"
}
trap on_exit EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 141' PIPE
trap 'exit 143' TERM

# ----------------------------------------------------------------------
# Post-success maintenance (contract v3): cache + system bootstrap refresh
# ----------------------------------------------------------------------
cache_updater() {
  # Cache the verified updater + manifest so later `--rollback` / `--check`
  # invocations work offline from the bootstrap (atomic replace, 0700).
  mkdir -p "$UPGRADE_CACHE_DIR" 2>/dev/null || { warn "cannot create the upgrade cache dir $UPGRADE_CACHE_DIR (non-fatal)"; return 0; }
  chmod 0700 "$UPGRADE_CACHE_DIR" 2>/dev/null || true
  if cp "$UPDATER_SELF" "$UPGRADE_CACHE_DIR/last-updater.sh.tmp" 2>/dev/null; then
    chmod 0700 "$UPGRADE_CACHE_DIR/last-updater.sh.tmp"
    mv -f "$UPGRADE_CACHE_DIR/last-updater.sh.tmp" "$UPGRADE_CACHE_DIR/last-updater.sh"
  else
    warn "could not cache the updater (non-fatal): offline --rollback may be unavailable"
  fi
  if [[ -n "$UPDATER_MANIFEST" && -f "$UPDATER_MANIFEST" ]]; then
    cp "$UPDATER_MANIFEST" "$UPGRADE_CACHE_DIR/last-manifest.json.tmp" 2>/dev/null \
      && mv -f "$UPGRADE_CACHE_DIR/last-manifest.json.tmp" "$UPGRADE_CACHE_DIR/last-manifest.json" || true
  fi
  return 0
}

refresh_system_bootstrap() {
  # Best-effort convenience: keep /usr/local/sbin/uaeg-upgrade in sync with
  # the RELEASE's bootstrap (the file the operator ran may live anywhere and
  # is NEVER touched). Operators can therefore also run `uaeg-upgrade`.
  local candidate="$SOURCE_DIR/upgrade.sh"
  [[ -f "$candidate" ]] || return 0
  if [[ -f "$SYSTEM_BOOTSTRAP" ]] && cmp -s "$candidate" "$SYSTEM_BOOTSTRAP"; then
    return 0
  fi
  if cp "$candidate" "$SYSTEM_BOOTSTRAP.tmp" 2>/dev/null; then
    chmod 0755 "$SYSTEM_BOOTSTRAP.tmp"
    mv -f "$SYSTEM_BOOTSTRAP.tmp" "$SYSTEM_BOOTSTRAP"
    say "system bootstrap refreshed: $SYSTEM_BOOTSTRAP (your own upgrade.sh file was NOT touched)"
  else
    warn "could not refresh $SYSTEM_BOOTSTRAP (non-fatal; your own upgrade.sh keeps working)"
  fi
  return 0
}

# ----------------------------------------------------------------------
# MODE: --check  (read-only status; contract U-11)
# ----------------------------------------------------------------------
run_check() {
  echo
  printf '\033[1mUAEG installation status\033[0m\n'
  echo "  installation   : $INSTALL_DIR $([[ $IS_INSTALLED -eq 1 ]] && echo '(detected)' || echo '(NOT detected)')"
  echo "  version        : $CUR_VERSION"
  echo "  data           : $DATA_DIR"
  echo "  configuration  : $CONFIG_FILE"
  echo "  service        : $([[ $NO_SERVICE -eq 1 ]] && echo 'no service manager (--no-service)' || echo "$SERVICE_NAME [$INIT_SYSTEM] ($(svc_active && echo active || echo inactive))")"
  if [[ $IS_INSTALLED -eq 1 ]]; then
    local st="$BACKUP_ROOT/.check-state.json"
    read_state "$st"
    echo "  database       : $(state_field "$st" "s['db_exists']")  quick_check=$(state_field "$st" "s['quick_check']")"
    echo "  keys           : active=$(state_field "$st" "len([k for k in s['keys'] if k['status']=='active'])")  revoked=$(state_field "$st" "len([k for k in s['keys'] if k['status']=='revoked'])")"
    echo "  dashboard      : bind=$(state_field "$st" "s['effective']['dash_bind']")  port=$(state_field "$st" "s['effective']['dash_port']")  tls=$(state_field "$st" "s['effective']['dash_tls']")"
    echo "  dashboard pw   : $(state_field "$st" "s['password_configured']")"
    rm -f "$st"
  fi

  echo
  printf '\033[1mUpgrade history\033[0m\n'
  local last
  last="$(latest_backup_dir)"
  if [[ -n "$last" && -f "$last/RECORD.json" ]]; then
    # S14 (audit 2026-12-12): pass the path as argv instead of interpolating
    # it into the python source (breaks on quotes; injection-shaped).
    local fin from to res
    read -r fin from to res < <(python3 - "$last/RECORD.json" <<'PY'
import json, sys
try:
    r = json.load(open(sys.argv[1], encoding="utf-8"))
    print(r.get("finished_at", "?"), r.get("from_version", "?"),
          r.get("to_version", "?"), r.get("result", "?"))
except Exception:
    print("?", "?", "?", "?")
PY
)
    echo "  latest         : $fin  $from -> $to  result=$res"
  else
    echo "  (no recorded upgrade history yet)"
  fi
  local nb
  nb="$(find "$BACKUP_ROOT" -maxdepth 1 -name 'upgrade-*' -type d 2>/dev/null | wc -l)"
  echo "  backups        : $nb (in $BACKUP_ROOT)"
  echo
  printf '\033[1mUpgrade target\033[0m\n'
  resolve_target_ref
  if [[ "$TARGET_REF" == origin/main ]]; then
    echo "  target         : origin/main (no release tags)"
  else
    echo "  target         : $TARGET_REF"
    if ver_gt "${TARGET_REF#v}" "$CUR_VERSION"; then
      echo "  status         : update available ($CUR_VERSION -> ${TARGET_REF#v})"
    elif [[ "${TARGET_REF#v}" == "$CUR_VERSION" ]]; then
      echo "  status         : already on the latest release"
    else
      echo "  status         : installed version is newer than the tag ($CUR_VERSION > ${TARGET_REF#v})"
    fi
  fi
  echo
  [[ $IS_INSTALLED -eq 1 ]] || exit 3
}

# ----------------------------------------------------------------------
# MODE: --rollback  (contract U-6)
# ----------------------------------------------------------------------
run_rollback() {
  [[ $IS_INSTALLED -eq 1 ]] || die "no UAEG installation detected - nothing to roll back"
  acquire_upgrade_lock   # mutating: a concurrent upgrade/rollback must not interleave
  local target="$ROLLBACK_TARGET"
  if [[ -z "$target" ]]; then
    target="$(latest_backup_dir)"
    [[ -n "$target" ]] || die "no COMPLETE upgrade backup found in $BACKUP_ROOT (interrupted backups without the .backup-complete marker are never restorable)"
  elif [[ ! -d "$target" ]]; then
    # allow a timestamp prefix or a bare dir name
    target="$BACKUP_ROOT/upgrade-${target#upgrade-}"
    [[ -d "$target" ]] || target="$(find "$BACKUP_ROOT" -maxdepth 1 -name "upgrade-*$(basename "$ROLLBACK_TARGET")*" -type d 2>/dev/null | LC_ALL=C sort -r | sed -n 1p)"
    [[ -n "$target" && -d "$target" ]] || die "backup not found for '$ROLLBACK_TARGET' (see: ls $BACKUP_ROOT)"
  fi
  # P2-6: an explicitly named (or latest-selected) backup must ALSO be
  # complete - this is the last line of defense against restoring a
  # partial copy over good live data. The AUTOMATIC rollback path
  # (perform_rollback) restores the backup the updater itself created in
  # the same run and never goes through run_rollback.
  if [[ ! -f "$target/.backup-complete" ]]; then
    die "backup '$target' is INCOMPLETE (no .backup-complete marker - an interrupted create_backup); refusing to restore it over live data"
  fi

  echo
  printf '\033[1mManual rollback\033[0m\n'
  echo "  backup   : $target"
  local bk_from="?" bk_to="?" bk_result="?"
  if [[ -f "$target/RECORD.json" ]]; then
    read -r bk_from bk_to bk_result < <(python3 - "$target/RECORD.json" <<'PY'
import json, sys
try:
    r = json.load(open(sys.argv[1], encoding="utf-8"))
    print(r.get("from_version", "?"), r.get("to_version", "?"), r.get("result", "?"))
except Exception:
    print("?", "?", "?")
PY
)
    echo "  from     : $bk_from -> $bk_to  result=$bk_result"
  fi
  echo "  app      : $([[ -d "$target/app" ]] && echo 'restored too' || echo 'NOT stored (data+config only)')"
  if [[ ! -d "$target/app" && -f "$target/RECORD.json" ]]; then
    # honest recovery path: the app itself is re-installable from the
    # immutable release tag recorded in this backup (contract U-6/U-7)
    local from_v=""
    from_v="$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('from_version','?'))" \
               "$target/RECORD.json" 2>/dev/null || true)"
    if [[ -n "$from_v" && "$from_v" != "?" ]]; then
      echo "             (app recovery: install.sh from the immutable tag v$from_v,"
      echo "              then --rollback for data+config from this backup)"
    fi
  fi
  echo
  warn "rollback replaces data & configuration with the PRE-UPGRADE state."
  warn "changes made AFTER that backup (new keys, new jobs) will be lost."
  if [[ $ASSUME_YES -ne 1 ]]; then
    local crc=0
    confirm_ask "Continue with the rollback? [y/N] " || crc=$?
    if [[ $crc -eq 1 ]]; then
      die "aborted"
    fi
    if [[ $crc -ne 0 ]]; then
      die "no confirmation was received: stdin is not a terminal, there is no
controlling terminal (/dev/tty), and no answer was piped in. Run the
rollback from an interactive terminal, or pass --yes. Nothing was changed."
    fi
  fi

  restore_backup "$target"
  if [[ -f "$target/RECORD.json" ]]; then
    record_event "$target/RECORD.json" \
      "manual-rollback at $(date -u +%Y-%m-%dT%H:%M:%SZ)" \
      || warn "could not record the manual-rollback event in RECORD.json"
  fi

  # S7 (audit 2026-12-12): post-restore verification - the manual rollback
  # path previously performed NO verification at all (in contrast to the
  # automatic rollback), and warn about the app/data version skew when the
  # backup stores no app copy (data restored under a NEWER application).
  local restored_ok=1 check_json="$target/rollback-state.json"
  read_state "$check_json"
  if [[ -x "$INSTALL_DIR/.venv/bin/uaeg" ]]; then
    local v_after
    v_after="$(UAEG_CONFIG="$CONFIG_FILE" UAEG_DATA_DIR="$DATA_DIR" \
      "$INSTALL_DIR/.venv/bin/uaeg" version 2>/dev/null | awk '{print $2}' || true)"
    echo "  app      : v${v_after:-unknown}"
    if [[ "$bk_from" != "?" && -n "$v_after" && "$v_after" != "$bk_from" ]]; then
      warn "version skew: the backup holds the data of v$bk_from but the
installed application is v$v_after. Prefer restoring a backup that includes
its app copy (the newest backup always does since v1.1.0), or re-install
v$bk_from from its immutable tag first and re-run --rollback."
      restored_ok=0
    fi
  fi
  if [[ "$(state_field "$check_json" "s['quick_check']")" != "ok" ]]; then
    warn "restored database quick_check: $(state_field "$check_json" "s['quick_check']")"
    restored_ok=0
  fi
  if [[ $NO_SERVICE -eq 0 ]]; then
    if svc_active; then
      say "rollback verified: service active again"
    else
      warn "rollback: service not active - start manually: $(svc_hint start)"
      restored_ok=0
    fi
  fi
  [[ $restored_ok -eq 1 ]] && say "rollback complete and verified."
  echo
  echo "  service : $(svc_hint status)"
  echo "  keys    : sudo uaeg keys list"
  echo
}

# ----------------------------------------------------------------------
# MODE: upgrade / dry-run (contract U-1 .. U-12)
# ----------------------------------------------------------------------
run_upgrade() {
  # ---- guards --------------------------------------------------------
  if [[ $IS_INSTALLED -eq 0 ]]; then
    die "no UAEG installation detected in $INSTALL_DIR.
upgrade.sh is for UPGRADING an existing installation only.
New install: download install.sh from the release page and run:
  sudo bash install.sh --domain <your-domain>" 3
  fi

  # public dashboard without a password must never pass through an upgrade
  local pre="$BACKUP_ROOT/.pre-state.json"
  read_state "$pre"
  local bind allow_pub pw
  bind="$(state_field "$pre" "s['effective']['dash_bind']")"
  allow_pub="$(state_field "$pre" "s['effective']['allow_public']")"
  pw="$(state_field "$pre" "s['password_configured']")"
  if [[ "$bind" == "0.0.0.0" || "$bind" == "::" || "$allow_pub" == "True" ]]; then
    if [[ "$pw" != "True" ]]; then
      rm -f "$pre"
      die "the dashboard is publicly bound ($bind) but no password is configured.
For safety the upgrade is refused. First run:  sudo uaeg pass  (interactive)
then re-run upgrade.sh. The dashboard password is independent of the MCP agent keys."
    fi
  fi

  # ---- resolve target --------------------------------------------------
  resolve_target_ref
  if [[ "$MODE" == "dry-run" ]]; then
    # Stage the target source too (isolated, read-only for the operator), so
    # the plan shows the REAL target version + commit - without changing
    # anything. If the source cannot be fetched (e.g. offline), degrade to a
    # plan without the version instead of failing the dry-run.
    if ! materialize_source best-effort; then
      TARGET_VERSION="${UAEG_TARGET_VERSION:-(unreadable)}"
      TARGET_SHA="n/a"
    fi
    echo
    printf '\033[1mUPGRADE PLAN (dry-run - no changes)\033[0m\n'
    echo "  installation   : $INSTALL_DIR (v$CUR_VERSION)"
    echo "  target         : v$TARGET_VERSION ($TARGET_REF, commit $TARGET_SHA)"
    if [[ -n "$OPT_SOURCE" ]]; then
      echo "  source         : $OPT_SOURCE (local, --source)"
    else
      echo "  source         : $REPO_URL (isolated staging; the operator clone is not touched)"
    fi
    echo "  data           : $DATA_DIR"
    echo "  configuration  : $CONFIG_FILE (preserved as-is - not modified)"
    echo "  backup         : $BACKUP_ROOT/upgrade-<ts> (consistent DB + config + app)"
    echo "  service        : $([[ $NO_SERVICE -eq 1 ]] && echo 'no systemd' || echo "controlled restart of $SERVICE_NAME (downtime ~15-60 s)")"
    echo
    echo "run without --dry-run to execute."
    rm -f "$pre"
    return 0
  fi

  materialize_source required

  # P2 (audit 2026-12-13, F-02): close the supply-chain loop. The signed
  # manifest pins the sha256 of install.sh and upgrade.sh, but the updater
  # then executed whatever the git tag staged WITHOUT comparing it to the
  # manifest - the authenticity of the code installed as root rested solely
  # on TLS to the git remote (and resolve_repo_url even prefers the
  # operator clone's origin, which may be a fork). Verify the staged files
  # against the signed manifest before anything is executed.
  verify_staged_assets

  # ---- version guards ---------------------------------------------------
  if ver_gt "$CUR_VERSION" "$TARGET_VERSION" && [[ $ALLOW_DOWNGRADE -eq 0 ]]; then
    die "target v$TARGET_VERSION is OLDER than the installed v$CUR_VERSION (downgrade).
If this is intentional: sudo bash upgrade.sh --version $TARGET_VERSION --allow-downgrade" 5
  fi
  if [[ "$CUR_VERSION" == "$TARGET_VERSION" ]]; then
    say "the target version equals the installed one (v$CUR_VERSION) - continuing as a re-install/repair"
  fi

  # ---- disk space guard (S10, audit 2026-12-12) --------------------------
  # One upgrade writes roughly: the updater backup (app+data+config) under
  # BACKUP_ROOT, install.sh's own application backup on INSTALL_DIR's
  # filesystem, the staged source clone under /tmp, and the rebuilt venv
  # contents. Check each filesystem that will carry a copy with a realistic
  # estimate (previously: 1.2x of the total, checked on the backup root only
  # - underestimating exactly the ENOSPC condition that turns restores into
  # data loss).
  local app_kb=0 data_kb=0
  [[ -d "$INSTALL_DIR" ]] && app_kb="$(du -sk "$INSTALL_DIR" 2>/dev/null | awk '{print $1}')"
  [[ -d "$DATA_DIR" ]] && data_kb="$(du -sk "$DATA_DIR" 2>/dev/null | awk '{print $1}')"
  # Requirements are summed per MOUNT POINT: on the usual single-partition
  # VPS every copy lands on the same disk, and checking each path on its own
  # let an upgrade start that could neither finish nor be restored.
  declare -A fs_need=()
  local mnt=""
  check_fs_kb() {  # $1 = path on the filesystem, $2 = required kb, $3 = label
    [[ -e "$1" ]] || return 0   # not created yet: nothing to check
    local avail
    mnt="$(df -Pk "$1" 2>/dev/null | awk 'NR==2{print $NF}')"
    fs_need["${mnt:-$1}"]=$(( ${fs_need["${mnt:-$1}"]:-0} + $2 ))
    set -- "$1" "${fs_need["${mnt:-$1}"]}" "$3"
    avail="$(df -Pk "$1" 2>/dev/null | awk 'NR==2{print $4}')"
    if [[ ! "$avail" =~ ^[0-9]+$ ]] || [[ "$avail" -lt "$2" ]]; then
      die "insufficient disk space on $3 ($1): need ~$(( $2 / 1024 )) MiB, available $(( ${avail:-0} / 1024 )) MiB"
    fi
  }
  check_fs_kb "$BACKUP_ROOT" "$(( app_kb + data_kb + 51200 ))" "the backup filesystem"
  check_fs_kb "$INSTALL_DIR" "$(( app_kb * 2 + 51200 ))" "the install filesystem"
  check_fs_kb "$DATA_DIR" "$data_kb" "the data filesystem (rollback copy)"
  check_fs_kb "${TMPDIR:-/tmp}" "102400" "the staging filesystem (/tmp)"

  # ---- concurrency lock (S11) ----------------------------------------
  acquire_upgrade_lock
  export UAEG_UPGRADE_LOCK_HELD=1

  # ---- interrupted-restore detection (S2 follow-up) ----------------------
  # A SIGKILL / power loss during restore_backup can leave a
  # <dir>.restore-aside.<pid> sibling holding the pre-restore copy.
  local leftover
  while IFS= read -r leftover; do
    warn "interrupted restore detected: $leftover"
    warn "verify its contents, then move it back manually or remove it"
  done < <(ls -d "$DATA_DIR".restore-aside.* "$INSTALL_DIR".restore-aside.* 2>/dev/null || true)

  # ---- plan + confirm -------------------------------------------------------
  local n_keys
  n_keys="$(state_field "$pre" "len(s['keys'])")"
  echo
  printf '\033[1mUPGRADE PLAN\033[0m\n'
  echo "  installation   : $INSTALL_DIR (v$CUR_VERSION)"
  echo "  target         : v$TARGET_VERSION ($TARGET_REF, commit $TARGET_SHA)"
  echo "  data           : $DATA_DIR ($n_keys agent keys)"
  echo "  configuration  : $CONFIG_FILE (preserved as-is - not modified)"
  echo "  backup         : $BACKUP_ROOT/upgrade-$TS (consistent DB + config + app)"
  echo "  service        : $([[ $NO_SERVICE -eq 1 ]] && echo 'no systemd' || echo "controlled restart of $SERVICE_NAME (downtime ~15-60 s)")"
  echo
  if [[ $ASSUME_YES -ne 1 ]]; then
    local crc=0
    confirm_ask "Continue with the upgrade to v$TARGET_VERSION? [y/N] " || crc=$?
    if [[ $crc -eq 1 ]]; then
      rm -f "$pre"
      die "cancelled by the operator"
    fi
    if [[ $crc -ne 0 ]]; then
      rm -f "$pre"
      die "no confirmation was received: stdin is not a terminal, there is no
controlling terminal (/dev/tty), and no answer was piped in - the operator's
answer could not be read (v0.3.4 misreported this as 'cancelled by the
operator'). Run the upgrade from an interactive terminal, or pass --yes for
an unattended upgrade. Nothing was changed."
    fi
  fi

  # ---- backup (U-3) ----------------------------------------------------------
  create_backup
  cp "$pre" "$BACKUP_DIR/before-state.json"
  rm -f "$pre"
  record_set "$BACKUP_DIR/RECORD.json" \
    "tool=uaeg-updater" "contract_version=3" "updater_interface=$UPDATER_INTERFACE" \
    "bootstrap_invoked=$( [[ $BOOTSTRAP_MODE -eq 1 ]] && echo true || echo false )" \
    "bootstrap_file=$BOOTSTRAP_FILE" \
    "mode=upgrade" \
    "started_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    "from_version=$CUR_VERSION" "to_version=$TARGET_VERSION" \
    "target_ref=$TARGET_REF" "target_git_sha=$TARGET_SHA" \
    "repo_url=$REPO_URL" \
    "source_dir=$SOURCE_DIR" "install_dir=$INSTALL_DIR" "data_dir=$DATA_DIR" \
    "config_file=$CONFIG_FILE" "service_name=$SERVICE_NAME" \
    "service_managed=$( [[ $NO_SERVICE -eq 0 ]] && echo true || echo false )" \
    "service_active_before=$(svc_active && echo true || echo false)" \
    "result=in-progress"

  # ---- execute the upgrade -----------------------------------------------------
  local installer="${OPT_INSTALLER:-$SOURCE_DIR/install.sh}"
  say "running the installer: $installer (upgrade mode, the old configuration is preserved)"
  local install_args=(--yes --install-dir "$INSTALL_DIR" --data-dir "$DATA_DIR"
                      --config-dir "$CONFIG_DIR")
  [[ $NO_SERVICE -eq 1 ]] && install_args+=(--no-service)
  # v0.4.1: propagate the operator's explicit downgrade consent to the
  # installer's in-place preflight (guard 1). The installer still refuses
  # schema-INCOMPATIBLE downgrades on its own (guard 2) - consent to deploy
  # older code is not consent to break the existing configuration.
  [[ $ALLOW_DOWNGRADE -eq 1 ]] && export UAEG_ALLOW_DOWNGRADE=1
  if ! bash "$installer" "${install_args[@]}" 2>&1 | tee "$BACKUP_DIR/install.log"; then
    warn "installer failed (log: $BACKUP_DIR/install.log)"
    return 1   # on_exit trap performs the rollback
  fi

  # ---- verify (U-4) --------------------------------------------------------------
  if ! verify_upgrade "$BACKUP_DIR/before-state.json"; then
    warn "post-upgrade verification FAILED"
    return 1   # on_exit trap performs the rollback
  fi

  # ---- success: record, cache, bootstrap, clean, prune ----------------------------
  record_set "$BACKUP_DIR/RECORD.json" \
    "finished_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    "result=success" \
    "verification=all-checks-passed" \
    "service_active_after=$(svc_active && echo true || echo false)"
  if [[ -d "$BACKUP_DIR/app" ]]; then
    # S7 (audit 2026-12-12): KEEP the app copy in the newest backup so a
    # manual --rollback restores a matched app+data+config pair (the
    # previous deletion left every retained backup data-only, so a later
    # rollback restored OLD data under the NEW app - the exact version-skew
    # class of the documented 2026-11-08 incident). prune_backups removes
    # app/ from all older backups.
    record_set "$BACKUP_DIR/RECORD.json" "app_backup_retained=true"
    say "full rollback pair retained: $BACKUP_DIR/app"
  fi
  cache_updater
  refresh_system_bootstrap
  prune_backups

  echo
  printf '\033[1mUPGRADE SUCCESSFUL: v%s -> v%s\033[0m\n' "$CUR_VERSION" "$TARGET_VERSION"
  echo
  echo "  verified     : version, service/healthz, agent keys identical, DB integrity,"
  echo "                configuration preserved, dashboard password intact"
  echo "  backup       : $BACKUP_DIR (data + config; rollback: sudo bash upgrade.sh --rollback)"
  echo "  installer log: $BACKUP_DIR/install.log"
  if [[ $BOOTSTRAP_MODE -eq 1 ]]; then
    echo "  bootstrap    : your upgrade.sh file was NOT modified - reuse it for the"
    echo "                 next upgrade (sudo bash upgrade.sh)"
  fi
  if [[ -d "$SCRIPT_DIR/.git" ]]; then
    echo "  note         : the operator clone $SCRIPT_DIR was NOT changed (source came"
    echo "                 from isolated staging of $REPO_URL)"
  fi
  echo
  echo "Next steps:"
  echo "  uaeg version && sudo uaeg doctor"
  echo "  sudo uaeg keys list   # confirm your agent keys are intact"
  [[ $NO_SERVICE -eq 0 ]] && echo "  systemctl status $SERVICE_NAME"
  echo
}

# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------
main() {
  if [[ $BOOTSTRAP_MODE -eq 1 ]]; then
    say "UAEG safe-upgrade updater (contract v3, interface v$UPDATER_INTERFACE, invoked by the bootstrap)"
  else
    say "UAEG safe-upgrade updater (contract v3, standalone)"
  fi

  detect_installation
  make_backups
  TS="$(date +%Y%m%d-%H%M%S)"

  case "$MODE" in
    check)     run_check ;;
    rollback)  run_rollback ;;
    dry-run)   run_upgrade ;;
    upgrade)   run_upgrade ;;
    *)         die "unknown mode: $MODE" ;;
  esac
}

main
