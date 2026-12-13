# Incident Response

> Scope: step-by-step playbooks with exact commands for the incident classes a UAEG
> deployment actually faces. UAEG grants authenticated agents full root by design
> (FR-010), so several playbooks hinge on two facts: revocation is immediate and
> *contains* the key's live work, and any local evidence on the VPS is modifiable by a
> root agent — preserve it externally before cleanup. Cross-references:
> [SECURITY.md](./SECURITY.md) (threat model), [TROUBLESHOOTING.md](./TROUBLESHOOTING.md)
> (recovery procedure FR-020), [UPGRADE_AND_ROLLBACK.md](./UPGRADE_AND_ROLLBACK.md).

## Severity classification

| Severity | Definition | Examples | Response target |
|----------|------------|----------|-----------------|
| **SEV-1** | Agent/root compromise in progress, or the VPS is unusable | Foreign key active; agent destroyed the OS; locked out of SSH and the dashboard | Immediate revocation + provider console; treat the host as lost |
| **SEV-2** | A credential or the TLS material is exposed, service still healthy | Leaked agent key; dashboard password shared; private key copied | Contain within minutes (revoke/rotate/replace) |
| **SEV-3** | Availability or integrity degradation, no indication of malice | Service down; DB corrupt; disk full; failed upgrade (auto-rolled back) | Restore service within the hour |
| **SEV-4** | Suspicious but unconfirmed activity | Unexpected commands in the audit log; unknown source IP in dashboard logs | Investigate same day; upgrade severity if confirmed |

Every playbook below starts with a **contain** step — when in doubt, contain first and
investigate second. Revoking a key you re-issued unnecessarily costs minutes;
under-reacting to a compromised key costs the host.

## (a) Suspected agent key compromise

An agent key is a root shell. Treat any leak (posted secret, exfiltrated client config,
suspicious commands you did not authorize) as SEV-2 minimum.

```bash
# 1. CONTAIN — revoke immediately. Revocation is instant for new requests AND
#    terminates that key's running background jobs (SIGTERM/SIGKILL, status
#    cancelled) and live PTY sessions (SIGHUP/SIGKILL).
sudo uaeg keys revoke <KEY_ID>

# 2. VERIFY — the key must show revoked, and no live work survives it:
uaeg keys list                       # status: revoked
uaeg jobs list --limit 20            # its jobs -> cancelled
uaeg sessions list --limit 20        # its sessions -> closed
# Where the containment shows up depends on the revocation path: the CLI prints
# the terminated session/job counts itself; a revocation performed on the
# DASHBOARD logs "containment for key ...: terminated N session(s), M job(s)"
# to the service log AND records a tool="revocation" audit entry:
sudo journalctl -u uaeg --since "30 min ago" | grep -i containment
# (OpenRC: grep -i containment /var/log/uaeg.log)
```

Do **not** use `--keep-processes` here — that flag exists for orderly decommissioning,
not containment. Do **not** "rotate" as the response: `uaeg keys rotate` is routine
credential hygiene and terminates nothing; revocation is the containment tool.

Then:

```bash
# 3. If the dashboard password may also be involved (e.g. the secret came from the
#    operator workstation), change it — this kills ALL dashboard sessions at once:
sudo uaeg pass

# 4. Investigate what the key did before you re-issue anything (dashboard Logs tab,
#    or the exec_logs table — see playbook (c)), then issue a FRESH key only when
#    you understand what happened:
sudo uaeg generate --name "agent-2"
```

## (b) Dashboard credential compromise

The dashboard can revoke keys, rotate them and kill sessions — treat its password as
root-equivalent. (Note the separation: the dashboard password never authenticates MCP,
and agent keys never authenticate the dashboard.)

