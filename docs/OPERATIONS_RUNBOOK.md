# Operations Runbook

> Scope: the routine operating procedures for a production UAEG instance —
> service lifecycle, health monitoring, log inspection, key management,
> certificate renewal, storage and resource limits, and a consolidated
> daily/weekly task calendar. First-time deployment is
> [PRODUCTION_DEPLOYMENT.md](./PRODUCTION_DEPLOYMENT.md); incidents and
> outages are [DISASTER_RECOVERY.md](./DISASTER_RECOVERY.md) and
> [TROUBLESHOOTING.md](./TROUBLESHOOTING.md).

All commands run on the VPS as the operator. `uaeg` is installed at
`/usr/local/bin/uaeg`. The CLI is init-system aware: on systemd hosts
(Debian/RHEL families) it drives `systemctl`; on OpenRC hosts (Alpine) it
drives `rc-service`/`rc-update` (2026-12-13 hardening — previously the CLI
always called `systemctl`, so Alpine hosts reported a bogus failure).

## Service lifecycle

Use `uaeg service` — it dispatches to the detected init system:

```bash
sudo uaeg service start      # start
sudo uaeg service stop       # stop
sudo uaeg service restart    # restart (config changes take effect here)
sudo uaeg service status     # status
sudo uaeg service enable     # start at boot
sudo uaeg service disable    # do not start at boot
```

Equivalents, if you prefer the native tools:

| Operation | systemd (Debian/RHEL) | OpenRC (Alpine) |
|-----------|------------------------|-----------------|
| Start / stop / restart / status | `systemctl <op> uaeg` | `rc-service uaeg <op>` |
| Enable at boot | `systemctl enable uaeg` | `rc-update add uaeg default` |

A controlled restart is the only moment a config change
(`uaeg config set ...`) takes effect. One restart interrupts live PTY
sessions (state is in memory); detached background jobs keep running by
design. Upgrades impose one controlled restart (±15–60 s downtime) — see
[UPGRADE_CONTRACT.md](./UPGRADE_CONTRACT.md).

## Health monitoring

The MCP listener serves an unauthenticated `/healthz`:

```bash
curl -k https://localhost:3902/healthz
# {"status":"ok","service":"UAEG","version":"1.1.0","uptime_seconds":3612.4}
```

It reports `status`, `service`, `version`, and `uptime_seconds` — a version
regression or a reset uptime is itself a signal (restart, crash loop, or
surprise upgrade).

```bash
uaeg status        # service state, listeners, dashboard auth mode, health
                   # (version + uptime), active/revoked keys, running
                   # jobs / open sessions, advertised MCP URL
uaeg doctor        # full diagnostics; every check must PASS
```

Machine-readable diagnostics for monitoring/automation
(`uaeg.doctor/v1` schema — stdout carries only the JSON):

```bash
uaeg doctor --json | jq .summary
uaeg doctor --json | jq -r '.checks[] | select(.status=="FAIL") | .name'
```

Exit codes: `uaeg doctor` returns 0 when all checks pass, 1 otherwise;
`uaeg status` returns 0 when both listeners are up and health answers, 1
otherwise, 2 when the configuration is unreadable.

## Log inspection

- **systemd hosts** (Debian/RHEL families) — journald:

```bash
sudo journalctl -u uaeg -n 100 --no-pager      # last 100 lines
sudo journalctl -u uaeg -f                     # follow
sudo journalctl -u uaeg --since "24 hours ago" --no-pager
```

- **OpenRC hosts** (Alpine) — the unit writes to `/var/log/uaeg.log`
  (`supervise-daemon`; add logrotate to taste):

```bash
tail -n 100 /var/log/uaeg.log
```

Log lines worth reacting to:

| Log line | Meaning |
|----------|---------|
| `LOW DISK: only N MiB free` | Free space under the data dir dropped below 256 MiB — a full disk is the precondition for database corruption |
| `TLS certificate expiring soon: ...` | Manual/certbot certificate near expiry — renew and restart |
| `self-signed certificate ROTATED ... fingerprint ...` | Self-signed pair regenerated (host change or near expiry); pinned clients must re-import |
| `startup reconciliation: ... interrupted` | Jobs unaccounted for (reboot or SIGKILL before exit was recorded) |
| `dashboard login succeeded from <ip>` / repeated `login failed` | Watch for brute-force (per-IP lockout after 5 failures / 15 min is built in) |

## Key management

List, review, and act:

```bash
uaeg keys list                 # KEY ID, NAME, PREFIX, STATUS, MODE, CREATED, LAST USED
sudo uaeg keys revoke <KEY_ID> # immediate revocation + containment
sudo uaeg keys rotate <KEY_ID> # routine rotation; new secret printed ONCE
```

- **Revoke** is immediate for new requests (next call gets `401`) and
  contains the key's running work: live PTY sessions terminated (SIGHUP then
  SIGKILL), running background jobs cancelled (SIGTERM then SIGKILL, status
  `cancelled`). Opt out per revocation with `--keep-processes`. The command
  prints the containment result.
- **Rotate** is continuity, not containment: the replacement is issued
  *before* the old key is revoked (the operator is never left keyless), the
  old row is kept for audit, and nothing is terminated. Reconfigure the
  agent with the new secret. Rotation is routine hygiene for a still-trusted
  key; the response to suspected compromise is **revoke first, then
  investigate**.
