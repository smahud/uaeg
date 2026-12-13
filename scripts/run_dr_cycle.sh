#!/usr/bin/env bash
# Local disaster-recovery cycle evidence (final audit 2026-12-13, V3 Phase 9).
# Mirrors report/DISASTER_RECOVERY_TEST.md §1: create -> backup -> verify ->
# DESTROY -> restore -> verify, with the real application code and the real
# `uaeg db backup` CLI. Writes a timestamped evidence file.
set -uo pipefail
cd "$(dirname "$0")/.."

BASE="$(mktemp -d /tmp/uaeg-dr.XXXXXX)"
OUT="report/evidence/final-20261213"
mkdir -p "$OUT"
EVID="$OUT/disaster_recovery_cycle.txt"
export UAEG_CONFIG="$BASE/config.json" UAEG_DATA_DIR="$BASE/var"
mkdir -p "$BASE/var"

step() { printf '%s | %s\n' "$(date -u +%H:%M:%SZ)" "$*" | tee -a "$EVID"; }

: > "$EVID"
step "=== UAEG local DR cycle (backup -> destroy -> restore -> verify) ==="
step "environment: $(python3 --version 2>&1), isolated dirs under $BASE"

step "step 1: create state (1 agent key + 1 completed job row)"
uaeg generate --name dr-key > "$BASE/key.txt" 2>&1
KEY_ID="$(python3 - "$BASE/var/uaeg.db" <<'PY'
import sqlite3, sys
con = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
row = con.execute("SELECT key_id, status FROM keys").fetchone()
print(f"{row[0]} {row[1]}")
PY
)"
step "  created key: $KEY_ID"
python3 - "$BASE/var/uaeg.db" <<'PY'
import sqlite3, sys, time
con = sqlite3.connect(sys.argv[1])
con.execute(
    "INSERT INTO jobs(job_id, command, cwd, pid, status, exit_code, finished_at,"
    " started_at, key_id, key_name) VALUES('job-dr-1','echo dr','/tmp',4242,"
    "'completed', 0, datetime('now'), datetime('now'), NULL, 'dr-key')")
con.commit()
print(f"{time.strftime('%H:%M:%SZ', time.gmtime())} |   inserted job row job-dr-1 (completed, exit 0)")
PY
step "  inserted job row job-dr-1 (completed, exit 0)"
step "  integrity: $(python3 -c "
import sqlite3
con = sqlite3.connect('file:$BASE/var/uaeg.db?mode=ro', uri=True)
print(con.execute('PRAGMA quick_check').fetchone()[0])
")"

step "step 2: uaeg db backup --out backup.db"
uaeg db backup --out "$BASE/backup.db" 2>&1 | tee -a "$EVID"

step "step 3: verify the BACKUP file independently"
BKP_CHECK="$(python3 -c "
import sqlite3
con = sqlite3.connect('file:$BASE/backup.db?mode=ro', uri=True)
print(con.execute('PRAGMA quick_check').fetchone()[0])
")"
step "  backup quick_check: $BKP_CHECK"
BKP_KEYS="$(python3 - "$BASE/backup.db" <<'PY'
import sqlite3, sys
con = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
rows = con.execute("SELECT key_id, status FROM keys").fetchall()
print(";".join(f"{a}:{b}" for a, b in rows))
PY
)"
step "  backup keys: $BKP_KEYS"

step "step 4: DESTROY the live database (uaeg.db + WAL/SHM)"
rm -f "$BASE/var/uaeg.db" "$BASE/var/uaeg.db-wal" "$BASE/var/uaeg.db-shm"
if [[ ! -e "$BASE/var/uaeg.db" ]]; then step "  destroyed (uaeg.db absent)"; fi

step "step 5: restore the verified backup to the live path"
cp "$BASE/backup.db" "$BASE/var/uaeg.db"
step "  restored"

step "step 6: verify restored state"
RESTORED="$(python3 - "$BASE/var/uaeg.db" <<'PY'
import sqlite3, sys
con = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
keys = ";".join(f"{a}:{b}" for a, b in con.execute("SELECT key_id, status FROM keys"))
job = con.execute("SELECT status, exit_code FROM jobs WHERE job_id='job-dr-1'").fetchone()
qc = con.execute("PRAGMA quick_check").fetchone()[0]
print(f"keys={keys} job_dr_1={job[0]}/exit{job[1]} quick_check={qc}")
PY
)"
step "  $RESTORED"
KEY_NOW="${RESTORED#keys=}"; KEY_NOW="${KEY_NOW%% job*}"

if [[ "$BKP_CHECK" == "ok" && "$KEY_NOW" == "$BKP_KEYS" && "$RESTORED" == *"job_dr_1=completed/exit0"* && "$RESTORED" == *"quick_check=ok"* ]]; then
  step "CYCLE: PASS - a backup is only valid after a restore has been tested"
  rm -rf "$BASE"
  exit 0
fi
step "CYCLE: FAIL"
rm -rf "$BASE"
exit 1