```bash
# 1. CONTAIN — a new password takes effect immediately (no restart) and revokes
#    every existing dashboard session:
sudo uaeg pass

# 2. REVIEW — who logged in, from where, and when:
sudo journalctl -u uaeg --since "24 hours ago" | grep -E "dashboard (login|session|created key|rotated key)"
# OpenRC: grep -E "dashboard (login|session|created key|rotated key)" /var/log/uaeg.log
# Look for: "dashboard login succeeded from <ip>" you do not recognize, lockout
# messages, "dashboard created key ...", "dashboard rotated key ...".

# 3. CHECK FOR FOREIGN KEYS — a dashboard session can mint agent keys:
uaeg keys list      # every key ID/name you cannot account for is hostile ->
sudo uaeg keys revoke <KEY_ID>   # (containment per playbook (a))

# 4. Tighten the network path if the source was external: confirm the bind is not
#    wider than intended and the CIDR allowlist is set:
uaeg config get dashboard.bind
uaeg config get network.allowed_dashboard_cidrs
```

Per-IP lockout (5 failed logins / 15 min) and CSRF/Origin checks are built in, so a
*brute-force* compromise is unlikely; assume the password itself was obtained.

## (c) Unauthorized command execution

You found commands in the audit log that nobody authorized.

```bash
# 1. IDENTIFY the owning key (dashboard Logs tab shows key ID + name per entry,
#    or query the audit table read-only; the command text lives in the JSON `meta`
#    column — schema in src/uaeg/db.py: ts, key_id, key_name, tool, meta, status,
#    exit_code, duration_ms, output_preview):
sudo sqlite3 -readonly /var/lib/uaeg/uaeg.db \
  "SELECT ts, key_id, key_name, tool, status, exit_code, substr(meta,1,200) FROM exec_logs ORDER BY id DESC LIMIT 50;"

# 2. CONTAIN — revoke the key (terminates its live jobs and PTY sessions):
sudo uaeg keys revoke <KEY_ID>

# 3. PRESERVE EVIDENCE BEFORE CLEANUP. Audit-trail integrity limitation: the agent
#    runs as root and root can modify the local database, the journal, and
#    /var/lib/uaeg — local evidence is indicative, not tamper-proof. Export it
#    off the VPS first:
sudo uaeg db backup --out /root/ir-$(date +%Y%m%d-%H%M%S).db   # integrity-verified snapshot
sudo tar -C / -czf /root/ir-varlib-$(date +%Y%m%d-%H%M%S).tar.gz var/lib/uaeg
# ...then copy both files OFF the VPS (scp to your workstation / object storage).
```

Only after the evidence is external: assess what the commands did, decide between
targeted cleanup and full rebuild (playbook (i)), and record the incident. If the
commands touched `/etc/uaeg`, the TLS material or the service unit, prefer a rebuild —
you cannot prove integrity of a root-owned host after hostile root access.

## (d) Certificate / TLS material compromise

The private key leaked, or the certificate was issued to an attacker.

```bash
# 1. Obtain replacement material from your CA (reissue — revoking the old
#    certificate at the CA is your/their process, outside UAEG).

# 2. Install it according to your TLS mode:
uaeg config get tls.mode
# certbot: reissue via certbot (needs port 80 free, standalone mode) — the renewal
#          deploy hook restarts UAEG automatically on renewal:
sudo certbot certonly --standalone -d gw.example.com    # operator-to-validate per your CA workflow
# manual:  place the new pair at the configured paths and restart:
uaeg config get tls.cert && uaeg config get tls.key
sudo install -m 0644 new.crt "$(uaeg config get tls.cert)"
sudo install -m 0600 new.key "$(uaeg config get tls.key)"
# self-signed: delete the pair; the service regenerates and logs the new fingerprint
sudo rm /var/lib/uaeg/tls/self-signed.crt /var/lib/uaeg/tls/self-signed.key

# 3. Restart and verify (startup refuses expired/unparseable material — fail closed):
sudo uaeg service restart
uaeg doctor          # subject, SAN, expiry; warns within 30 days of expiry
```

Notes: UAEG enforces TLS 1.2+ on the listeners; an expired manual/certbot certificate
is a clean startup error, and a self-signed pair that no longer matches `public_host`
is rotated automatically at startup with a loud fingerprint warning. Clients that
pinned the old fingerprint must re-import the new one (`uaeg doctor` prints it).

## (e) Database corruption

