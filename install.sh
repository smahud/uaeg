#!/usr/bin/env bash
#
# UAEG - Universal Agent Execution Gateway unified installer (PRD FR-001/FR-002).
#
# Since v0.4.0 this ONE file is the public installation AND upgrade entrypoint
# (docs/UPGRADE_CONTRACT.md, contract v4 / docs/INSTALL.md). Download it ONCE
# and reuse the same local file forever:
#
#   sudo bash install.sh                  # fresh install if absent,
#                                         # SAFE UPGRADE to the latest release
#                                         # if already installed (signature-
#                                         # verified bootstrap -> updater)
#   sudo bash install.sh --check          # status + available update
#   sudo bash install.sh --dry-run        # preview, change nothing
#   sudo bash install.sh --rollback       # restore the latest upgrade backup
#   sudo bash install.sh --repair         # re-run the installer in place,
#                                         # persistent data is preserved
#   sudo bash install.sh --start|--stop|--restart|--status
#   sudo bash install.sh --version        # print this file's version
#   sudo bash install.sh --version X.Y.Z  # pin the target release (fresh
#                                         # install tag or upgrade target)
#
# First-install flags (--port, --domain, --cert/--key, --dashboard-bind, ...)
# are all preserved; on an existing installation passing any of them runs the
# IN-PLACE installer flow (reconfiguration, v0.3.x behavior) - the verified
# safe-upgrade path is selected by the BARE invocation (optionally --yes and
# --version X.Y.Z) and by the commands above.
#
# The safe-upgrade path reuses the permanent upgrade architecture (contract
# v3/v4, docs/BOOTSTRAP.md): resolve the target release -> download the signed
# manifest -> verify the Ed25519 signature against the trusted keyring
# embedded below -> download the versioned updater -> verify sha256+size
# against the signed manifest -> execute it (detect -> backup -> isolated
# staging -> install -> verify zero data loss -> auto-rollback). The
# bootstrap logic embedded here speaks the SAME binding interface (v1) as
# upgrade.sh, which remains available as a standalone asset for operators
# who downloaded it in the past.
#
# Usage (fresh install):
#   git clone https://github.com/smahud/uaeg.git
#   cd uaeg
#   sudo ./install.sh --domain gw.example.com           # Let's Encrypt TLS
#   sudo ./install.sh --cert fullchain.pem --key priv.pem  # operator certs
#   sudo ./install.sh --self-signed                     # LAN/experimental
#
set -euo pipefail

# ----------------------------------------------------------------------
# Supported operating systems (v1.1.0, docs/OS_SUPPORT.md)
#
# The installer auto-detects the OS family and adapts EVERY system-level
# step (dependency packages, python interpreter selection, service
# manager, firewall helper, certbot source):
#
#   debian family : Debian 12/13 (+ older), Ubuntu 20.04+, Mint, ...
#                   apt-get, systemd, ufw
#   rhel family   : RHEL 8/9/10, Rocky, AlmaLinux, CentOS Stream,
#                   Fedora, Amazon Linux - dnf/yum, systemd, firewalld
#   alpine        : Alpine 3.19+ - apk, OpenRC
#
# Windows is in preparation only (docs/WINDOWS_SUPPORT.md): running this
# script under Git Bash/MSYS/Cygwin is refused with a clear message.
#
# Existing Debian 12/13 installations keep their exact behavior: the
# upgrade contract, paths, and service layout are unchanged.
# ----------------------------------------------------------------------

# ----------------------------------------------------------------------
# Defaults
# ----------------------------------------------------------------------
MCP_PORT=3902
MCP_PORT_GIVEN=0
DASHBOARD_PORT=3903
DASHBOARD_PORT_GIVEN=0
DASHBOARD_BIND="loopback"     # loopback | lan | public | <ip>
DASHBOARD_BIND_GIVEN=0
DASHBOARD_PUBLIC=0
DOMAIN=""
PUBLIC_IP=""
PUBLIC_HOST=""               # resolved later; "" = keep existing on upgrades
PUBLIC_HOST_GIVEN=0
CERT_FILE=""
KEY_FILE=""
TLS_MODE="self-signed"
TLS_MODE_GIVEN=0
# Which TLS SOURCE the operator selected on the command line (exactly one
# per invocation - enforced after parsing, before any mutation):
TLS_SRC_DOMAIN=0        # --domain        (certbot)
TLS_SRC_MANUAL=0        # --cert / --key  (manual)
TLS_SRC_SELFSIGNED=0    # --self-signed
DATA_DIR="/var/lib/uaeg"
CONFIG_DIR="/etc/uaeg"
INSTALL_DIR="/opt/uaeg"
DATA_DIR_GIVEN=0
CONFIG_DIR_GIVEN=0
INSTALL_DIR_GIVEN=0
SERVICE_NAME="uaeg"
NO_SERVICE=0
ASSUME_YES=0
OPEN_FIREWALL=0
UPGRADING=0
SUCCEEDED=0
SERVICE_WAS_ACTIVE=0
APP_BACKUP=""
CONFIG_BACKUP=""
# Release this installer belongs to (used for standalone bootstrap, FR-002).
# Override the source version at runtime with: --version X.Y.Z or UAEG_VERSION=X.Y.Z
UAEG_RELEASE_VERSION="1.1.7"
FETCH_VERSION=""

# ----------------------------------------------------------------------
# Unified-installer state (contract v4)
# ----------------------------------------------------------------------
MODE_CMD=""                  # "" (install/upgrade) | update | start|stop|restart|status |
                             # check|dry-run|rollback|repair
PRINT_VERSION_ONLY=0
FORCE_INPLACE=0              # --repair (and the updater-invoked in-place flow)
BARE_INVOCATION=1            # 1 = only --yes/--version were given (safe-upgrade
                             # eligible on an existing installation)
CONFIG_FLAGS_GIVEN=0         # any first-install configuration flag was given
TARGETING_FLAGS_GIVEN=0      # any --install-dir/--data-dir/... flag was given

# Optional rollback backup ID (--rollback [ID])
ROLLBACK_ID=""

# Bootstrap identity of THIS file (docs/BOOTSTRAP.md). The embedded
# bootstrap speaks updater interface v1 - identical to upgrade.sh.
INSTALLER_INTERFACE="1"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SELF_FILE="$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || echo "${BASH_SOURCE[0]}")"
SELF_SHA_BEFORE="$(sha256sum "$SELF_FILE" 2>/dev/null | awk '{print $1}' || echo unknown)"

# Original command line, preserved verbatim (audit 2026-12-12, S1): the
# argument-parsing loop below consumes "$@", so the sudo and systemd-run
# re-execs MUST use this copy. Re-executing with an empty "$@" silently
# turned read-only requests (e.g. `install.sh --check` as non-root) into
# MUTATING default installs on existing installations.
ORIGINAL_ARGS=("$@")

# Interrupt handling (audit 2026-12-12, S12): bash does NOT run the EXIT
# trap for an untrapped SIGTERM. Without these traps a `systemctl stop`-
# triggered TERM (or an SSH hangup) mid-deploy would kill the installer
# WITHOUT the rollback that the EXIT trap provides.
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 141' PIPE
trap 'exit 143' TERM

# Standalone-install source staging (audit 2026-12-12, S25): the fetched
# release tree must be removed on every exit path, not only the happy one.
TMP_SRC=""
cleanup_tmp_src() {
  if [[ -n "${TMP_SRC:-}" && -d "$TMP_SRC" ]]; then rm -rf "$TMP_SRC"; fi
  TMP_SRC=""
  return 0
}

# Release channel (env overrides exist for mirrors and the contract test
# suite; signature verification applies UNCONDITIONALLY).
RELEASE_API_BASE="${UAEG_RELEASE_API_BASE:-https://api.github.com/repos/smahud/uaeg}"
RELEASE_DOWNLOAD_BASE="${UAEG_RELEASE_DOWNLOAD_BASE:-https://github.com/smahud/uaeg/releases/download}"
# "latest" asset alias (docs/BOOTSTRAP.md): .../releases/latest/download/<asset>.
# Derived from the download base so mirrors keep working; v0.4.1 fixes the
# v0.4.0 recovery hints that pointed at the non-existent
# .../releases/download/latest-mismatch/... path.
RELEASE_LATEST_BASE="${RELEASE_DOWNLOAD_BASE%/download}/latest/download"

# System paths (env-overridable so isolated tests can redirect them).
SYSTEM_UAEG_BIN="${UAEG_SYSTEM_UAEG_BIN:-/usr/local/bin/uaeg}"

# ----------------------------------------------------------------------
# Trusted release-signing public keys (Ed25519, PEM) - used by the embedded
# safe-upgrade bootstrap below. Key rotation policy: docs/BOOTSTRAP.md.
# Adding a key here is an exceptional, operator-visible bootstrap refresh -
# never silent.
# --- TRUSTED KEYRING BEGIN (tests substitute the key between these markers) ---
_TRUSTED_KEY_1="-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAGnV8BEK2kZMk8JER3qe+Azc2Qidn2+c1tn4LSsCB5r4=
-----END PUBLIC KEY-----"
_TRUSTED_KEY_2="-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAS6XMyzmiARYxhkDoBsMZdNE1SXNtyGCNJV6R+Uvznq4=
-----END PUBLIC KEY-----"
_TRUSTED_KEY_3="-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEABBIDBLITvWPB+YC0iDMYvVi3r/0gqdbaAGhy8CLuC/Q=
-----END PUBLIC KEY-----"
_TRUSTED_KEY_4="-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEA2Ei9ZnJs97L3KzRQwjdASwGbp/ooWSr9retQyZj7qcU=
-----END PUBLIC KEY-----"
_TRUSTED_KEY_5="-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAVXitrX+/jxv0DGBhQl2WViMnZ7rHYmhTIsMcXmgyFYo=
-----END PUBLIC KEY-----"
_TRUSTED_KEY_6="-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEANSw5R9iTjWi3QMm8aiYSkRQIjewZFtJeF9mzmpZJld4=
-----END PUBLIC KEY-----"
_TRUSTED_KEY_7="-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEA8S9Tlm/RRHNDdiE6KaaPuUKayAcZmPx5xyU9/w196xI=
-----END PUBLIC KEY-----"
_TRUSTED_KEY_8="-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAxTjB+PiqUOqiC511YEobIpZsRTyXvkaKwkAdC6mnh5g=
-----END PUBLIC KEY-----"
# ---- TRUSTED KEYRING END ----

# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
say()  { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARNING:\033[0m %s\n' "$*" >&2; }
die()  { local _rc="${2:-1}"; printf '\033[1;31mERROR:\033[0m %s\n' "$1" >&2; exit "$_rc"; }

# confirm_ask <prompt> — read the operator's y/N answer.
#
# The answer MUST come from the operator's KEYBOARD, never from the script's
# stdin. The installer can execute with stdin already consumed or detached
# (`curl ... | bash`, `bash install.sh < /dev/null`, closed stdin under
# sudo/CI); a plain `read` then returns EOF or script text while the typed
# "y" never arrives — previously misreported as a plain "aborted", or a
# silent `set -e` death with no message at all.
#   1. stdin is a terminal  -> read stdin (normal interactive run)
#   2. /dev/tty available   -> read the controlling terminal (the fix)
#   3. neither              -> read one line from stdin (piped automation)
# Returns: 0 = explicit yes (y/yes, any case); 1 = explicit no / empty line;
#          2 = NO answer at all — callers must report that truthfully.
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

pyproject_version() {  # $1 = pyproject.toml path (prints version or nothing)
  sed -n 's/^version[[:space:]]*=[[:space:]]*"\(.*\)"/\1/p' "$1" 2>/dev/null | head -1
}

installed_app_version() {  # version deployed at $INSTALL_DIR ("" if none/unknown)
  [[ -f "$INSTALL_DIR/pyproject.toml" ]] || return 0
  pyproject_version "$INSTALL_DIR/pyproject.toml"
}

app_python() {  # sanitized application interpreter (v0.4.1 invariant):
  # the code that validates and writes the configuration MUST be the code
  # deployed at $INSTALL_DIR - never a stale PYTHONPATH entry, a stray
  # package in the working directory (-P keeps CWD out of sys.path) or an
  # inherited environment surprise. UAEG_* overrides stay caller-controlled.
  env -u PYTHONPATH "$VENV_DIR/bin/python" -P "$@"
}

usage() {
  cat <<'USAGE'
UAEG unified installer & upgrade entrypoint (docs/INSTALL.md, docs/UPGRADE_CONTRACT.md)

Download this file ONCE. It installs UAEG on a fresh host and performs every
future SAFE UPGRADE of an existing installation (verified signed release
manifest -> versioned updater -> backup -> zero-data-loss verification ->
automatic rollback).

Commands:
  (default)              no existing installation: fresh install.
                         existing installation + bare invocation: safe upgrade
                         to the latest stable release
  update | upgrade       safe update of an EXISTING installation. From a
                         full source checkout (git clone with
                         pyproject.toml): guarded IN-PLACE upgrade from THIS
                         tree - keys, database, dashboard password, TLS
                         material and configuration preserved; an OLDER
                         tree over a NEWER installation is refused (exit 5).
                         Standalone installer file (no checkout): the
                         verified release channel - identical to the bare
                         invocation. No installation: exit 3.
  --check                read-only: installation status + available update
  --dry-run              preview: upgrade plan (or fresh-install plan), no
                         changes
  --rollback [ID]        restore the latest upgrade backup (works offline from
                         the cached updater after the first upgrade)
  --repair               re-run the installer in place over the existing
                         installation: redeploys the application, rebuilds the
                         venv, rewrites the systemd unit - persistent data
                         (keys, database, dashboard password, TLS material)
                         and the existing configuration are preserved.
                         v0.4.1 safety: the source tree this script runs
                         from must not be OLDER than the installed app
                         (refused, exit 5) and its schema must accept the
                         existing configuration (verified BEFORE the
                         service is stopped or any file is replaced)
  --start                start the UAEG systemd service
  --stop                 stop the UAEG systemd service
  --restart              restart the UAEG systemd service
  --status               show the UAEG service status
  --version              print this installer's version and exit
  --version X.Y.Z        pin the target release (fresh-install tag, or the
                         safe-upgrade target on an existing installation)
  -h, --help             show this help

First-install options (a fresh install accepts all of these; on an existing
installation they select the IN-PLACE reconfiguration flow - v0.3.x behavior
- because the safe-upgrade path never changes your configuration):
  --port N               MCP (public HTTPS) port                    [3902]
  --dashboard-port N     dashboard port                             [3903]
  --dashboard-bind X     loopback | lan | public | <ip>            [loopback]
                           'public' binds 0.0.0.0 with HTTPS + password login
                           (requires 'sudo uaeg pass' to have been run first)
  --domain DOMAIN        public DNS name; provisions Let's Encrypt via certbot
  --public-ip IP         public IP address (for display / self-signed SAN)
  --cert FILE --key FILE operator-provided TLS certificate pair (manual
                         mode). The pair must MATCH (fullchain.pem + privkey.pem
                         from ONE issuance); parse, key-match, expiry and
                         SAN vs the configured host are validated BEFORE
                         any installation mutation. Give the FULL CHAIN
                         (fullchain.pem, not cert.pem). Complete tutorial:
                         docs/TLS.md
  --self-signed          generate a self-signed certificate (default)
  --data-dir PATH        persistent data directory                  [/var/lib/uaeg]
  --config-dir PATH      configuration directory                    [/etc/uaeg]
  --install-dir PATH     application install directory              [/opt/uaeg]
  --no-service           install without registering systemd (containers/tests)
  --open-firewall        open the MCP (and public dashboard, if any) port in
                         ufw (Debian family) or firewalld (RHEL family)
  --yes                  assume yes for all prompts (unattended)

Environment:
  UAEG_RELEASE_API_BASE / UAEG_RELEASE_DOWNLOAD_BASE  release channel
  overrides (mirrors, contract tests). Signatures are ALWAYS verified.
  UAEG_VERSION                                          default release for a
  standalone fresh install (same as --version X.Y.Z)

Exit codes:
  0 success                 3 no existing installation found
  1 error (refused/failed)  4 reserved
  2 failure -> rolled back  5 downgrade refused - on EVERY path (safe
  upgrade and the in-place/--repair flow alike, v0.4.1). Deliberate
  downgrades go through: sudo bash upgrade.sh --version X.Y.Z --allow-downgrade
USAGE
}

# ----------------------------------------------------------------------
# Argument parsing
# ----------------------------------------------------------------------
need_value() {  # $1=option name, $2=remaining argc (incl. the option), $3=candidate
  # Fail with an actionable message instead of bash's raw "unbound
  # variable" when a value-taking option is last on the command line, and
  # treat an option-like token ("--cert --key x") as a MISSING value.
  if [[ "$2" -lt 2 || -z "${3:-}" || "$3" == -* ]]; then
    die "option $1 requires a value (see --help)"
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --start)            MODE_CMD="start"; shift ;;
    --stop)             MODE_CMD="stop"; shift ;;
    --restart)          MODE_CMD="restart"; shift ;;
    --status)           MODE_CMD="status"; shift ;;
    --check)            MODE_CMD="check"; shift ;;
    --dry-run)          MODE_CMD="dry-run"; shift ;;
    # U-2 (2026-12-16, update-entrypoint fix): the operator-natural
    # `install.sh update` (bare word) and `install.sh --update` were
    # rejected with "unknown option" even though updating is the
    # installer's primary job. Word and flag forms are accepted;
    # "upgrade" is an exact alias.
    --update)           MODE_CMD="update"; shift ;;
    --upgrade)          MODE_CMD="update"; shift ;;
    update|upgrade)     MODE_CMD="update"; shift ;;
    --rollback)
      MODE_CMD="rollback"
      # optional backup ID (timestamp prefix), forwarded to the updater as
      # --backup ID - same interface as `upgrade.sh --rollback [ID]`
      if [[ $# -ge 2 && "$2" != -* ]]; then ROLLBACK_ID="$2"; shift; fi
      shift ;;
    --repair)           MODE_CMD="repair"; FORCE_INPLACE=1; shift ;;
    --port)             need_value "$1" "$#" "${2:-}"; MCP_PORT="$2"; MCP_PORT_GIVEN=1; CONFIG_FLAGS_GIVEN=1; BARE_INVOCATION=0; shift 2 ;;
    --dashboard-port)   need_value "$1" "$#" "${2:-}"; DASHBOARD_PORT="$2"; DASHBOARD_PORT_GIVEN=1; CONFIG_FLAGS_GIVEN=1; BARE_INVOCATION=0; shift 2 ;;
    --dashboard-bind)   need_value "$1" "$#" "${2:-}"; DASHBOARD_BIND="$2"; DASHBOARD_BIND_GIVEN=1; CONFIG_FLAGS_GIVEN=1; BARE_INVOCATION=0; shift 2 ;;
    --domain)           need_value "$1" "$#" "${2:-}"; DOMAIN="$2"; TLS_MODE="certbot"; TLS_MODE_GIVEN=1; TLS_SRC_DOMAIN=1; PUBLIC_HOST_GIVEN=1; CONFIG_FLAGS_GIVEN=1; BARE_INVOCATION=0; shift 2 ;;
    --public-ip)        need_value "$1" "$#" "${2:-}"; PUBLIC_IP="$2"; PUBLIC_HOST_GIVEN=1; CONFIG_FLAGS_GIVEN=1; BARE_INVOCATION=0; shift 2 ;;
    --cert)             need_value "$1" "$#" "${2:-}"; CERT_FILE="$2"; TLS_MODE="manual"; TLS_MODE_GIVEN=1; TLS_SRC_MANUAL=1; CONFIG_FLAGS_GIVEN=1; BARE_INVOCATION=0; shift 2 ;;
    --key)              need_value "$1" "$#" "${2:-}"; KEY_FILE="$2"; TLS_MODE="manual"; TLS_MODE_GIVEN=1; TLS_SRC_MANUAL=1; CONFIG_FLAGS_GIVEN=1; BARE_INVOCATION=0; shift 2 ;;
    --self-signed)      TLS_MODE="self-signed"; TLS_MODE_GIVEN=1; TLS_SRC_SELFSIGNED=1; CONFIG_FLAGS_GIVEN=1; BARE_INVOCATION=0; shift ;;
    --data-dir)         need_value "$1" "$#" "${2:-}"; DATA_DIR="$2"; DATA_DIR_GIVEN=1; TARGETING_FLAGS_GIVEN=1; BARE_INVOCATION=0; shift 2 ;;
    --config-dir)       need_value "$1" "$#" "${2:-}"; CONFIG_DIR="$2"; CONFIG_DIR_GIVEN=1; TARGETING_FLAGS_GIVEN=1; BARE_INVOCATION=0; shift 2 ;;
    --install-dir)      need_value "$1" "$#" "${2:-}"; INSTALL_DIR="$2"; INSTALL_DIR_GIVEN=1; TARGETING_FLAGS_GIVEN=1; BARE_INVOCATION=0; shift 2 ;;
    --no-service)       NO_SERVICE=1; TARGETING_FLAGS_GIVEN=1; BARE_INVOCATION=0; shift ;;
    --open-firewall)    OPEN_FIREWALL=1; CONFIG_FLAGS_GIVEN=1; BARE_INVOCATION=0; shift ;;
    --yes|-y)           ASSUME_YES=1; shift ;;
    --version)
      # Ambiguity resolved (contract v4): bare "--version" PRINTS this
      # file's version; "--version X.Y.Z" pins the target release for both
      # the fresh-install and the safe-upgrade paths.
      if [[ $# -ge 2 && "$2" != -* ]]; then
        FETCH_VERSION="$2"; shift 2
      else
        PRINT_VERSION_ONLY=1; shift
      fi ;;
    -h|--help)          usage; exit 0 ;;
    *)                  die "unknown option: $1 (see --help)" ;;
  esac
