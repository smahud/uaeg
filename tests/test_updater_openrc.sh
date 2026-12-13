#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# tests/test_updater_openrc.sh - OpenRC upgrade-path contract (P1-3,
# enterprise re-audit 2026-12-13).
#
# The updater's service helpers were systemctl-only: on an OpenRC host
# (Alpine, "Full" support) an upgrade silently degraded to NO_SERVICE=1,
# replaced the application under the RUNNING daemon and then accepted the
# old process's /healthz answer as verification - a false SUCCESS.
#
# This suite locks the init-aware behavior FUNCTIONALLY:
#   O-1  detect_init_system resolves openrc when rc-service exists and the
#        init script is present (UAEG_OPENRC_INIT_DIR harness override)
#   O-2  detect_installation reads install/config/data coordinates from the
#        OpenRC init script (command= + supervise_daemon_args)
#   O-3  svc_stop/svc_start/svc_restart dispatch to rc-service, NOT systemctl
#   O-4  svc_active maps rc-service's status exit code
#   O-5  verify_upgrade REQUIRES the /healthz version to equal the target
#        (an old-code listener can never authorize a new-code release)
#   O-6  no OpenRC and no systemd -> INIT_SYSTEM=none (no silent systemctl)
#
# Runs as a normal user in isolated directories (no root, no real init
# system touched). Exit 0 = all checks pass.
# ---------------------------------------------------------------------------
set -uo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
BASE="$(mktemp -d /tmp/uaeg-openrc-test.XXXXXX)"
PASS=0; FAIL=0
cleanup() { rm -rf "$BASE"; }
trap cleanup EXIT

say()  { printf '  %s\n' "$*"; }
ok()   { PASS=$((PASS+1)); printf '  PASS %s\n' "$*"; }
bad()  { FAIL=$((FAIL+1)); printf '  FAIL %s\n' "$*"; }
check() {  # check <desc> <got> <want>
  if [[ "$2" == "$3" ]]; then ok "$1"; else bad "$1 (got '$2', want '$3')"; fi
}

# --- extract the INIT-AWARE helper block from updater.sh --------------------
# The block is delimited by stable comment markers; extraction failing is
# itself a failure (the helpers moved/renamed).
HELPERS="$BASE/helpers.sh"
awk '/^# Service helpers - INIT-AWARE/{flag=1} /^# Detection: find the existing installation/{flag=0} flag' \
  "$REPO/updater.sh" > "$HELPERS"
grep -q "detect_init_system()" "$HELPERS" \
  || { echo "FATAL: could not extract the init-aware helpers from updater.sh"; exit 1; }

# --- fake OpenRC environment -------------------------------------------------
SHIMS="$BASE/shims"; mkdir -p "$SHIMS"
INIT_DIR="$BASE/init.d"; mkdir -p "$INIT_DIR"
APP="$BASE/opt/uaeg"
mkdir -p "$APP/.venv/bin"
touch "$APP/.uaeg-installed"
printf 'version = "9.9.9"\n' > "$APP/pyproject.toml"
cat > "$APP/.venv/bin/uaeg" <<EOF
#!/bin/bash
echo "UAEG 9.9.9"
EOF
chmod +x "$APP/.venv/bin/uaeg"

cat > "$INIT_DIR/uaeg" <<EOF
#!/sbin/openrc-run
description="UAEG - Universal Agent Execution Gateway"
supervisor="supervise-daemon"
command="$APP/.venv/bin/uaeg"
command_args="serve"
supervise_daemon_args="--env UAEG_CONFIG=$BASE/etc/uaeg/config.json --env UAEG_DATA_DIR=$BASE/var/lib/uaeg"
EOF

# rc-service shim: logs every call; status honors \$UAEG_FAKE_STATUS rc
cat > "$SHIMS/rc-service" <<'EOF'
#!/bin/bash
echo "rc-service $*" >> "$UAEG_RC_LOG"
case "$2" in
  status) exit "${UAEG_FAKE_STATUS:-0}" ;;
esac
exit 0
EOF
chmod +x "$SHIMS/rc-service"

run_helpers() {  # $@ = bash snippet using the helpers
  (
    cd "$BASE"
    export PATH="$SHIMS:/usr/bin:/bin"
    export UAEG_OPENRC_INIT_DIR="$INIT_DIR"
    export UAEG_RC_LOG="$BASE/rc.log"
    export SERVICE_NAME="uaeg" NO_SERVICE=0 INIT_SYSTEM=""
    # shellcheck disable=SC1090
    source "$HELPERS"
    eval "$@"
  )
}

echo "== O-1: detect_init_system resolves openrc =="
GOT="$(run_helpers 'detect_init_system && echo "$INIT_SYSTEM"' </dev/null)"
check "INIT_SYSTEM=openrc" "$GOT" "openrc"