Symptoms: `uaeg serve` exits with code 2 and a clean error (no traceback); `uaeg doctor`
reports `database ... INTEGRITY CHECK FAILED`. Since the 2026-12-13 re-audit, startup
runs `PRAGMA quick_check` and **fails closed** — the service never serves from a
corrupt file, catching page-level corruption that previously surfaced hours later as
per-request failures.

```bash
# 1. Confirm the diagnosis (doctor reports `database ... INTEGRITY CHECK FAILED`):
uaeg doctor

# 2. Restore from a verified backup (canonical procedure: TROUBLESHOOTING.md §12;
#    `uaeg db check` runs quick_check on the live database path, so it verifies
#    the RESTORED file once it is in place):
sudo uaeg service stop
cp /var/lib/uaeg/uaeg.db /var/lib/uaeg/uaeg.db.broken-$(date +%Y%m%d)   # keep evidence
cp /var/lib/uaeg/uaeg-backup-<ts>.db /var/lib/uaeg/uaeg.db
uaeg db check                         # -> quick_check: ok
sudo uaeg service start
uaeg status                           # keys/jobs are back
```

If you have **no backup** (last resort): stop the service, move `uaeg.db` aside, start —
a fresh database is created and **all keys must be re-issued** (`sudo uaeg generate`);
the old file can be inspected read-only with `sqlite3` for job history and the audit
log. Prevention: schedule `sudo uaeg db backup` (see
[MONITORING_AND_ALERTING.md](./MONITORING_AND_ALERTING.md)) and never let the disk fill
(a full disk is the precondition for corruption).

> Note: the server error text also points at a `docs/BACKUP_AND_RESTORE.md`, which does
> not exist in this repository — the authoritative restore procedure is
> [TROUBLESHOOTING.md](./TROUBLESHOOTING.md) section 12. (A dedicated
> `docs/DISASTER_RECOVERY.md` likewise does not exist; operator-to-validate if one was
> expected in your environment.)

## (f) Disk exhaustion

Symptoms: `LOW DISK` warnings in the log (hourly pass warns below 256 MiB free),
`uaeg doctor` `disk space` FAIL below 200 MiB, jobs failing to write output.

```bash
# 1. What is using the space:
df -h /var/lib/uaeg
du -sh /var/lib/uaeg/jobs/* | sort -h | tail

# 2. Stop runaway jobs — cancel terminates the job's process group:
uaeg jobs list --limit 20
sudo uaeg jobs cancel <JOB_ID>

# 3. Retention runs hourly on its own (14 d / 400 dirs / 4 GiB total); for immediate
#    relief, remove completed job directories (metadata stays in the DB; job_output
#    stops serving output for those jobs):
sudo rm -rf /var/lib/uaeg/jobs/<JOB_ID>

# 4. Going forward, tighten the caps (then restart):
uaeg config set exec.max_job_output_bytes 8388608     # 8 MiB per stream
sudo uaeg service restart
```

Full walkthrough: [TROUBLESHOOTING.md](./TROUBLESHOOTING.md) section 10. Longer term:
see [CAPACITY_PLANNING.md](./CAPACITY_PLANNING.md) for the storage model and the
1 GiB alert threshold.

## (g) Service outage

```bash
# 1. Snapshot the state (init-aware commands work on systemd AND OpenRC):
uaeg service status          # active / boot enablement / detected init
uaeg status                  # listeners, health probe, counts
uaeg doctor                  # pinpoints the failing component

# 2. Read the logs:
sudo journalctl -u uaeg -n 100 --no-pager        # systemd hosts
sudo tail -n 100 /var/log/uaeg.log               # OpenRC (Alpine) hosts

# 3. Common causes and fixes:
sudo systemctl status uaeg --no-pager            # config error? port clash? (exit 2 = config/DB)
ss -ltnp | grep -E '3902|3903'                   # port already in use
sudo uaeg service start                          # plain "it was stopped"
sudo uaeg repair                                 # files/unit damaged (verified re-install)
```

If the service will not come back and an agent may have damaged the OS or the firewall,
switch to the out-of-band recovery procedure (provider console, snapshot restore):
[TROUBLESHOOTING.md](./TROUBLESHOOTING.md) "Recovery procedure (FR-020)". That
procedure includes revoking the key the agent used *before* reconnecting it.