done

if [[ $PRINT_VERSION_ONLY -eq 1 ]]; then
  echo "UAEG unified installer v${UAEG_RELEASE_VERSION} (updater interface v${INSTALLER_INTERFACE})"
  exit 0
fi

# N-12 (final audit 2026-12-13): a --version pin is silently ignored when
# running from a full source checkout (the pin only governs the
# standalone/bootstrap fetch paths) - say so instead of surprising the
# operator with a different deployed version than requested.
if [[ -n "${FETCH_VERSION:-}" && -f "$SCRIPT_DIR/pyproject.toml" ]]; then
  warn "--version $FETCH_VERSION is ignored for this run: a full source checkout is present and will be deployed as-is (the pin applies to the standalone/bootstrap paths)"
fi

if [[ -n "$MODE_CMD" && $CONFIG_FLAGS_GIVEN -eq 1 && "$MODE_CMD" != "dry-run" && "$MODE_CMD" != "repair" ]]; then
  die "configuration flags (--port, --dashboard-bind, --domain, ...) apply to the
install flow, not to --$MODE_CMD. For a read-only preview use --dry-run;
to APPLY configuration changes to an existing installation use --repair."
fi

# ----------------------------------------------------------------------
# Manual TLS preflight (A2, enterprise program 2026-12-13)
# ----------------------------------------------------------------------
# Full validation of an operator-provided certificate/key pair. It runs
# at parse time (pre-root, pre-mutation: no privilege escalation, no apt,
# no service stop, no file write has happened yet), again post-root before
# the first installation mutation, and finally in the TLS provisioning
# phase through the application's OWN tlsutil validator with the fully
# resolved public host. It uses openssl ONLY (no venv/app dependency at
# the early stages) and NEVER prints private-key material.
#
# $1 = the expected host ("" -> SAN validation deferred: the host may not be
#      resolvable pre-mutation; the provisioning phase enforces it with the
#      final resolved host via tlsutil, which compares IPv6 literals
#      semantically - bash only compares textually and would false-reject
#      equivalent IPv6 spellings, so IPv6 SANs are deferred on purpose).
preflight_manual_tls() {
  local host="${1:-}"

  command -v openssl >/dev/null 2>&1 || {
    warn "openssl is not available yet - the manual TLS preflight is deferred"
    warn "to the TLS provisioning phase (after the OS packages are installed)."
    warn "Nothing has been changed."
    return 0
  }
  if [[ ! -r "$CERT_FILE" || ! -r "$KEY_FILE" ]]; then
    if [[ $EUID -ne 0 ]]; then
      warn "the certificate/key files are not readable as the current user -"
      warn "the full manual TLS preflight re-runs as root BEFORE the first"
      warn "installation mutation."
      return 0
    fi
    # As root there is no "later" left: unreadable material is a failure.
    [[ -r "$CERT_FILE" ]] || die "manual TLS preflight: certificate file is not readable: $CERT_FILE"
    [[ -r "$KEY_FILE" ]]   || die "manual TLS preflight: private key file is not readable: $KEY_FILE"
  fi

  # 1) the certificate must parse as X.509 PEM
  if ! openssl x509 -in "$CERT_FILE" -noout >/dev/null 2>&1; then
    die "manual TLS preflight: cannot parse the certificate $CERT_FILE
   - it is not a valid PEM certificate (an X.509 certificate in
  -----BEGIN CERTIFICATE----- blocks; fullchain.pem is a valid input).
  Recovery: check the file, or re-issue the certificate. NOTHING was changed.
See docs/TLS.md for the certificate/key tutorial."
  fi
  # 2) the private key must parse (an unencrypted PEM key is expected:
  #    UAEG does not unlock passphrase-protected keys)
  if ! openssl pkey -in "$KEY_FILE" -noout >/dev/null 2>&1; then
    die "manual TLS preflight: cannot parse the private key $KEY_FILE
   - it is not a valid PEM private key (the service cannot load it at
  startup either). Recovery: provide the correct key file
  (privkey.pem from the same issuance as the certificate).
  NOTHING was changed. See docs/TLS.md for the certificate/key tutorial."
  fi
  # 3) the pair must MATCH - the classic late failure: a valid certificate
  #    beside the WRONG key only explodes when the service starts.
  local cert_pub="" key_pub=""
  cert_pub="$(openssl x509 -in "$CERT_FILE" -noout -pubkey 2>/dev/null | tr -d '\n' || true)"
  key_pub="$(openssl pkey -in "$KEY_FILE" -pubout 2>/dev/null | tr -d '\n' || true)"
  if [[ -z "$cert_pub" || -z "$key_pub" || "$cert_pub" != "$key_pub" ]]; then
    die "manual TLS preflight: the certificate and the private key do NOT
  belong to each other (their public keys differ):
      certificate : $CERT_FILE
      private key : $KEY_FILE
  The service would refuse to start with this pair. fullchain.pem and
  privkey.pem must come from the SAME issuance.
  Recovery: provide the matching key (or certificate). NOTHING was changed.
See docs/TLS.md for the certificate/key tutorial."
  fi
  # 4) expiry is a hard failure (the server fails closed on expired
  #    manual material at startup)
  if ! openssl x509 -in "$CERT_FILE" -noout -checkend 0 >/dev/null 2>&1; then
    local notafter=""
    notafter="$(openssl x509 -in "$CERT_FILE" -noout -enddate 2>/dev/null | cut -d= -f2 || true)"
    die "manual TLS preflight: the certificate has EXPIRED
  (notAfter=${notafter:-unknown}) - the service refuses to start with
  expired material. Renew it ('certbot renew' or a new pair) and re-run.
  NOTHING was changed."
  fi
  # 5) SAN coverage of the expected host, when the host is already known.
  #    DNS: case-insensitive textual compare. IPv4: textual compare.
  #    IPv6: DEFERRED to the tlsutil validator (semantic comparison - a
  #    textual compare would false-reject equivalent spellings).
  local san_mode="deferred"
  if [[ -n "$host" ]]; then
    if [[ "$host" == *:* ]]; then
      say "manual TLS preflight: SAN vs IPv6 host is verified in the TLS"
      say "provisioning phase (semantic IPv6 comparison via uaeg.tlsutil)"
    else
      local san_want="" san_entries="" entry="" san_found=0 is_ip=0
      if [[ "$host" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]]; then
        is_ip=1; san_want="ipaddress:$host"
      else
        san_want="dns:$host"
      fi
      san_entries="$(openssl x509 -in "$CERT_FILE" -noout -ext subjectAltName 2>/dev/null \
                    | tail -n +2 | tr -d ' \t' | tr '\n' ',' | tr 'A-Z' 'a-z' || true)"
      san_found=0
      IFS=',' read -r -a san_arr <<<"$san_entries"
      for entry in "${san_arr[@]}"; do
        [[ -n "$entry" ]] || continue
        if [[ "$entry" == "$san_want" ]]; then san_found=1; break; fi
        # openssl prints 'IP Address:x' - normalized above to 'ipaddress:x'
      done
      if [[ $san_found -eq 0 ]]; then
        die "manual TLS preflight: the certificate does not cover the configured
  host '$host' (SAN: ${san_entries:-none}). Hosted MCP clients would fail
  hostname verification with this combination.
  Recovery: pass --public-ip/--domain matching the certificate's SAN, or
  provide a certificate that covers '$host'. NOTHING was changed.
See docs/TLS.md for the certificate/key tutorial."
      fi
      san_mode=$([[ $is_ip -eq 1 ]] && echo "IP" || echo "DNS")
      san_mode="ok ($san_mode SAN matches '$host')"
    fi
  fi
  # 6) private-key permission hygiene (advisory, never a blocker here:
  #    the service runs as root and reads 0600 material).
  local key_mode=""
  key_mode="$(stat -c '%a' "$KEY_FILE" 2>/dev/null || true)"
  [[ -n "$key_mode" ]] || key_mode="$(stat -f '%Lp' "$KEY_FILE" 2>/dev/null || true)"
  if [[ "$key_mode" =~ ^[0-7]+$ ]] && (( (8#$key_mode & 044) != 0 )); then
    warn "the private key $KEY_FILE is readable beyond its owner (mode $key_mode)"
    warn "recommended: chmod 0600 $KEY_FILE"
  fi
  say "manual TLS preflight OK: parse, key match, expiry${host:+, SAN $san_mode}"
  say "(preflight validates the files only - service startup is verified at the"
  say " end of the installation)"
}

# ----------------------------------------------------------------------
# TLS option contract (contract audit 2026-11-09). Everything below runs
# BEFORE any mutation: no privilege escalation, no apt, no service stop, no
# file write has happened yet. The canonical TLS interface is exactly:
#   --domain DOMAIN | --cert FILE --key FILE | --self-signed
# (there is NO --tls-mode / --cert-file / --key-file option; the v0.4.1
# recovery runbook shipped with those non-existent flags and is corrected
# by the same audit). One invocation selects ONE TLS source, and manual
# TLS requires the complete pair to exist - previously "--cert x" without
# "--key" was only detected AFTER the application had already been copied
# to the install directory (partial fresh install), and mixing e.g.
# "--domain --cert" silently took the last one.
# ----------------------------------------------------------------------
if (( TLS_SRC_DOMAIN + TLS_SRC_MANUAL + TLS_SRC_SELFSIGNED > 1 )); then
  die "conflicting TLS options: choose exactly ONE of
    --domain DOMAIN         (Let's Encrypt via certbot)
    --cert FILE --key FILE  (operator-provided certificate, manual mode)
    --self-signed           (local testing only)
(see --help)"
fi
if [[ $TLS_SRC_MANUAL -eq 1 ]]; then
  [[ -n "$CERT_FILE" && -n "$KEY_FILE" ]] || die "manual TLS requires BOTH --cert FILE and --key FILE (see --help)"
  [[ -f "$CERT_FILE" ]] || die "certificate file not found: $CERT_FILE"
  [[ -f "$KEY_FILE" ]] || die "key file not found: $KEY_FILE"
  # A2 (enterprise program 2026-12-13): existence + parse are NOT enough.
  # A mismatched pair, an expired or wrong-SAN certificate previously
  # passed here and only failed when the service started - AFTER the
  # application had been replaced and the service stopped. Full preflight
  # now runs pre-mutation: with --public-ip the SAN is validated here
  # already; otherwise SAN validation is deferred to the provisioning
  # phase (with the final resolved host).
  preflight_manual_tls "${PUBLIC_IP:-}"
fi

# P3 (audit 2026-12-13, F-08): paths with whitespace produce silently broken
# service units (systemd truncates Environment= at the first space; the
# OpenRC --env arguments split). Reject them loudly at parse time instead.
for _pathvar in "$INSTALL_DIR" "$DATA_DIR" "$CONFIG_DIR" "$CERT_FILE" "$KEY_FILE"; do
  case "$_pathvar" in
    *[[:space:]]*)
      die "path with whitespace is not supported (systemd/OpenRC unit limitation): '$_pathvar'"
      ;;
  esac
done

# ----------------------------------------------------------------------
# Root + OS + prerequisites
# ----------------------------------------------------------------------
if [[ $EUID -ne 0 ]]; then
  if command -v sudo >/dev/null 2>&1; then
    say "re-running as root via sudo..."
    exec sudo "$0" "${ORIGINAL_ARGS[@]}"
  fi
  die "this installer must run as root (try: sudo ./install.sh)"
fi

# ----------------------------------------------------------------------
# Self-update protection (audit 2026-11-10, finding F4)
# ----------------------------------------------------------------------
# When started from INSIDE the UAEG service (an agent ran this installer via
# shell_exec / a background job), we sit in the unit's systemd cgroup and the
# service stop performed by this installer (or by the verified updater it
# launches) would kill THIS process too (KillMode=control-group; setsid does
# NOT escape a cgroup). Mutating modes re-exec into a transient systemd scope
# - a separate cgroup that survives the service stop - or refuse loudly.
# Read-only modes (status, check, dry-run) never touch the service.
selfupdate_guard() {
  [[ $NO_SERVICE -eq 1 ]] && return 0
  case "$MODE_CMD" in status|check|dry-run) return 0 ;; esac
  local cg=""
  cg="$(cat "${UAEG_CGROUP_FILE:-/proc/self/cgroup}" 2>/dev/null)" || return 0
  case "$cg" in
    *"/${SERVICE_NAME}.service"*)
      # Re-exec needs a REAL script file (SELF_FILE is the resolved
      # BASH_SOURCE); a stdin/eval invocation cannot be re-executed safely.
      if command -v systemd-run >/dev/null 2>&1 && [[ -f "$SELF_FILE" ]]; then
        say "self-update: running inside the ${SERVICE_NAME}.service cgroup;"
        say "self-update: re-executing in a transient systemd scope so the operation survives the service stop"
        exec systemd-run --scope --quiet --unit="uaeg-selfupdate-$$" bash "$SELF_FILE" "$@"
      fi
      die "refusing to run a mutating operation from inside the ${SERVICE_NAME}.service
cgroup: stopping the service would kill this installer mid-flight (systemd
KillMode=control-group; setsid does not escape the cgroup) and it cannot be
re-executed into a detached scope (no systemd-run, or the script is not
running from a file). Run it from an operator shell (SSH/console) instead.
   (nothing was changed)"
      ;;
  esac
  return 0
}
selfupdate_guard "${ORIGINAL_ARGS[@]}"

# ----------------------------------------------------------------------
# Existing-installation detection (for the unified dispatch only; the
# install flow below keeps its own detection. Priority mirrors updater.sh:
# systemd unit > /usr/local/bin/uaeg symlink > default marker.)
# ----------------------------------------------------------------------
DISPATCH_UNIT_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
[[ -f "$DISPATCH_UNIT_FILE" ]] || DISPATCH_UNIT_FILE="/lib/systemd/system/${SERVICE_NAME}.service"
DISPATCH_INSTALL_DIR=""
if [[ -f "$DISPATCH_UNIT_FILE" ]]; then
  _unit_exec="$(sed -n 's/^ExecStart=//p' "$DISPATCH_UNIT_FILE" | head -1)"
  if [[ -n "$_unit_exec" ]]; then
    DISPATCH_INSTALL_DIR="$(dirname "$(dirname "$(dirname "$_unit_exec")")")"
  fi
fi
if [[ -z "$DISPATCH_INSTALL_DIR" && -L "$SYSTEM_UAEG_BIN" ]]; then
  _link_target="$(readlink -f "$SYSTEM_UAEG_BIN" 2>/dev/null || true)"
  if [[ "$_link_target" == */.venv/bin/uaeg ]]; then
    DISPATCH_INSTALL_DIR="$(dirname "$(dirname "$(dirname "$_link_target")")")"
  fi
fi
[[ -n "$DISPATCH_INSTALL_DIR" ]] || DISPATCH_INSTALL_DIR="$INSTALL_DIR"
IS_INSTALLED=0
if [[ -f "$DISPATCH_INSTALL_DIR/.uaeg-installed" ]] \
   || { [[ -f "$DISPATCH_INSTALL_DIR/pyproject.toml" ]] && [[ -x "$DISPATCH_INSTALL_DIR/.venv/bin/uaeg" ]]; }; then
  IS_INSTALLED=1
fi

# Directories the operator did not name come from the EXISTING service
# definition, never from the defaults: `--repair` or `--port N` on a host with
# a custom data dir otherwise re-pointed the service to an empty database.
# (The updater always passes all three explicitly.)
_unit_cfg="" ; _unit_data=""
if [[ -f "$DISPATCH_UNIT_FILE" ]]; then
  _unit_cfg="$(sed -n 's/^Environment=UAEG_CONFIG=//p' "$DISPATCH_UNIT_FILE" | head -1)"
  _unit_data="$(sed -n 's/^Environment=UAEG_DATA_DIR=//p' "$DISPATCH_UNIT_FILE" | head -1)"
elif [[ -f "${UAEG_OPENRC_INIT_DIR:-/etc/init.d}/${SERVICE_NAME}" ]]; then
  _orc="${UAEG_OPENRC_INIT_DIR:-/etc/init.d}/${SERVICE_NAME}"
  _unit_cfg="$(sed -n 's/.*--env UAEG_CONFIG=\([^ "]*\).*/\1/p' "$_orc" | head -1)"
  _unit_data="$(sed -n 's/.*--env UAEG_DATA_DIR=\([^ "]*\).*/\1/p' "$_orc" | head -1)"
