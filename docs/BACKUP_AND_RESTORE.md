# Backup and Restore

> Scope: what must be backed up on a UAEG host, the online-backup method for
> the SQLite database, provider-level snapshots, the restore procedure,
> operator-defined RPO/RTO targets, and the mandatory test-restore
> requirement. Related: [DISASTER_RECOVERY.md](./DISASTER_RECOVERY.md)
> (scenario playbook), [OPERATIONS_RUNBOOK.md](./OPERATIONS_RUNBOOK.md)
> (task calendar), [UPGRADE_CONTRACT.md](./UPGRADE_CONTRACT.md) (the
> updater's own recovery points).

UAEG keeps all authoritative state in two places: `/etc/uaeg` (configuration)
and `/var/lib/uaeg` (SQLite database, key verifiers, dashboard password, TLS
material, job artifacts). Everything else is reinstallable. Backups contain
key verifiers and audit history — treat them as secrets (mode 0600/0700,
never committed to any repository, stored off-box encrypted).

## What to back up

| Path | Contents | Required to restore |
|------|----------|---------------------|
| `/etc/uaeg/` | `config.json` (mode 0600) — ports, binds, TLS mode, `public_host` | Yes — reproduces the exact configuration |
| `/var/lib/uaeg/uaeg.db` | SQLite: agent keys (SHA-256 verifiers), jobs/sessions rows, `exec_logs` audit trail | Yes — restores auth state and history |
| `/var/lib/uaeg/dashboard-pass.json` | Dashboard password (scrypt hash, mode 0600) | Yes — restores dashboard login |
| `/var/lib/uaeg/tls/` | Self-signed pair (`self-signed.crt`/`self-signed.key`), self-signed mode only | Optional — a valid pair is reused, an invalid one is rotated at next startup |
| `/var/lib/uaeg/jobs/` | Background job artifacts (`stdout`/`stderr`/`exit`) | Optional — bounded by retention (14 days / 400 jobs / 4 GiB) |
| `/etc/letsencrypt/` | Certbot certificates + renewal config (certbot mode) | For `tls.mode: certbot` — or reissue with `--domain` |
| `/var/backups/uaeg/` | Upgrade recovery points (updater-managed: `RECORD.json`, `before/after-state.json`, `data/`, `config/`) | Rollback pool — managed by the updater, not a substitute for scheduled backups |

`/opt/uaeg` (the application) never needs backing up — reinstall it with the
verified one-line installer.

## Online database backup — `uaeg db backup`

The database backup uses the **SQLite online backup API**: the snapshot is
transactionally consistent **while the service keeps running** (readers and
writers unaffected; no torn WAL state is copied). The command verifies the
snapshot immediately — a corrupt backup is worse than none, so a failed
verification is an error, not a warning:

```bash
sudo uaeg db backup
# backup OK: /var/lib/uaeg/uaeg-backup-20261213-030000.db (N bytes, integrity verified)

sudo uaeg db backup --out /root/uaeg-before-upgrade.db   # explicit destination
```

- Default destination: `<data_dir>/uaeg-backup-<timestamp>.db` (mode 0600).
- `uaeg db check` runs `PRAGMA quick_check` against the live database.
- The safe-upgrade updater takes the same style of snapshot automatically
  before every upgrade (contract U-3) — upgrades are not a substitute for a
  schedule.
- The `sqlite3` CLI is **not** installed by `install.sh`; install it with
  your package manager (e.g. `apt install sqlite3`) if you want to inspect
  files offline (`sqlite3 <file>.db 'PRAGMA quick_check;'`).

## Provider-level snapshots

A whole-VM snapshot taken by your VPS provider captures configuration,
database, TLS material, and the application in one image. This is the only
backup that also covers OS-level state, and it is the documented recovery
path when an agent damages the machine itself (FR-020).

- Availability, scheduling, retention, and restore mechanics of provider
  snapshots are outside UAEG — **to be validated by the operator** for your
  provider and plan.
- A snapshot you have never restored is not a recovery point. Rehearse the
  restore at least once (see the drill below).

## Restore procedure

### A. Database-only restore (corruption, bad write)

```bash
sudo uaeg service stop                                  # systemd: systemctl stop uaeg; OpenRC: rc-service uaeg stop
sqlite3 <backup>.db 'PRAGMA quick_check;'               # must print: ok
cp /var/lib/uaeg/uaeg.db /var/lib/uaeg/uaeg.db.broken-$(date +%Y%m%d)   # keep the broken file as evidence
cp <backup>.db /var/lib/uaeg/uaeg.db
chmod 600 /var/lib/uaeg/uaeg.db
sudo uaeg service start
uaeg doctor                       # database check must PASS (quick_check: ok)
uaeg status                        # keys/jobs are back
```

Changes made after the backup was taken (keys issued, jobs run, audit rows)
are lost to the backup point — that loss is your RPO in action.

### B. Full-state restore (fresh host, total loss)

Same skeleton, restoring the whole set — the step-by-step playbook with
exact commands is [DISASTER_RECOVERY.md](./DISASTER_RECOVERY.md)
(Scenario 1): fresh verified install → stop → restore `/etc/uaeg` and
`/var/lib/uaeg` (database, dashboard password, TLS material, optionally
`jobs/`) → start → verify (`uaeg doctor`, `uaeg keys list`, `curl -k
https://localhost:3902/healthz`).

## RPO / RTO targets

UAEG defines no product-level RPO/RTO. These are **operator-defined
targets** — the values below are proposals only:

| Target | Proposed value | Realized by |
|--------|----------------|-------------|
| RPO (max acceptable data loss) | 24 h | Daily provider snapshot + daily `sudo uaeg db backup` |
| RTO (max acceptable downtime) | 1 h | Fresh install (~minutes) + full-state restore + verify, executed from a rehearsed runbook |

**These numbers must be measured during your test restores and accepted by
the operator** — an unmeasured RTO is a guess, not a target. If your
tolerance is lower, raise the snapshot/backup frequency; the database backup
is online and cheap enough to run hourly.

## A backup is only valid after a RESTORE has been tested

Untested backups are a liability: they feel like coverage while potentially
restoring nothing. Run this drill on a **disposable instance** — never on
production — when you first deploy and at every recovery drill
(quarterly recommended, [DISASTER_RECOVERY.md](./DISASTER_RECOVERY.md)):

1. Provision a disposable VPS/VM with a supported OS.
2. Install UAEG fresh with the verified one-line installer (do not configure
   keys yet).
3. Copy your backup set to it (config, `uaeg.db`, `dashboard-pass.json`,
   TLS material if self-signed).
4. Stop the service, restore the files (procedure B above), start it.
5. Verify: `uaeg doctor` all-PASS; `uaeg keys list` shows the expected key
   count; `curl -k https://localhost:3902/healthz` answers; dashboard login
   works with the restored password file.
6. **Record the elapsed time** — that measurement, not the proposal above, is
   your real RTO. Accept it or improve the runbook.
7. Destroy the disposable instance; file the drill record with your
   operations log.

## Schedule template

| When | Action | Output |
|------|--------|--------|
| Daily | `sudo uaeg db backup` | `uaeg-backup-<ts>.db` under `/var/lib/uaeg` — copy off-box |
| Daily | Provider VM snapshot | Provider-side image |
| Daily | Copy `/etc/uaeg` + `/var/lib/uaeg` (config, password file, TLS) off-box | Encrypted off-box copy |
| Weekly | Check backup integrity off-box (`PRAGMA quick_check`) | Verification record |
| Quarterly | Full test-restore drill on a disposable instance | Drill record incl. measured RTO |
| On every upgrade | (automatic) updater recovery point under `/var/backups/uaeg` | `RECORD.json` + state evidence |

Retention of your scheduled copies is your choice; the updater's own
rollback pool keeps the 5 most recent upgrade backups by default
(`--keep-backups N`, minimum effective 1 — it never deletes the only
recovery point).

## See also

- [DISASTER_RECOVERY.md](./DISASTER_RECOVERY.md) — recovery scenarios with exact commands
- [OPERATIONS_RUNBOOK.md](./OPERATIONS_RUNBOOK.md) — the task calendar that executes this schedule
- [UPGRADE_CONTRACT.md](./UPGRADE_CONTRACT.md) — what the updater backs up and guarantees (U-3, U-4, U-6)
- [TROUBLESHOOTING.md](./TROUBLESHOOTING.md#12-database-corrupt-or-unreadable) — database corruption symptoms
- [INSTALL.md](./INSTALL.md) — the verified one-line installer used in full restores
- [SECURITY.md](./SECURITY.md) — why backups must be treated as secrets
