#!/usr/bin/env bash
#
# UAEG OS-support test suite (v1.1.0, docs/OS_SUPPORT.md).
#
# Verifies the multi-OS layer of install.sh/updater.sh WITHOUT touching the
# real system:
#   - OS family detection (debian/rhel/alpine/unknown) from os-release
#     fixtures (UAEG_OS_RELEASE_FILE)
#   - package-manager selection (apt-get / dnf|yum / apk)
#   - portable semver comparator (ver_gt, no `sort -V`) incl. prereleases
#   - latest_version_tag (portable `sort -V | tail -1` replacement)
#   - the unit writers (systemd + OpenRC) generate correct files into test
#     directories (UAEG_SYSTEMD_UNIT_DIR / UAEG_OPENRC_INIT_DIR)
#   - the S1 fix: ORIGINAL_ARGS is captured and used by every re-exec site
#   - python interpreter selection (>= 3.11) when python3 is available
#
# Runs on the host (any Linux with bash) and inside alpine/rockylinux CI
# containers (python-dependent tests skip when python3 is absent).
#
# Usage: bash tests/test_os_support.sh [repo_dir]

set -u

REPO="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
PASS=0; FAIL=0; FAILED=()
WORK="$(mktemp -d /tmp/uaeg-os-test.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT INT TERM

t()    { printf '\033[1;36m[%s]\033[0m %s\n' "$(date +%H:%M:%S)" "$*"; }
ok()   { printf '  \033[1;32mPASS\033[0m %s\n' "$*"; PASS=$((PASS+1)); }
no()   { printf '  \033[1;31mFAIL\033[0m %s\n' "$*"; FAIL=$((FAIL+1)); FAILED+=("$*"); }
assert_eq() { [[ "$1" == "$2" ]] && ok "$3" || no "$3 (got '$1', want '$2')"; }
assert_in()  { grep -qF -- "$2" "$1" && ok "$3" || no "$3 ('$2' not found in $1)"; }

# ----------------------------------------------------------------------
# Extract the testable blocks from install.sh / updater.sh
# ----------------------------------------------------------------------
extract_between() { # $1=file $2=begin-marker $3=end-marker
  sed -n "/$2/,/$3/p" "$1"
}

extract_between "$REPO/install.sh" "^# --- OS DETECTION BEGIN" "^# --- OS DETECTION END ---" \
  > "$WORK/os-detect.sh"
extract_between "$REPO/install.sh" "^# ver_gt — true when" "^}" > "$WORK/vergt.sh"
extract_between "$REPO/install.sh" "^# --- SERVICE MANAGEMENT BEGIN ---" "^# --- SERVICE MANAGEMENT END ---" \
  > "$WORK/service.sh"
extract_between "$REPO/updater.sh" "^# ver_gt — true when" "^}" > "$WORK/vergt-upd.sh"
extract_between "$REPO/updater.sh" "^# latest_version_tag:" "^}" > "$WORK/latesttag.sh"

[[ -s "$WORK/os-detect.sh" ]] && ok "extracted OS detection block from install.sh" \
                           || no "OS detection block not found in install.sh"
[[ -s "$WORK/vergt.sh" ]] && ok "extracted ver_gt from install.sh" \
                        || no "ver_gt not found in install.sh"
[[ -s "$WORK/service.sh" ]] && ok "extracted service-management block from install.sh" \
                          || no "service-management block not found in install.sh"
[[ -s "$WORK/vergt-upd.sh" ]] && ok "extracted ver_gt from updater.sh" \
                            || no "ver_gt not found in updater.sh"
[[ -s "$WORK/latesttag.sh" ]] && ok "extracted latest_version_tag from updater.sh" \
                             || no "latest_version_tag not found in updater.sh"