fi
if [[ $IS_INSTALLED -eq 1 ]] \
   && [[ $INSTALL_DIR_GIVEN -eq 0 || "$INSTALL_DIR" -ef "$DISPATCH_INSTALL_DIR" ]]; then
  if [[ $DATA_DIR_GIVEN -eq 0 && -n "$_unit_data" ]]; then DATA_DIR="$_unit_data"; fi
  if [[ $CONFIG_DIR_GIVEN -eq 0 && -n "$_unit_cfg" ]]; then CONFIG_DIR="$(dirname "$_unit_cfg")"; fi
fi

# ----------------------------------------------------------------------
# Service management (init-system abstraction, v1.1.0)
#
# Debian/RHEL families use systemd; Alpine uses OpenRC. Every service
# operation goes through these helpers so the rest of the installer stays
# init-system agnostic (docs/OS_SUPPORT.md).
# --- SERVICE MANAGEMENT BEGIN ---
INIT_SYSTEM="none"           # systemd | openrc | none
SERVICE_UNIT_FILE=""         # systemd unit path (when systemd)
OPENRC_INIT_FILE=""          # OpenRC init.d path (when OpenRC)

detect_init_system() {
  INIT_SYSTEM="none"; SERVICE_UNIT_FILE=""; OPENRC_INIT_FILE=""
  if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
    INIT_SYSTEM="systemd"
    SERVICE_UNIT_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
    [[ -f "$SERVICE_UNIT_FILE" ]] || SERVICE_UNIT_FILE="/lib/systemd/system/${SERVICE_NAME}.service"
  elif command -v rc-service >/dev/null 2>&1 && [[ -d /etc/init.d ]]; then
    INIT_SYSTEM="openrc"
    OPENRC_INIT_FILE="/etc/init.d/${SERVICE_NAME}"
  fi
}

svc_active() {          # 0 = the UAEG service is running
  case "$INIT_SYSTEM" in
    systemd) systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null ;;
    openrc)  rc-service "$SERVICE_NAME" status >/dev/null 2>&1 ;;
    *) return 1 ;;
  esac
}
# The rollback ignores HUP/INT/TERM/PIPE, and ignored signals survive exec: a
# daemon started by OpenRC from there would never react to them again.
svc_start()   { case "$INIT_SYSTEM" in systemd) systemctl start "$SERVICE_NAME";; openrc) ( trap - HUP INT TERM PIPE; rc-service "$SERVICE_NAME" start );; esac; }
svc_stop()    { case "$INIT_SYSTEM" in systemd) systemctl stop "$SERVICE_NAME";; openrc)  rc-service "$SERVICE_NAME" stop;;  esac; }
svc_restart() { case "$INIT_SYSTEM" in systemd) systemctl restart "$SERVICE_NAME";; openrc) ( trap - HUP INT TERM PIPE; rc-service "$SERVICE_NAME" restart );; esac; }
svc_enable()  {
  case "$INIT_SYSTEM" in
    systemd) systemctl enable "$SERVICE_NAME" >/dev/null ;;
    openrc)  rc-update add "$SERVICE_NAME" default >/dev/null 2>&1 || true ;;
  esac
}
service_installed() {    # unit/init-script registered?
  case "$INIT_SYSTEM" in
    systemd) [[ -f "/etc/systemd/system/${SERVICE_NAME}.service" || -f "/lib/systemd/system/${SERVICE_NAME}.service" ]] ;;
    openrc)  [[ -e "/etc/init.d/${SERVICE_NAME}" ]] ;;
    *) return 1 ;;
  esac
}

show_service_logs() {   # best-effort tail of the service logs (journal or file)
  if command -v journalctl >/dev/null 2>&1; then
    journalctl -u "$SERVICE_NAME" -n 30 --no-pager || true
  elif [[ -f "/var/log/${SERVICE_NAME}.log" ]]; then
    tail -n 30 "/var/log/${SERVICE_NAME}.log" || true
  fi
}

write_systemd_unit() {  # $1=venv bin  $2=config file  $3=data dir
  # UAEG_SYSTEMD_UNIT_DIR: test harness override (default: the real path)
  local unit_dir="${UAEG_SYSTEMD_UNIT_DIR:-/etc/systemd/system}"
  cat > "$unit_dir/${SERVICE_NAME}.service" <<ENDOFUNIT
[Unit]
Description=UAEG - Universal Agent Execution Gateway
Documentation=https://github.com/smahud/uaeg
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
# UAEG intentionally runs as root: authenticated agents receive full native
# OS execution by design (PRD FR-010, FR-013). Do not harden-sandbox this
# unit - that would break the product's core capability.
User=root
ExecStart=$1/uaeg serve
Environment=UAEG_CONFIG=$2
Environment=UAEG_DATA_DIR=$3
Restart=on-failure
RestartSec=2
TimeoutStopSec=20
# Defense-in-depth for the SQLite -wal/-shm sidecars and job output files:
# they are created by the service and must never be world-readable
# (the application also chmods them; audit 2026-12-12, C1).
UMask=0027

[Install]
WantedBy=multi-user.target
ENDOFUNIT
  [[ "$unit_dir" == "/etc/systemd/system" ]] && systemctl daemon-reload
}

write_openrc_unit() {   # $1=venv bin  $2=config file  $3=data dir
  # UAEG_OPENRC_INIT_DIR: test harness override (default: the real path)
  local init_dir="${UAEG_OPENRC_INIT_DIR:-/etc/init.d}"
  # P2 (audit 2026-12-13, F-05): supervise_daemon_args are ONLY honored
  # with supervisor="supervise-daemon" - without that line the generated
  # script silently dropped UAEG_CONFIG/UAEG_DATA_DIR (custom --config-dir
  # / --data-dir installs then ran against the DEFAULT paths on Alpine,
  # creating a fresh empty database) and the log redirection was ignored.
  # command_background/pidfile belong to the start-stop-daemon style and
  # are incompatible with supervise-daemon, which manages its own pidfile.
  cat > "$init_dir/${SERVICE_NAME}" <<ENDOFUNIT
#!/sbin/openrc-run

description="UAEG - Universal Agent Execution Gateway"
supervisor="supervise-daemon"
command="$1/uaeg"
command_args="serve"
pidfile="/run/${SERVICE_NAME}.pid"
output_log="/var/log/${SERVICE_NAME}.log"
error_log="/var/log/${SERVICE_NAME}.log"
supervise_daemon_args="--env UAEG_CONFIG=$2 --env UAEG_DATA_DIR=$3"

depend() {
  need net
  after firewall
}
ENDOFUNIT
  chmod 0755 "$init_dir/${SERVICE_NAME}"
}
# --- SERVICE MANAGEMENT END ---

# ----------------------------------------------------------------------
# Service-management commands (--start/--stop/--restart/--status)
# ----------------------------------------------------------------------
cmd_service() {
  local action="$1" rc=0
  if [[ "$INIT_SYSTEM" == "none" ]]; then
    if command -v systemctl >/dev/null 2>&1 || command -v rc-service >/dev/null 2>&1; then
      if [[ $IS_INSTALLED -eq 1 ]]; then
        die "no ${SERVICE_NAME} service is registered (systemd unit or
OpenRC script not found - installed with --no-service?). Start the server
directly:
  UAEG_CONFIG=$CONFIG_DIR/config.json UAEG_DATA_DIR=$DATA_DIR uaeg serve"
      fi
      die "UAEG is not installed. Install it first:  sudo bash install.sh"
    fi
    die "no supported init system (systemd or OpenRC) found: --$action
requires one. Containers and --no-service installs should run the server
directly:  uaeg serve"
  fi
  if ! service_installed; then
    if [[ $IS_INSTALLED -eq 1 ]]; then
      die "no ${SERVICE_NAME} service registered (no systemd unit and no
OpenRC script - installed with --no-service?). Start the server directly:
  UAEG_CONFIG=$CONFIG_DIR/config.json UAEG_DATA_DIR=$DATA_DIR uaeg serve"
    fi
    die "UAEG is not installed. Install it first:  sudo bash install.sh"
  fi
  case "$action" in
    start)   say "starting ${SERVICE_NAME}"; svc_start || rc=$? ;;
    stop)    say "stopping ${SERVICE_NAME}"; svc_stop || rc=$? ;;
    restart) say "restarting ${SERVICE_NAME}"; svc_restart || rc=$? ;;
    status)
      case "$INIT_SYSTEM" in
        systemd) systemctl status "$SERVICE_NAME" --no-pager -l || rc=$? ;;
        openrc)  rc-service "$SERVICE_NAME" status || rc=$? ;;
      esac
      ;;
  esac
  if [[ "$action" == "status" ]]; then
    if command -v curl >/dev/null 2>&1; then
      local hp
      hp="$(python3 - "$CONFIG_DIR/config.json" <<'PY' 2>/dev/null || echo ""
import json, sys
try:
    print(json.load(open(sys.argv[1]))["mcp"]["port"])
except Exception:
    pass
PY
)"
      if [[ "$hp" =~ ^[0-9]+$ ]] \
         && curl -sk --max-time 2 "https://127.0.0.1:${hp}/healthz" 2>/dev/null | grep -q '"ok"'; then
        say "health check: https://127.0.0.1:${hp}/healthz OK"
      fi
    fi
  else
    [[ $rc -eq 0 ]] && say "${SERVICE_NAME} ${action}: done" || warn "${SERVICE_NAME} ${action}: service command exited $rc"
  fi
  exit "$rc"
}

detect_init_system

# ----------------------------------------------------------------------
# Embedded safe-upgrade bootstrap (mirrors upgrade.sh, interface v1)
# ----------------------------------------------------------------------
BOOTSTRAP_WORK=""
bootstrap_cleanup() { [[ -n "$BOOTSTRAP_WORK" && -d "$BOOTSTRAP_WORK" ]] && rm -rf "$BOOTSTRAP_WORK"; return 0; }

fetch_latest_tag() {
  curl -fsSL --max-time 30 \
    -H "Accept: application/vnd.github+json" \
    "$RELEASE_API_BASE/releases/latest" 2>/dev/null \
    | python3 -c "import json,sys; print(json.load(sys.stdin).get('tag_name',''))" \
    || echo ""
}