- Watch `LAST USED`: a key that never advances while its agent should be
  working indicates the client is not reaching auth (wrong URL/port) — see
  [TROUBLESHOOTING.md](./TROUBLESHOOTING.md#3-agent-gets-401-unauthorized).

Full procedures and the security regime around them:
[SECURITY_OPERATIONS.md](./SECURITY_OPERATIONS.md).

## Certificate lifecycle

| Mode | Renewal | Operator action |
|------|---------|-----------------|
| `certbot` | `certbot renew` (standalone; port 80 must be free); the deploy hook `/etc/letsencrypt/renewal-hooks/deploy/uaeg.sh` restarts UAEG so the new certificate is loaded | Keep port 80 reachable; verify with `uaeg doctor` (expiry) |
| `manual` | Operator replaces `tls.cert`/`tls.key` | Restart the service after replacing the pair |
| `self-signed` | Automatic | None — validated at every startup; rotated with a loud warning when the host changed or expiry is within the 30-day window |

Since the **2026-12-13 enterprise re-audit**, certificate expiry is no longer
a startup-only check:

- the **hourly retention pass** re-checks expiry for `manual`/`certbot`
  certificates while the service runs and logs
  `TLS certificate expiring soon: ... (reload/restart the service to serve
  the renewed certificate)` — a certbot renewal on disk does not take effect
  in the loaded context until a restart;
- self-signed pairs rotate themselves within the 30-day window
  (`RENEWAL_WINDOW_DAYS = 30`), so they cannot silently expire under a long
  uptime.

`uaeg doctor` reports subject, SAN, and expiry (a loud note within the last
30 days). An expired manual/certbot certificate is a fail-closed startup
error — the service refuses to start with invalid TLS material.

## Storage monitoring

Retention is bounded and enforced **at startup and hourly** (2026-12-13
enterprise re-audit) — a long-running service stays storage-bounded without
restarts. Exact keys and defaults:

| Control | Config key | Default |
|---------|-----------|---------|
| Job artifact age | `exec.job_retention_days` | 14 days |
| Job artifact count | `exec.job_retention_count` | 400 finalized directories |
| Job artifact total size | `exec.max_total_job_bytes` | 4 GiB (4294967296) |
| Per-stream job output cap | `exec.max_job_output_bytes` | 64 MiB (67108864) |
| Finalized DB rows | `exec.row_retention_days` | 90 days |
| Audit log (`exec_logs`) rows | not configurable | 20,000 rows (oldest trimmed) |

- Running jobs are never touched by retention; if running jobs alone exceed
  the total-size ceiling, a loud warning is logged.
- Monitor with `uaeg status` (running jobs / open sessions), `du -sh
  /var/lib/uaeg/jobs/*`, and `uaeg doctor` (disk-space check). The service
  logs `LOW DISK` below 256 MiB free under the data directory.

## Resource limits

| Limit | Config key | Default | Exceeding it |
|-------|-----------|---------|--------------|
| Concurrent running jobs | `exec.max_concurrent_jobs` | 16 | Further `background=true` requests rejected with an actionable error |
| Concurrent PTY sessions | `exec.max_sessions` | 16 | `shell_open` rejected |
| PTY idle timeout | `exec.session_idle_timeout_s` | 86400 s (24 h) | Abandoned sessions closed by the hourly sweep (`0` disables) |
| Sync `shell_exec` output | `exec.max_output_bytes` | 1 MiB per stream | Output truncated |
| PTY ring buffer | `exec.pty_buffer_bytes` | 256 KiB | Older output dropped per session |

Change a limit, then restart:

```bash
sudo uaeg config set exec.max_concurrent_jobs 8
sudo uaeg service restart      # systemd hosts: sudo systemctl restart uaeg
                              # OpenRC hosts: sudo rc-service uaeg restart
uaeg config show               # confirm the effective configuration
```

All values are validated at startup — a typo'd bound is refused, never
silently applied.

## Task calendar

| Cadence | Task | Command |
|---------|------|---------|
| Daily | Health snapshot | `uaeg status` |
| Daily | Review the audit log (dashboard **Logs** tab — `exec_logs`) for commands you did not expect | browser, or `sqlite3` read-only on the VPS |
| Daily | Scan the service log for warnings | `sudo journalctl -u uaeg --since "24 hours ago" --no-pager` (OpenRC: `tail /var/log/uaeg.log`) |
| Weekly | Full diagnostics | `uaeg doctor` (resolve every FAIL) |
| Weekly | Disk usage under `/var/lib/uaeg` | `du -sh /var/lib/uaeg /var/lib/uaeg/jobs` |
| Weekly | Key review: revoke unused keys | `uaeg keys list` |
| Weekly | Database backup (or per your RPO — see [BACKUP_AND_RESTORE.md](./BACKUP_AND_RESTORE.md)) | `sudo uaeg db backup` |
| Monthly | Dashboard password change (operator policy) | `sudo uaeg pass` |
| Monthly | Update check (upgrade when convenient) | `uaeg update --check`, then `sudo uaeg update --dry-run`, then `sudo uaeg update` |
| Quarterly | Recovery drill incl. a test restore | [DISASTER_RECOVERY.md](./DISASTER_RECOVERY.md) |

## See also

- [SECURITY_OPERATIONS.md](./SECURITY_OPERATIONS.md) — key lifecycle procedures, anomaly monitoring, audit-trail limits
- [BACKUP_AND_RESTORE.md](./BACKUP_AND_RESTORE.md) — backup schedule, RPO/RTO, test restores
- [DISASTER_RECOVERY.md](./DISASTER_RECOVERY.md) — recovery scenarios with exact commands
- [USAGE.md](./USAGE.md) — full CLI reference and exit codes
- [CONFIGURATION.md](./CONFIGURATION.md) — every config key with defaults
- [TROUBLESHOOTING.md](./TROUBLESHOOTING.md) — symptom-driven diagnosis
- [OS_SUPPORT.md](./OS_SUPPORT.md) — systemd vs OpenRC specifics