## (h) Failed update

Exit code `2` from `uaeg update` / `sudo bash install.sh` means the failure already
triggered the **automatic rollback** — the pre-upgrade app, data and configuration were
restored and the service restarted. Verify, then investigate:

```bash
uaeg version                    # back to the previous version
uaeg doctor                     # healthy again?
uaeg rollback                   # list recovery points (read-only)

# Evidence for the failure — every run records a machine-readable result:
sudo cat /var/backups/uaeg/upgrade-<ts>/RECORD.json
sudo cat /var/backups/uaeg/upgrade-<ts>/install.log
```

Common causes: signature/key-rotation refusal (one-time `install.sh` re-download —
[UPGRADE_AND_ROLLBACK.md](./UPGRADE_AND_ROLLBACK.md#when-upgrades-refuse)), the
disk-space guard (free space per filesystem; nothing was changed), or a health-check
failure (investigate the install log before retrying). If the service is unhealthy
after a rollback, restore explicitly:

```bash
uaeg rollback                                  # pick the newest recovery point id
sudo uaeg rollback --backup upgrade-<ts>       # confirmed restore (destructive)
```

## (i) Malicious agent activity (rebuild path)

When the audit trail shows hostile intent (firewall rewrites, credential harvesting,
UAEG itself stopped/uninstalled), assume the host is lost — root-level compromise of a
root-owned host is not cleanable with confidence.

```bash
# 1. CONTAIN:
sudo uaeg keys revoke <KEY_ID>          # or revoke every key if unsure which

# 2. FORENSIC SNAPSHOT of the UAEG state BEFORE wiping anything:
sudo uaeg db backup --out /root/forensic-$(date +%Y%m%d-%H%M%S).db
sudo tar -C / -czf /root/forensic-varlib-$(date +%Y%m%d-%H%M%S).tar.gz \
     var/lib/uaeg etc/uaeg
# Take a provider snapshot of the whole VPS as well if your platform allows it.
# Then copy ALL evidence off the VPS.

# 3. REBUILD: restore the provider snapshot taken before the incident, or reprovision
#    the VPS and reinstall (INSTALL.md). Do not reuse key material from the
#    compromised install — generate fresh keys.

# 4. Feed the findings back: per-agent keys (one key per agent, named), dashboard
#    password set, CIDR allowlist, snapshots configured — see
#    PRODUCTION_ACCEPTANCE.md before declaring the new host production-ready.
```

## Escalation template

Fill this in when an incident is opened; keep it with the incident record.

```text
Incident ID:            IR-YYYYMMDD-NN
Opened (UTC):           <timestamp>
Severity:               SEV-<1-4>          (upgraded/downgraded at: <timestamps>)
Summary:                <one paragraph: what was observed, by whom, where>
Affected host:          <VPS hostname / provider / snapshot id>
Evidence preserved:     <db backup path + off-host copy location, tar paths, screenshots>
Containment actions:    <keys revoked (IDs), password changed, cert replaced, ...>
                             timestamps:
Root cause (prelim):    <known / under investigation>
Next steps / owner:     <action — owner — due>
Comms:                  <who was notified, when>
```

Escalation rules of thumb: SEV-1 → provider console immediately + revoke all keys;
SEV-2 → contain within minutes, notify anyone whose workflows depend on the revoked
credential; anything involving suspected hostile root activity → default to the rebuild
path (playbook (i)) and treat local evidence as untrusted until exported.

## See also

- [SECURITY.md](./SECURITY.md) — threat model, key handling, revocation containment
- [TROUBLESHOOTING.md](./TROUBLESHOOTING.md) — symptom tables, DB recovery, FR-020 procedure
- [UPGRADE_AND_ROLLBACK.md](./UPGRADE_AND_ROLLBACK.md) — failed-update and rollback detail
- [MONITORING_AND_ALERTING.md](./MONITORING_AND_ALERTING.md) — the alerts that detect these incidents early
- [PRODUCTION_ACCEPTANCE.md](./PRODUCTION_ACCEPTANCE.md) — re-certifying a rebuilt host
