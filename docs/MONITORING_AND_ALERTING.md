# Monitoring and Alerting

> Scope: how to observe a running UAEG deployment — the health endpoint, the CLI
> diagnostics, where logs land per init system, what the service logs (and never logs),
> which alerts to wire, and why log forwarding off the VPS is recommended for this
> product specifically. Everything below is verified against `src/uaeg/app.py`,
> `src/uaeg/cli.py`, `src/uaeg/opscli.py`, `src/uaeg/server.py` and
> `src/uaeg/logging_util.py`.

## Health endpoints

Two public, unauthenticated routes exist on the MCP listener (default port 3902, HTTPS):

| Route | Response | Notes |
|-------|----------|-------|
| `GET /healthz` | `{"status": "ok", "service": "UAEG", "version": "1.1.0", "uptime_seconds": 5407.0}` | The canonical liveness probe. Carries **no secrets** — only status, service name, version, uptime |
| `GET /` | Service info JSON (description, `mcp_endpoint`, docs link) | Human/README pointer; also no secrets |

Probe from the VPS itself (the certificate usually does not match `localhost`):

```bash
curl -sk https://localhost:3902/healthz        # -k: cert may not match "localhost"
curl -sk https://<MCP-BIND-IP>:3902/healthz    # or the configured mcp.bind address
```

The endpoint requires HTTPS in production. A probe seeing plain HTTP means
`UAEG_DEV_INSECURE_HTTP=1` is set — that combination is only legal on loopback binds
and should never exist on a production host. Alert on `uptime_seconds` resetting to a
small value repeatedly — that is a restart loop even while every individual probe passes.

## CLI diagnostics (with exit codes)

| Command | What it reports | Exit codes |
|---------|-----------------|------------|
| `uaeg status` | Service state (init-aware), listeners, dashboard auth mode, health probe, key/job counts, advertised MCP URL | `0` listeners up + health ok · `1` otherwise · `2` config unreadable |
| `uaeg doctor` | Full diagnostics: config, data dir, database (incl. `quick_check`), service, both listeners, health endpoint, TLS (subject/SAN/expiry/key permissions), execution user, dashboard auth, exec shell, disk space | `0` all checks passed · `1` at least one FAIL |
| `uaeg doctor --json` | The same checks as machine-readable JSON, schema `uaeg.doctor/v1`: `checks[]` with `PASS`/`FAIL`, `notes[]`, `summary`, `exit_code`; stdout carries only the JSON | same as `doctor` |

`doctor --json` is the intended automation interface:

```bash
uaeg doctor --json | jq -r '.summary'
uaeg doctor --json | jq -r '.checks[] | select(.status=="FAIL") | .name'
```

Doctor is non-mutating by design (it never repairs — use `uaeg repair` / `uaeg update` /
`uaeg rollback`), works even when the service is down, and never reveals key material,
verifiers or passwords in any output mode.

Two disk thresholds are worth distinguishing: the service itself logs a `LOW DISK`
warning below **256 MiB** free under the data directory, while `uaeg doctor`'s
`disk space` check FAILs below **200 MiB**. By the time doctor fails, the service has
already been warning for a while — alert at a much higher threshold (see the table below).

## Log sources

| Init system | Where logs go | How to read |
|-------------|---------------|-------------|
| systemd (Debian/RHEL families) | journald, captured from stdout by the unit | `sudo journalctl -u uaeg -n 100 --no-pager` (add `--since "1 hour ago"` or `-f` to follow) |
| OpenRC (Alpine) | `/var/log/uaeg.log` (the `supervise-daemon` unit redirects output there) | `tail -n 100 /var/log/uaeg.log`; add logrotate to taste |
| no service manager (`--no-service`, containers) | stdout of `uaeg serve` | whatever captures that process's output |

Log line format (INFO level by default):

```text
2026-12-13T10:15:02+0000 INFO    uaeg.server: UAEG v1.1.0 starting: MCP https://gw.example.com:3902/mcp (tls=on) | dashboard http://127.0.0.1:3903 | data=/var/lib/uaeg
```

## What the service logs

Verified log events in `src/uaeg/` — useful signals for alert rules and review:

