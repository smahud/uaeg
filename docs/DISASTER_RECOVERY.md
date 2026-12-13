# Disaster Recovery

> Scope: step-by-step recovery playbooks for the failure scenarios a UAEG
> operator can face — total VPS loss, database corruption, failed upgrades,
> compromised credentials, TLS certificate loss, and provider snapshot
> restores — plus the quarterly recovery drill. Backup fundamentals are
> [BACKUP_AND_RESTORE.md](./BACKUP_AND_RESTORE.md); symptom-level diagnosis
> is [TROUBLESHOOTING.md](./TROUBLESHOOTING.md).

Every scenario below ends with the same three verifications: `uaeg doctor`
all-PASS, `uaeg status` healthy, and `uaeg keys list` showing the expected
key set. If any of the three fails, the recovery is not complete.

## Before you need it

| Prerequisite | Why | Owner |
|--------------|-----|-------|
| Provider console access (VNC/serial) that does not depend on SSH, UAEG, or the VPS firewall | An agent with root can break all normal access paths (FR-020) | Operator / provider — **to be validated** |
| Recent provider snapshot **and** a restore you have rehearsed at least once | The recovery path when the OS itself is damaged | Operator |
| Daily `sudo uaeg db backup` copied **off-box** | Database restore points | [BACKUP_AND_RESTORE.md](./BACKUP_AND_RESTORE.md) |
| This runbook stored **off-box** (printed or on another host) | A runbook on the dead host is useless | Operator |
| Known recovery points | `uaeg rollback` lists them read-only | Automatic (every verified upgrade) |

## Scenario 1 — total VPS loss (fresh host)

The host is gone or being reinstalled from scratch. You need: a supported
OS, your off-box backup set (`config.json`, `uaeg.db`,
`dashboard-pass.json`, TLS material), and DNS pointing at the new IP.

```bash
# 1) fresh install on the new host (approximate the old configuration with flags)
curl -fsSLO https://github.com/smahud/uaeg/releases/latest/download/install.sh
curl -fsSLO https://github.com/smahud/uaeg/releases/latest/download/install.sh.sha256
sha256sum -c install.sh.sha256
sudo bash install.sh --domain gw.example.com        # certbot mode
# public IP instead: --public-ip 203.0.113.10 --cert gw.crt --key gw.key

# 2) stop, then overlay your persistent state
sudo uaeg service stop
sudo cp <backup-set>/config.json           /etc/uaeg/config.json
sudo cp <backup-set>/uaeg.db               /var/lib/uaeg/uaeg.db
sudo cp <backup-set>/dashboard-pass.json   /var/lib/uaeg/dashboard-pass.json
sudo cp <backup-set>/self-signed.crt <backup-set>/self-signed.key /var/lib/uaeg/tls/   # self-signed mode only
sudo chown root:root /etc/uaeg/config.json /var/lib/uaeg/uaeg.db /var/lib/uaeg/dashboard-pass.json
sudo chmod 600   /etc/uaeg/config.json /var/lib/uaeg/uaeg.db /var/lib/uaeg/dashboard-pass.json

# 3) start and verify
sudo uaeg service start
uaeg doctor                       # all checks must PASS
uaeg status
uaeg keys list                     # expected key set is back (verifiers restored)
curl -k https://localhost:3902/healthz
```

Notes:

- **Keys do not need reissuing** when the database is restored — the
  verifiers come back with it, and the agents keep their existing secrets.
- If the **public IP changed**, update DNS first; if `public_host` changed,
  a self-signed pair is rotated at the next startup (loud warning) and a
  certbot certificate must be reissued (`--domain`).
- Job artifacts (`/var/lib/uaeg/jobs/`) are optional; copy them back if you
  also saved them.
- An invalid/restored TLS pair is validated at every startup: reused only
  when provably valid, rotated otherwise (2026-12-13 hardening).

## Scenario 2 — database corruption

