#!/usr/bin/env bash
#
# UAEG uninstaller. Removes the service, unit and application files.
# Keeps /etc/uaeg and /var/lib/uaeg (config, keys, job output, audit logs)
# unless --purge is given.
#
# v1.1.0 (audit 2026-12-12):
#   - S1: the sudo re-exec preserves the original command line (the parsing
#     loop consumes "$@") - `uninstall.sh --purge` as non-root previously
#     re-ran WITHOUT --purge.
#   - S6: value-taking options fail with an actionable message instead of
#     an unbound-variable death.
#   - S15: --purge now also removes the secret-bearing upgrade backups
#     (/var/backups/uaeg: full DB copies with every agent key) and the
#     cached updater - and prints exactly what is kept otherwise.
#   - init-system aware: stops/disables the service under systemd OR
#     OpenRC (Alpine).
#
# v1.1.0 (enterprise re-audit 2026-12-13):
#   - P2-4: --purge is DESTRUCTIVE and irreversible (keys DB, TLS material,
#     full backups); it now requires an explicit interactive confirmation
#     (or --yes for unattended use - print the exact paths first either way).
#   - P2-5: the uninstall lock now takes THE SAME LOCK FILE the
#     installer/updater hold (/var/lock/uaeg-upgrade.lock) - the previous
#     separate uaeg-uninstall.lock provided zero mutual exclusion, so a
#     concurrent install/repair could interleave with the rm -rf.
#
set -euo pipefail

SERVICE_NAME="uaeg"
INSTALL_DIR="/opt/uaeg"
CONFIG_DIR="/etc/uaeg"
DATA_DIR="/var/lib/uaeg"
BACKUPS_DIR="/var/backups/uaeg"
UPGRADE_CACHE_DIR=""          # derived from DATA_DIR below (P3, F-11)
PURGE=0
ASSUME_YES=0

# Original command line, preserved verbatim (audit 2026-12-12, S1).
ORIGINAL_ARGS=("$@")

