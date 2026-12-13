# Production Deployment

> Scope: planning and executing a **first** production deployment of UAEG on a
> dedicated VPS — infrastructure prerequisites, OS support, network ports, DNS,
> firewall, TLS provisioning, dashboard exposure rules, key provisioning, the
> verified one-line install, and post-install verification. Day-to-day
> operation is covered by [OPERATIONS_RUNBOOK.md](./OPERATIONS_RUNBOOK.md);
> backup by [BACKUP_AND_RESTORE.md](./BACKUP_AND_RESTORE.md); recovery by
> [DISASTER_RECOVERY.md](./DISASTER_RECOVERY.md).

UAEG lets hosted AI agents execute shell commands **as root** on a Linux VPS
over MCP/HTTPS, by design (FR-010). Every decision in this document follows
from that single fact: the machine must be dedicated, disposable, and hold
nothing you cannot afford to lose
([SECURITY.md](./SECURITY.md) · [LIMITATIONS.md](./LIMITATIONS.md)).

## Infrastructure prerequisites

### A dedicated, isolated VPS or VM — REQUIRED

- **Never shared hosting, never a multi-tenant box you do not fully control.**
  An authenticated agent key is equivalent to a root shell on the host
  (FR-005, FR-010, FR-013). There is no sandbox, no permission gate, and no
  confirmation step between a tool call and execution.