Symptoms: `uaeg serve` exits with code 2 and a clean, traceback-free error;
`uaeg doctor` reports `database ... INTEGRITY CHECK FAILED`. Since the
**2026-12-13 enterprise re-audit**, startup runs `PRAGMA quick_check` and
**fails closed** before serving anything — page-level corruption no longer
surfaces hours later as confusing per-request failures.

### Restore from a backup (preferred)

```bash
sudo uaeg service stop
sqlite3 <backup>.db 'PRAGMA quick_check;'                       # must print: ok
cp /var/lib/uaeg/uaeg.db /var/lib/uaeg/uaeg.db.broken-$(date +%Y%m%d)   # keep evidence
cp <backup>.db /var/lib/uaeg/uaeg.db
chmod 600 /var/lib/uaeg/uaeg.db
sudo uaeg service start
uaeg doctor && uaeg status        # keys/jobs are back
```

### No backup — last resort (reinitialize + reissue keys)

```bash
sudo uaeg service stop
mv /var/lib/uaeg/uaeg.db /var/lib/uaeg/uaeg.db.corrupt-$(date +%Y%m%d)
sudo uaeg service start            # a fresh database is created
sudo uaeg generate --name "my-agent"   # re-issue keys; every agent must be reconfigured
```

Keep the moved file: it can be inspected read-only with `sqlite3` (job
history, session records, the audit log). The old key verifiers lived in it —
after reinitialization **all old keys are dead** and every agent needs a new
secret.

## Scenario 3 — failed upgrade

Any failure during a verified upgrade (installer error, failed health check,
failed verification, even Ctrl+C) triggers **automatic rollback**: app, data
and configuration are restored, the service restarts, exit code `2` means
"failed and already rolled back". Nothing was lost — verify, then decide:

```bash
uaeg version        # back at the pre-upgrade version
uaeg doctor
uaeg status
```

Manual restore to an earlier recovery point (e.g. the automatic rollback
itself failed, or you want to go further back):

```bash
uaeg rollback                                       # READ-ONLY: list recovery points
sudo uaeg rollback --backup upgrade-20261212-1015   # restore that point
```

- Restoring **always names an explicit backup id** — the CLI deliberately
  does not expose a "latest" shorthand; pick an id from the listing.
- The updater asks for a **final confirmation** before replacing data and
  configuration. Changes made *after* that backup (new keys, jobs, audit
  rows) are lost — the warning is part of the prompt.
- `--yes` skips the confirmation (dangerous); without it the command is
  interactive.
- Equivalents: `sudo bash install.sh --rollback [ID]` (defaults to the
  latest backup) and `sudo bash upgrade.sh --rollback` — the latter works
  **offline** from the cached updater at
  `/var/lib/uaeg/upgrade/last-updater.sh` after the first successful upgrade.
- The full backup stays on disk afterwards as evidence + manual recovery
  material (default retention: the 5 most recent, `--keep-backups N`).

## Scenario 4 — compromised credentials

Order matters — contain first, investigate second:

```bash
uaeg keys list                      # identify the suspect key(s)
sudo uaeg keys revoke <KEY_ID>      # immediate 401 + containment:
                                    #   its live PTY sessions terminated (SIGHUP/SIGKILL),
                                    #   its running jobs cancelled (SIGTERM/SIGKILL)
sudo uaeg pass                      # new dashboard password; ALL existing dashboard
                                    # sessions are revoked instantly
```

Then:

1. Review the audit trail (dashboard **Logs** tab / `exec_logs`) for exactly
   what the key ran; the trail records command text, per key ID and name.
2. If host integrity is in doubt (the agent had root — assume it could have
   touched anything), prefer restoring a known-good provider snapshot
   (Scenario 6) over "cleaning up" in place.
3. After any snapshot restore, **re-revoke keys that were revoked after the
   snapshot point** — the rollback resurrects their active status (see
   Scenario 6).
4. Issue fresh keys only once you understand what happened.