say()  { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARNING:\033[0m %s\n' "$*" >&2; }

need_value() {  # $1=option name, $2=remaining argc, $3=candidate
  if [[ "$2" -lt 2 || -z "${3:-}" || "$3" == -* ]]; then
    echo "ERROR: option $1 requires a value (see --help)" >&2
    exit 1
  fi
}

safe_rm() {  # validated rm -rf (refuse "", "/", relative paths)
  case "$1" in
    ""|"/") echo "ERROR: refusing to remove dangerous path: '$1'" >&2; exit 1 ;;
    /*) ;;
    *)  echo "ERROR: refusing to remove relative path: '$1' (must be absolute)" >&2; exit 1 ;;
  esac
  rm -rf "$1"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --purge)          PURGE=1; shift ;;
    -y|--yes)         ASSUME_YES=1; shift ;;
    --install-dir)    need_value "$1" "$#" "${2:-}"; INSTALL_DIR="$2"; shift 2 ;;
    --config-dir)     need_value "$1" "$#" "${2:-}"; CONFIG_DIR="$2"; shift 2 ;;
    --data-dir)       need_value "$1" "$#" "${2:-}"; DATA_DIR="$2"; shift 2 ;;
    --backups-dir)    need_value "$1" "$#" "${2:-}"; BACKUPS_DIR="$2"; shift 2 ;;
    -h|--help)
      cat <<'USAGE'
UAEG uninstaller

Options:
  --purge            also remove config, data AND the secret-bearing
                     upgrade backups (/var/backups/uaeg) - IRREVERSIBLE;
                     asks for confirmation unless --yes is also given
  --yes, -y          non-interactive: skip the --purge confirmation
  --install-dir PATH [/opt/uaeg]
  --config-dir PATH  [/etc/uaeg]
  --data-dir PATH    [/var/lib/uaeg]
  --backups-dir PATH [/var/backups/uaeg]
USAGE
      exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 1 ;;
  esac
done

if [[ $EUID -ne 0 ]]; then
  if command -v sudo >/dev/null 2>&1; then
    exec sudo "$0" "${ORIGINAL_ARGS[@]}"
  fi
  echo "must run as root" >&2
  exit 1
fi

# P3 (audit 2026-12-13, F-11): the upgrade cache lives under the DATA dir
# (the updater follows UAEG_DATA_DIR), not a hardcoded /var/lib path.
UPGRADE_CACHE_DIR="${DATA_DIR%/}/upgrade"
# N-8 (final audit 2026-12-13): the updater ALSO keeps its hardcoded default
# cache (/var/lib/uaeg/upgrade) on custom-data-dir installs - a --purge that
# only removed ${DATA_DIR}/upgrade left root-owned updater/manifest copies
# behind on "fully purged" hosts. Remove both (the second only when it
# actually differs).
UPGRADE_CACHE_DIR_DEFAULT="/var/lib/uaeg/upgrade"

# P3 (F-11): a concurrent install/upgrade fighting an uninstall corrupts
# the installation - take the same lock the updaters use when available.
# P2-5 (enterprise re-audit 2026-12-13): THE SAME LOCK FILE
# (/var/lock/uaeg-upgrade.lock) as install.sh/updater.sh - the previous
# separate uaeg-uninstall.lock file provided ZERO mutual exclusion (flock
# on different files never conflicts), so a concurrent install.sh --repair
# or updater run could interleave with this rm -rf.
if command -v flock >/dev/null 2>&1; then
  # N-9 (final audit 2026-12-13): mirror the install.sh/updater.sh lock
  # resolution exactly (UAEG_UPGRADE_LOCK override + /var/lock fallback
  # to /tmp) - the hardcoded path silently lost mutual exclusion under an
  # env override or an uncreatable /var/lock.
  UPGRADE_LOCK_FILE="${UAEG_UPGRADE_LOCK:-/var/lock/uaeg-upgrade.lock}"
  _lockdir="$(dirname "$UPGRADE_LOCK_FILE")"
  if ! mkdir -p "$_lockdir" 2>/dev/null; then UPGRADE_LOCK_FILE="/tmp/uaeg-upgrade.lock"; fi
  if ! { exec 9>"$UPGRADE_LOCK_FILE"; } 2>/dev/null; then
    warn "could not open the upgrade lock ($UPGRADE_LOCK_FILE) - continuing WITHOUT the lock"
  elif ! flock -n 9; then
    echo "ERROR: another UAEG installer/updater is running - try again after it finishes" >&2
    exit 1
  fi
fi

# Without --purge the data and configuration are promised to survive, but
# removing the install dir takes everything nested inside it along.
if [[ $PURGE -ne 1 ]]; then
  _root="$(readlink -f "$INSTALL_DIR" 2>/dev/null || echo "$INSTALL_DIR")"
  for _kept in "$DATA_DIR" "$CONFIG_DIR"; do
    _real="$(readlink -f "$_kept" 2>/dev/null || echo "$_kept")"
    if [[ -e "$_kept" && "$_real/" == "$_root/"* ]]; then
      echo "ERROR: $_kept is inside the install dir $INSTALL_DIR and would be deleted with it." >&2
      echo "Move it elsewhere first, or use --purge to remove everything. NOTHING was changed." >&2
      exit 1
    fi
  done
fi

say "stopping and removing the UAEG service"
# P3 (F-11): on hosts with BOTH systemctl and rc-service present (some
# containers/migration setups) the OpenRC artifacts were never removed -
# stop through every manager present and remove BOTH unit files.
if command -v systemctl >/dev/null 2>&1; then
  systemctl stop "$SERVICE_NAME" 2>/dev/null || true
  systemctl disable "$SERVICE_NAME" 2>/dev/null || true
  if systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
    warn "the service is STILL ACTIVE after the stop attempt"
    warn "files will be removed from under the running daemon - kill it manually if needed"
  fi
  rm -f "/etc/systemd/system/${SERVICE_NAME}.service" "/lib/systemd/system/${SERVICE_NAME}.service" \
        "/usr/lib/systemd/system/${SERVICE_NAME}.service"
  systemctl daemon-reload || true
fi
if command -v rc-service >/dev/null 2>&1; then
  rc-service "$SERVICE_NAME" stop 2>/dev/null || true
  rc-update del "$SERVICE_NAME" default 2>/dev/null || true
  rm -f "/etc/init.d/${SERVICE_NAME}"
fi
if ! command -v systemctl >/dev/null 2>&1 && ! command -v rc-service >/dev/null 2>&1; then
  warn "no init system found (systemd/OpenRC) - nothing to stop"
fi
# P3 (F-11): the certbot renewal hook installed by install.sh must not
# outlive the installation (it would restart a nonexistent service).
rm -f /etc/letsencrypt/renewal-hooks/deploy/uaeg.sh 2>/dev/null || true

say "removing application files: $INSTALL_DIR"
safe_rm "$INSTALL_DIR"
rm -f /usr/local/bin/uaeg /usr/local/sbin/uaeg-upgrade

# Kill any background jobs started by UAEG? They are detached by design;
# leave them running (they may be intentional long-lived processes).
warn "detached background jobs (if any) keep running; inspect $DATA_DIR/jobs"

if [[ $PURGE -eq 1 ]]; then
  # P2-4 (enterprise re-audit 2026-12-13): --purge destroys the ONLY copies
  # of the agent keys, TLS material and the full upgrade backups - every
  # other destructive operation in this suite asks first; this one must
  # too. Print the exact paths, then require an explicit y/N (or --yes).
  say "purge will IRREVERSIBLY remove:"
  echo "  $CONFIG_DIR       (configuration, TLS material)"
  echo "  $DATA_DIR         (keys database, job output, audit logs)"
  echo "  $BACKUPS_DIR      (upgrade backups - FULL COPIES of the keys DB)"
  echo "  $UPGRADE_CACHE_DIR  (cached verified updater)"
  if [[ "$UPGRADE_CACHE_DIR_DEFAULT" != "$UPGRADE_CACHE_DIR" ]]; then
    echo "  $UPGRADE_CACHE_DIR_DEFAULT  (hardcoded default cache - N-8)"
  fi
  if [[ $ASSUME_YES -ne 1 ]]; then
    if [[ -t 0 ]]; then
      read -r -p "type YES to purge everything: " answer </dev/tty
    else
      read -r -p "type YES to purge everything: " answer || answer=""
    fi
    if [[ "$answer" != "YES" ]]; then
      echo "confirmation not received - keeping config, data and backups; aborting purge" >&2
      exit 1
    fi
  fi
  say "purging configuration and data"
  safe_rm "$CONFIG_DIR"
  safe_rm "$DATA_DIR"
  # S15 (audit 2026-12-12): the upgrade backups under /var/backups/uaeg hold
  # FULL COPIES of the keys database and the dashboard password hash; the
  # cached updater is executable root-owned code. --purge removes them too.
  safe_rm "$BACKUPS_DIR"
  safe_rm "$UPGRADE_CACHE_DIR"
  # N-8 (final audit 2026-12-13): also the hardcoded default cache when the
  # installation used a custom data dir (see the comment at the top).
  if [[ "$UPGRADE_CACHE_DIR_DEFAULT" != "$UPGRADE_CACHE_DIR" ]]; then
    safe_rm "$UPGRADE_CACHE_DIR_DEFAULT"
  fi
  say "purged: $CONFIG_DIR $DATA_DIR $BACKUPS_DIR"
else
  say "kept for your records (use --purge to remove):"
  echo "  $CONFIG_DIR"
  echo "  $DATA_DIR"
  echo "  $BACKUPS_DIR  (upgrade backups - contain FULL COPIES of the keys DB)"
fi

say "UAEG uninstalled"
