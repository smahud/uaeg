# DISASTER RECOVERY TEST — UAEG

| Field | Value |
|---|---|
| Date | 2026-12-13T07:15:07Z (run timestamp) |
| Repository / commit | https://github.com/smahud/uaeg — remediation state `32a33fd` (working tree at test time) |
| Environment | Linux sandbox, Python 3.12.16, isolated config/data dirs |
| Evidence | `report/evidence/enterprise-20261213/disaster_recovery_cycle.txt` |
| Status | **LOCAL CYCLE: PASS** · **VPS-LEVEL DRILLS: BLOCKED** (see §3) |

## 1. Local backup → destroy → restore → verify cycle (executed, PASS)

Procedure executed with the real application code and the real `uaeg db backup` CLI:

| # | Step | Result |
|---|---|---|
| 1 | Create DB with 1 agent key + 1 completed job row; integrity `quick_check` | ok; 1 active key |
| 2 | `python3 -m uaeg db backup --out backup.db` (SQLite online-backup API) | rc=0 — "backup OK: … (65536 bytes, integrity verified)" |
| 3 | Verify the BACKUP file independently | `quick_check: ok` |
| 4 | **DESTROY the live database** (uaeg.db + WAL/SHM removed) | destroyed |
| 5 | Restore the verified backup to the live path | done |
| 6 | Verify: keys identical (key_id + status), job row `completed`, `quick_check` | **all identical/ok** |

**Cycle result: PASS** — a backup is only declared valid after a restore has been tested; that requirement is met for the database component.

## 2. Upgrade-path rollback evidence (from the contract suite, PASS)

The 292-check upgrade-contract suite exercises, on every run: automatic rollback on failed verification, manual rollback to an explicit backup id, refusal of incomplete backups (`.backup-complete` marker, E-19), downgrade refusal, and data/key/TLS preservation across the full cycle — all PASS (`report/evidence/enterprise-20261213/suite_summaries.txt`).

## 3. VPS-level DR drills (BLOCKED)

The following drills require a real host and remain **BLOCKED** (same constraint as cross-platform acceptance):

| Drill | Status |
|---|---|
| Total VPS loss → reinstall + restore keys/TLS/config | BLOCKED — procedure ready in `docs/DISASTER_RECOVERY.md` |
| Provider-snapshot restore | BLOCKED — provider-dependent |
| OS reboot with active jobs (interrupted reconciliation on real init) | BLOCKED — covered partially by CI/service tests |
| Certbot renewal + restart cycle on a real domain | BLOCKED |

**To close**: run the quarterly drill checklist in `docs/DISASTER_RECOVERY.md` on the staging VPS and attach evidence here.

## 4. RPO/RTO

Values are **operator-defined targets, not measurements**: proposed RPO 24 h (daily snapshot + pre-upgrade backups), RTO 1 h (reinstall + restore). These MUST be measured during the VPS drills and formally accepted by the operator before production sign-off (per program rules, no invented values).