Full regime: [SECURITY_OPERATIONS.md](./SECURITY_OPERATIONS.md).

## Scenario 5 — TLS certificate loss

| Mode | Recovery |
|------|----------|
| `self-signed` | `sudo uaeg service restart` — the pair is validated at **every** startup; an unusable/missing pair is regenerated (rotated) automatically with a loud log warning. Or re-run `sudo bash install.sh --self-signed`. |
| `certbot` | `sudo certbot renew` (or re-run `sudo bash install.sh --domain gw.example.com`); the renewal deploy hook `/etc/letsencrypt/renewal-hooks/deploy/uaeg.sh` restarts UAEG so the renewed certificate is loaded. |
| `manual` | Replace `tls.cert`/`tls.key` with a valid, matching pair, then `sudo uaeg service restart`. |

Verify afterwards:

```bash
uaeg doctor       # TLS check: subject, SAN, expiry, fingerprint
```

Fail-closed rules that apply here (2026-12-13 hardening): an expired
manual/certbot certificate is a startup error — the service refuses to start
with invalid TLS material; a SAN mismatch against `public_host` is a loud
warning. Since the 2026-12-13 enterprise re-audit, expiry is also re-checked
**hourly while running** for manual/certbot certificates, and self-signed
pairs auto-rotate inside the 30-day window.

## Scenario 6 — provider snapshot restore

Restoring a whole-VM snapshot is executed from the provider console — the
exact steps are provider-specific and **to be validated by the operator**.
After the machine boots:

```bash
uaeg version        # the version from snapshot time — expect it to be older
uaeg doctor
uaeg status
uaeg keys list
```

Audit these consequences of rolling the whole state back:

| Effect | Action |
|--------|--------|
| Keys created after the snapshot are gone from the DB | Their agents now get `401`; reissue if still wanted |
| **Keys revoked after the snapshot are active again** | Re-revoke them immediately — the rollback resurrects revoked state |
| Jobs/sessions recorded after the snapshot are gone | Expected; unaccountable jobs are honestly marked `interrupted` at startup reconciliation |
| IP may have changed | Update DNS; check `public_host` (`uaeg config get public_host`) |
| Certificates: a certbot renewal after the snapshot is rolled back | `sudo certbot renew`, restart |

## Recovery drill checklist (quarterly recommended)

| # | Step | Pass criterion |
|---|------|----------------|
| 1 | Provider console login works without SSH | You get a shell |
| 2 | Latest off-box `uaeg db backup` verifies | `sqlite3 <file> 'PRAGMA quick_check;'` → ok |
| 3 | Full test-restore on a **disposable** instance succeeds | [BACKUP_AND_RESTORE.md](./BACKUP_AND_RESTORE.md) drill; `uaeg doctor` all-PASS |
| 4 | Dashboard login works on the restored instance | Password file restored correctly |
| 5 | Measured RTO recorded and accepted by the operator | Written into the drill record |
| 6 | Post-snapshot re-revocation rehearsed (Scenario 6 table) | `uaeg keys list` matches expectations |
| 7 | `uaeg rollback` listing reviewed; at least one point known good | `uaeg rollback` (read-only) |
| 8 | This runbook reachable off-box | — |

## See also

- [BACKUP_AND_RESTORE.md](./BACKUP_AND_RESTORE.md) — what to back up, RPO/RTO, the test-restore drill
- [SECURITY_OPERATIONS.md](./SECURITY_OPERATIONS.md) — credential compromise regime
- [OPERATIONS_RUNBOOK.md](./OPERATIONS_RUNBOOK.md) — routine monitoring that catches these early
- [TROUBLESHOOTING.md](./TROUBLESHOOTING.md) — symptom-driven diagnosis incl. the FR-020 recovery procedure
- [UPGRADE_CONTRACT.md](./UPGRADE_CONTRACT.md) — the binding guarantees behind Scenario 3 (U-3..U-6)
- [INSTALL.md](./INSTALL.md) — the verified installer used in Scenario 1
