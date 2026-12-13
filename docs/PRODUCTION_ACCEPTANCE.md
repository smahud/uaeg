# Production Acceptance

> Scope: the acceptance checklist an operator runs before declaring a UAEG deployment
> production-ready. Work through the gates in order — each builds on the previous one —
> and record results in the [sign-off table](#8-sign-off). This checklist certifies the
> *deployment*; the functional AT-01..AT-19 runbook in [ACCEPTANCE.md](./ACCEPTANCE.md)
> is the per-test command reference, and the repository's release/production decisions
> are recorded under `report/` (e.g. `report/PRODUCTION_READINESS.md`,
> `report/ENTERPRISE_PRODUCTION_READINESS.md`, `report/RELEASE_DECISION.md`) — a GO
> decision there plus this checklist passing is the full production-readiness process.

## 0. Ground rules

- Run every gate on the actual target VPS, not a laptop or container.
- A gate passes only when **all** of its checks pass; record failures and fix them
  before moving on.
- Fill in the [sign-off table](#8-sign-off) as you go — operator name, date, signature
  per gate.
- Commands are written for the default ports (MCP 3902, dashboard 3903); substitute
  yours. `sudo uaeg service <action>` is init-aware and works on both systemd and
  OpenRC (Alpine) hosts.

Record the environment before starting (it goes into your acceptance record):

```bash
cat /etc/os-release; python3 --version; uaeg version
uaeg config show | head -20          # effective configuration snapshot
```

## 1. Pre-install gate

| # | Check | Pass criteria |
|---|-------|---------------|
| 1.1 | Dedicated VPS confirmed | The host holds nothing you care about; agents get unrestricted root (FR-010) — this is a product property, not a config option |
| 1.2 | OS from the support matrix | Debian 12/13, Ubuntu 22.04+, Mint (apt/systemd) · RHEL 8/9/10, Rocky, AlmaLinux, CentOS Stream, Fedora, Amazon Linux (dnf/systemd) · Alpine 3.19+ (apk/OpenRC) — [OS_SUPPORT.md](./OS_SUPPORT.md) |
| 1.3 | DNS + firewall | A/AAAA record points at the VPS (for certbot), inbound TCP open on the MCP port only, port 80 free for certbot issuance/renewal if used |
| 1.4 | Provider snapshot configured | A snapshot exists AND you have restored one at least once (rehearsed) — this is the FR-020 recovery path |
| 1.5 | Out-of-band access | Provider console (VNC/serial) works without SSH or the VPS firewall |

## 2. Install gate

```bash
sudo ./install.sh --domain gw.example.com        # or the verified one-line install
```

| # | Check | Command | Pass criteria |
|---|-------|---------|---------------|
| 2.1 | Fresh install completes | (installer output) | No errors; installer polls `/healthz` successfully and prints the connection URL |
| 2.2 | Service registered and active | `uaeg service status` | `active`; boot enablement `enabled` |
| 2.3 | Full diagnostics pass | `uaeg doctor` | `all checks passed` (exit 0). The execution-user check must pass **as root** — that is the supported deployment |
| 2.4 | Health endpoint answers with the right version | `curl -sk https://localhost:3902/healthz` | `{"status":"ok","service":"UAEG","version":"X.Y.Z"}` where X.Y.Z == `uaeg version` |

## 3. TLS gate

| # | Check | Command | Pass criteria |
|---|-------|---------|---------------|
| 3.1 | Certificate valid and parsed | `uaeg doctor` | `TLS certificate` check PASS; subject shown |
| 3.2 | SAN covers the host | `uaeg doctor` | The URL host (domain or IP) appears in the SAN list; no SAN-mismatch warning in the log |
| 3.3 | Expiry headroom | `uaeg doctor` | Expires in **more than 30 days** (doctor warns within 30; the retention pass warns hourly) |
| 3.4 | TLS 1.2+ only | `openssl s_client -connect gw.example.com:3902 -tls1_1 </dev/null 2>&1 \| grep -c "alert protocol version"` (expect a handshake failure) and `... -tls1_2` (expect a handshake) | TLS 1.2 connects, older versions do not (the server sets `minimum_version = TLSv1_2`) |
| 3.5 | Trusted by hosted clients | connect the real agent platform (AT-04) | No certificate errors — self-signed is a FAIL for production (most hosted clients reject it; use certbot or trusted manual material) |
| 3.6 | Key file permissions | `uaeg doctor` | No "private key is readable beyond its owner" problem line |

## 4. Authentication gate

| # | Check | Command | Pass criteria |
|---|-------|---------|---------------|
| 4.1 | Key generation works | `sudo uaeg generate --name "prod-agent"` | Secret printed exactly once; `uaeg keys list` shows the key `active` |
| 4.2 | Dashboard password set | `sudo uaeg pass` | Interactive prompt completes (min 12 chars); takes effect immediately |
| 4.3 | Public dashboard requires auth | open `https://HOST:3903` (if `--dashboard-bind public`) | Login page guards every route; unauthenticated API calls rejected. A wildcard bind without password + TLS refuses to *start* — that guard itself passing is part of this check |
| 4.4 | Wrong key rejected | `curl -sk https://localhost:3902/mcp -H "Authorization: Bearer uaeg_invalid" -o /dev/null -w "%{http_code}\n"` | `401` (the auth middleware answers `Unauthorized: invalid or revoked bearer token` for any bogus bearer on `/mcp`); `LAST USED` in `uaeg keys list` does not advance for the bogus attempts |
| 4.5 | Per-key separation understood | `uaeg keys list` | One named key per agent is the operating model (surgical revocation + per-agent audit) |

## 5. Functional gate

Run these through the real hosted agent (the platform-side test is AT-04..AT-13);
`server_info` should be the agent's first call. A raw JSON-RPC probe is possible over
the Streamable HTTP endpoint but the exact client headers are SDK-version-dependent —
operator-to-validate; the hosted-agent round-trip is the authoritative test.

| # | Check | How | Pass criteria |
|---|-------|-----|---------------|
| 5.1 | MCP initialize round-trip | Connect the hosted agent to `https://HOST:3902/mcp` with `Authorization: Bearer <key>` | initialize + `tools/list` succeed; 13 tools listed (incl. `shell_exec`, `shell_open`, `job_*`) |
| 5.2 | `shell_exec` echo test | agent runs `shell_exec` with `echo acceptance-$HOSTNAME` | Output matches; `exec_user` context is root (AT-05 behavior) |
| 5.3 | Background job lifecycle | `shell_exec("sleep 2; echo done", background=true)` → `job_status` → `job_output` → `job_wait` | Job goes `running` → `completed`, exit 0, output retrievable |
| 5.4 | PTY session lifecycle | `shell_open` → `shell_input` → `shell_output` → `shell_close` | Input echoed back with advancing sequence cursors; session closes cleanly; `shell_sessions()` lists/then drops it |
| 5.5 | Revocation terminates live resources | Open a PTY session and start a background job with key A, then `sudo uaeg keys revoke <A>` | Session closes, job → `cancelled`, the CLI reports the terminated session/job counts (`containment for key ...`); key A now gets `401`; other keys unaffected |
| 5.6 | Audit trail records it all | Dashboard **Logs** tab | Every call above appears with key identity, tool, status, exit code, duration, redacted command text |

## 6. Lifecycle gate

| # | Check | How | Pass criteria |
|---|-------|-----|---------------|
| 6.1 | Service restart preserves data | `sudo uaeg service restart`, then `uaeg keys list` / `uaeg jobs list` | Keys and job history intact; PTY *sessions* are gone by design (in-memory — LIMITATIONS.md); background jobs survive and reattach |
| 6.2 | Safe upgrade to latest | see commands below | Exit 0; version advanced; keys identical; `uaeg doctor` green; `RECORD.json` evidence written under `/var/backups/uaeg/` |
| 6.3 | Rollback drill executed | see commands below | Restore completes with confirmation; version/data match the recovery point; the drill proves the recovery path works before you need it |
| 6.4 | Backup created AND test-restored | see commands below | Backup reports `integrity verified`; the restore boots with the expected keys; **an untested backup does not count** |
| 6.5 | OS reboot survival | `sudo reboot`, then reconnect | Service active without manual start (boot-enabled); background jobs from before the reboot report `interrupted` — never falsely `running` (FR-009); dashboard and MCP reachable again |

### 6.2 Safe upgrade (commands)

```bash
uaeg update --check                 # read-only: confirms an update is available
sudo uaeg update                    # interactive; the updater shows the plan first
# post-flight:
uaeg version                        # the new version
uaeg doctor                         # all checks passed
sudo uaeg keys list                 # identical key set
curl -sk https://localhost:3902/healthz    # "version" matches `uaeg version`
```

### 6.3 Rollback drill (commands)

```bash
uaeg rollback                       # LIST recovery points (read-only, never restores)
sudo uaeg rollback --backup <ID>    # restore the newest one; the updater confirms
# re-verify afterwards:
uaeg version && uaeg doctor && sudo uaeg keys list
```

The drill is destructive by definition (state returns to the recovery point) — run it
right after the 6.2 upgrade, before real work accumulates, and re-run the upgrade
afterwards if you want to stay current.

### 6.4 Backup + test-restore (commands)

```bash
sudo uaeg db backup --out /root/acceptance.db     # must print: integrity verified

# test-restore (canonical procedure: TROUBLESHOOTING.md §12):
sudo uaeg service stop
sudo cp /var/lib/uaeg/uaeg.db /root/pre-restore.db       # keep the current DB
sudo cp /root/acceptance.db /var/lib/uaeg/uaeg.db
uaeg db check                       # -> quick_check: ok
sudo uaeg service start && uaeg status   # keys/jobs present from the backup
# then put the current DB back the same way (stop, copy /root/pre-restore.db, check, start)
```

## 7. Monitoring gate

| # | Check | How | Pass criteria |
|---|-------|-----|---------------|
| 7.1 | Alerts wired | External monitor probing `https://HOST:3902/healthz` + service state + disk (< 1 GiB) + TLS expiry (< 14 days) — see [MONITORING_AND_ALERTING.md](./MONITORING_AND_ALERTING.md) | At least healthz + disk alerts live before sign-off; test-fire one alert |
| 7.2 | Log access verified | `sudo journalctl -u uaeg -n 20 --no-pager` (systemd) or `tail -n 20 /var/log/uaeg.log` (OpenRC) | Recent log lines visible; format readable |
| 7.3 | Log forwarding (if required by your policy) | journald remote / file shipper for `/var/log/uaeg.log`, plus periodic `uaeg db backup` copied off-host | Off-host copy confirmed — local logs are root-modifiable, so forwarding is the evidence path |

## 8. Sign-off

| Gate | Result (PASS/FAIL) | Operator name | Date | Signature |
|------|--------------------|---------------|------|-----------|
| 1. Pre-install | | | | |
| 2. Install | | | | |
| 3. TLS | | | | |
| 4. Authentication | | | | |
| 5. Functional | | | | |
| 6. Lifecycle | | | | |
| 7. Monitoring | | | | |
| **Production declaration** | | | | |

A deployment is production-ready when all gates are signed off **and** the operator has
explicitly accepted the standing risk that an authenticated agent has unrestricted root
on this host ([SECURITY.md](./SECURITY.md), [LIMITATIONS.md](./LIMITATIONS.md)). File
the completed table with your incident/ops records; when the repository's decision
records under `report/` apply to your release train, cross-reference them here.

## See also

- [ACCEPTANCE.md](./ACCEPTANCE.md) — the AT-01..AT-19 functional runbook
- [INSTALL.md](./INSTALL.md) — install options and post-install verification
- [SECURITY.md](./SECURITY.md) / [LIMITATIONS.md](./LIMITATIONS.md) — the risk you are accepting
- [MONITORING_AND_ALERTING.md](./MONITORING_AND_ALERTING.md) — the alert set referenced in gate 7
- [UPGRADE_AND_ROLLBACK.md](./UPGRADE_AND_ROLLBACK.md) — the upgrade/rollback drill in gate 6
- [INCIDENT_RESPONSE.md](./INCIDENT_RESPONSE.md) — what to have rehearsed before day one
