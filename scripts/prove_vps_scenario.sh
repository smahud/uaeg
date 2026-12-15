#!/usr/bin/env bash
# prove_vps_scenario.sh — definitive end-to-end proof of the 2026-12-16
# VPS incident and its fix, replicating the operator's exact session:
#
#   root@speedtest:~/uaeg# git pull origin main && ./install.sh update && uaeg version
#   ==> ... installing application to /opt/uaeg
#   comm: berkas 1 ada dalam keadaan tidak terurut
#   comm: berkas 2 ada dalam keadaan tidak terurut
#   comm: input is not in sorted order
#   WARNING: installation failed - rolling back to the previous working state
#   ==> restored previous application files
#   root@speedtest:~/uaeg# uaeg version
#   uaeg 1.0.0
#
# Phases:
#   P1  fresh install of a v1.0.0 baseline (isolated dirs, real venv)
#   PA  `install.sh update` from the v1.1.2 tree (commit 6e39ee6 = EXACTLY
#       what GitHub main serves = exactly the operator's checkout) under
#       the id_ID.UTF-8-collation emulator (hostile comm)  -> must FAIL
#       with the transcript's exact signature, roll back, version 1.0.0
#   PB  the SAME v1.1.2 update under the C locale (no emulator) -> must
#       SUCCEED (models the operator's immediate workaround:
#       `sudo LC_ALL=C ./install.sh update`)
#   PC  `install.sh update` from the FIXED tree (v1.1.3) under the SAME
#       hostile locale -> must SUCCEED, data preserved
#
# The hostile comm is a faithful behavioral emulator of comm under a
# linguistic UTF-8 collation: byte-ordered lists violate the locale's
# collating sequence, so it prints the localized diagnostics and exits 1 —
# exactly the production failure (the sandbox lacks id_ID locale data).
set -u
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE="$(mktemp -d /tmp/uaeg-vps-proof.XXXXXX)"
INSTALL="$BASE/opt/uaeg"; DATA="$BASE/var/lib/uaeg"; CONFIG="$BASE/etc/uaeg"
TESTBIN="$BASE/bin"; LOG="$BASE/run.log"; VENV_UAEG="$INSTALL/.venv/bin/uaeg"
BUGGY=73731b6^                 # 6e39ee6 — GitHub main today (operator checkout)
FIXED=HEAD                      # 73731b6 — the R1 fix (v1.1.3)
PASS=0; FAIL=0; FAILED=()
KEEP_BASE="${UAEG_PROOF_KEEP:-0}"
cleanup() {
  if [[ $FAIL -gt 0 || $KEEP_BASE == 1 ]]; then
    printf '[proof kept for inspection: %s]\n' "$BASE"
  else
    rm -rf "$BASE"
  fi
}
trap cleanup EXIT INT TERM
t()  { printf '\n[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }
ok() { printf '  PASS %s\n' "$*"; PASS=$((PASS+1)); }
no() { printf '  FAIL %s\n' "$*"; FAIL=$((FAIL+1)); FAILED+=("$*"); }
say() { printf '==> %s\n' "$*"; }

# ---- the same test-only redirects the CI suite applies (root-check off,
# apt off, system paths redirected into $BASE) ----------------------------
patch_installsh() {  # $1 src -> stdout
  sed -e 's|^if \[\[ \$EUID -ne 0 \]\]; then|if false; then|' \
      -e '/^pkg_refresh()/,/^}/c\pkg_refresh() { :; }' \
      -e '/^pkg_install()/,/^}/c\pkg_install() { :; }' \
      -e 's|^apt-get update -qq$|:|' \
      -e 's|^apt-get install -y -qq python3 python3-venv openssl curl >/dev/null$|:|' \
      -e 's|^ln -sf "\$VENV_DIR/bin/uaeg" /usr/local/bin/uaeg$|ln -sf "$VENV_DIR/bin/uaeg" __TESTBIN__/uaeg|' \
      -e 's|/usr/local/sbin/uaeg-upgrade|__TESTSBIN__/uaeg-upgrade|g' \
      -e 's|DATA_DIR="/var/lib/uaeg"|DATA_DIR="__TESTBASE__/var/lib/uaeg"|' \
      -e 's|CONFIG_DIR="/etc/uaeg"|CONFIG_DIR="__TESTBASE__/etc/uaeg"|' \
      -e 's|INSTALL_DIR="/opt/uaeg"|INSTALL_DIR="__TESTBASE__/opt/uaeg"|' \
      "$1" | sed -e "s|__TESTBIN__|$TESTBIN|g" -e "s|__TESTSBIN__|$BASE/sbin|g" -e "s|__TESTBASE__|$BASE|g"
}
make_source() {  # $1 git rev, $2 dir, $3 version-override (optional)
  mkdir -p "$2" "$TESTBIN" "$BASE/sbin"
  git -C "$REPO" archive "$1" | tar -C "$2" -xf -
  [[ -n "${3:-}" ]] && sed -i "s/^version *= *\".*\"/version = \"$3\"/; s/^__version__ *= *\".*\"/__version__ = \"$3\"/" \
    "$2/pyproject.toml" "$2/src/uaeg/__init__.py"
  patch_installsh "$2/install.sh" > "$2/install-test.sh"
}
env_uaeg()   { UAEG_CONFIG="$CONFIG/config.json" UAEG_DATA_DIR="$DATA" "$VENV_UAEG" "$@"; }
ver()        { env_uaeg version 2>/dev/null | awk '{print $2}'; }
db_keys()    { python3 - "$DATA/uaeg.db" <<'PY'
import sqlite3, sys
con = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
print(";".join(f"{a}:{b}" for a, b in con.execute("SELECT key_id, status FROM keys ORDER BY key_id")))
PY
}
db_check()   { python3 -c "import sqlite3; print(sqlite3.connect('file:$DATA/uaeg.db?mode=ro', uri=True).execute('PRAGMA quick_check').fetchone()[0])"; }

# ---- the hostile comm: emulator of comm under a linguistic collation ----
mkdir -p "$BASE/hostile-bin"
cat > "$BASE/hostile-bin/comm" <<'HOSTILE_COMM'
#!/bin/sh
# comm as it behaves under id_ID.UTF-8 (any non-C UTF-8 locale): the
# collating sequence is NOT byte order, so byte-sorted lists are diagnosed
# as unsorted. Prints the localized production diagnostics and exits 1.
echo "comm: berkas 1 ada dalam keadaan tidak terurut" >&2
echo "comm: berkas 2 ada dalam keadaan tidak terurut" >&2
echo "comm: input is not in sorted order" >&2
exit 1
HOSTILE_COMM
chmod +x "$BASE/hostile-bin/comm"

export PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_INPUT=1

echo "=============================================================="
echo " VPS SCENARIO PROOF — 2026-12-16 comm/locale incident (R1)"
echo " buggy source: $(git -C "$REPO" log --oneline -1 $BUGGY | head -1) (v1.1.2 = operator checkout)"
echo " fixed source: $(git -C "$REPO" log --oneline -1 $FIXED | head -1)"
echo " base: $BASE"
echo "=============================================================="

# ----------------------------------------------------------------------
t "P1: fresh install — v1.0.0 baseline (what the VPS runs today)"
# ----------------------------------------------------------------------
make_source "$BUGGY" "$BASE/src-v100" "1.0.0"
bash "$BASE/src-v100/install-test.sh" \
  --port 3952 --dashboard-port 3953 --dashboard-bind loopback \
  --public-ip 127.0.0.1 --self-signed \
  --install-dir "$INSTALL" --config-dir "$CONFIG" --data-dir "$DATA" \
  --no-service --yes > "$LOG" 2>&1
rc=$?
[[ $rc -eq 0 ]] && ok "P1 install rc=0" || no "P1 install rc=$rc"
[[ "$(ver)" == "1.0.0" ]] && ok "P1 installed version 1.0.0" || no "P1 version: $(ver)"
env_uaeg generate --name agent-alpha >/dev/null 2>&1
env_uaeg generate --name agent-bravo >/dev/null 2>&1
env_uaeg config set dashboard.port 3954 >/dev/null 2>&1
KEYS_0="$(db_keys)"
[[ "$(db_check)" == "ok" ]] && ok "P1 DB ok, 2 agent keys: ${KEYS_0:0:24}..." || no "P1 DB broken"

# ----------------------------------------------------------------------
t "PA: ./install.sh update from the v1.1.2 checkout under id_ID.UTF-8 (emulated) — MUST FAIL EXACTLY LIKE THE VPS"
# ----------------------------------------------------------------------
make_source "$BUGGY" "$BASE/src-v112"     # version stays 1.1.2 (as served by GitHub main)
PATH="$BASE/hostile-bin:$PATH" bash "$BASE/src-v112/install-test.sh" update \
  --install-dir "$INSTALL" --config-dir "$CONFIG" --data-dir "$DATA" \
  --no-service --yes > "$BASE/pa.log" 2>&1
rc=$?
cp "$BASE/pa.log" "$LOG"
[[ $rc -ne 0 ]] && ok "PA update rc=$rc (non-zero — the script aborted, like on the VPS)" || no "PA unexpectedly succeeded"
# the exact five signature lines from the operator's transcript (the
# installer's say()/warn() wrap '==>'/'WARNING:' in invisible ESC bytes,
# so the match uses the ESC-free cores of the lines):
for sig in \
  'comm: berkas 1 ada dalam keadaan tidak terurut' \
  'comm: berkas 2 ada dalam keadaan tidak terurut' \
  'comm: input is not in sorted order' \
  'installation failed - rolling back to the previous working state' \
  'restored previous application files' ; do
  grep -qF -- "$sig" "$LOG" && ok "PA transcript line present: $sig" || no "PA transcript line MISSING: $sig"
done
# failure position matches the transcript: after 'installing application to'
grep -qF 'installing application to' "$LOG" && ok "PA failed at the deploy step (after 'installing application to')" || no "PA deploy line missing"
# rollback: nothing mutated
[[ "$(ver)" == "1.0.0" ]] && ok "PA after rollback: uaeg version -> 1.0.0 (EXACTLY the operator's session)" || no "PA version after rollback: $(ver)"
[[ "$(db_keys)" == "$KEYS_0" ]] && ok "PA keys unchanged (zero data loss)" || no "PA keys changed"
[[ "$(db_check)" == "ok" ]] && ok "PA DB ok" || no "PA DB broken"
# no backup leak: the interrupted backup was cleaned or left clearly aside
ls -d "$INSTALL".upgrade-bak-* >/dev/null 2>&1 \
  && no "PA leaked an upgrade backup (inspect)" \
  || ok "PA no leftover upgrade backup in place"

# ----------------------------------------------------------------------
t "PB: the SAME v1.1.2 update under the C locale — the immediate workaround (sudo LC_ALL=C ./install.sh update)"
# ----------------------------------------------------------------------
bash "$BASE/src-v112/install-test.sh" update \
  --install-dir "$INSTALL" --config-dir "$CONFIG" --data-dir "$DATA" \
  --no-service --yes > "$BASE/pb.log" 2>&1
rc=$?
cp "$BASE/pb.log" "$LOG"
[[ $rc -eq 0 ]] && ok "PB rc=0 — pinning the locale unblocks the upgrade TODAY" || no "PB rc=$rc"
[[ "$(ver)" == "1.1.2" ]] && ok "PB version 1.1.2 (workaround deploys the buggy tree)" || no "PB version: $(ver)"
[[ "$(db_keys)" == "$KEYS_0" ]] && ok "PB keys preserved" || no "PB keys changed"

# ----------------------------------------------------------------------
t "PC: ./install.sh update from the FIXED v1.1.3 checkout under the SAME hostile locale — MUST SUCCEED"
# ----------------------------------------------------------------------
make_source "$FIXED" "$BASE/src-v113"
PATH="$BASE/hostile-bin:$PATH" bash "$BASE/src-v113/install-test.sh" update \
  --install-dir "$INSTALL" --config-dir "$CONFIG" --data-dir "$DATA" \
  --no-service --yes > "$BASE/pc.log" 2>&1
rc=$?
cp "$BASE/pc.log" "$LOG"
[[ $rc -eq 0 ]] && ok "PC rc=0 — the fixed installer succeeds under the SAME locale that killed v1.1.2" || no "PC rc=$rc"
[[ "$(ver)" == "1.1.3" ]] && ok "PC uaeg version -> 1.1.3" || no "PC version: $(ver)"
[[ "$(db_keys)" == "$KEYS_0" ]] && ok "PC keys identical (zero data loss)" || no "PC keys changed"
[[ "$(db_check)" == "ok" ]] && ok "PC DB integrity ok" || no "PC DB broken"
python3 -c "
import json
cfg = json.load(open('$CONFIG/config.json'))
assert cfg['dashboard']['port'] == 3954, cfg['dashboard']['port']
print('  PASS PC operator config preserved (dashboard.port=3954)')
" && PASS=$((PASS+1)) || no "PC config not preserved"
if grep -qF 'not in sorted order' "$LOG" || grep -qF 'tidak terurut' "$LOG"; then
  no "PC still hit a comm diagnostic"
else
  ok "PC zero comm diagnostics in the log"
fi

echo
echo "=============================================================="
if [[ $FAIL -eq 0 ]]; then
  echo " VPS SCENARIO PROOF: ALL $PASS CHECKS PASSED"
  echo " PA reproduced the operator transcript exactly; PC proves the fix."
  echo "=============================================================="
  exit 0
fi
echo " VPS SCENARIO PROOF: $FAIL FAILED / $PASS passed"
for f in "${FAILED[@]}"; do echo "   - $f"; done
echo "=============================================================="
exit 1
