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
set -euo pipefail

SERVICE_NAME="uaeg"
INSTALL_DIR="/opt/uaeg"
CONFIG_DIR="/etc/uaeg"
DATA_DIR="/var/lib/uaeg"
BACKUPS_DIR="/var/backups/uaeg"
UPGRADE_CACHE_DIR="/var/lib/uaeg/upgrade"
PURGE=0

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
    --install-dir)    need_value "$1" "$#" "${2:-}"; INSTALL_DIR="$2"; shift 2 ;;
    --config-dir)     need_value "$1" "$#" "${2:-}"; CONFIG_DIR="$2"; shift 2 ;;
    --data-dir)       need_value "$1" "$#" "${2:-}"; DATA_DIR="$2"; shift 2 ;;
    --backups-dir)    need_value "$1" "$#" "${2:-}"; BACKUPS_DIR="$2"; shift 2 ;;
    -h|--help)
      cat <<'USAGE'
UAEG uninstaller

Options:
  --purge            also remove config, data AND the secret-bearing
                     upgrade backups (/var/backups/uaeg)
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

say "stopping and removing the UAEG service"
# init-system aware stop/disable (systemd on Debian/RHEL, OpenRC on Alpine)
if command -v systemctl >/dev/null 2>&1; then
  systemctl stop "$SERVICE_NAME" 2>/dev/null || true
  systemctl disable "$SERVICE_NAME" 2>/dev/null || true
  rm -f "/etc/systemd/system/${SERVICE_NAME}.service" "/lib/systemd/system/${SERVICE_NAME}.service"
  systemctl daemon-reload || true
elif command -v rc-service >/dev/null 2>&1; then
  rc-service "$SERVICE_NAME" stop 2>/dev/null || true
  rc-update del "$SERVICE_NAME" default 2>/dev/null || true
  rm -f "/etc/init.d/${SERVICE_NAME}"
else
  warn "no init system found (systemd/OpenRC) - nothing to stop"
fi

say "removing application files: $INSTALL_DIR"
safe_rm "$INSTALL_DIR"
rm -f /usr/local/bin/uaeg /usr/local/sbin/uaeg-upgrade

# Kill any background jobs started by UAEG? They are detached by design;
# leave them running (they may be intentional long-lived processes).
warn "detached background jobs (if any) keep running; inspect $DATA_DIR/jobs"

if [[ $PURGE -eq 1 ]]; then
  say "purging configuration and data"
  safe_rm "$CONFIG_DIR"
  safe_rm "$DATA_DIR"
  # S15 (audit 2026-12-12): the upgrade backups under /var/backups/uaeg hold
  # FULL COPIES of the keys database and the dashboard password hash; the
  # cached updater is executable root-owned code. --purge removes them too.
  safe_rm "$BACKUPS_DIR"
  safe_rm "$UPGRADE_CACHE_DIR"
  say "purged: $CONFIG_DIR $DATA_DIR $BACKUPS_DIR"
else
  say "kept for your records (use --purge to remove):"
  echo "  $CONFIG_DIR"
  echo "  $DATA_DIR"
  echo "  $BACKUPS_DIR  (upgrade backups - contain FULL COPIES of the keys DB)"
fi

say "UAEG uninstalled"