# helper shims needed by the extracted service block
cat > "$WORK/shims.sh" <<'SHIMS'
say()  { printf '==> %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$1" >&2; exit 1; }
SHIMS

# ----------------------------------------------------------------------
t "ver_gt: portable semver comparator (S8)"
# ----------------------------------------------------------------------
(
  set -u
  # shellcheck disable=SC1090
  . "$WORK/vergt.sh"
  P=0; F=0
  chk() { # want-rc name a b
    local want="$1" name="$2"; shift 2
    if ver_gt "$@"; then got=0; else got=1; fi
    if [[ "$got" == "$want" ]]; then P=$((P+1)); else F=$((F+1)); echo "  MISMATCH: $name"; fi
  }
  chk 0 "1.1.0 > 1.0.0"        1.1.0 1.0.0
  chk 0 "2.0.0 > 1.99.99"      2.0.0 1.99.99
  chk 0 "1.10.0 > 1.9.0"       1.10.0 1.9.0
  chk 0 "0.3.10 > 0.3.9"       0.3.10 0.3.9
  chk 0 "1.0.0 > 1.0.0rc1"     1.0.0 1.0.0rc1
  chk 0 "1.0.0-rc.1 > 1.0.0-rc.0"  1.0.0-rc.1 1.0.0-rc.0
  chk 1 "1.0.0rc1 < 1.0.0"     1.0.0rc1 1.0.0
  chk 1 "1.0.0 not > 1.0.0"    1.0.0 1.0.0
  chk 1 "1.0.0 < 1.0.1"        1.0.0 1.0.1
  chk 1 "0.3.9 < 0.3.10"       0.3.9 0.3.10
  chk 1 "9.9.9 not > 10.0.0"   9.9.9 10.0.0
  if [[ $F -eq 0 ]]; then echo "  ALL ver_gt CASES PASS ($P)"; exit 0; else echo "  $F ver_gt CASES FAIL"; exit 1; fi
) && ok "ver_gt handles all ordering cases (incl. prerelease < release)" \
  || no "ver_gt ordering is wrong"

# the same comparator must exist in updater.sh (same interface).
# sha256 compare (NOT cmp): minimal containers like rockylinux:9 do not
# ship diffutils - the suite itself must stay dependency-free.
if [[ "$(sha256sum "$WORK/vergt.sh" | awk '{print $1}')" \
      == "$(sha256sum "$WORK/vergt-upd.sh" | awk '{print $1}')" ]]; then
  ok "install.sh and updater.sh share the identical comparator"
else
  no "comparator drift between install.sh and updater.sh"
fi

# ----------------------------------------------------------------------
t "latest_version_tag: portable highest-version picker (S8)"
# ----------------------------------------------------------------------
got="$(printf '%s\n' v0.3.3 v0.10.0 v0.9.9 v0.3.10 v0.3.9 | bash -c '
  set -u; . "$1"; . "$2"
  latest_version_tag
' _ "$WORK/vergt-upd.sh" "$WORK/latesttag.sh")"
assert_eq "$got" "v0.10.0" "highest numeric tag wins (0.10.0 > 0.9.9, 0.3.10 > 0.3.9)"
got="$(printf 'v1.0.0rc1\nv1.0.0\n' | bash -c 'set -u; . "$1"; . "$2"; latest_version_tag' _ "$WORK/vergt-upd.sh" "$WORK/latesttag.sh")"
assert_eq "$got" "v1.0.0" "plain release beats its prerelease"
got="$(printf '' | bash -c 'set -u; . "$1"; . "$2"; latest_version_tag' _ "$WORK/vergt-upd.sh" "$WORK/latesttag.sh")"
assert_eq "$got" "" "empty input -> empty output"

# ----------------------------------------------------------------------
t "detect_os: family detection from os-release fixtures"
# ----------------------------------------------------------------------
detect_case() { # id like want label
  local rel="$WORK/os-release"
  {
    printf 'ID=%s\n' "$1"
    [[ -n "$2" ]] && printf 'ID_LIKE="%s"\n' "$2"
    printf 'VERSION_ID=%s\n' "${3:-9.9}"
    printf 'PRETTY_NAME="%s %s"\n' "$1" "${3:-9.9}"
  } > "$rel"
  local got
  got="$(UAEG_OS_RELEASE_FILE="$rel" bash -c '
    set -u; . "$1"
    detect_os
    printf "%s|%s" "$OS_FAMILY" "$OS_ID"
  ' _ "$WORK/os-detect.sh")"
  assert_eq "$got" "$4|$1" "$5"
}
detect_case debian  ""          12    debian "debian 12 -> debian family"
detect_case debian  ""          13    debian "debian 13 -> debian family"
detect_case ubuntu  "debian"    24.04 debian "ubuntu -> debian family"
detect_case linuxmint "debian ubuntu" 21 debian "mint -> debian family (ID_LIKE)"
detect_case rocky   "rhel fedora" 9.4 rhel   "rocky -> rhel family"
detect_case almalinux "rhel fedora centos" 9 rhel "alma -> rhel family"
detect_case fedora  "fedora"     40    rhel   "fedora -> rhel family"
detect_case rhel    "rhel"       9.4   rhel   "rhel -> rhel family"
detect_case centos  "rhel fedora" 9    rhel   "centos -> rhel family"
detect_case amzn    "fedora"     2023  rhel   "amazon linux -> rhel family"
detect_case alpine  ""           3.20  alpine "alpine -> alpine family"
detect_case arch    ""           ""    unknown "arch -> unknown (unsupported)"
detect_case opensuse "suse"      ""    unknown "opensuse -> unknown (unsupported)"

# missing os-release entirely
got="$(UAEG_OS_RELEASE_FILE="$WORK/does-not-exist" bash -c '
  set -u; . "$1"; detect_os; printf "%s" "$OS_FAMILY"
' _ "$WORK/os-detect.sh")"
assert_eq "$got" "unknown" "missing os-release -> unknown"

# PKG_MANAGER: dnf preferred over yum on the rhel family
mkdir -p "$WORK/fakebin-dnf"
printf '#!/bin/sh\nexit 0\n' > "$WORK/fakebin-dnf/dnf"; chmod +x "$WORK/fakebin-dnf/dnf"
printf 'ID=rocky\nVERSION_ID=9.4\nPRETTY_NAME="Rocky Linux 9.4"\nID_LIKE="rhel fedora"\n' > "$WORK/os-release"
got="$(PATH="$WORK/fakebin-dnf:$PATH" UAEG_OS_RELEASE_FILE="$WORK/os-release" bash -c '
  set -u; . "$1"; detect_os; printf "%s" "$PKG_MANAGER"
' _ "$WORK/os-detect.sh")"
assert_eq "$got" "dnf" "rhel family with dnf -> PKG_MANAGER=dnf"

printf 'ID=rocky\nVERSION_ID=9.4\nPRETTY_NAME="Rocky Linux 9.4"\nID_LIKE="rhel fedora"\n' > "$WORK/os-release"
got="$(PATH="/nonexistent-only" UAEG_OS_RELEASE_FILE="$WORK/os-release" bash -c '
  set -u; . "$1"; detect_os; printf "%s" "$PKG_MANAGER"
' _ "$WORK/os-detect.sh")"
assert_eq "$got" "" "rhel family without dnf/yum -> empty PKG_MANAGER (install refuses)"

# ----------------------------------------------------------------------
t "pkg wrappers: package-manager routing (mocked)"
# ----------------------------------------------------------------------
mkdir -p "$WORK/mockbin"
for pm in apt-get dnf yum apk; do
  printf '#!/bin/sh\necho "%s $*" >> "%s/pkg.log"\n' "$pm" "$WORK" > "$WORK/mockbin/$pm"
  chmod +x "$WORK/mockbin/$pm"
done
pkg_case() { # family pm expected-command label
  local got
  got="$(PATH="$WORK/mockbin:$PATH" bash -c '
    set -u; . "$1"
    OS_FAMILY="$2"
    # shellcheck disable=SC2034
    PKG_MANAGER="$3"
    pkg_refresh
    pkg_install testpkg another
  ' _ "$WORK/os-detect.sh" "$1" "$2")"
  assert_in "$WORK/pkg.log" "$3" "$4"
  : > "$WORK/pkg.log"
}
pkg_case debian apt-get "apt-get install -y -qq testpkg" "debian family -> apt-get install -qq"
pkg_case rhel   dnf     "dnf install -y testpkg"       "rhel family -> dnf install"
pkg_case rhel   yum     "yum install -y testpkg"       "rhel family (legacy) -> yum install"
pkg_case alpine apk     "apk add --quiet testpkg"      "alpine family -> apk add --quiet"

# ----------------------------------------------------------------------
t "unit writers: systemd + OpenRC generation (test dirs, no real paths)"
# ----------------------------------------------------------------------
mkdir -p "$WORK/units-sys" "$WORK/units-openrc"
UAEG_SYSTEMD_UNIT_DIR="$WORK/units-sys" \
bash -c '
  set -u; . "$1"; . "$2"
  SERVICE_NAME="uaeg"
  write_systemd_unit "/opt/uaeg/.venv/bin" "/etc/uaeg/config.json" "/var/lib/uaeg"
' _ "$WORK/shims.sh" "$WORK/service.sh"
assert_in "$WORK/units-sys/uaeg.service" "ExecStart=/opt/uaeg/.venv/bin/uaeg serve" "systemd unit: correct ExecStart"
assert_in "$WORK/units-sys/uaeg.service" "Environment=UAEG_CONFIG=/etc/uaeg/config.json" "systemd unit: UAEG_CONFIG env"
assert_in "$WORK/units-sys/uaeg.service" "Environment=UAEG_DATA_DIR=/var/lib/uaeg" "systemd unit: UAEG_DATA_DIR env"
assert_in "$WORK/units-sys/uaeg.service" "UMask=0027" "systemd unit: UMask hardening (C1)"

UAEG_OPENRC_INIT_DIR="$WORK/units-openrc" \
bash -c '
  set -u; . "$1"; . "$2"
  SERVICE_NAME="uaeg"
  write_openrc_unit "/opt/uaeg/.venv/bin" "/etc/uaeg/config.json" "/var/lib/uaeg"
' _ "$WORK/shims.sh" "$WORK/service.sh"
assert_in "$WORK/units-openrc/uaeg" "#!/sbin/openrc-run" "openrc script: correct interpreter"
assert_in "$WORK/units-openrc/uaeg" 'command="/opt/uaeg/.venv/bin/uaeg"' "openrc script: correct command"
assert_in "$WORK/units-openrc/uaeg" "--env UAEG_CONFIG=/etc/uaeg/config.json" "openrc script: config env"
assert_in "$WORK/units-openrc/uaeg" "supervise_daemon_args" "openrc script: supervised (survives restarts)"
[[ -x "$WORK/units-openrc/uaeg" ]] && ok "openrc script is executable" || no "openrc script not executable"

# ----------------------------------------------------------------------
t "S1: re-execs must preserve the original command line (static proof)"
# ----------------------------------------------------------------------
for script in install.sh updater.sh upgrade.sh uninstall.sh; do
  f="$REPO/$script"
  assert_in "$f" 'ORIGINAL_ARGS=("$@")' "$script captures ORIGINAL_ARGS before parsing"
  assert_in "$f" '"${ORIGINAL_ARGS[@]}"' "$script re-execs with ORIGINAL_ARGS"
done

# ----------------------------------------------------------------------
t "S8: no GNU sort -V left in the shell entrypoints"
# ----------------------------------------------------------------------
for script in install.sh updater.sh upgrade.sh uninstall.sh; do
  if grep -v '^[[:space:]]*#' "$REPO/$script" | grep -q "sort -V"; then
    no "$script still uses sort -V (busybox-incompatible)"
  else
    ok "$script is free of sort -V"
  fi
done

# ----------------------------------------------------------------------
t "python interpreter selection (>= 3.11) - only when python3 exists"
# ----------------------------------------------------------------------
if command -v python3 >/dev/null 2>&1; then
  # say/die shims: the extracted block calls the installer helpers
  select_out="$(bash -c '
    set -u
    say()  { printf "==> %s\n" "$*"; }
    die()  { printf "ERROR: %s\n" "$1" >&2; exit 1; }
    . "$1"
    OS_FAMILY="debian"
    if select_python3; then printf "BIN:%s" "$PYTHON_BIN"; fi
  ' _ "$WORK/os-detect.sh" 2>&1)"
  if python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    case "$select_out" in
      BIN:/*) ok "select_python3 picked an interpreter: ${select_out#BIN:}" ;;
      *)      no "select_python3 returned nothing on a >= 3.11 host: $select_out" ;;
    esac
  else
    # python3 is OLDER than 3.11 (e.g. rockylinux:9 default is 3.9):
    # select_python3 must refuse with the actionable per-family message.
    case "$select_out" in
      *"Python >= 3.11 is required"*) ok "select_python3 refuses an old python3 with the per-family instructions" ;;
      *) no "select_python3 must die with 'Python >= 3.11 is required' (got: $select_out)" ;;
    esac
  fi
else
  echo "  SKIP: python3 not present on this host (container)"
fi

# ----------------------------------------------------------------------
t "shell entrypoints parse (bash -n)"
# ----------------------------------------------------------------------
for script in install.sh updater.sh upgrade.sh uninstall.sh; do
  if bash -n "$REPO/$script" 2>/dev/null; then
    ok "$script parses cleanly"
  else
    no "$script has a syntax error"
  fi
done

# ----------------------------------------------------------------------
echo
echo "=============================================================="
if [[ $FAIL -eq 0 ]]; then
  echo " OS-SUPPORT SUITE: ALL $PASS CHECKS PASSED"
  echo "=============================================================="
  exit 0
fi
echo " OS-SUPPORT SUITE: $FAIL FAILED / $PASS passed"
for f in "${FAILED[@]}"; do echo "   - $f"; done
echo "=============================================================="
exit 1
