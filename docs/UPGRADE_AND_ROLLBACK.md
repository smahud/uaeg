# Upgrade and Rollback

> Scope: the operator's guide to upgrading a UAEG installation through the verified
> release channel, what the upgrade guarantees (and proves), and how to restore a
> previous state with rollback. Covers `uaeg update`, `uaeg repair`, `uaeg rollback`,
> the equivalent `install.sh` operations, and the OpenRC (Alpine) specifics. The
> binding engineering contract is [UPGRADE_CONTRACT.md](./UPGRADE_CONTRACT.md)
> (clauses U-1..U-16); this document is the practical runbook for it.

## Before you upgrade

1. **Read the release notes** for the target release on GitHub
   (`https://github.com/smahud/uaeg/releases`). Release-signing key rotations
   (e.g. `uaeg-release-2` → `uaeg-release-3` at v0.4.0, `uaeg-release-4` → `uaeg-release-5`
   at v1.0.0) are announced there; a rotation means an old bootstrap will refuse the new
   manifest (see [When upgrades refuse](#when-upgrades-refuse)).
2. **Take a provider snapshot** of the VPS. The updater creates its own consistent backup
   (below), but a snapshot is the out-of-band recovery path when the OS itself is the
   problem (FR-020).
3. **Record the current state** for your log:

   ```bash
   uaeg version                 # installed version
   sudo uaeg keys list          # key IDs + statuses (must be identical afterwards)
   uaeg doctor                  # everything green before you start
   df -h /var/backups /opt /tmp # the updater pre-checks these filesystems
   ```

4. **Check disk space.** The updater verifies free space per filesystem (backup root,
   install dir, `/tmp`) and refuses to start rather than fail mid-copy. A full disk
   mid-upgrade was the historical data-loss trigger; the guard plus the rename-aside
   restore (audit S2/S10, 2026-12-12) close it.
5. **Public dashboard?** An upgrade refuses to run while the dashboard is bound publicly
   without a password (fail-safe, contract U-8). Run `sudo uaeg pass` first if applicable.

## The verified chain

Every safe upgrade runs the same chain, no matter which entrypoint you use
(`sudo uaeg update`, `sudo bash install.sh`, or `sudo bash upgrade.sh`):

```text
operator entrypoint
  (uaeg update / install.sh / upgrade.sh / /usr/local/sbin/uaeg-upgrade)
        |
        v
1. resolve the target release from the GitHub release channel
        |
2. download the release manifest (uaeg-manifest.json + Ed25519 signature)
   and VERIFY the signature against the trusted keyring embedded in the bootstrap
        |    tampered manifest / foreign key  -> refuse (exit 1), nothing runs
        v
3. download the versioned updater (uaeg-updater-<v>.sh)
   and VERIFY its SHA-256 + size against the signed manifest
        |    checksum mismatch  -> refuse (exit 1), nothing runs
        v
4. snapshot: /var/backups/uaeg/upgrade-<ts>/
   - database via the SQLite online backup API (transactionally consistent,
     safe while the service runs)
   - the whole data dir (job output, TLS material, dashboard password hash)
   - /etc/uaeg (configuration)
   - the application + venv (for full rollback)
        |
5. stage the release in an isolated directory and install in place
   - your configuration is preserved; no bind/TLS/port flags are ever applied
        |
6. zero-data-loss verification (proof, not assumption - recorded in RECORD.json)
        |    any check fails  -> AUTOMATIC ROLLBACK (exit 2)
        v
7. restart the service (one controlled restart, ±15-60 s downtime) and report
```

`uaeg update` does not implement a second updater in Python — it delegates to the
locally installed system bootstrap at `/usr/local/sbin/uaeg-upgrade` (written by
`install.sh`, refreshed by every successful upgrade) and propagates its exit codes
unchanged. Nothing unverified is ever executed, and no script is downloaded and run
from Python.

## Commands

All commands below are verified against `uaeg --help` / `src/uaeg/cli.py` and
`opscli.py`:

| Command | What it does |
|---------|--------------|
| `uaeg update --check` | Read-only: installed vs. latest available version |
| `sudo uaeg update --dry-run` | Preview the upgrade plan; changes nothing |
| `sudo uaeg update` | Verified safe upgrade to the latest stable release (interactive) |
| `sudo uaeg update --version X.Y.Z --yes` | Pin the target release, non-interactive |
| `sudo bash install.sh update` | Same safe update, invoked on the installer file — from a **git checkout** it performs the guarded in-place upgrade of the installation from that source tree (see below); standalone installer file: identical to the bare invocation |
| `uaeg repair --dry-run` | Preview the verified re-install plan |
| `sudo uaeg repair` | Verified re-install of the CURRENT version (preserves everything) |
| `uaeg rollback` | **LIST recovery points only** (read-only) |
| `sudo uaeg rollback --backup <ID>` | Restore one recovery point (asks for confirmation) |
| `sudo uaeg rollback --backup <ID> --yes` | Restore without the final confirmation (dangerous) |
| `sudo uaeg service restart` | Init-aware service restart (systemd or OpenRC) |

The same operations exist on the installer file you downloaded once
(`sudo bash install.sh update`, `--check`, `--dry-run`, `--rollback [ID]`, `--repair`,
`--start/--stop/--restart/--status`). A **bare** `sudo bash install.sh` on an existing
installation always selects the verified safe-upgrade path (contract U-16); passing any
first-install configuration flag (`--port`, `--dashboard-bind`, `--domain`, ...) selects
the in-place reconfiguration flow instead. `update` and `upgrade` are exact aliases
(word or `--update`/`--upgrade` flag — accepted since the 2026-12-16 update-entrypoint
fix; older installer files answer `unknown option: update`, see
[TROUBLESHOOTING.md](./TROUBLESHOOTING.md#14-uaeg-update--invalid-choice-or-installsh-update--unknown-option)).

### Updating from a git checkout (no newer signed release yet)

The verified channel only ever deploys **signed releases** — a freshly merged
`main` (for example the tree carrying a fix you are waiting for) is not a release
until the owner tags and signs it. To update an existing installation from a
full source checkout instead:

```bash
cd ~/uaeg                     # the git clone (contains pyproject.toml)
git pull origin main
sudo bash install.sh update   # guarded in-place upgrade from THIS tree
```

What `install.sh update` from a checkout does — the same guarded in-place flow
as `--repair`, deployed from the checkout's tree:

- keys, the database, the dashboard password, the TLS material and the
  existing configuration are **preserved** (nothing is reset or regenerated);
- a source tree **older** than the installed application is refused
  pre-mutation (exit 5 — refresh the checkout first);
- the staged schema must **accept the existing configuration** (probed before
  the service is stopped or any file is replaced);
- the detected custom layout (`--install-dir`/`--data-dir`/`--config-dir`)
  is honored (a second default-layout copy is refused).

After it completes, `uaeg update` (the CLI command) exists on the installed
version and answers through the trusted bootstrap — reporting "no update
available" until the next signed release is published.

### Restoring ALWAYS names an explicit backup

A bare `uaeg rollback` only lists recovery points and restores nothing. The updater's
own "latest" shorthand is deliberately not exposed; you must pick an id from the listing:

```bash
uaeg rollback
# recovery points under /var/backups/uaeg:
# BACKUP                      FROM     TO       RESULT        APP COPY
# upgrade-20261212-1015       1.0.0    1.1.0    success       data+config only
# ...
#
# restore one (DESTRUCTIVE - replaces data & configuration with the
# pre-upgrade state; the updater asks for confirmation):
#   sudo uaeg rollback --backup upgrade-20261212-1015

sudo uaeg rollback --backup upgrade-20261212-1015     # confirmed interactively
```

Restoring replaces data **and** configuration with the pre-upgrade state — keys and
jobs created *after* that backup are lost. The backup itself stays on disk as evidence.

## What the upgrade preserves

| Item | Location | Guarantee |
|------|----------|-----------|
| Agent keys | `/var/lib/uaeg/uaeg.db` (`keys` table) | Never written by the upgrade; the verification proves the `(key_id, status)` set is identical |
| Jobs, sessions, audit log | `/var/lib/uaeg/uaeg.db` | Backed up via the online backup API; row counts verified non-decreasing |
| Dashboard password | `/var/lib/uaeg/dashboard-pass.json` | Preserved (when one exists); dashboard verified to answer 200/302 afterwards |
| TLS material | `/etc/letsencrypt/...`, `tls.cert`/`tls.key`, `/var/lib/uaeg/tls/` | Copied in the backup, never regenerated by a safe upgrade |
| Configuration | `/etc/uaeg/config.json` | The existing configuration always wins (FR-003); no flags are applied |
| Job output files | `/var/lib/uaeg/jobs/` | Part of the data-dir snapshot |
| Detached background jobs | running processes | Keep running by design; the job manager reattaches after the restart |

No secrets are ever printed or stored by the upgrade: `uaeg pass` stays interactive-only,
and verifier hashes never appear in logs or `RECORD.json` (contract U-9).

## What the verification proves

After the upgrade, the updater verifies (and writes to `RECORD.json` plus
`before-state.json` / `after-state.json` in the backup directory):

1. the installed version equals the target version;
2. the service is active and `/healthz` answers (its `version` field reports the running
   version; non-systemd hosts get a smoke test instead);
3. the agent key set is **identical** — same `(key_id, status)` pairs before and after;
4. the database passes `PRAGMA quick_check` = `ok`;
5. row counts of `jobs` / `sessions` / `exec_logs` did not decrease (keys exactly equal);
6. the effective configuration is unchanged (ports, bind, TLS, `public_host` — absent
   keys normalized to defaults);
7. the dashboard password is still configured (when it was before) and the dashboard
   page answers 200/302.

Any failed check fails the upgrade → automatic rollback.

## OpenRC (Alpine) note

Since the 2026-12-13 re-audit the whole operations layer is **init-aware**: `uaeg status`,
`uaeg doctor`, `uaeg service <action>` and the updater detect the init system
(`/run/systemd/system` present → systemd; `rc-service` present → OpenRC) and use
`systemctl` or `rc-service`/`rc-update` accordingly. Previously the CLI always called
`systemctl`, which reported a bogus failure on Alpine. On an OpenRC host:

- the unit is `/etc/init.d/uaeg`, supervised by `supervise-daemon`;
- service logs go to `/var/log/uaeg.log` (add logrotate to taste), not the journal;
- restart with `sudo uaeg service restart` (equivalent to `sudo rc-service uaeg restart`).

## Post-upgrade verification steps

Run these after every upgrade (the updater already proved most of them, but confirm
independently — evidence beats trust):

```bash
uaeg version                      # the target version
uaeg status                       # service active, listeners up, health OK
uaeg doctor                       # all checks passed
sudo uaeg keys list               # every key still listed with its status
curl -sk https://localhost:3902/healthz   # "version" must match `uaeg version`
sudo uaeg db check                # quick_check: ok
```

If anything looks wrong, do not debug the new version first — restore:

```bash
uaeg rollback                             # pick the recovery point id
sudo uaeg rollback --backup <ID>          # confirmed restore
```

## Rollback details

- **Automatic** — any failure after the backup is created (installer error, failed
  health check, failed verification, even Ctrl+C) restores the pre-upgrade app, data
  and configuration, restarts the service and exits with code `2`. The backup is kept.
- **Manual** — `sudo uaeg rollback --backup <ID>` (see above). The newest backup also
  retains its matched application copy (the 2026-12-12 audit S7 fix), so a manual
  restore does not create an app/data version skew; older backups hold data + config
  only and the restore prints the app-recovery hint (reinstall the recorded
  `from_version` tag, then restore data).
- **Offline** — after the first successful upgrade the updater caches a verified copy
  of itself at `/var/lib/uaeg/upgrade/last-updater.sh`; `--rollback` works without
  network access.
- **Retention** — the 5 newest backup directories are kept by default
  (`--keep-backups N`, effective minimum 1). Retention never deletes the only
  recovery point.
- **Idempotent** — re-running the upgrade is safe; upgrading to the same version is a
  legitimate repair.

Backup directory layout (`/var/backups/uaeg/upgrade-<ts>/`):

```text
RECORD.json          machine record: mode, from/to version, result, timings
before-state.json    pre-upgrade state   (re-comparable audit evidence)
after-state.json     post-upgrade state  (re-comparable audit evidence)
install.log          full installer output
smoke-serve.log      smoke-test log (non-systemd hosts)
app/                 pre-upgrade application (newest backup only, after S7)
config/              copy of /etc/uaeg
data/                consistent DB snapshot + the whole data dir
```

## Exit codes

Propagated unchanged from the trusted chain by `uaeg update` / `uaeg repair` /
`uaeg rollback --backup`:

| Code | Meaning |
|------|---------|
| 0 | success |
| 1 | error / refused (including signature verification failure and `CONFIG_INCOMPATIBLE` pre-mutation refusals) |
| 2 | failed and **already rolled back** — the pre-upgrade state is restored |
| 3 | no installation found (`--check`, `--rollback`) |
| 4 | reserved (CLI-level: upgrade bootstrap missing at `/usr/local/sbin/uaeg-upgrade`) |
| 5 | downgrade refused (explicit downgrades: `upgrade.sh --version X.Y.Z --allow-downgrade`) |

`uaeg rollback --backup` additionally remaps a delegated `1` to `10` (recovery
failure) so a failed RESTORE is distinguishable from a failed UPDATE in automation.
The full CLI exit-code table is in `uaeg --help` and [USAGE.md](./USAGE.md#exit-codes).

## When upgrades refuse

| Refusal | Meaning | Recovery |
|---------|---------|----------|
| `signature invalid` / `key rotation` | The manifest is signed by a key your bootstrap does not trust — either genuinely untrusted (investigate!) or a deliberate signing-key rotation | One-time refresh: re-download and checksum-verify `install.sh` from the latest release, then run it |
| `updater interface` too new | The release speaks a newer bootstrap↔updater interface | Same one-time refresh |
| `REFUSING to deploy OLDER source` (exit 5) | A repair/in-place run whose source is older than the installed app | Use the verified channel, or refresh the checkout to the installed tag |
| `CONFIG_INCOMPATIBLE` | The staged source's config schema rejects your existing configuration | Reconcile `/etc/uaeg/config.json` by hand (backup first); never delete fields to work around it |
| disk space guard | Not enough free space on an involved filesystem | Free space; nothing was changed |

These are all fail-closed: the installation is untouched. See
[TROUBLESHOOTING.md](./TROUBLESHOOTING.md) sections 9a/9b/13 for the full walkthroughs.

## See also

- [UPGRADE_CONTRACT.md](./UPGRADE_CONTRACT.md) — the binding contract (U-1..U-16)
- [BOOTSTRAP.md](./BOOTSTRAP.md) — bootstrap design, key-rotation policy
- [INSTALL.md](./INSTALL.md) — installer flags, dispatch rules, lifecycle table
- [USAGE.md](./USAGE.md) — CLI reference for update/repair/rollback/service, exit codes
- [TROUBLESHOOTING.md](./TROUBLESHOOTING.md) — upgrade refusals, database recovery
- [MONITORING_AND_ALERTING.md](./MONITORING_AND_ALERTING.md) — watching the service after upgrades