| Event | Example log line / marker | When |
|-------|---------------------------|------|
| Startup | `UAEG v<version> starting: MCP ... \| dashboard ... \| data=...` | every start |
| Startup reconciliation | `startup reconciliation: <counts> jobs, <n> sessions from previous run` | every start — jobs reattach, sessions are new |
| Config warnings | `config: <warning>` (self-signed TLS, advisory restricted paths, missing `exec.shell`) | startup validation |
| Retention passes | `audit log retention: removed N old exec_logs row(s)` · `row retention: pruned N finalized job row(s), M session row(s)` | hourly since the 2026-12-13 re-audit (plus at startup) |
| TLS expiry warnings | `TLS certificate expiring soon: ... (reload/restart the service to serve the renewed certificate)` | at startup **and hourly** since 2026-12-13 (manual/certbot material) |
| Self-signed rotation | `self-signed certificate ROTATED ... fingerprint ... -> ...` | when the SAN no longer matches `public_host` or expiry < 30 days |
| Low disk | `LOW DISK: only N MiB free under /var/lib/uaeg - free space to protect the database and job output from corruption` | every retention pass below 256 MiB free |
| Containment (revocation) | `containment for key <key_id>: terminated N session(s), M job(s)` | when a key is revoked from the dashboard (the in-service path; a CLI `uaeg keys revoke` prints the same counts to the operator's terminal, and dashboard revocations also record a `tool="revocation"` audit row) |
| Job lifecycle | `job <id> finished: <status> (exit N)` · `job <id> interrupted (process gone, no exit recorded)` · `job <id> cancelled` | background job state changes |
| Idle session sweep | `session <id> idle for N s (limit 86400 s) - closing` | hourly sweep closes PTY sessions idle beyond `exec.session_idle_timeout_s` |
| Job truncation markers | `<stream>.truncated` marker file in `/var/lib/uaeg/jobs/<job_id>/`; `job_output` then reports `"truncated_on_disk": true` | when a job stream hits the `exec.max_job_output_bytes` cap |
| Dashboard auth | `dashboard login succeeded from <ip> (new session issued)` · lockout rejections | password logins and failures |
| Listener failure | `... listener failed ... - stopping the whole service` (CRITICAL) | the service refuses to run half-alive; the init system restarts it |

## What is NEVER logged

The redaction contract lives in [SECURITY.md](./SECURITY.md#secret-redaction-in-logs);
the boundaries that matter for monitoring:

- **Agent key secrets.** Only SHA-256 verifiers are stored; logs and listings show key
  IDs, names and short prefixes — never the `uaeg_...` secret.
- **Dashboard passwords.** Stored as a salted scrypt hash; `uaeg pass` is
  interactive-only and never called by any script.
- **Private keys / TLS key material.** Fingerprints and SANs are logged, keys are not.
- **Authorization headers.** Rejected requests are logged without header values;
  command text stored in the audit log passes through `security.redact_secrets()`
  (bearer/basic values, `uaeg_`/`sk-`/`AKIA`-style tokens, private key blocks, and
  `password=`-style assignments become `***REDACTED***`).
- **Environment variable values** passed to `shell_exec` were never logged at all.

Two deliberate exceptions to keep in mind: **raw job output files**
(`/var/lib/uaeg/jobs/<job_id>/stdout|stderr`) are never altered — a secret printed by a
command stays on disk verbatim — and the authenticated agent always receives its own
full output. Only UAEG's own logs/metadata are masked.

## Recommended alerts

| Alert | Check | Suggested threshold | Severity |
|-------|-------|--------------------|----------|
| healthz unreachable | `curl -sk --max-time 10 https://HOST:3902/healthz` | ≥ 2 consecutive failures | critical |
| Service inactive | `uaeg status` exit ≠ 0, or `systemctl is-active uaeg` ≠ active / `rc-service uaeg status` | any | critical |
| Disk pressure | free space under `/var/lib/uaeg` (and `/`) | warn < 1 GiB, critical < 512 MiB | high — a full disk precedes DB corruption |
| TLS expiring | expiry from `uaeg doctor` output (it warns within 30 days) | warn < 14 days, critical < 7 days | high — expired cert = agents down |
| Restart loop | `uptime_seconds` from `/healthz` small on consecutive probes, or repeated `UAEG v... starting` lines | > 3 restarts / hour | high |
| Containment event | `containment for key ...` in the log | any unexpected occurrence | investigate — someone revoked a key |

The disk numbers above are alert thresholds (operator judgement), not built-in
constants; the built-in behaviors are the 256 MiB `LOW DISK` warning and doctor's
200 MiB FAIL.

## External log forwarding (recommended for UAEG specifically)

Because authenticated agents run **as root**, a compromised or misbehaving agent can
edit or delete every local source of truth: the journal, `/var/log/uaeg.log`, the SQLite
audit log, and the job output files. Local logs are a convenience, not evidence. For a
production deployment, ship at least one stream off the VPS in (near) real time:

- **journald** → systemd-journal-remote, or any agent that tails `journalctl -u uaeg -f`;
- **OpenRC** → forward `/var/log/uaeg.log` (rsyslog, vector, fluent-bit, or a simple
  `tail -F | ssh logger@loghost` pipe);
- **periodic snapshots of the audit trail** → `sudo uaeg db backup --out /root/uaeg-$(date +%F).db`
  in a cron job, copied off-host (the backup is integrity-verified on write).

The exact forwarding stack is operator-to-validate against your infrastructure; what
matters is that a root process on the VPS cannot reach the copy.

## Simple cron-based monitoring example

A minimal, dependency-free watchdog that pages a file (adapt the notification to your
stack — this example only records). Run as root's crontab (`sudo crontab -e`),
every 5 minutes:

```bash
#!/bin/bash
# /usr/local/bin/uaeg-watchdog  (chmod 700) - minimal UAEG monitor
# Checks: healthz answers, doctor passes, disk headroom. Logs to /var/log/uaeg-watchdog.log.
set -u
HOST_URL="https://localhost:3902/healthz"
DATA_DIR="/var/lib/uaeg"
LOG="/var/log/uaeg-watchdog.log"
DISK_WARN_MIB=1024

stamp() { date -u +"%Y-%m-%dT%H:%M:%SZ"; }

# 1. health endpoint (2 consecutive failures are handled by cron cadence + log review)
if ! curl -sk --max-time 10 "$HOST_URL" >/dev/null 2>&1; then
  echo "$(stamp) CRITICAL healthz unreachable ($HOST_URL)" >>"$LOG"
fi

# 2. structured diagnostics (exit 1 = at least one FAIL)
if ! uaeg doctor >/dev/null 2>&1; then
  echo "$(stamp) WARNING uaeg doctor reported a failing check" >>"$LOG"
fi

# 3. disk headroom under the data directory
free_mib=$(( $(stat -f -c %a "$DATA_DIR") * $(stat -f -c %S "$DATA_DIR") / 1048576 ))
if [ "$free_mib" -lt "$DISK_WARN_MIB" ]; then
  echo "$(stamp) WARNING only ${free_mib} MiB free under $DATA_DIR" >>"$LOG"
fi

exit 0
```

```cron
*/5 * * * * /usr/local/bin/uaeg-watchdog
```

Notes: `stat -f` is GNU coreutils (`df -BM --output=avail "$DATA_DIR"` is a portable
alternative — operator-to-validate per host); the script writes locally, so pair it
with the log forwarding above if the log itself must survive a bad agent. For anything
more than a single host, prefer a real monitoring system probing `/healthz` from
outside the VPS.

## See also

- [SECURITY.md](./SECURITY.md) — threat model, redaction contract, audit-log guarantees
- [TROUBLESHOOTING.md](./TROUBLESHOOTING.md) — symptom-driven diagnosis, doctor walkthrough
- [USAGE.md](./USAGE.md) — `uaeg status` / `uaeg doctor` reference, exit codes
- [CAPACITY_PLANNING.md](./CAPACITY_PLANNING.md) — what consumes disk and memory over time
- [INCIDENT_RESPONSE.md](./INCIDENT_RESPONSE.md) — what to do when an alert fires
- [OS_SUPPORT.md](./OS_SUPPORT.md) — journald vs `/var/log/uaeg.log` per OS family