- **No sensitive business data on the execution host.** Assume the agent will
  eventually run `rm -rf` or equivalent
  ([SECURITY.md](./SECURITY.md#operational-hardening)). This is the only
  supported deployment profile.
- **Out-of-band access arranged up front**: a provider console (VNC/serial)
  that does not depend on SSH, UAEG, or the VPS firewall, plus provider
  snapshots with a restore procedure you have rehearsed at least once
  ([TROUBLESHOOTING.md](./TROUBLESHOOTING.md#recovery-procedure-fr-020)).
- Root access to the VPS. The installer runs as root and the service runs as
  root by design (`uaeg doctor` verifies this and fails otherwise).
- Network egress for the distro package manager and `pip`.

### Supported operating systems

The single `install.sh` auto-detects the OS family and adapts every
system-level step ([OS_SUPPORT.md](./OS_SUPPORT.md)):

| Family | Distributions | Init system | Firewall helper | Status |
|--------|---------------|-------------|-----------------|--------|
| Debian | Debian 12/13, Ubuntu 22.04+, Mint and `ID_LIKE=debian` derivatives | systemd | ufw | Full |
| RHEL | RHEL 8/9/10, Rocky, AlmaLinux, CentOS Stream, Fedora, Amazon Linux | systemd | firewalld | Full |
| Alpine | Alpine 3.19+ (bash auto-installed) | OpenRC | — (manual hint; no firewall enabled by default) | Full |
| Windows | 10/11 | — | — | Preparation only — use WSL2 meanwhile |

Python 3.11+ is required; the installer auto-selects the interpreter
(including RHEL AppStreams `python3.11`/`python3.12`/`python3.13` when the
system `python3` is older). Unknown families are refused with an interactive
confirmation (`--yes` auto-accepts).

## Network layout and ports

One process, two listeners ([ARCHITECTURE.md](./ARCHITECTURE.md)):

| Port | Default | Protocol | Intended exposure |
|------|---------|----------|-------------------|
| MCP | `3902` (`mcp.port`) | **HTTPS — TLS mandatory**, never plain HTTP on a public bind | Public internet (agents) |
| Dashboard | `3903` (`dashboard.port`) | HTTP on private binds by default; **HTTPS required for any public bind** (`dashboard.tls`) | Loopback/LAN (operator); public only with password + TLS |
| 80 | — | HTTP | Open **only** during certbot standalone issuance/renewal (`--domain`) |

- `mcp.port` and `dashboard.port` must differ; startup validation enforces it.
- UAEG never silently falls back to plain HTTP on the public listener. The
  only escape hatch is `UAEG_DEV_INSECURE_HTTP=1`, which since the 2026-12-13
  hardening is refused at startup unless **both** listeners are loopback-bound
  — development only, never production.

## DNS and firewalls

- **DNS**: an A/AAAA record pointing at the VPS public IP (recommended —
  enables Let's Encrypt). The configured `public_host` must match the name the
  agents use; the certificate must cover it (SAN), otherwise hosted clients
  fail hostname verification.
- **Firewall — expose only 3902 publicly.** Keep 3903 closed while the
  dashboard is loopback/LAN-bound. Open it only for a deliberately public
  dashboard (see below). With `--open-firewall` the installer opens the MCP
  port in the detected firewall; manually:

```bash
sudo ufw allow 3902/tcp                 # Debian family (ufw)
sudo firewall-cmd --permanent --add-port=3902/tcp \
  && sudo firewall-cmd --reload         # RHEL family (firewalld)
# Alpine: no firewall enabled by default — open the port per your setup
```

- **certbot needs port 80 free and reachable** during issuance *and* renewal
  (standalone mode). Keep it reachable, or re-open it before renewal is due.

## TLS provisioning

| Mode (`tls.mode`) | Use when | Material | Lifecycle |
|---|---|---|---|
| `certbot` | You have a public domain (recommended) | Let's Encrypt via certbot standalone; files served from `/etc/letsencrypt/live/<public_host>/` | Renewal deploy hook `/etc/letsencrypt/renewal-hooks/deploy/uaeg.sh` (written by the installer) restarts UAEG after each successful renewal |
| `manual` | Public IP only, or an existing trusted certificate | Operator-provided `tls.cert`/`tls.key` files (must cover the host/IP in their SAN) | Operator renews; validated at startup — fail-closed on unparseable/expired material, loud warning on SAN mismatch |
| `self-signed` | Local testing only | Generated at `/var/lib/uaeg/tls/self-signed.{crt,key}` | Validated on every startup; auto-rotated when the host changed or expiry is within the 30-day window (loud log warning; 2026-12-13 hardening). **Most hosted clients reject self-signed certificates** — do not use for real agents |

Since the 2026-12-13 hardening, both the installer and the runtime provision
self-signed certificates through one shared module (`uaeg.tlsutil`): one
correctly typed SAN per host (`DNS:` for names, `IP:` for literals), reuse
only when provably valid, loud rotation, atomic writes.

## Dashboard exposure rules

| Bind | `dashboard.bind` | Requirements |
|------|------------------|--------------|
| Loopback (default) | `127.0.0.1` | None; reachable only on the VPS (use an SSH tunnel from your workstation) |
| LAN | a private (RFC1918) IP | Keep 3903 off the public internet; optional CIDR allowlist `network.allowed_dashboard_cidrs`; run `sudo uaeg pass` so the login is enforced |
| Public | `0.0.0.0` | **Fail-closed**: requires `dashboard.allow_public: true` AND `dashboard.tls: true` AND a dashboard password (`sudo uaeg pass`) — the service refuses to start otherwise |

Exposing the dashboard to the internet (HTTPS + password) — set the password
FIRST, then re-run the installer (it aborts if the password is missing):

```bash
sudo uaeg pass                                        # interactive; never scripted
sudo ./install.sh --dashboard-bind public --domain gw.example.com
sudo ufw allow 3903/tcp                               # only when deliberately public
```

Until a password exists, the dashboard runs in legacy unauthenticated mode
and MUST stay on a private bind (FR-015). Changing the password revokes all
existing dashboard sessions immediately; MCP agent keys are a separate
credential and are not affected.

## Key provisioning

One key per agent, named after the agent — per-agent keys give per-agent
audit trails and surgical revocation ([USAGE.md](./USAGE.md)):

```bash
sudo uaeg generate --name "my-agent"
```

- The secret (48 characters, `uaeg_...`, 256 bits of CSPRNG entropy) is shown
  **exactly once**; only a SHA-256 verifier is stored. Copy it into your
  password manager immediately — it cannot be recovered.
- Agents connect with `Authorization: Bearer <UAEG_AGENT_KEY>` against
  `https://<public_host>:3902/mcp`.
- Lost a secret? `uaeg keys rotate <KEY_ID>` (replacement issued before the
  old key is revoked) or revoke + generate.

## Installation

### Option A — one-line verified install (recommended)

Never execute an unverified script as root — verify the checksum first:

```bash
curl -fsSLO https://github.com/smahud/uaeg/releases/latest/download/install.sh
curl -fsSLO https://github.com/smahud/uaeg/releases/latest/download/install.sh.sha256
sha256sum -c install.sh.sha256        # must print: install.sh: OK
sudo bash install.sh --domain gw.example.com --dashboard-bind lan --open-firewall
```

The same downloaded file is later your permanent upgrade tool
([UPGRADE_CONTRACT.md](./UPGRADE_CONTRACT.md)): `sudo bash install.sh` on an
existing installation performs the verified safe upgrade.

### Option B — git checkout install

```bash
git clone https://github.com/smahud/uaeg.git
cd uaeg
sudo ./install.sh --domain gw.example.com
```

### Common flags

| Flag | Default | Effect |
|------|---------|--------|
| `--port N` | `3902` | Public MCP HTTPS port |
| `--dashboard-port N` | `3903` | Dashboard port |
| `--dashboard-bind {ip\|lan\|loopback\|public}` | `loopback` | Dashboard bind (`public` requires a password first) |
| `--domain DOMAIN` | — | certbot standalone certificate (port 80 must be free) |
| `--public-ip IP` + `--cert/--key` | — | Manual trusted TLS for a public IP |
| `--self-signed` | fallback | Local testing only |
| `--open-firewall` | — | Open the MCP port in the detected firewall |
| `--no-service` | — | Skip service registration (containers) |
| `--version X.Y.Z` / `--yes` | — | Pin target release / non-interactive |

## Post-install verification

Run in order; resolve every failure before connecting an agent:

```bash
sudo systemctl status uaeg --no-pager   # active (enabled); OpenRC: sudo rc-service uaeg status
uaeg status                             # service, listeners, health, key/job counts
uaeg doctor                             # full diagnostics — every check must PASS
curl -k https://localhost:3902/healthz  # {"status":"ok","service":"UAEG","version":...,"uptime_seconds":...}
sudo uaeg generate --name "first-agent" # create the first key; secret shown once
```

`uaeg doctor` checks (each prints actionable remediation on failure):
config, data dir, database integrity (`PRAGMA quick_check`), service state,
both listeners, `/healthz`, TLS certificate (subject, SAN, expiry), execution
user (root), dashboard auth, `exec.shell`, and disk space. Machine-readable
output for automation: `uaeg doctor --json` (versioned `uaeg.doctor/v1`
schema).

## Production readiness checklist

| # | Item | Verified by |
|---|------|-------------|
| 1 | Dedicated VPS; no sensitive data on it; no shared tenancy | Operator decision (this document) |
| 2 | Out-of-band console access tested; provider snapshot + tested restore | [DISASTER_RECOVERY.md](./DISASTER_RECOVERY.md) |
| 3 | Supported OS from the matrix above | `install.sh` detection |
| 4 | DNS A/AAAA → VPS; `public_host` matches the certificate | `uaeg doctor` (TLS check) |
| 5 | Only 3902/tcp public; 3903 private; port 80 reachable for certbot | `sudo ufw status` / `sudo firewall-cmd --list-ports` |
| 6 | Trusted TLS (certbot or manual); self-signed rejected by clients | `uaeg doctor` |
| 7 | Dashboard on a private bind; `sudo uaeg pass` set; public bind only with password + TLS | `uaeg status` (`dash auth` line) |
| 8 | One key per agent; secrets stored off-box in a password manager | `uaeg keys list` |
| 9 | `uaeg doctor` all-PASS; `/healthz` answers | `uaeg doctor` |
| 10 | Backups scheduled AND a test-restore performed on a disposable instance | [BACKUP_AND_RESTORE.md](./BACKUP_AND_RESTORE.md) |
| 11 | Operator has read [SECURITY.md](./SECURITY.md) and [LIMITATIONS.md](./LIMITATIONS.md) | — |

Items 2 and 10 are **to be validated by the operator** — UAEG cannot verify
them for you; they are the documented recovery prerequisites (FR-020).

## See also

- [OPERATIONS_RUNBOOK.md](./OPERATIONS_RUNBOOK.md) — daily/weekly operator tasks
- [SECURITY_OPERATIONS.md](./SECURITY_OPERATIONS.md) — the operator's security regime
- [BACKUP_AND_RESTORE.md](./BACKUP_AND_RESTORE.md) — what to back up and how to restore
- [DISASTER_RECOVERY.md](./DISASTER_RECOVERY.md) — recovery scenarios with exact commands
- [INSTALL.md](./INSTALL.md) — full installer reference
- [CONFIGURATION.md](./CONFIGURATION.md) — config schema and validation rules
- [OS_SUPPORT.md](./OS_SUPPORT.md) — OS matrix, init systems, firewalls
- [SECURITY.md](./SECURITY.md) / [LIMITATIONS.md](./LIMITATIONS.md) — threat model and honest limits
