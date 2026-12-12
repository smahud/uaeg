# Upgrade and Recovery Guide — Verified Procedures (2026-12-13)

Procedures below are verified by the upgrade-contract suite (58 T-blocks
equivalent, rc=0 on this hardening branch) and the new hardening tests.

## 1. Routine verified upgrade

```bash
sudo bash install.sh                 # or: sudo bash upgrade.sh (permanent bootstrap)
```

Guarantees (contract v3, unchanged + strengthened):

1. The downloaded updater is Ed25519-manifest-verified BEFORE execution.
2. **New:** the staged `install.sh`/`upgrade.sh` are additionally sha256-checked
   against the signed manifest whenever the manifest covers the target release
   (tampered/retagged sources are refused before anything changes).
3. Pre-upgrade backup: consistent SQLite snapshot (online backup API), full
   data dir, config, and the application tree.
4. Installer: version + schema preflight BEFORE mutation; **new:** disk-space
   preflight; **new:** application backup carries a completeness marker.
5. Zero-data-loss verification after upgrade: no key lost or altered,
   DB integrity, config effective values unchanged, listeners answer on
   their effective binds (**new:** LAN-bound dashboards probed correctly).
6. Automatic full rollback (rename-aside, marker-gated) on any failure —
   including **new:** refusing to restart the service when the data restore
   itself failed (it stays stopped with a recovery pointer instead of
   booting an empty database).

Recovery point: newest backup under `/var/backups/uaeg/` keeps a matched
app+data+config pair for manual rollback (`install.sh --rollback`).

## 2. Pre-change database snapshot (new, safe while serving)

```bash
sudo uaeg db backup --out /root/pre-change.db   # 0600, atomic, quick_check-verified
sudo uaeg db check                               # -> quick_check: ok
```

## 3. Restore from a database backup (verified procedure)

```bash
sudo systemctl stop uaeg                          # rc-service uaeg stop on OpenRC
sudo uaeg db check                                # verify the snapshot first
cp /var/lib/uaeg/uaeg.db /var/lib/uaeg/uaeg.db.broken-$(date +%Y%m%d)   # evidence
cp /root/pre-change.db /var/lib/uaeg/uaeg.db
sudo systemctl start uaeg
uaeg status                                       # keys/jobs/sessions restored
```

## 4. Corrupt database, no backup (last resort)

Stop the service, move `uaeg.db` aside, start — a fresh database is created;
agent keys must be re-issued. See [TROUBLESHOOTING.md §12](../docs/TROUBLESHOOTING.md).

## 5. Manual rollback to the previous application

```bash
sudo bash install.sh --rollback          # restores the newest verified backup
```

The rollback only trusts backups with the `.backup-complete` marker; an
interrupted (partial) backup is refused with its path printed for manual
inspection — the live tree is never destroyed by one.

## 6. Interrupted installation / power loss mid-upgrade

- Stale `.upgrade-bak-*` backups older than a day are swept at the next
  upgrade start.
- A partially-restored data dir leaves a `.restore-aside.*` copy next to the
  destination; the updater prints its exact path.
- Job reconciliation after any restart is honest: only (boot id, pid,
  start-time)-proven processes stay `running`; everything else is marked
  `interrupted` — never falsely reported.

## 7. TLS recovery

| Situation | Action |
|---|---|
| Self-signed cert does not match new host | Restart the service: the pair auto-rotates at startup with a loud fingerprint change (log + `uaeg doctor`) |
| Self-signed cert expiring | Auto-rotates within the 30-day window at next start |
| Manual/certbot cert broken | Fix the files at `tls.cert`/`tls.key` (or certbot); the service fail-closes at load with a clear error until then |
| Cert expired while service running | Clients fail TLS; replace the material and restart — startup logs the expiry warning |

## 8. Recovery from "the agent destroyed UAEG" (FR-020)

Provider console/snapshot is the recovery path: restore the snapshot, or
reinstall on a fresh VPS with `install.sh` and re-issue keys. Detached
background jobs are intentionally left running by uninstall; kill them via
the jobs table or `pkill` as needed.