verify_manifest_signature() {  # $1=manifest $2=signature ; 0 = trusted
  local k
  for k in "$BOOTSTRAP_WORK/trusted"/*.pub; do
    if openssl pkeyutl -verify -pubin -inkey "$k" \
      -rawin -in "$1" -sigfile "$2" >/dev/null 2>&1; then
      return 0
    fi
  done
  return 1
}

fetch_verified_updater() {  # $1=tag $2=version ; sets UPDATER_PATH/MANIFEST_PATH
  local tag="$1" ver="$2" manifest_url sig_url
  manifest_url="$RELEASE_DOWNLOAD_BASE/$tag/uaeg-manifest.json"
  sig_url="$RELEASE_DOWNLOAD_BASE/$tag/uaeg-manifest.json.sig"

  say "fetching release manifest: $manifest_url"
  curl -fsSL --max-time 120 -o "$BOOTSTRAP_WORK/manifest.json" "$manifest_url" \
    || die "could not download the release manifest for $tag
(network problem, or the release is missing uaeg-manifest.json - nothing was changed)"

  say "fetching manifest signature: $sig_url"
  curl -fsSL --max-time 120 -o "$BOOTSTRAP_WORK/manifest.json.sig" "$sig_url" \
    || die "could not download the manifest signature for $tag (incomplete release; nothing was changed)"

  say "verifying manifest signature (embedded trusted keyring)"
  if ! verify_manifest_signature "$BOOTSTRAP_WORK/manifest.json" "$BOOTSTRAP_WORK/manifest.json.sig"; then
    die "RELEASE MANIFEST SIGNATURE INVALID for $tag.
The manifest is not signed by ANY trusted UAEG release key.
Possible causes: release not published by the project, artifact tampering, or a
key rotation (see docs/BOOTSTRAP.md - Recovery). NOTHING was executed or changed.
Recovery (one-time bootstrap refresh):
  curl -fsSLO $RELEASE_LATEST_BASE/install.sh
  curl -fsSLO $RELEASE_LATEST_BASE/install.sh.sha256
  sha256sum -c install.sh.sha256"
  fi

  read -r UPDATER_REL UPDATER_SHA UPDATER_SIZE UPDATER_IFACE MANIFEST_VER \
    < <(python3 - "$BOOTSTRAP_WORK/manifest.json" <<'PY'
import json, sys
try:
    m = json.load(open(sys.argv[1], encoding="utf-8"))
except ValueError:
    sys.exit(3)
def fail(msg):
    print(f"ERR {msg}", file=sys.stderr); sys.exit(2)
if m.get("product") != "uaeg":
    fail("manifest product is not 'uaeg'")
up = m.get("updater") or {}
path, sha, size, iface = up.get("path"), up.get("sha256"), up.get("size"), up.get("interface")
ver = m.get("version", "")
import re
if not ver or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+[0-9A-Za-z.-]*", ver):
    fail("manifest version missing/invalid")
if not path or "/" in path or path.startswith(".") or not path.endswith(".sh"):
    fail("manifest updater.path missing or unsafe (must be a bare .sh filename)")
if not (isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha)):
    fail("manifest updater.sha256 missing/invalid")
if not (isinstance(size, int) and 0 < size < 50_000_000):
    fail("manifest updater.size missing/invalid")
if not (isinstance(iface, int) and iface >= 1):
    fail("manifest updater.interface missing/invalid")
print(path, sha, size, iface, ver)
PY
  ) || true   # N-4 (final audit 2026-12-13): a malformed manifest previously killed the script via set -e BEFORE the crafted message below could print (read hits EOF, rc=1)
  if [[ -z "${UPDATER_REL:-}" || -z "${UPDATER_SHA:-}" || -z "${MANIFEST_VER:-}" || -z "${UPDATER_IFACE:-}" ]]; then
    die "the release manifest is malformed (no usable updater coordinates) - refusing to continue (nothing was changed)"
  fi
  if [[ "$MANIFEST_VER" != "$ver" ]]; then
    die "manifest version ($MANIFEST_VER) does not match the requested release ($ver) - refusing to continue"
  fi
  if (( UPDATER_IFACE > INSTALLER_INTERFACE )); then
    die "the updater in release $tag speaks interface v$UPDATER_IFACE, but this
installer supports up to v$INSTALLER_INTERFACE. Refresh the installer ONCE:
  curl -fsSLO $RELEASE_LATEST_BASE/install.sh
  curl -fsSLO $RELEASE_LATEST_BASE/install.sh.sha256
  sha256sum -c install.sh.sha256
(see docs/BOOTSTRAP.md - exceptional recovery; this is the only situation
that requires re-downloading this file)."
  fi

  say "downloading versioned updater: $UPDATER_REL ($tag)"
  curl -fsSL --max-time 120 -o "$BOOTSTRAP_WORK/updater.sh" \
    "$RELEASE_DOWNLOAD_BASE/$tag/$UPDATER_REL" \
    || die "could not download the updater $UPDATER_REL (nothing was changed)"

  say "verifying updater integrity (sha256 + size against the signed manifest)"
  local got_sha got_size
  got_sha="$(sha256sum "$BOOTSTRAP_WORK/updater.sh" | awk '{print $1}')"
  got_size="$(wc -c < "$BOOTSTRAP_WORK/updater.sh")"
  if [[ "$got_sha" != "$UPDATER_SHA" ]]; then
    die "UPDATER SHA-256 MISMATCH (expected $UPDATER_SHA, got $got_sha).
The downloaded updater does not match the signed manifest - refusing to
execute it. Nothing was changed."
  fi
  if [[ "$got_size" != "$UPDATER_SIZE" ]]; then
    die "updater size mismatch (expected $UPDATER_SIZE, got $got_size) - refusing to execute"
  fi

  UPDATER_PATH="$BOOTSTRAP_WORK/updater.sh"
  MANIFEST_PATH="$BOOTSTRAP_WORK/manifest.json"
}

run_bootstrap_mode() {  # $1 = upgrade | check | dry-run | rollback
  local bmode="$1"
  local cache_dir="${UAEG_UPGRADE_CACHE_DIR:-/var/lib/uaeg/upgrade}"
  local cached_updater="$cache_dir/last-updater.sh"
  local cached_manifest="$cache_dir/last-manifest.json"
  local updater_path="" manifest_path="" target_version="" target_tag=""
  local forward_args=()
  local rc=0

  command -v curl >/dev/null 2>&1 || die "curl is required (release discovery and artifact download)"
  command -v openssl >/dev/null 2>&1 || die "openssl is required (manifest signature verification)"
  command -v sha256sum >/dev/null 2>&1 || die "sha256sum is required (artifact integrity verification)"
  command -v python3 >/dev/null 2>&1 || die "python3 is required (manifest parsing)"

  # Targeting flags are valid updater flags: forward them so custom-path
  # installations are detected correctly by the updater.
  [[ -n "$FETCH_VERSION" ]] && forward_args+=(--version "$FETCH_VERSION")
  [[ $ASSUME_YES -eq 1 ]] && forward_args+=(--yes)
  [[ -n "${ROLLBACK_ID:-}" ]] && forward_args+=(--backup "$ROLLBACK_ID")
  # Only what the operator named: forwarding a default would override the
  # updater's own detection of a custom layout.
  [[ $INSTALL_DIR_GIVEN -eq 1 ]] && forward_args+=(--install-dir "$INSTALL_DIR")
  [[ $DATA_DIR_GIVEN -eq 1 ]] && forward_args+=(--data-dir "$DATA_DIR")
  [[ $CONFIG_DIR_GIVEN -eq 1 ]] && forward_args+=(--config-dir "$CONFIG_DIR")
  [[ $NO_SERVICE -eq 1 ]] && forward_args+=(--no-service)

  if [[ "$bmode" == "rollback" && -f "$cached_updater" ]]; then
    say "rollback: using the cached updater ($cached_updater)"
    updater_path="$cached_updater"
    [[ -f "$cached_manifest" ]] && manifest_path="$cached_manifest"
  else
    if [[ -n "$FETCH_VERSION" ]]; then
      target_version="${FETCH_VERSION#v}"
      target_tag="v$target_version"
    else
      say "resolving the latest published release from $RELEASE_API_BASE"
      target_tag="$(fetch_latest_tag)"
      [[ -n "$target_tag" ]] || die "could not determine the latest release
(network problem or no published releases). For offline rollback use:
  sudo bash install.sh --rollback   (uses the cached updater)"
      target_version="${target_tag#v}"
    fi
    BOOTSTRAP_WORK="$(mktemp -d /tmp/uaeg-bootstrap.XXXXXX)"
    chmod 700 "$BOOTSTRAP_WORK"
    # S22 (audit 2026-12-12): a signal handler that does not exit would
    # resume the script with the workspace already deleted. INT/TERM must
    # exit so the EXIT trap (bootstrap_cleanup) actually runs.
    trap bootstrap_cleanup EXIT
    trap 'bootstrap_cleanup; exit 129' HUP
    trap 'bootstrap_cleanup; exit 130' INT
    trap 'bootstrap_cleanup; exit 141' PIPE
    trap 'bootstrap_cleanup; exit 143' TERM
    mkdir -p "$BOOTSTRAP_WORK/trusted"
    printf '%s\n' "$_TRUSTED_KEY_1" > "$BOOTSTRAP_WORK/trusted/1.pub"
    printf '%s\n' "$_TRUSTED_KEY_2" > "$BOOTSTRAP_WORK/trusted/2.pub"
    printf '%s\n' "$_TRUSTED_KEY_3" > "$BOOTSTRAP_WORK/trusted/3.pub"
    printf '%s\n' "$_TRUSTED_KEY_4" > "$BOOTSTRAP_WORK/trusted/4.pub"
    printf '%s\n' "$_TRUSTED_KEY_5" > "$BOOTSTRAP_WORK/trusted/5.pub"
    printf '%s\n' "$_TRUSTED_KEY_6" > "$BOOTSTRAP_WORK/trusted/6.pub"
    printf '%s\n' "$_TRUSTED_KEY_7" > "$BOOTSTRAP_WORK/trusted/7.pub"
    printf '%s\n' "$_TRUSTED_KEY_8" > "$BOOTSTRAP_WORK/trusted/8.pub"
    fetch_verified_updater "$target_tag" "$target_version"
    updater_path="$UPDATER_PATH"
    manifest_path="$MANIFEST_PATH"
  fi

  [[ -n "$updater_path" && -f "$updater_path" ]] || die "no updater available for this operation
(network failed and no cached updater exists at $cached_updater)."

  export UAEG_BOOTSTRAP="1"
  export UAEG_BOOTSTRAP_FILE="$SELF_FILE"
  [[ -n "$target_version" ]] && export UAEG_TARGET_VERSION="$target_version"
  [[ -n "$target_tag" ]] && export UAEG_RELEASE_TAG="$target_tag"
  [[ -n "$manifest_path" ]] && export UAEG_MANIFEST="$manifest_path"
  export UAEG_UPDATER="$updater_path"

  local mode_flag=""
  [[ "$bmode" == "check" ]] && mode_flag="--check"
  [[ "$bmode" == "dry-run" ]] && mode_flag="--dry-run"
  [[ "$bmode" == "rollback" ]] && mode_flag="--rollback"

  say "running the verified updater: $updater_path"
  if [[ -n "$mode_flag" ]]; then
    bash "$updater_path" $mode_flag ${forward_args[@]+"${forward_args[@]}"} || rc=$?
  else
    bash "$updater_path" ${forward_args[@]+"${forward_args[@]}"} || rc=$?
  fi

  bootstrap_cleanup
  BOOTSTRAP_WORK=""

  # Post-condition: this file (the operator's installer) must be untouched.
  local self_sha_after
  self_sha_after="$(sha256sum "$SELF_FILE" 2>/dev/null | awk '{print $1}' || echo unknown)"
  if [[ "$SELF_SHA_BEFORE" != "$self_sha_after" ]]; then
    warn "the installer file changed during the operation ($SELF_FILE).
The updater is not allowed to modify it - please verify the file or re-
download it once (docs/BOOTSTRAP.md - exceptional recovery)."
  fi

  exit "$rc"
}

# ----------------------------------------------------------------------
# Unified dispatch
# ----------------------------------------------------------------------
case "$MODE_CMD" in
  start|stop|restart|status)
    cmd_service "$MODE_CMD"
    ;;
  update)
    # U-2 (2026-12-16, update-entrypoint fix): `install.sh update` on an
    # existing installation. Full source checkout -> guarded in-place
    # upgrade from THIS tree (the same preflighted, data-preserving flow
    # as --repair: version-order guard, schema probe, backup, rollback);
    # standalone installer file -> the verified release channel, exactly
    # like the bare invocation. Nothing to update -> exit 3 (same code as
    # --check, docs/UPGRADE_AND_ROLLBACK.md).
    if [[ $IS_INSTALLED -ne 1 ]]; then
      say "no existing UAEG installation detected - nothing to update"
      echo "  fresh install with : sudo bash install.sh --domain <your-domain>"
      echo "  (or a bare run)   : sudo bash install.sh"
      exit 3
    fi
    if [[ -f "$SCRIPT_DIR/pyproject.toml" ]]; then
      say "update: existing installation at $DISPATCH_INSTALL_DIR"
      say "update: upgrading IN PLACE from this source checkout ($SCRIPT_DIR)"
      say "(data and configuration preserved; older-tree-over-newer-install is refused, exit 5)"
      say "(verified-channel upgrade instead:  sudo bash install.sh --check, then bare  sudo bash install.sh)"
      FORCE_INPLACE=1
    else
      say "existing installation detected - safe upgrade via the verified release channel"
      run_bootstrap_mode "upgrade"
    fi
    ;;
  check)
    if [[ $IS_INSTALLED -eq 1 ]]; then
      say "existing installation detected - running the verified status check"
      run_bootstrap_mode "check"
    fi
    say "no existing UAEG installation detected"
    latest_rel="$(fetch_latest_tag 2>/dev/null || true)"
    [[ -n "$latest_rel" ]] && echo "  latest release : $latest_rel"
    echo "  install with   : sudo bash install.sh --domain <your-domain>"
    exit 3
    ;;
  dry-run)
    if [[ $IS_INSTALLED -eq 1 ]]; then
      if [[ $CONFIG_FLAGS_GIVEN -eq 1 ]]; then
        die "configuration flags cannot be previewed on an existing installation
with --dry-run (the safe upgrade never changes configuration). To APPLY
configuration changes use:  sudo bash install.sh --repair <flags>"
      fi
      say "existing installation detected - verified upgrade preview"
      run_bootstrap_mode "dry-run"
    fi
    echo
    printf '\033[1mFRESH INSTALL PLAN (dry-run - no changes)\033[0m\n'
    echo "  install dir    : $INSTALL_DIR"
    echo "  data dir       : $DATA_DIR"
    echo "  config dir     : $CONFIG_DIR"
    echo "  MCP port       : $MCP_PORT (public HTTPS)"
    echo "  dashboard      : $DASHBOARD_BIND:$DASHBOARD_PORT"
    echo "  TLS mode       : $TLS_MODE"
    [[ $NO_SERVICE -eq 1 ]] && echo "  service        : none (--no-service)" \
                            || echo "  service        : systemd unit '${SERVICE_NAME}.service'"
    [[ -n "$FETCH_VERSION" ]] && echo "  release        : v$FETCH_VERSION (pinned)" \
                              || echo "  release        : v$UAEG_RELEASE_VERSION (this file's release)"
    echo
    echo "run without --dry-run to install."
    exit 0
    ;;
  rollback)
    if [[ $IS_INSTALLED -eq 1 ]]; then
      run_bootstrap_mode "rollback"
    fi
    die "no UAEG installation detected - nothing to roll back"
    ;;
  repair)
    say "--repair: re-running the installer in place (persistent data preserved)"
    FORCE_INPLACE=1
    ;;
esac

# Default mode: fresh install, verified safe upgrade, or in-place flow.
if [[ "${UAEG_BOOTSTRAP:-0}" != "1" && $FORCE_INPLACE -eq 0 ]]; then
  if [[ $IS_INSTALLED -eq 1 && $BARE_INVOCATION -eq 1 ]]; then
    say "existing installation detected at $DISPATCH_INSTALL_DIR - safe upgrade via the verified release channel"
    say "(to re-run the installer in place instead, use: sudo bash install.sh --repair)"
    run_bootstrap_mode "upgrade"
  fi
else
  # Invoked inside the verified upgrade pipeline (by the updater), or --repair:
  # run the in-place installer flow below.
  :
fi

# N-2 (final audit 2026-12-13): a --repair (or config-flag-driven) IN-PLACE
# run on a CUSTOM-LAYOUT installation previously deployed a SECOND copy at
# the DEFAULT paths: the dispatch detected the real install dir but only
# used it to choose the bootstrap path, while the in-place flow kept
# $INSTALL_DIR=/opt/uaeg - the service unit was rewritten to the default
# tree and served an EMPTY database while the real installation and data
# stayed untouched on disk. Refuse with the exact re-run guidance instead.
# (The verified-upgrade path is unaffected: the updater always forwards the
# detected --install-dir/--data-dir/--config-dir coordinates.)
if [[ $IS_INSTALLED -eq 1 && ( $FORCE_INPLACE -eq 1 || $INSTALL_DIR_GIVEN -eq 0 ) \
      && ! "$DISPATCH_INSTALL_DIR" -ef "$INSTALL_DIR" ]]; then
  die "refusing this in-place run: an installation already exists at
  $DISPATCH_INSTALL_DIR
(detected from the service unit / system uaeg symlink), but this run
would deploy to the DEFAULT layout at $INSTALL_DIR - installing a SECOND
copy and re-pointing the service to it (an empty database), while your
real installation and data are left unused.
Re-run with the detected layout, e.g.:
  sudo bash install.sh --repair --install-dir '$DISPATCH_INSTALL_DIR' \
       --data-dir <its data dir> --config-dir <its config dir>
or simply use the verified safe-upgrade channel (it detects and forwards
the custom layout automatically):
  sudo bash install.sh
NOTHING was changed."
fi

# Resolve a symlinked install dir: `cp -a <link>` would back up the link only.
if [[ -L "$INSTALL_DIR" ]]; then INSTALL_DIR="$(readlink -f "$INSTALL_DIR")"; fi

say "UAEG installer starting"

# ----------------------------------------------------------------------
# A2 stage 2 (enterprise program 2026-12-13): the manual-TLS preflight
# RE-RUNS as root BEFORE the first installation mutation (the upgrade
# lock, the service stop, the application replacement). Running as root
# it can also read 0600 material the parse-time pass could not. The
# expected host is the best pre-mutation knowledge: --public-ip, else the
# EXISTING configuration's public_host (upgrades), else deferred to the
# TLS provisioning phase (which validates with the final resolved host
# through the application's own tlsutil validator).
# ----------------------------------------------------------------------
if [[ $TLS_SRC_MANUAL -eq 1 ]]; then
  _pf_host="${PUBLIC_IP:-}"
  if [[ -z "$_pf_host" && -f "$CONFIG_DIR/config.json" ]]; then
    _pf_host="$(grep -o '"public_host"[[:space:]]*:[[:space:]]*"[^"]*"' \
                "$CONFIG_DIR/config.json" 2>/dev/null \
                | head -1 | sed 's/.*:"\([^"]*\)"/\1/' || true)"
    [[ "$_pf_host" == localhost ]] && _pf_host=""   # not a meaningful SAN target
    [[ -n "$_pf_host" ]] && say "manual TLS preflight: using the existing configured host '$_pf_host' for SAN validation"
  fi
  preflight_manual_tls "${_pf_host:-}"
fi

if [[ ! -f "$SCRIPT_DIR/pyproject.toml" ]]; then
  # Standalone bootstrap (FR-002): this script was downloaded on its own
  # (checksum-verified by the operator); fetch the matching release source.
  VERSION="${FETCH_VERSION:-${UAEG_VERSION:-$UAEG_RELEASE_VERSION}}"
  # `--version v1.2.3` must mean 1.2.3: the raw value never matched the
  # manifest, which silently skipped the signed source archive below.
  VERSION="${VERSION#v}"
  # v0.4.1: a standalone --repair must never fetch its own (possibly older)
  # pinned release over a NEWER installed application (incident 2026-11-08
  # variant: old downloaded installer + newer installation). Check the pin
  # against the installed version BEFORE downloading anything.
  STANDALONE_INST_VER="$(installed_app_version)"
  if [[ -n "$STANDALONE_INST_VER" ]] \
     && ver_gt "$STANDALONE_INST_VER" "${VERSION#v}" \
     && [[ "${UAEG_ALLOW_DOWNGRADE:-0}" != "1" ]]; then
    die "REFUSING to --repair with a standalone installer pinned to v${VERSION#v}
while the installed application is NEWER (v$STANDALONE_INST_VER at $INSTALL_DIR).
Deploying this file's source would be a silent downgrade - the exact mechanism
of the 2026-11-08 production incident (older config schema rejecting the
existing 'dashboard.tls' field). NOTHING was changed.

Recovery:
  a) safe upgrade to the latest release with THIS file:  sudo bash install.sh
  b) get the current installer once:
       curl -fsSLO $RELEASE_LATEST_BASE/install.sh
       curl -fsSLO $RELEASE_LATEST_BASE/install.sh.sha256
       sha256sum -c install.sh.sha256" 5
  fi
  say "standalone installer: fetching UAEG v${VERSION} source from GitHub"
  command -v curl >/dev/null 2>&1 || die "curl is required for standalone installation"
  # N-13 (final audit 2026-12-13): the same tool preflight as the bootstrap
  # path - on a host without openssl/sha256sum/python3 the run previously
  # died deep inside manifest verification with the misleading message
  # 'RELEASE MANIFEST SIGNATURE INVALID'.
  command -v openssl >/dev/null 2>&1 || die "openssl is required (manifest signature verification)"
  command -v sha256sum >/dev/null 2>&1 || die "sha256sum is required (artifact integrity verification)"
  command -v python3 >/dev/null 2>&1 || die "python3 is required (manifest parsing)"
  TMP_SRC="$(mktemp -d /tmp/uaeg-bootstrap.XXXXXX)"
  # S25 (audit 2026-12-12): the EXIT trap releases the fetched tree on
  # every exit path (replaced later by the rollback trap, which also
  # calls cleanup_tmp_src).
  trap cleanup_tmp_src EXIT

  # P1-2 (enterprise re-audit 2026-12-13): the fresh-install source fetch
  # is now COVERED BY THE RELEASE SIGNATURE. Previously the application
  # source (which runs as root) was extracted from GitHub's auto-generated
  # archive protected ONLY by TLS, even though a signed manifest pinning
  # that exact release exists - weaker trust than the upgrade path for the
  # same artifact class. Order: (1) fetch + Ed25519-verify the signed
  # manifest for this version, (2) when it pins a source archive
  # (v1.1.0+), download THAT asset and verify sha256+size, (3) fall back
  # to the auto-archive for older releases, verifying the extracted
  # install.sh/upgrade.sh against the manifest pins (partial coverage,
  # loudly stated).
  rel_tag="v${VERSION#v}"
  manifest_json="$TMP_SRC/manifest.json" manifest_sig="$TMP_SRC/manifest.json.sig"
  # Materialize the embedded keyring for verification: the bootstrap mode
  # writes it under BOOTSTRAP_WORK, but this STANDALONE path runs before
  # bootstrap mode ever initializes it (verify_manifest_signature reads
  # "$BOOTSTRAP_WORK/trusted"/*.pub - an empty glob would fail CLOSED, but
  # with a confusing message; make the trusted dir explicit here).
  STANDALONE_TRUSTED="$TMP_SRC/trusted"
  mkdir -p "$STANDALONE_TRUSTED"
  printf '%s\n' "$_TRUSTED_KEY_1" > "$STANDALONE_TRUSTED/1.pub"
  printf '%s\n' "$_TRUSTED_KEY_2" > "$STANDALONE_TRUSTED/2.pub"
  printf '%s\n' "$_TRUSTED_KEY_3" > "$STANDALONE_TRUSTED/3.pub"
  printf '%s\n' "$_TRUSTED_KEY_4" > "$STANDALONE_TRUSTED/4.pub"
  printf '%s\n' "$_TRUSTED_KEY_5" > "$STANDALONE_TRUSTED/5.pub"
  printf '%s\n' "$_TRUSTED_KEY_6" > "$STANDALONE_TRUSTED/6.pub"
  printf '%s\n' "$_TRUSTED_KEY_7" > "$STANDALONE_TRUSTED/7.pub"
  printf '%s\n' "$_TRUSTED_KEY_8" > "$STANDALONE_TRUSTED/8.pub"
  say "fetching the signed release manifest for $rel_tag"
  if curl -fsSL --max-time 120 -o "$manifest_json" \
       "$RELEASE_DOWNLOAD_BASE/$rel_tag/uaeg-manifest.json" \
     && curl -fsSL --max-time 120 -o "$manifest_sig" \
       "$RELEASE_DOWNLOAD_BASE/$rel_tag/uaeg-manifest.json.sig"; then
    if ! BOOTSTRAP_WORK="$TMP_SRC" verify_manifest_signature "$manifest_json" "$manifest_sig"; then
      die "RELEASE MANIFEST SIGNATURE INVALID for $rel_tag.
The manifest is not signed by ANY trusted UAEG release key - the source
fetch is refused. Nothing was executed or changed."
    fi
    read -r SRC_ARCHIVE_PATH SRC_ARCHIVE_SHA SRC_ARCHIVE_SIZE SRC_ARCHIVE_VER \
      < <(python3 - "$manifest_json" <<'PY' 2>/dev/null || true
import json, sys
try:
    m = json.load(open(sys.argv[1], encoding="utf-8"))
except (OSError, ValueError):
    raise SystemExit(0)
src = (m.get("source") or {}).get("archive") or {}
path, sha, size = src.get("path"), src.get("sha256"), src.get("size")
ver = m.get("version", "")
if path and sha and isinstance(size, int) and path.endswith(".tar.gz"):
    print(path, sha, size, ver)
PY
) || true
    if [[ -n "${SRC_ARCHIVE_PATH:-}" && -n "${SRC_ARCHIVE_SHA:-}" && "$SRC_ARCHIVE_VER" == "$VERSION" ]]; then
      say "downloading the signed source archive: $SRC_ARCHIVE_PATH"
      # Neutral local name: the extraction target dir below is located via
      # the 'uaeg-*' glob and must not collide with the archive file.
      src_archive="$TMP_SRC/source-archive.tar.gz"
      curl -fsSL --max-time 300 -o "$src_archive" \
        "$RELEASE_DOWNLOAD_BASE/$rel_tag/$SRC_ARCHIVE_PATH" \
        || die "could not download the source archive $SRC_ARCHIVE_PATH (nothing was changed)"
      got_arc_sha=""; got_arc_size=""
      got_arc_sha="$(sha256sum "$src_archive" | awk '{print $1}')"
      got_arc_size="$(wc -c < "$src_archive")"
      [[ "$got_arc_sha" == "$SRC_ARCHIVE_SHA" ]] \
        || die "SOURCE ARCHIVE SHA-256 MISMATCH (expected $SRC_ARCHIVE_SHA, got $got_arc_sha).
The downloaded source does not match the SIGNED manifest - refusing to install."
      [[ "$got_arc_size" == "$SRC_ARCHIVE_SIZE" ]] \
        || die "source archive size mismatch (expected $SRC_ARCHIVE_SIZE, got $got_arc_size)"
      say "source archive verified against the signed manifest (${got_arc_sha:0:16}...)"
      tar -C "$TMP_SRC" -xzf "$src_archive"
    else
      # Older release (pre source-pinning): auto-archive, but the extracted
      # installer scripts are still verified against the manifest pins.
      say "release predates source archiving - using the GitHub archive"
      # N-5 (final audit 2026-12-13): a fetch/extract failure previously
      # died silently via set -e (curl|tar) with no actionable message.
      curl -fsSL "https://github.com/smahud/uaeg/archive/refs/tags/${rel_tag}.tar.gz" \
        | tar -C "$TMP_SRC" -xz \
        || die "could not fetch/extract the release archive for $rel_tag (network issue or the tag vanished). Re-run, or bootstrap the current release: sudo bash install.sh"
      probe_dir=""
      probe_dir="$(echo "$TMP_SRC"/uaeg-*)"
      python3 - "$manifest_json" "$probe_dir" "$VERSION" <<'PY' || die "the extracted release does NOT match the signed manifest - refusing to install (nothing was changed)"
import hashlib, json, sys
from pathlib import Path
m = json.load(open(sys.argv[1], encoding="utf-8"))
src_dir, version = Path(sys.argv[2]), sys.argv[3]
if str(m.get("version", "")) != version:
    sys.exit(f"the signed manifest is for v{m.get('version')}, not v{version}")
problems = []
for name in ("install.sh", "upgrade.sh"):
    pinned = (m.get("assets") or {}).get(name) or {}
    want = (pinned.get("sha256") or "").lower()
    if not want:
        continue
    f = src_dir / name
    if not f.is_file():
        problems.append(f"{name} missing from the extracted archive")
        continue
    got = hashlib.sha256(f.read_bytes()).hexdigest()
    if got != want:
        problems.append(f"{name}: extracted {got[:16]}... != manifest pin {want[:16]}...")
if problems:
    for p in problems:
        print(f"  MISMATCH: {p}", file=sys.stderr)
    raise SystemExit(1)
print("  extracted install.sh/upgrade.sh match the signed manifest (source pinning unavailable for this release)")
PY
    fi
  else
    die "could not download the release manifest for $rel_tag from the release channel - refusing an UNVERIFIED source fetch (nothing was changed). Manual recovery: follow the documented one-time bootstrap refresh in docs/BOOTSTRAP.md"
  fi
  SCRIPT_DIR="$(echo "$TMP_SRC"/uaeg-*)"
  [[ -f "$SCRIPT_DIR/pyproject.toml" ]] || die "downloaded release archive is missing pyproject.toml"
  say "source ready: $SCRIPT_DIR (signature-verified)"
fi

# ----------------------------------------------------------------------
# P0 preflight (v0.4.1): the in-place flow must never deploy older or
# configuration-incompatible source over an existing installation.
#
# Production incident 2026-11-08 (host.zerotier.my.id): `install.sh --repair`
# was run from a stale checkout whose src/uaeg/config.py predated the
# dashboard `tls` field (added in v0.3.0). The old source was copied over
# /opt/uaeg, the venv was re-pointed at it (pip install -e), and only THEN
# was the existing (v0.3.0+ schema) configuration validated ->
# "DashboardConfig.__init__() got an unexpected keyword argument 'tls'"
# -> failed repair, stopped service, rollback. Both guards below run
# BEFORE the service is stopped and before any application, venv or
# configuration byte is touched.
# ----------------------------------------------------------------------
preflight_inplace_safety() {
  local src_ver inst_ver
  inst_ver="$(installed_app_version)"
  [[ -n "$inst_ver" ]] || return 0   # no existing installation: fresh install

  src_ver="$(pyproject_version "$SCRIPT_DIR/pyproject.toml")"

  # -- guard 1: refuse to deploy older source over a newer installation --
  if [[ -n "$src_ver" ]] && ver_gt "$inst_ver" "$src_ver"; then
    if [[ "${UAEG_ALLOW_DOWNGRADE:-0}" == "1" ]]; then
      warn "UAEG_ALLOW_DOWNGRADE=1: deploying OLDER source (v$src_ver from $SCRIPT_DIR)
over the installed v$inst_ver, as explicitly requested by the operator"
    else
      die "REFUSING to deploy OLDER source over the installed application.

  installed application : v$inst_ver  ($INSTALL_DIR)
  source to be deployed : v$src_ver  ($SCRIPT_DIR)

This is exactly the mechanism of the 2026-11-08 production incident: an
older schema rejected the existing configuration ('dashboard.tls') AFTER
the application had already been replaced. NOTHING was changed.

Recovery:
  a) safe upgrade to a published release:  sudo bash install.sh [--version X.Y.Z]
  b) repair the installed version: run this installer from a checkout of
     v$inst_ver:   git fetch --tags && git checkout v$inst_ver
  c) intentional downgrade:  sudo bash upgrade.sh --version $src_ver --allow-downgrade" 5
    fi
  else
    say "preflight: source v${src_ver:-unknown} vs installed v$inst_ver - version order OK"
  fi

  # -- guard 2: the staged schema must accept the EXISTING configuration --
  local cfg_file="$CONFIG_DIR/config.json"
  [[ -f "$cfg_file" ]] || return 0
  local venv_py="$INSTALL_DIR/.venv/bin/python"
  [[ -x "$venv_py" ]] || return 0

  local stage probe out rc=0
  stage="$(mktemp -d /tmp/uaeg-preflight.XXXXXX)" \
    || die "could not create the preflight staging directory"
  chmod 700 "$stage"
  tar -C "$SCRIPT_DIR" -cf - \
    --exclude=.git --exclude=.venv --exclude='*.egg-info' \
    --exclude=__pycache__ --exclude=.pytest_cache --exclude=dist --exclude=build \
    . | tar -C "$stage" -xf -
  probe="$stage/config-probe.json"
  cp "$cfg_file" "$probe"

  # The probe imports uaeg.config FROM THE STAGED SOURCE (the injected
  # PYTHONPATH precedes site-packages and the editable install) using the
  # EXISTING venv interpreter with a sanitized environment: an operator's
  # PYTHONPATH or a stray package in the working directory must never
  # shadow the code that is about to be deployed. Only the exact incident
  # shape can fail here: newer-schema config vs older/different schema.
  out="$(env -u PYTHONPATH -u UAEG_CONFIG -u UAEG_DATA_DIR \
          PYTHONPATH="$stage/src" "$venv_py" -P - "$probe" "$stage/src" <<'PY' 2>&1
import sys
from pathlib import Path

import uaeg
import uaeg.config

expected_src = Path(sys.argv[2]).resolve()
origin = Path(uaeg.__file__).resolve()
if not origin.is_relative_to(expected_src):
    print(
        f"RUNTIME_MISMATCH: the probe interpreter loaded uaeg from {origin}, "
        f"not from the staged source {expected_src}. A stale package "
        "(PYTHONPATH, working directory or site-packages) is shadowing "
        "the source that is about to be deployed."
    )
    sys.exit(7)

try:
    uaeg.config.Config.load(sys.argv[1])  # load + validate with the STAGED schema
except uaeg.config.ConfigError as exc:
    print(f"CONFIG_INCOMPATIBLE: {exc}")
    sys.exit(6)

print(f"SCHEMA_OK uaeg={uaeg.__version__}")
PY
)" || rc=$?
  rm -rf "$stage"
  if [[ $rc -ne 0 || "$out" != SCHEMA_OK* ]]; then
    die "the existing configuration is NOT compatible with the source about to be deployed.

  source to be deployed : v${src_ver:-unknown} ($SCRIPT_DIR)
  existing configuration : $cfg_file

$out

NOTHING was changed: this check runs BEFORE the service is stopped and
before any application file is replaced. The source's configuration schema
does not accept a field that the existing configuration contains (the
2026-11-08 incident class: an older DashboardConfig rejected 'dashboard.tls').
Recovery:
  a) run this installer from a CURRENT checkout:
       git fetch --tags && git checkout v$inst_ver
  b) safe upgrade to a published release:  sudo bash install.sh
  c) deliberate downgrade to a schema-incompatible version additionally
     requires reconciling the configuration BY HAND first (the installer
     never edits the existing configuration): back it up, remove the
     fields the target version does not know, then re-run with
     UAEG_ALLOW_DOWNGRADE=1  (supported path: sudo bash upgrade.sh
     --version $src_ver --allow-downgrade)"
  fi
  say "preflight: existing configuration accepted by the staged schema ($out)"
}
preflight_inplace_safety

# ----------------------------------------------------------------------
# OS detection + package-manager abstraction (v1.1.0, docs/OS_SUPPORT.md)
#
# One installer, three Linux families. Every system-level step below is
# selected from these two variables (OS_FAMILY + PKG_MANAGER), so adding a
# distribution means mapping its /etc/os-release ID to a family - nothing
# else. UAEG_OS_RELEASE_FILE lets tests point detection at fixtures.
# --- OS DETECTION BEGIN (tests exercise the functions below) ---
OS_FAMILY="unknown"          # debian | rhel | alpine | unknown
OS_ID=""
OS_VERSION_ID=""
OS_PRETTY_NAME="unknown"
PKG_MANAGER=""              # apt-get | dnf | yum | apk ("" for debian: direct)
PYTHON_BIN=""               # selected >= 3.11 interpreter (select_python3)

detect_os() {
  local rel="${UAEG_OS_RELEASE_FILE:-/etc/os-release}"
  OS_ID=""; OS_VERSION_ID=""; OS_PRETTY_NAME="unknown"
  if [[ -r "$rel" ]]; then
    # shellcheck disable=SC1090
    . "$rel"
    OS_ID="${ID:-unknown}"
    OS_VERSION_ID="${VERSION_ID:-}"
    OS_PRETTY_NAME="${PRETTY_NAME:-unknown}"
  fi
  case "${ID:-}" in
    debian|ubuntu|devuan|linuxmint|kali|raspbian|pop|astra) OS_FAMILY="debian" ;;
    rhel|redhat|fedora|centos|rocky|almalinux|ol|amzn|amzn2|cloudlinux|virtuozzo|nobara|scientific|anolis|openeuler) OS_FAMILY="rhel" ;;
    alpine) OS_FAMILY="alpine" ;;
    *)
      # ID_LIKE carries the ancestry on derivatives (e.g. "rhel fedora").
      case " ${ID_LIKE:-} " in
        *" debian "*|*" ubuntu "*) OS_FAMILY="debian" ;;
        *" rhel "*|*" fedora "*|*" centos "*) OS_FAMILY="rhel" ;;
        *" alpine "*) OS_FAMILY="alpine" ;;
        *) OS_FAMILY="unknown" ;;
      esac
      ;;
  esac
  PKG_MANAGER=""
  case "$OS_FAMILY" in
    rhel)
      if command -v dnf >/dev/null 2>&1; then PKG_MANAGER="dnf"
      elif command -v yum >/dev/null 2>&1; then PKG_MANAGER="yum"
      fi
      ;;
  esac
}

# Unsupported hosts get a clear, actionable refusal instead of a confusing
# late failure (Windows support is in preparation: docs/WINDOWS_SUPPORT.md).
detect_windows_or_unsupported() {
  case "$(uname -s 2>/dev/null)" in
    MINGW*|MSYS*|CYGWIN*|Windows_NT)
      die "this is a Windows host (Git Bash / MSYS / Cygwin detected).
Native Windows support (Windows 10/11) is in PREPARATION - see
docs/WINDOWS_SUPPORT.md for the design and the WSL2 interim path.
On Windows today: use WSL2 with a Debian, RHEL-family or Alpine
distribution and run this installer inside it." ;;
    Darwin)
      die "macOS is not supported. Use a Linux VPS (Debian 12/13, RHEL 8+,
Alpine 3.19+)." ;;
  esac
}

# Package-manager wrappers. These are the ONLY places that invoke a
# distro package manager (the CI installer job and the upgrade-contract
# suite patch these functions to no-ops for hermetic runs).
pkg_refresh() {
  case "$OS_FAMILY" in
    debian) DEBIAN_FRONTEND=noninteractive apt-get update -qq ;;
    rhel)   $PKG_MANAGER makecache >/dev/null 2>&1 || true ;;
    alpine) apk update --quiet >/dev/null ;;
  esac
}
pkg_install() {  # packages...
  case "$OS_FAMILY" in
    debian) DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$@" >/dev/null ;;
    rhel)   $PKG_MANAGER install -y "$@" >/dev/null ;;
    alpine) apk add --quiet "$@" >/dev/null ;;
  esac
}

# select_python3: pick a >= 3.11 interpreter. RHEL 8/9 ship python3 = 3.6/
# 3.9 by default but offer python3.11 / python3.12 / python3.13 AppStreams;
# Debian 12+/Ubuntu 24.04+/Alpine 3.19+ default python3 already qualifies
# (Ubuntu 22.04 ships 3.10: a separately installed python3.11+ is picked up).
select_python3() {
  local candidates=(python3 python3.13 python3.12 python3.11)
  local c
  for c in "${candidates[@]}"; do
    command -v "$c" >/dev/null 2>&1 || continue
    if "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      PYTHON_BIN="$(command -v "$c")"
      return 0
    fi
  done
  # The system default is too old: install the distro's newer interpreter
  # package (RHEL AppStreams cover every supported major).
  if [[ "$OS_FAMILY" == "rhel" ]]; then
    for c in python3.13 python3.12 python3.11; do
      if pkg_install "$c" "$c-pip" 2>/dev/null; then
        if command -v "$c" >/dev/null 2>&1 \
           && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
          PYTHON_BIN="$(command -v "$c")"
          return 0
        fi
      fi
    done
  fi
  die "Python >= 3.11 is required (default python3: $(python3 --version 2>&1 || echo missing)).
Install a supported interpreter on ${OS_PRETTY_NAME}:
  Debian/Ubuntu : apt-get install python3 python3-venv
  RHEL family   : dnf install python3.12 python3.12-pip   (or python3.11)
  Alpine        : apk add python3 py3-pip"
}

# Base dependencies per family. git: the safe-upgrade updater stages every
# release via git; iproute2: bind-address detection (`ip route get`, `ss`);
# bash on Alpine: the default exec.shell (/bin/bash) and this installer.
install_base_dependencies() {
  say "installing system dependencies (OS family: $OS_FAMILY)"
  pkg_refresh
  case "$OS_FAMILY" in
    debian)
      pkg_install python3 python3-venv python3-pip openssl curl ca-certificates git iproute2
      ;;
    rhel)
      pkg_install python3 python3-pip openssl curl ca-certificates git tar iproute2
      ;;
    alpine)
      pkg_install bash python3 py3-pip openssl curl ca-certificates git tar iproute2
      ;;
  esac
  select_python3
}
# --- OS DETECTION END ---

detect_windows_or_unsupported
detect_os

case "$OS_FAMILY" in
  debian|rhel|alpine)
    say "detected OS: ${OS_PRETTY_NAME} (family: ${OS_FAMILY}${OS_VERSION_ID:+, version $OS_VERSION_ID})"
    ;;
  *)
    warn "unsupported or unrecognized OS: ${OS_PRETTY_NAME} (id=${OS_ID:-unknown})"
    warn "supported families: Debian-based, RHEL-based (Rocky/Alma/Fedora/...), Alpine 3.19+"
    if [[ $ASSUME_YES -eq 1 ]]; then
      warn "continuing anyway (--yes)"
    else
      crc=0
      confirm_ask "Continue anyway? [y/N] " || crc=$?
      if [[ $crc -eq 1 ]]; then
        die "aborted"
      fi
      if [[ $crc -ne 0 ]]; then
        die "no confirmation was received: stdin is not a terminal, there is no
controlling terminal (/dev/tty), and no answer was piped in. Run the
installer from an interactive terminal, or pass --yes."
      fi
    fi
    ;;
esac

install_base_dependencies

# ----------------------------------------------------------------------
# Upgrade/install lock (audit 2026-12-12, S11): two concurrent mutating
# operations (operator SSH + an agent-initiated upgrade, or cron) would
# interleave backups, fight over the venv and race the rollback logic.
# The updater holds this lock and passes UAEG_UPGRADE_LOCK_HELD=1 to the
# installer it launches, so the child does not deadlock against its parent.
# ----------------------------------------------------------------------
UPGRADE_LOCK_FILE="${UAEG_UPGRADE_LOCK:-/var/lock/uaeg-upgrade.lock}"
acquire_upgrade_lock() {
  [[ "${UAEG_UPGRADE_LOCK_HELD:-0}" == "1" ]] && return 0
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
    die "another UAEG install/upgrade appears to be running (lock: $UPGRADE_LOCK_FILE).
If you are certain that none is, remove the lock file and retry."
  fi
  say "acquired the install/upgrade lock ($UPGRADE_LOCK_FILE)"
}
acquire_upgrade_lock

# ----------------------------------------------------------------------
# Application installation (with upgrade rollback)
# ----------------------------------------------------------------------
if [[ -d "$INSTALL_DIR" && -f "$INSTALL_DIR/.uaeg-installed" ]]; then
  UPGRADING=1
  say "existing installation found at $INSTALL_DIR - upgrading in place"
  if [[ $NO_SERVICE -eq 0 ]] && svc_active; then
    SERVICE_WAS_ACTIVE=1
    svc_stop || true
    # v0.4.1: replacing application files under a live service must never
    # happen; a hung stop is a hard pre-mutation failure (was `|| true`).
    if svc_active; then
      die "could not stop the running '$SERVICE_NAME' service - refusing to
replace application files under a live service. Investigate:
  systemctl status $SERVICE_NAME
  journalctl -u $SERVICE_NAME -n 50 --no-pager"
    fi
  fi
fi

CONFIG_FILE="$CONFIG_DIR/config.json"

# Rollback on failure: an interrupted upgrade must never leave the VPS with
# a stopped service, a half-replaced application or a reset configuration.
rollback() {
  local status=$?
  # See updater.sh on_exit: a dropped SSH session (HUP, dead output) must not
  # cut the rollback short.
  trap '' HUP INT TERM PIPE
  if [[ $status -ne 0 ]] && ! { { echo; } 2>/dev/null && echo >&2; }; then
    exec >>/var/log/uaeg-install-rollback.log 2>&1 || exec >/dev/null 2>&1 || true
  fi
  cleanup_tmp_src
  # N-10 (final audit 2026-12-13): the deploy step's staged source and
  # file-list temp dirs are removed on EVERY exit path (previously only
  # the happy path cleaned them; a mid-deploy failure leaked both).
  [[ -n "${STAGE_DIR:-}" && -d "$STAGE_DIR" ]] && rm -rf "$STAGE_DIR"
  [[ -n "${LIST_DIR:-}" && -d "$LIST_DIR" ]] && rm -rf "$LIST_DIR"
  if [[ $SUCCEEDED -eq 1 ]]; then
    # N-6 (final audit 2026-12-13): a failure AFTER the verified success
    # point (firewall hints, final output) must not claim or perform a
    # rollback - the installation itself is complete and consistent.
    # The old code 'restored' only the old CONFIG under the NEW app here,
    # leaving an inconsistent hybrid state with a misleading message.
    if [[ $status -ne 0 ]]; then
      warn "a post-installation step failed (see above) - the installation itself SUCCEEDED and was NOT rolled back"
    fi
    exit $status
  fi
  if [[ $status -ne 0 && $UPGRADING -eq 1 ]]; then
    warn "installation failed - rolling back to the previous working state"
    if [[ -n "$CONFIG_BACKUP" && -f "$CONFIG_BACKUP" && -f "$CONFIG_FILE" ]]; then
      if cp "$CONFIG_BACKUP" "$CONFIG_FILE"; then
        say "restored previous configuration from $CONFIG_BACKUP"
      else
        warn "could not restore the configuration backup - restore manually from $CONFIG_BACKUP"
      fi
    fi
    if [[ -n "$APP_BACKUP" && -d "$APP_BACKUP" ]]; then
      # P2 (audit 2026-12-13, F-04): the old rollback did rm -rf live;
      # mv backup. A SIGKILL or ENOSPC during the cp -a could leave a
      # PARTIAL backup tree that still passed the -d check - destroying the
      # working installation. Only a backup with the completeness marker
      # (written after cp -a finished) is trusted, and restoration is
      # rename-aside: move the broken tree out of the way, move the backup
      # in, and only then delete the aside.
      if [[ -f "$APP_BACKUP/.backup-complete" ]]; then
        local aside="${INSTALL_DIR}.broken-$$"
        if mv "$INSTALL_DIR" "$aside" 2>/dev/null && mv "$APP_BACKUP" "$INSTALL_DIR"; then
          rm -rf "$aside"
          say "restored previous application files"
        elif [[ -d "$aside" && ! -e "$INSTALL_DIR" ]]; then
          mv "$aside" "$INSTALL_DIR"
          warn "could not restore the application backup - recover manually from $APP_BACKUP"
        else
          warn "could not restore application backup - recover manually from $APP_BACKUP"
        fi
      else
        warn "application backup $APP_BACKUP is INCOMPLETE (interrupted copy)"
        warn "the live application was left in place - inspect $APP_BACKUP before removing it"
      fi
    fi
    if [[ $SERVICE_WAS_ACTIVE -eq 1 && $NO_SERVICE -eq 0 ]]; then
      svc_restart \
        || warn "could not restart the previous service - start it manually:  uaeg serve (or the service manager command for ${INIT_SYSTEM})"
    fi
  elif [[ $status -ne 0 && $UPGRADING -eq 0 ]]; then
    # N-6 (final audit 2026-12-13): a failed FRESH install has no previous
    # state to restore - the old message claimed a rollback that never
    # happened, hiding the half-installed tree. State it honestly.
    warn "fresh installation FAILED - there is no previous installation to roll back to"
    warn "the partially installed tree remains at $INSTALL_DIR; fix the cause and re-run, or remove it:"
    warn "  rm -rf '$INSTALL_DIR'"
    # Nothing configured yet: drop the "installed" markers so that the advised
    # re-run is a fresh install again instead of an upgrade doomed to fail.
    if [[ ! -f "$CONFIG_DIR/config.json" ]]; then
      rm -f "$INSTALL_DIR/.uaeg-installed" "$INSTALL_DIR/.venv/bin/uaeg"
    fi
  fi
  exit $status
}
trap rollback EXIT

if [[ $UPGRADING -eq 1 ]]; then
  # P2 (F-04): remove upgrade backups abandoned by an earlier interrupted
  # run (SIGKILL/power loss prevented the cleanup) - older than one day.
  find "$(dirname "$INSTALL_DIR")" -maxdepth 1 -type d \
    -name "$(basename "$INSTALL_DIR").upgrade-bak-*" -mtime +1 \
    -exec rm -rf {} + 2>/dev/null || true
  APP_BACKUP="${INSTALL_DIR}.upgrade-bak-$(date +%Y%m%d-%H%M%S)"
  say "backing up the current application (rollback safety): $APP_BACKUP"
  # P2 (F-04): disk-space preflight before the cp -a - ENOSPC mid-copy is
  # the classic upgrade failure and previously left a partial backup that
  # the rollback could then not distinguish from a complete one.
  _needed_kb=$(( $(du -sk "$INSTALL_DIR" 2>/dev/null | awk '{print $1}') + 4096 ))
  _free_kb="$(df -Pk "$(dirname "$INSTALL_DIR")" 2>/dev/null | awk 'NR==2{print $4}')"
  if [[ -n "$_free_kb" ]] && [[ "$_free_kb" -lt "$_needed_kb" ]]; then
    die "insufficient disk space for the upgrade backup: need ~$(( _needed_kb / 1024 )) MiB, have $(( _free_kb / 1024 )) MiB - free space and re-run"
  fi
  if cp -a "$INSTALL_DIR" "$APP_BACKUP"; then
    # Completeness marker: the rollback only ever trusts a finished backup.
    touch "$APP_BACKUP/.backup-complete"
  else
    rm -rf "$APP_BACKUP"
    die "could not back up the current application (disk full?) - upgrade aborted, NOTHING was changed"
  fi
fi

# v1.1.0 (audit 2026-12-12, S13): deploy from a staged copy and PRUNE files
# that no longer exist in the new source. The previous tar-only overlay
# left files from older versions in $INSTALL_DIR (stale modules stayed
# importable through the editable install). The .venv is explicitly
# preserved: upgrades must never force a full venv rebuild.
say "installing application to $INSTALL_DIR"
STAGE_DIR="$(mktemp -d /tmp/uaeg-app-stage.XXXXXX)"
chmod 0700 "$STAGE_DIR"
tar -C "$SCRIPT_DIR" -cf - \
  --exclude=.git --exclude=.venv --exclude='*.egg-info' \
  --exclude=__pycache__ --exclude=.pytest_cache --exclude=dist --exclude=build \
  . | tar -C "$STAGE_DIR" -xf -
touch "$STAGE_DIR/.uaeg-installed"
chmod -R go-w "$STAGE_DIR"
mkdir -p "$INSTALL_DIR"
LIST_DIR="$(mktemp -d /tmp/uaeg-app-lists.XXXXXX)"
chmod 0700 "$LIST_DIR"
# P1 (audit 2026-12-13, F-01): the stale-file prune must NEVER delete
# operator-owned state. A --data-dir/--config-dir located INSIDE
# $INSTALL_DIR (a supported layout: e.g. --install-dir /opt/uaeg
# --data-dir /opt/uaeg/data) puts uaeg.db, TLS keys, dashboard-pass.json
# and the jobs/ tree under the pruned tree - without these excludes,
# `install.sh --repair` deleted the live database/keys while the updater
# path only survived by accident (its keys-identical check rolled back).
PRUNE_EXCLUDES=()
_prune_exclude() {  # $1 = an absolute path to exclude (relative to INSTALL_DIR)
  local rel=""
  # python3, not `realpath --relative-to`: BusyBox (Alpine) lacks the option,
  # and the resulting empty path silently disabled this protection.
  rel="$(python3 -c 'import os, sys
print(os.path.relpath(os.path.realpath(sys.argv[2]), os.path.realpath(sys.argv[1])))' \
    "$INSTALL_DIR" "$1")" && [[ -n "$rel" ]] \
    || die "cannot determine whether '$1' lies inside $INSTALL_DIR - refusing to prune stale files"
  case "$rel" in
    # N-16 (final audit 2026-12-13): a data/config dir EQUAL to the install
    # dir is a degenerate layout. rel="." previously produced an EMPTY
    # exclude pattern, so the stale-file prune deleted the database, TLS
    # material and job artifacts living under the application tree. Fail
    # closed instead.
    ".") die "refusing this layout: '$1' is the SAME directory as the install dir ($INSTALL_DIR) - the stale-file prune could destroy the database/TLS/job data. Use a --data-dir/--config-dir OUTSIDE the application tree." ;;
    ../*|"../"|"..") return 0 ;;   # outside the install dir: nothing to do
  esac
  PRUNE_EXCLUDES+=(! -path "./${rel}" ! -path "./${rel}/*")
}
_prune_exclude "$DATA_DIR"
_prune_exclude "$CONFIG_DIR"
( cd "$STAGE_DIR"   && find . -type f ! -name .uaeg-installed | LC_ALL=C sort ) > "$LIST_DIR/keep"
( cd "$INSTALL_DIR" && find . -type f \
    ! -path './.venv/*' ! -name '.uaeg-installed' "${PRUNE_EXCLUDES[@]}" \
    | LC_ALL=C sort ) > "$LIST_DIR/have"
# stale = present in the installation, absent from the new source.
#
# R1 (2026-12-16 live incident, Debian 13 / id_ID.UTF-8): this set
# difference used `comm -13`. `comm` compares lines with the COLLATING
# SEQUENCE OF ITS OWN LOCALE (strcoll) - while both lists above are
# byte-ordered (`LC_ALL=C sort`). For every non-C UTF-8 locale those two
# orders DISAGREE (bytewise "./README.md" < "./docs/" while collated
# "./docs/" < "./README.md"), so comm diagnosed "berkas 1/2 ada dalam
# keadaan tidak terurut" + "input is not in sorted order", exited 1, and
# `set -e -o pipefail` turned the prune step into a failed installation ->
# full rollback on a healthy host. Two independent hardenings:
#   (1) the difference is computed with awk: no sorted-input requirement
#       and no collation, so no operator locale can break the prune;
#   (2) the awk-less fallback re-sorts BOTH lists under LC_ALL=C and runs
#       comm itself under LC_ALL=C (byte collation == byte sort == safe).
# Fail-closed guard first: an EMPTY `keep` list would mark EVERY installed
# file stale - a broken/empty source checkout must never prune the live
# installation away.
if [[ ! -s "$LIST_DIR/keep" ]]; then
  die "internal error: the staged source file list is empty - refusing to prune (every installed file would look stale). Inspect the source checkout at $SCRIPT_DIR and re-run."
fi
STALE_LIST="$LIST_DIR/stale"
if command -v awk >/dev/null 2>&1; then
  awk 'FILENAME == ARGV[1] { seen[$0] = 1; next } !($0 in seen)' \
    "$LIST_DIR/keep" "$LIST_DIR/have" > "$STALE_LIST"
else
  LC_ALL=C sort -o "$LIST_DIR/keep" "$LIST_DIR/keep"
  LC_ALL=C sort -o "$LIST_DIR/have" "$LIST_DIR/have"
  LC_ALL=C comm -13 "$LIST_DIR/keep" "$LIST_DIR/have" > "$STALE_LIST"
fi
while IFS= read -r stale; do
  rm -f "$INSTALL_DIR/$stale"
done < "$STALE_LIST"
rm -rf "$LIST_DIR"
# overlay (the venv, config and data are never part of the source tree)
tar -C "$STAGE_DIR" -cf - . | tar -C "$INSTALL_DIR" -xf -
rm -rf "$STAGE_DIR"

VENV_DIR="$INSTALL_DIR/.venv"
if [[ ! -x "$VENV_DIR/bin/python" ]]; then
  say "creating virtualenv"
  # PYTHON_BIN: the >= 3.11 interpreter selected per OS family
  # (RHEL 8/9 default python3 is 3.6/3.9 - too old; select_python3 picked
  # an AppStream interpreter there). An existing venv is never rebuilt
  # here, preserving upgrades of already-working installations.
  "$PYTHON_BIN" -m venv "$VENV_DIR"
fi
say "installing python dependencies (pinned: mcp/starlette/uvicorn)"
# P2-7 (enterprise re-audit 2026-12-13): the BUILD TOOLCHAIN is pinned too.
# `pip install --upgrade pip setuptools wheel` pulled the LATEST releases
# from PyPI at install/upgrade time (as root) - a compromised or yanked
# toolchain release would ship straight into every deployment, while the
# application dependencies themselves are ==-pinned. Same supply-chain
# posture as the CI action pins (A5). Bump deliberately, with a release
# note, never implicitly.
"$VENV_DIR/bin/pip" install -q \
  "pip==25.3" "setuptools==80.9.0" "wheel==0.45.1"
"$VENV_DIR/bin/pip" install -q --no-build-isolation -e "$INSTALL_DIR"

ln -sf "$VENV_DIR/bin/uaeg" /usr/local/bin/uaeg

# System bootstrap convenience copy (upgrade contract v3/v4): operators can
# run `sudo uaeg-upgrade` in addition to their own downloaded upgrade.sh or
# install.sh. The operator's own bootstrap files are NEVER touched by any
# upgrade.
if [[ -f "$SCRIPT_DIR/upgrade.sh" ]]; then
  if ! cmp -s "$SCRIPT_DIR/upgrade.sh" /usr/local/sbin/uaeg-upgrade 2>/dev/null; then
    say "installing the system upgrade bootstrap: /usr/local/sbin/uaeg-upgrade"
    if cp "$SCRIPT_DIR/upgrade.sh" /usr/local/sbin/uaeg-upgrade.tmp \
       && chmod 0755 /usr/local/sbin/uaeg-upgrade.tmp \
       && mv -f /usr/local/sbin/uaeg-upgrade.tmp /usr/local/sbin/uaeg-upgrade; then
      :
    else
      warn "could not install /usr/local/sbin/uaeg-upgrade (non-fatal; bash upgrade.sh keeps working)"
    fi
  fi
fi

# ----------------------------------------------------------------------
# Directories + dashboard bind address
# ----------------------------------------------------------------------
mkdir -p "$CONFIG_DIR"
chmod 0750 "$CONFIG_DIR"
mkdir -p "$DATA_DIR"
chmod 0700 "$DATA_DIR"
mkdir -p "$DATA_DIR/jobs" "$DATA_DIR/sessions" "$DATA_DIR/tls"

resolve_dashboard_bind() {
  case "$DASHBOARD_BIND" in
    loopback|127.0.0.1|localhost)
      echo "127.0.0.1" ;;
    public|0.0.0.0|::)
      # NOTE: this function runs inside a command substitution (a sub-
      # shell). Do NOT set DASHBOARD_PUBLIC here - the assignment would
      # be lost. The caller derives it from the resolved bind address.
      echo "0.0.0.0" ;;
    lan)
      # Prefer a proper private (RFC1918) address; "lan" must never
      # silently bind the dashboard to a public interface.
      local ip
      ip=$(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 \
           | while read -r a; do
               case "$a" in
                 10.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*|192.168.*) echo "$a"; break ;;
               esac
             done)
      [[ -z "$ip" ]] && ip=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<NF;i++) if($i=="src"){print $(i+1); exit}}' || true)
      # `|| true`: BusyBox hostname has no -I; pipefail would exit silently.
      [[ -z "$ip" ]] && ip=$(hostname -I 2>/dev/null | awk '{print $1}' || true)
      [[ -n "$ip" ]] || die "could not detect a LAN address; use --dashboard-bind <ip> or loopback"
      if ! "$VENV_DIR/bin/python" -c "import ipaddress,sys; sys.exit(0 if ipaddress.ip_address(sys.argv[1]).is_private else 1)" "$ip" >/dev/null 2>&1; then
        warn "no private (RFC1918) address was found on this host."
        warn "The only detected address is '$ip', which appears to be PUBLIC."
        warn "For a public dashboard use: --dashboard-bind public (requires 'sudo uaeg pass' + TLS)."
        die "use --dashboard-bind loopback, --dashboard-bind public, or --dashboard-bind <private-ip>"
      fi
      echo "$ip" ;;
    *)
      echo "$DASHBOARD_BIND" ;;
  esac
}
DASH_BIND_IP="$(resolve_dashboard_bind)"

# D10 (audit 2026-11-09): resolve_dashboard_bind runs in a subshell, so
# the historical `DASHBOARD_PUBLIC=1` inside it NEVER reached this shell.
# Since v0.3.0 this silently skipped the password prerequisite check and
# made the config writer omit dashboard.allow_public/dashboard.tls, so
# every `--dashboard-bind public` invocation (fresh install AND --repair)
# was ultimately refused by Config.validate with a confusing error after
# the application had already been deployed. Derive the public opt-in
# HERE, in the parent shell, from the resolved bind address.
case "$DASH_BIND_IP" in
  0.0.0.0|::) DASHBOARD_PUBLIC=1 ;;
esac

# ----------------------------------------------------------------------
# Public dashboard requires a password BEFORE anything is reconfigured
# ----------------------------------------------------------------------
if [[ $DASHBOARD_PUBLIC -eq 1 ]]; then
  if ! UAEG_DATA_DIR="$DATA_DIR" app_python -c \
      "from uaeg import dashauth; import sys; sys.exit(0 if dashauth.password_is_configured() else 1)" >/dev/null 2>&1; then
    die "public dashboard requested (--dashboard-bind public) but no dashboard password is
configured. For security the installer refuses to expose an unauthenticated dashboard.

  Step 1: run  sudo uaeg pass   interactively on this server
  Step 2: re-run this installer with --dashboard-bind public

The password is stored as a salted scrypt hash and is separate from the MCP
agent keys (which are not affected)."
  fi
  say "public dashboard: password verified, enabling HTTPS + password login"
fi

# ----------------------------------------------------------------------
# Public host
# ----------------------------------------------------------------------
if [[ $UPGRADING -eq 1 && $PUBLIC_HOST_GIVEN -eq 0 && $TLS_MODE_GIVEN -eq 0 ]]; then
  say "upgrade: keeping the existing public_host and TLS configuration"
else
  PUBLIC_HOST="${DOMAIN:-$PUBLIC_IP}"
  if [[ -z "$PUBLIC_HOST" && $UPGRADING -eq 1 && -f "$CONFIG_FILE" ]]; then
    # R-02 (re-audit 2026-12-13): a reconfiguration (e.g. an explicit
    # --self-signed) without --domain/--public-ip must NOT mint the
    # certificate for a freshly auto-detected address while the config
    # keeps its existing public_host - the SAN and public_host would
    # silently disagree after the upgrade. Read the existing configured
    # host and provision for THAT instead (an explicit --domain/--public-ip
    # still replaces it; the branches above handled the no-flags case).
    EXISTING_PUBLIC_HOST=""
    if _existing_host="$(app_python - "$CONFIG_FILE" <<'PY' 2>/dev/null
import json, sys
try:
    cfg = json.load(open(sys.argv[1]))
    host = cfg.get("public_host") or ""
    print(host if isinstance(host, str) else "")
except Exception:
    pass
PY
    )"; then
      EXISTING_PUBLIC_HOST="${_existing_host//[[:space:]]/}"
    fi
    if [[ -n "$EXISTING_PUBLIC_HOST" && "$EXISTING_PUBLIC_HOST" != "localhost" ]]; then
      PUBLIC_HOST="$EXISTING_PUBLIC_HOST"
      say "upgrade: no --domain/--public-ip given - keeping the existing public_host '$PUBLIC_HOST' so the certificate SAN and the configuration stay consistent"
    fi
  fi
  if [[ -z "$PUBLIC_HOST" ]]; then
    # A2 (audit 2026-12-13): host detection must not collapse to 'localhost'
    # just because the host has no default IPv4 route (LAN-only servers,
    # containers, no-internet setups). Detection order:
    #   1. src address of the default IPv4 route (public/private IPv4)
    #   2. first non-loopback IPv4 from `hostname -I` (LAN without route)
    #   3. src address of the default IPv6 route (IPv6-only hosts)
    #   4. 'localhost' with a LOUD warning (clients cannot verify the cert)
    PUBLIC_HOST=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<NF;i++) if($i=="src"){print $(i+1); exit}}' || true)
    if [[ -z "$PUBLIC_HOST" ]] && command -v hostname >/dev/null 2>&1; then
      PUBLIC_HOST=$(hostname -I 2>/dev/null | awk '{for (i = 1; i <= NF; i++) if ($i !~ /^127\./) {print $i; exit}}' || true)
    fi
    if [[ -z "$PUBLIC_HOST" ]]; then
      PUBLIC_HOST=$(ip -6 route get 2001:4860:4860::8888 2>/dev/null | awk '{for(i=1;i<NF;i++) if($i=="src"){print $(i+1); exit}}' || true)
    fi
    [[ -n "$PUBLIC_HOST" ]] || PUBLIC_HOST="localhost"
    # Audit 2026-11-09 (silent-downgrade guard): an EXPLICITLY requested TLS
    # source (--cert/--key, --self-signed) must never be silently replaced
    # by self-signed because address detection failed on this host. Only
    # the implicit default (no TLS flags at all) may fall back to
    # self-signed - an explicit operator choice is kept as given.
    if [[ $TLS_MODE_GIVEN -eq 1 ]]; then
      warn "no --domain/--public-ip given; using detected address '$PUBLIC_HOST' (keeping the explicitly requested TLS mode: $TLS_MODE)"
    else
      warn "no --domain/--public-ip given; using detected address '$PUBLIC_HOST' (self-signed TLS only)"
      TLS_MODE="self-signed"
    fi
  fi
fi

# ----------------------------------------------------------------------
# TLS provisioning
# ----------------------------------------------------------------------
RUN_TLS_PROVISION=0
if [[ $UPGRADING -eq 0 || $TLS_MODE_GIVEN -eq 1 ]]; then
  RUN_TLS_PROVISION=1
fi

if [[ $RUN_TLS_PROVISION -eq 1 ]]; then
if [[ "$TLS_MODE" == "certbot" ]]; then
  say "provisioning Let's Encrypt certificate for $DOMAIN (requires open port 80)"
  if ss -ltn 2>/dev/null | awk '{print $4}' | grep -qE '(:|\])80$'; then
    die "port 80 is already in use; free it (or stop the listener) and re-run, or use --cert/--key"
  fi
  if ! command -v certbot >/dev/null 2>&1; then
    say "installing certbot (OS family: $OS_FAMILY)"
    if ! pkg_install certbot; then
      if [[ "$OS_FAMILY" == "rhel" ]]; then
        # EPEL carries certbot on RHEL-family installs where the base
        # repos do not (Rocky/Alma: epel-release; RHEL proper needs the URL).
        say "certbot not in the base repos - enabling EPEL and retrying"
        if ! pkg_install epel-release; then
          $PKG_MANAGER install -y "https://dl.fedoraproject.org/pub/epel/epel-release-latest-${OS_VERSION_ID%%.*}.noarch.rpm" >/dev/null || true
        fi
        pkg_install certbot \
          || die "certbot installation failed on ${OS_PRETTY_NAME}. Install certbot manually, then re-run (or use --cert/--key)."
      else
        die "certbot installation failed on ${OS_PRETTY_NAME}. Install certbot manually, then re-run (or use --cert/--key)."
      fi
    fi
  fi
  if certbot certonly --standalone --non-interactive --agree-tos \
       --register-unsafely-without-email -d "$DOMAIN"; then
    say "certificate issued: /etc/letsencrypt/live/$DOMAIN/"
    # restart UAEG on renewal (init-system aware, v1.1.0)
    mkdir -p /etc/letsencrypt/renewal-hooks/deploy
    cat > /etc/letsencrypt/renewal-hooks/deploy/uaeg.sh <<EOF
#!/bin/sh
# Reload UAEG with the renewed certificate (written by install.sh)
systemctl restart uaeg 2>/dev/null || rc-service uaeg restart 2>/dev/null || true
EOF
    chmod +x /etc/letsencrypt/renewal-hooks/deploy/uaeg.sh
  else
    die "certbot failed to issue a certificate for $DOMAIN. Check DNS A record and port 80 reachability, then re-run. (Alternative: --cert/--key with your own certificate, or --self-signed for LAN-only testing.)"
  fi
elif [[ "$TLS_MODE" == "manual" ]]; then
  [[ -n "$CERT_FILE" && -n "$KEY_FILE" ]] || die "manual TLS requires both --cert and --key"
  # A2 (enterprise program 2026-12-13): the parse-time and post-root bash
  # preflights caught parse/pair/expiry (and SAN when the host was known
  # pre-mutation). HERE the validation is performed by the application's
  # OWN validator (uaeg.tlsutil.validate_manual_pair - the same module the
  # server validates with at startup) against the FINAL resolved public
  # host, including semantic IPv6 SAN comparison. Problems are fatal
  # (die -> the rollback trap restores the previous state); notes are
  # advisory warnings. Private-key material is never printed.
  app_python - "$CERT_FILE" "$KEY_FILE" "$PUBLIC_HOST" <<'PY' \
    || die "manual TLS preflight FAILED (see the message above) - NOTHING about the pair passed validation; fix the certificate/key (see docs/TLS.md) and re-run"
import sys

try:
    from uaeg import tlsutil
except ImportError:  # staged release predates the uaeg.tlsutil module
    tlsutil = None

cert, key, host = sys.argv[1], sys.argv[2], sys.argv[3]
validator = getattr(tlsutil, "validate_manual_pair", None) if tlsutil else None
if validator is None:
    # The staged application is an OLDER release (pre enterprise program)
    # without the shared validator. This installer must be able to install
    # and repair every historical release, so it degrades gracefully: the
    # bash-level preflight that already ran (parse, key match, expiry, SAN
    # when the host was known pre-mutation) stands as the result.
    print(
        "manual TLS preflight: the staged application predates "
        "tlsutil.validate_manual_pair - the bash-level preflight result "
        "stands (parse, key match, expiry, and SAN where determinable)",
        flush=True,
    )
    sys.exit(0)
result = validator(cert, key, host)
for note in result["notes"]:
    print(f"MANUAL_TLS_NOTE: {note}", flush=True)
if result["problems"]:
    for problem in result["problems"]:
        print(f"MANUAL_TLS_ERROR: {problem}", file=sys.stderr, flush=True)
    sys.exit(1)
print(f"manual TLS preflight OK (tlsutil, host={host}): parse, key match, "
      "expiry, SAN validated", flush=True)
PY
  say "using operator-provided certificate: $CERT_FILE"
else
  # self-signed (generated now, reused later by the server)
  # A1/A3 (audit 2026-12-13): the certificate is provisioned through
  # uaeg.tlsutil - the SAME single source of truth the runtime uses.
  # The previous inline openssl call emitted the invalid SAN
  # "DNS:<host>,IP:<host>" for every host type and fell back to a second
  # invocation with NO SAN at all (rejected by every modern client).
  # tlsutil builds one correctly typed SAN (DNS: or IP:), generates
  # atomically, and REUSES an existing pair only when it still covers
  # the current host and is not near expiry (loud rotation otherwise).
  CERT_OUT="$DATA_DIR/tls/self-signed.crt"
  KEY_OUT="$DATA_DIR/tls/self-signed.key"
  mkdir -p "$DATA_DIR/tls"
  if [[ "$PUBLIC_HOST" == "localhost" ]]; then
    warn "no resolvable public address - the self-signed certificate will use"
    warn "'localhost' as its SAN. Hosted clients connecting by IP will need"
    warn "--public-ip or --domain to get a matching certificate."
  fi
  app_python - "$PUBLIC_HOST" "$CERT_OUT" "$KEY_OUT" <<'PY' \
    || die "self-signed certificate provisioning failed (see the message above)"
import sys

from uaeg import tlsutil

host, cert, key = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    result = tlsutil.ensure_self_signed(cert, key, host)
except tlsutil.TlsProvisionError as exc:
    print(f"SELF_SIGNED_ERROR: {exc}", flush=True)
    sys.exit(1)
action = result["action"]
if action == "generated":
    print(f"generated a self-signed certificate for {host} "
          f"(fingerprint sha256:{result.get('fingerprint')}) - hosted MCP "
          "clients will NOT trust it", flush=True)
elif action == "rotated":
    # ensure_self_signed already warned about the fingerprint change via
    # its default logger; surface the reason again for the installer log.
    print(f"ROTATED the self-signed certificate: {result.get('reason')}", flush=True)
else:
    print(f"reused the existing self-signed certificate for {host} "
          f"(fingerprint sha256:{result.get('fingerprint')})", flush=True)
PY
  chmod 0600 "$KEY_OUT" 2>/dev/null || true
fi
fi  # end RUN_TLS_PROVISION

# ----------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------
# Fresh install: write a new config from the installer flags.
# Upgrade: PRESERVE the existing configuration (FR-003) and apply ONLY the
# values explicitly passed on this invocation's flags; everything the
# operator changed with `uaeg config set` or the dashboard survives.
# ----------------------------------------------------------------------
if [[ -f "$CONFIG_FILE" ]]; then
  CONFIG_BACKUP="$CONFIG_DIR/config.json.bak-$(date +%Y%m%d-%H%M%S)"
  cp "$CONFIG_FILE" "$CONFIG_BACKUP"
  say "existing configuration found - backing up to $CONFIG_BACKUP"
fi
CONFIG_EXISTS=0
[[ -f "$CONFIG_FILE" ]] && CONFIG_EXISTS=1

say "writing configuration: $CONFIG_FILE"
UAEG_CONFIG="$CONFIG_FILE" UAEG_DATA_DIR="$DATA_DIR" app_python - "$CONFIG_FILE" \
  "$CONFIG_EXISTS" "$PUBLIC_HOST" "$MCP_PORT" "$MCP_PORT_GIVEN" \
  "$DASHBOARD_PORT" "$DASHBOARD_PORT_GIVEN" "$DASH_BIND_IP" "$DASHBOARD_BIND_GIVEN" \
  "$TLS_MODE" "$TLS_MODE_GIVEN" "$CERT_FILE" "$KEY_FILE" "$PUBLIC_HOST_GIVEN" \
  "$DASHBOARD_PUBLIC" "$INSTALL_DIR" <<'PY' \
  || die "configuration could not be written - see the error above"
import sys
from pathlib import Path

import uaeg
from uaeg.config import Config, ConfigError

# v0.4.1 invariant: the schema that validates and writes the configuration
# MUST belong to the application being deployed at $INSTALL_DIR - never a
# stale PYTHONPATH entry, a stray CWD package or an old site-packages copy
# (the interpreter itself is sanitized by app_python; this is the proof).
_origin = Path(uaeg.__file__).resolve()
_expected = Path(sys.argv[16]).resolve() / "src"
if not _origin.is_relative_to(_expected):
    print(
        f"CONFIG_ERROR: runtime/package mismatch - this interpreter loaded "
        f"uaeg from {_origin}, expected {_expected}. A stale package is "
        "shadowing the application; the configuration was NOT written. "
        "Re-run the installer with --repair from a current checkout.",
        file=sys.stderr,
    )
    sys.exit(9)

(
    config_file, config_exists, public_host,
    mcp_port, mcp_port_given,
    dash_port, dash_port_given,
    dash_bind, dash_bind_given,
    tls_mode, tls_mode_given, cert_file, key_file,
    public_host_given, dash_public,
) = sys.argv[1:16]

if config_exists == "1":
    try:
        cfg = Config.load(config_file)  # operator's values survive upgrades
    except ConfigError as exc:
        print(f"CONFIG_ERROR: existing configuration is invalid: {exc}", file=sys.stderr)
        sys.exit(9)
else:
    cfg = Config()

if mcp_port_given == "1":
    cfg.mcp.port = int(mcp_port)
if dash_port_given == "1":
    cfg.dashboard.port = int(dash_port)
if dash_bind_given == "1":
    cfg.dashboard.bind = dash_bind
if dash_public == "1":
    # Explicit public dashboard opt-in: password was verified by the
    # installer before reaching here; TLS is mandatory for public binds.
    cfg.dashboard.allow_public = True
    cfg.dashboard.tls = True
if tls_mode_given == "1":
    cfg.tls.mode = tls_mode
    cfg.tls.cert = cert_file or None
    cfg.tls.key = key_file or None
if public_host_given == "1" and public_host:
    cfg.public_host = public_host
elif config_exists == "0" and public_host:
    # fresh install: the detected/explicit host is the initial value
    cfg.public_host = public_host

try:
    warnings = cfg.validate()
except ConfigError as exc:
    print(f"CONFIG_ERROR: {exc}", file=sys.stderr)
    sys.exit(9)
cfg.save(config_file)
for w in warnings:
    print(f"config warning: {w}", file=sys.stderr)
print(f"config written ({'preserved existing settings' if config_exists == '1' else 'fresh install'})")
PY

# ----------------------------------------------------------------------
# systemd / OpenRC service registration (init-system aware, v1.1.0)
# ----------------------------------------------------------------------
if [[ $NO_SERVICE -eq 1 ]]; then
  warn "--no-service: skipping service registration (start manually with: uaeg serve)"
else
  case "$INIT_SYSTEM" in
    systemd)
      say "installing systemd service"
      write_systemd_unit "$VENV_DIR/bin" "$CONFIG_FILE" "$DATA_DIR"
      svc_enable
      svc_restart
      ;;
    openrc)
      say "installing OpenRC service: $OPENRC_INIT_FILE"
      write_openrc_unit "$VENV_DIR/bin" "$CONFIG_FILE" "$DATA_DIR"
      svc_enable
      svc_restart
      ;;
    *)
      warn "no supported init system (systemd or OpenRC) detected -"
      warn "skipping service registration. Start the server manually:  uaeg serve"
      warn "(re-run this installer on an init-system host to register the service)"
      NO_SERVICE=1
      ;;
  esac
fi

# ----------------------------------------------------------------------
# Health verification
# ----------------------------------------------------------------------
# Use the EFFECTIVE values from the (possibly preserved) configuration -
# not the installer defaults - so upgrades of customized installs verify
# the real listener.
EFFECTIVE_PORTS="$(app_python - "$CONFIG_FILE" <<'PY'
import json, sys

cfg = json.load(open(sys.argv[1]))
print(cfg["mcp"]["port"])
print(cfg["dashboard"]["port"])
print(cfg.get("public_host", ""))
print(cfg.get("dashboard", {}).get("bind", "127.0.0.1"))
print(str(cfg.get("dashboard", {}).get("tls", False)).lower())
# Effective TLS mode from the (possibly preserved) configuration - the
# installer's own $TLS_MODE variable only reflects what THIS invocation
# requested, never what an upgrade kept in place (audit 2026-11-10, F3:
# preserved-certbot upgrades used to be summarized as "self-signed").
tls = cfg.get("tls") if isinstance(cfg.get("tls"), dict) else {}
print(tls.get("mode", "self-signed"))
PY
)" || die "could not read the effective configuration"
EFFECTIVE_MCP_PORT="$(echo "$EFFECTIVE_PORTS" | sed -n 1p)"
EFFECTIVE_DASH_PORT="$(echo "$EFFECTIVE_PORTS" | sed -n 2p)"
EFFECTIVE_HOST="$(echo "$EFFECTIVE_PORTS" | sed -n 3p)"
EFFECTIVE_DASH_BIND="$(echo "$EFFECTIVE_PORTS" | sed -n 4p)"
EFFECTIVE_DASH_TLS="$(echo "$EFFECTIVE_PORTS" | sed -n 5p)"
EFFECTIVE_TLS_MODE="$(echo "$EFFECTIVE_PORTS" | sed -n 6p)"
# Fall back to the requested mode only when the read-back yielded nothing
# (should not happen: the config file is always written before this point).
[[ -z "$EFFECTIVE_TLS_MODE" ]] && EFFECTIVE_TLS_MODE="$TLS_MODE"

if [[ $NO_SERVICE -eq 0 ]]; then
  say "verifying service health"
  HEALTH_OK=0
  for _ in $(seq 1 30); do
    if curl -sk --max-time 2 "https://127.0.0.1:${EFFECTIVE_MCP_PORT}/healthz" | grep -q '"ok"'; then
      HEALTH_OK=1
      break
    fi
    sleep 1
  done
  if [[ $HEALTH_OK -eq 0 ]]; then
    warn "service did not become healthy in 30s"
    show_service_logs
    die "installation incomplete - rolling back; inspect the logs above, fix the cause and re-run"
  fi
  say "health check passed"

  # Dashboard listener proof (v0.4.1): the MCP health check proves the
  # process is serving and the listeners are supervised fail-together, but
  # the repair contract additionally requires POSITIVE evidence that the
  # dashboard listener answers on its effective bind address (the effective
  # configuration is authoritative, not this invocation's flags).
  DASH_PROBE_HOST="$EFFECTIVE_DASH_BIND"
  [[ "$DASH_PROBE_HOST" == "0.0.0.0" ]] && DASH_PROBE_HOST="127.0.0.1"
  if [[ "$DASH_PROBE_HOST" == "::" ]]; then DASH_PROBE_HOST="[::1]"; fi
  DASH_PROBE_SCHEME="http"
  [[ "$EFFECTIVE_DASH_TLS" == "true" ]] && DASH_PROBE_SCHEME="https"
  DASH_OK=0
  for _ in $(seq 1 15); do
    if curl -sk --max-time 2 -o /dev/null \
         "${DASH_PROBE_SCHEME}://${DASH_PROBE_HOST}:${EFFECTIVE_DASH_PORT}/login" 2>/dev/null; then
      DASH_OK=1
      break
    fi
    sleep 1
  done
  if [[ $DASH_OK -eq 0 ]]; then
    warn "the dashboard listener did not answer on ${DASH_PROBE_SCHEME}://${DASH_PROBE_HOST}:${EFFECTIVE_DASH_PORT}/login"
    show_service_logs
    die "installation incomplete - the dashboard listener is not reachable on its effective bind; rolling back"
  fi
  say "dashboard listener verified: ${DASH_PROBE_SCHEME}://${DASH_PROBE_HOST}:${EFFECTIVE_DASH_PORT}"
fi

# Upgrade completed successfully: drop the rollback backup.
if [[ -n "$APP_BACKUP" && -d "$APP_BACKUP" ]]; then
  say "upgrade verified - removing rollback backup $APP_BACKUP"
  rm -rf "$APP_BACKUP"
  APP_BACKUP=""
fi
# N-6 (final audit 2026-12-13): everything from here on (firewall hints,
# final summary output) is post-success - a failure in these steps must
# not trigger the rollback path (which would hybrid-restore the old
# config under the new app).
SUCCEEDED=1

# ----------------------------------------------------------------------
# Firewall hints (ufw on the Debian family, firewalld on the RHEL family;
# v1.1.0 makes the hint - and the --open-firewall action - init-aware)
# ----------------------------------------------------------------------
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
  if [[ $OPEN_FIREWALL -eq 1 ]]; then
    say "opening MCP port $EFFECTIVE_MCP_PORT/tcp in ufw"
    ufw allow "$EFFECTIVE_MCP_PORT/tcp"
    case "$EFFECTIVE_DASH_BIND" in
      0.0.0.0|::)
        say "opening public dashboard port $EFFECTIVE_DASH_PORT/tcp in ufw"
        ufw allow "$EFFECTIVE_DASH_PORT/tcp" ;;
    esac
  else
    warn "ufw is active. Allow the MCP port yourself, e.g.:"
    warn "    ufw allow ${EFFECTIVE_MCP_PORT}/tcp"
    case "$EFFECTIVE_DASH_BIND" in
      0.0.0.0|::)
        warn "The dashboard is public - also allow its port:"
        warn "    ufw allow ${EFFECTIVE_DASH_PORT}/tcp" ;;
      *)
        warn "(the dashboard is LAN/loopback-private - do NOT open ${EFFECTIVE_DASH_PORT})" ;;
    esac
  fi
elif command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
  if [[ $OPEN_FIREWALL -eq 1 ]]; then
    say "opening MCP port $EFFECTIVE_MCP_PORT/tcp in firewalld"
    firewall-cmd --permanent --add-port="${EFFECTIVE_MCP_PORT}/tcp" >/dev/null
    case "$EFFECTIVE_DASH_BIND" in
      0.0.0.0|::)
        say "opening public dashboard port $EFFECTIVE_DASH_PORT/tcp in firewalld"
        firewall-cmd --permanent --add-port="${EFFECTIVE_DASH_PORT}/tcp" >/dev/null ;;
    esac
    firewall-cmd --reload >/dev/null
  else
    warn "firewalld is active. Allow the MCP port yourself, e.g.:"
    warn "    firewall-cmd --permanent --add-port=${EFFECTIVE_MCP_PORT}/tcp && firewall-cmd --reload"
    case "$EFFECTIVE_DASH_BIND" in
      0.0.0.0|::)
        warn "The dashboard is public - also allow its port:"
        warn "    firewall-cmd --permanent --add-port=${EFFECTIVE_DASH_PORT}/tcp && firewall-cmd --reload" ;;
      *)
        warn "(the dashboard is LAN/loopback-private - do NOT open ${EFFECTIVE_DASH_PORT})" ;;
    esac
  fi
else
  if [[ $OPEN_FIREWALL -eq 1 ]]; then
    warn "no supported firewall (ufw / firewalld) detected - nothing was opened."
    warn "If a firewall is active on this host, allow: tcp/${EFFECTIVE_MCP_PORT} (MCP)"
  else
    warn "no supported firewall (ufw / firewalld) detected. If a firewall is"
    warn "active on this host, allow: tcp/${EFFECTIVE_MCP_PORT} (MCP)"
  fi
fi

# ----------------------------------------------------------------------
# Summary
# ----------------------------------------------------------------------
echo
printf '\033[1mUAEG installed successfully.\033[0m\n'
echo
EFFECTIVE_DASH_SCHEME="http"
[[ "$EFFECTIVE_DASH_TLS" == "true" ]] && EFFECTIVE_DASH_SCHEME="https"
EFFECTIVE_HOST_DISPLAY="$EFFECTIVE_HOST"
EFFECTIVE_DASH_BIND_DISPLAY="$EFFECTIVE_DASH_BIND"
case "$EFFECTIVE_HOST" in
  *:*) EFFECTIVE_HOST_DISPLAY="[${EFFECTIVE_HOST}]" ;;   # IPv6 literal (A8)
esac
case "$EFFECTIVE_DASH_BIND" in
  *:*) [[ "$EFFECTIVE_DASH_BIND" != "::" ]] && EFFECTIVE_DASH_BIND_DISPLAY="[${EFFECTIVE_DASH_BIND}]" ;;
esac
case "$EFFECTIVE_DASH_BIND" in
  0.0.0.0|::)
    echo "  Dashboard    : ${EFFECTIVE_DASH_SCHEME}://${EFFECTIVE_HOST_DISPLAY}:${EFFECTIVE_DASH_PORT} (public - password login + HTTPS)" ;;
  127.0.0.1|localhost)
    echo "  Dashboard    : ${EFFECTIVE_DASH_SCHEME}://127.0.0.1:${EFFECTIVE_DASH_PORT} (loopback only - NOT reachable from other machines)" ;;
  *)
    echo "  Dashboard    : ${EFFECTIVE_DASH_SCHEME}://${EFFECTIVE_DASH_BIND_DISPLAY}:${EFFECTIVE_DASH_PORT} (LAN bind - reachable only from that interface)" ;;
esac
echo "  MCP endpoint : https://${EFFECTIVE_HOST_DISPLAY}:${EFFECTIVE_MCP_PORT}/mcp"
echo "  Config       : $CONFIG_FILE"
echo "  Data         : $DATA_DIR"
echo "  TLS mode     : $EFFECTIVE_TLS_MODE"
case "$INIT_SYSTEM" in
  systemd) [[ $NO_SERVICE -eq 0 ]] && echo "  Service      : systemctl status ${SERVICE_NAME}" ;;
  openrc)  [[ $NO_SERVICE -eq 0 ]] && echo "  Service      : rc-service ${SERVICE_NAME} status" ;;
esac
echo
echo "Next steps:"
case "$EFFECTIVE_DASH_BIND" in
  0.0.0.0|::) ;;
  *)
    echo "  0. (optional) enable dashboard login + remote access:"
    echo "       sudo uaeg pass"
    echo "       sudo bash install.sh --repair --dashboard-bind public  # + your TLS flags"
    echo "       sudo ufw allow ${EFFECTIVE_DASH_PORT}/tcp   # if a firewall is active" ;;
esac
echo "  1. Create an agent key:"
echo "       uaeg generate                     # name defaults to this server's hostname"
echo "       uaeg generate --name \"Claude\"      # or set an explicit name"
echo "  2. Configure your hosted agent's MCP connector:"
echo "       URL:                  https://${EFFECTIVE_HOST_DISPLAY}:${EFFECTIVE_MCP_PORT}/mcp"
echo "       Authentication:       Bearer token (the generated uaeg_... secret)"
echo "  3. Verify health:"
echo "       uaeg doctor"
echo "  4. Future upgrades (this same file, downloaded once):"
echo "       sudo bash install.sh            # verified safe upgrade"
echo "       sudo bash install.sh --check    # status + available update"
echo
[[ "$TLS_MODE" == "self-signed" ]] && warn "self-signed TLS: most hosted platforms will reject this certificate. Use --domain (Let's Encrypt) for real agent connections."
echo "Docs: https://github.com/smahud/uaeg/tree/main/docs"