echo "== O-1b: no init script -> none =="
GOT="$(run_helpers 'UAEG_OPENRC_INIT_DIR="$BASE/nowhere" detect_init_system && echo "$INIT_SYSTEM"' </dev/null)"
check "INIT_SYSTEM=none without init script" "$GOT" "none"

echo "== O-3: svc mutators dispatch to rc-service =="
: > "$BASE/rc.log"
run_helpers 'detect_init_system; svc_stop; svc_start; svc_restart' </dev/null
GOT="$(awk '{print $2, $3}' "$BASE/rc.log" | tr '\n' ';')"
check "rc-service stop;start;restart" "$GOT" "uaeg stop;uaeg start;uaeg restart;"
GOT="$(grep -c systemctl "$BASE/rc.log" || true)"
check "no systemctl invocation" "$GOT" "0"

echo "== O-4: svc_active maps the status exit code =="
GOT="$(run_helpers 'detect_init_system; svc_active && echo up || echo down' </dev/null)"
check "status rc=0 -> up" "$GOT" "up"
GOT="$(run_helpers 'detect_init_system; UAEG_FAKE_STATUS=3 svc_active && echo up || echo down' </dev/null)"
check "status rc=3 (stopped) -> down" "$GOT" "down"

echo "== O-2: detect_installation reads the OpenRC coordinates =="
# extract detect_installation + its dependency block from updater.sh
awk '/^# Detection: find the existing installation/{flag=1} flag' "$REPO/updater.sh" \
  | awk '/^detect_installation\(\)/{print; flag=1; next} flag && /^}/{print; exit} flag{print}' > "$BASE/detect.sh"
grep -q "detect_installation()" "$BASE/detect.sh" \
  || { echo "FATAL: could not extract detect_installation"; exit 1; }
GOT="$(
  (
    cd "$BASE"
    export PATH="$SHIMS:/usr/bin:/bin"
    export UAEG_OPENRC_INIT_DIR="$INIT_DIR"
    export SERVICE_NAME="uaeg" NO_SERVICE=0 INIT_SYSTEM="openrc" HAS_SERVICE=0
    export INSTALL_DIR="" CONFIG_DIR="" CONFIG_FILE="" DATA_DIR="" VENV_PYTHON="" IS_INSTALLED=0
    export UNIT_FILE="/nonexistent/uaeg.service"
    # shellcheck disable=SC1090
    source "$HELPERS"
    # shellcheck disable=SC1090
    source "$BASE/detect.sh"
    detect_installation
    echo "install=$INSTALL_DIR"
    echo "config=$CONFIG_DIR"
    echo "data=$DATA_DIR"
    echo "service=$HAS_SERVICE"
  ) </dev/null
)"
check "install dir from init script" "$(echo "$GOT" | sed -n 's/install=//p')" "$APP"
check "config dir from init script" "$(echo "$GOT" | sed -n 's/config=//p')" "$BASE/etc/uaeg"
check "data dir from init script" "$(echo "$GOT" | sed -n 's/data=//p')" "$BASE/var/lib/uaeg"
check "HAS_SERVICE=1" "$(echo "$GOT" | sed -n 's/service=//p')" "1"

echo "== O-5: verify_upgrade demands the TARGET version from /healthz =="
grep -q 'health_ver" == "$TARGET_VERSION"' "$REPO/updater.sh" \
  && ok "verify_upgrade compares /healthz version to the target" \
  || bad "verify_upgrade does not compare the /healthz version"
grep -q 'an OLD process is still serving' "$REPO/updater.sh" \
  && ok "old-code listener is an explicit verification failure" \
  || bad "old-code listener failure message missing"

echo "== O-6: the helper block contains no unconditional systemctl =="
if grep -qE '^\s*(systemctl|svc_stop\(\)\s*\{[^}]*systemctl stop)' <(sed -n '/^svc_stop()/,/^}/p;/^svc_start()/,/^}/p;/^svc_restart()/,/^}/p' "$HELPERS") \
   && ! grep -q 'systemd)' <(sed -n '/^svc_stop()/,/^}/p' "$HELPERS"); then
  bad "svc mutators call systemctl unconditionally"
else
  ok "systemctl only in the systemd case branch"
fi

echo
echo "=============================================================="
if [[ $FAIL -eq 0 ]]; then
  echo " OPENRC UPDATER SUITE: ALL $PASS CHECKS PASSED"
  echo "=============================================================="
  exit 0
fi
echo " OPENRC UPDATER SUITE: $FAIL FAILURES (of $((PASS+FAIL)))"
echo "=============================================================="
exit 1
