# V3 DISASTER RECOVERY RESULTS — UAEG

| Field | Value |
|---|---|
| Date | 2026-12-13 (UTC) |
| Version / commit | v1.1.0 candidate (`c588f3f`/`c57a8eb`/`90d6d73`) |
| Local cycle (executed this round) | **PASS** — `report/evidence/final-20261213/disaster_recovery_cycle.txt` (reproducible via `scripts/run_dr_cycle.sh`) |
| Upgrade-path rollback | **PASS** — 291/291 contract checks (auto-rollback, explicit rollback, markerless-backup refusal, downgrade refusal, key/DB/TLS/config preservation) |
| Infrastructure-level DR | **BLOCKED — NOT EXECUTED** (requires a real host; local restoration ≠ infrastructure DR) |
| RPO/RTO | **PROPOSED targets only — UNMEASURED, UNACCEPTED** |

## 1. Local backup → destroy → restore → verify (executed 2026-12-13, PASS)

Fresh execution with the remediated code and the real `uaeg db backup`
CLI (reproducible: `bash scripts/run_dr_cycle.sh`):

| # | Step | Result |
|---|---|---|
| 1 | create state: 1 agent key + 1 completed job; `quick_check` | ok, key active |
| 2 | `uaeg db backup --out backup.db` (SQLite online-backup API) | rc=0, integrity verified |
| 3 | verify the BACKUP file independently | `quick_check: ok`; key row present |
| 4 | **DESTROY** the live DB (db + WAL + SHM) | destroyed |
| 5 | restore the verified backup | done |
| 6 | verify: keys identical, job `completed/exit 0`, `quick_check` ok | **all identical/ok** |

Cycle: **PASS** — a backup is only valid after a restore has been tested.

## 2. Upgrade-path rollback evidence

291/291 checks green on the committed tree, including: automatic
rollback on failed verification (with the smoke checks now requiring
the correct VERSION — N-1), rollback to an explicit backup id, refusal
of incomplete backups (`.backup-complete` markers, E-19), downgrade
refusal, and key/DB/config/TLS preservation. N-3 additionally makes the
restore verify the service actually stopped before swapping data.

## 3. Infrastructure-level drills (BLOCKED)

| Drill | Status |
|---|---|
| Total VPS loss → fresh provision + restore keys/TLS/config | **BLOCKED** (procedure: docs/DISASTER_RECOVERY.md, ready) |
| Provider-snapshot restore | **BLOCKED** (provider-dependent) |
| OS reboot with active jobs (real init reconciliation) | **BLOCKED** (partially covered by CI/service tests) |
| Certbot renewal + restart cycle on a real domain | **BLOCKED** |

Local backup restoration is NOT infrastructure disaster recovery
(mandate §12): the drills above must run on a real host before Gate G10
can pass.

## 4. RPO / RTO

- **Proposed targets** (owner to accept or amend): RPO 24 h (daily
  snapshot + pre-upgrade backups); RTO 1 h (reinstall + restore).
- **Status: unmeasured and unaccepted.** An unmeasured RTO is a guess;
  the values must be measured during the VPS drills and formally
  accepted (Gate G10 + owner risk acceptance).

## 5. Blocker record

| Field | Value |
|---|---|
| Blocker | no real VPS to destroy/rebuild/reboot; no provider snapshot API access |
| Responsible party | repository owner |
| Required action | run the drill checklist in docs/DISASTER_RECOVERY.md on the staging VPS (simulate total loss: destroy the host, re-provision, restore from off-host backup; reboot with active jobs; certbot renewal) |
| Evidence needed to close | timestamps, measured recovery time vs RTO, measured data loss vs RPO, functional MCP verification after recovery, data-consistency check |
