# UAEG — Universal Agent Execution Gateway

UAEG is an open-source gateway that lets a compatible cloud-hosted AI agent execute real shell
commands, run background jobs, and drive interactive terminals on a remote Linux VPS over
MCP (Model Context Protocol) and HTTPS — with no SSH, no tunnels, no local agent runtime, and
no external control plane. The agent stays on its hosting platform; UAEG gives it the full
native capabilities of the server, up to and including root.

[![CI](https://github.com/smahud/uaeg/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/smahud/uaeg/actions/workflows/ci.yml)

**Current release: v1.1.8** (tag `v1.1.8`) — retires the release-signing keys 1-3
([docs/BOOTSTRAP.md](docs/BOOTSTRAP.md)); building on v1.1.7, the 2026-12-25 production-hardening fixes
for the runtime, dashboard and upgrade chain
([report](report/PRODUCTION_HARDENING_2026-12-25.md), including the behaviour changes
to check before upgrading); building on the 2026-12-18 detected-address
display in `uaeg generate`/`keys rotate`: every newly minted secret is printed with
the server's live addresses (local IPv4, public IPv4, public IPv6 when present),
pre-detected at service startup and re-checked every minute in the background, with
the MCP endpoint URL built from the best detected address (an operator-pinned domain
always wins); the
2026-12-18 fleet-simulation reliability gate
([fleet report](report/FLEET_SIMULATION_100ENV_2026-12-18.md)): every CI run stands
up 100 fully isolated "server × client via uaeg" virtual environments and requires
**100% command execution, zero failures**; and the 2026-12-18 official-SDK-client
verification ([verification report](report/MCP_SDK_CLIENT_VERIFICATION_2026-12-18.md))
— building on multi-OS
support (Debian/RHEL/Alpine families), init-system abstraction (systemd +
OpenRC), and the 2026-12-12 audit fixes ([docs/OS_SUPPORT.md](docs/OS_SUPPORT.md),
[audit report](report/OS_SUPPORT_AUDIT_2026-12-12.md)) — the 2026-12-13
comprehensive hardening program ([final audit](report/COMPREHENSIVE_FINAL_AUDIT.md)):
a single-source TLS module with typed SANs and validated reuse/rotation, loopback-only
development HTTP, duplicate-Authorization rejection, capped request bodies on both
listeners, PID-identity verification for background jobs, bounded job output and
retention, PTY orphan cleanup, init-aware CLI, verified online database backups, and
CI release gates (ShellCheck / ruff / pip-audit) — the 2026-12-16 key-acceptance
fix (K-1, [fix report](report/KEY_ACCEPTANCE_FIX_2026-12-16.md)): a valid generated
key is now accepted in every standard credential presentation (raw Authorization
token, `Bearer Bearer`, X-API-Key, HTTP Basic / URL userinfo, query parameters),
while previously generated keys keep working — and the 2026-12-16 update-entrypoint
fix (U-2, [fix report](report/UPDATE_ENTRYPOINT_FIX_2026-12-16.md)):
`sudo bash install.sh update` now works as the operator update entrypoint (from a
git checkout: guarded in-place upgrade; standalone: the verified channel), and the
recovery for pre-v1.1.0 installations whose `uaeg update` answers "invalid choice"
is documented. The repository carries its own audit trail
— release decisions, security findings, and test evidence — under [report/](report/).

> **SECURITY WARNING — READ THIS BEFORE INSTALLING**
>
> - **An authenticated agent receives full, unrestricted root access to the VPS.** There is
>   no sandbox, no permission gate, and no confirmation step between a tool call and
>   execution.
> - UAEG is intended for a **dedicated, disposable, experimental VPS** operated by a single
>   trusted person. Do not install it on a machine that holds anything you care about.
> - Optional "restricted paths" are **advisory rules communicated to the agent — they are not
>   a security boundary.** A root shell can bypass them trivially (FR-014).
> - The dashboard has a **native password login** (since v0.3.0). Set the password with
>   `sudo uaeg pass`. Since the 2026-12-13 audit, ANY non-loopback bind requires a password
>   (or the explicit, discouraged `dashboard.allow_lan_no_password` opt-out) or the service
>   refuses to start — fail closed. A public (`0.0.0.0`) dashboard bind additionally requires
>   HTTPS. Loopback remains passwordless until configured.
> - An agent can stop UAEG itself, rewrite firewall rules, or destroy the operating system.
>   A provider console and snapshots are the recovery path (FR-020).
>
> Read [docs/SECURITY.md](docs/SECURITY.md) and [docs/LIMITATIONS.md](docs/LIMITATIONS.md)
> before deploying.

## Features

- Native execution on the real host — not a simulated filesystem or cloud sandbox (FR-007).
- Full root control for authenticated agents, by design (FR-010, FR-013).
- Remote MCP over Streamable HTTPS with bearer-key authentication; multiple independent
  keys with immediate revocation — revoking a key also terminates that key's live
  sessions and background jobs (FR-004, FR-005, FR-011, FR-012).
- Background jobs that survive client disconnects and service restarts with honest
  state reporting across reboots (interrupted, never falsely running) (FR-009).
- Interactive persistent terminals (real PTYs) with input, resize, and reconnection (FR-008).
- LAN/loopback dashboard for key management, live sessions, audit logs, and server status
  (FR-015, FR-016); command text and output previews are secret-redacted in the audit trail.
- Dashboard authentication (v0.3.0): `uaeg pass` sets a scrypt-hashed login password; all
  pages and API routes then require a revocable server-side session (HttpOnly cookie,
  CSRF token, per-IP lockout). Public exposure over HTTPS with `0.0.0.0` is supported
  safely once a password exists.
- One systemd service, one SQLite database, three runtime dependencies (FR-019). Fail-closed
  startup: a broken listener, config, certificate or database stops the whole service with a
  clear error instead of running half-alive.
- Guided installer with an integrity-verified one-line option (FR-001, FR-002); since v0.4.0
  `install.sh` is the single public entrypoint — the same downloaded file installs UAEG, performs
  every future safe upgrade (signature-verified release manifest, auto-backup, zero-data-loss
  verification, automatic rollback), and manages the service
  (`--check`, `--dry-run`, `--rollback`, `--repair`, `--start/--stop/--restart/--status`) under
  the [upgrade contract](docs/UPGRADE_CONTRACT.md).

## Architecture

One process, two listeners. The MCP listener is public and bearer-authenticated; the
dashboard listener is private by default and password-protected once `uaeg pass` has been
run.

```text
  Hosted AI agent                     Operator (browser)
  (any remote MCP client)             (LAN/loopback, or public with a password)
        |                                         |
        | HTTPS   https://HOST:3902/mcp           | HTTP(S) http(s)://HOST:3903
        | Authorization: Bearer <UAEG_AGENT_KEY>  | (login page -> session cookie)
        v                                         v
 +---------------------------------------------------------------+
 |                    UAEG service (systemd)                     |
 |                                                               |
 |  +--------------------------+   +---------------------------+ |
 |  | MCP listener (TLS)       |   | Dashboard listener        | |
 |  | bearer auth per request  |   | password login + sessions | |
 |  | stateful MCP sessions    |   | optional CIDR allowlist   | |
 |  +------------+-------------+   +-------------+-------------+ |
 |               |                               |               |
 |      shared runtime: keys, jobs, PTY sessions, audit log      |
 |      SQLite database (/var/lib/uaeg/uaeg.db, WAL mode)       |
 +------------------------------+--------------------------------+
                                |
                                |  native root execution
                                v
                        Debian VPS host OS
       (shell, files, packages, systemd, Docker, networking)
```

Details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Quickstart

```bash
git clone https://github.com/smahud/uaeg.git
cd uaeg
sudo ./install.sh --domain gw.example.com   # see docs/INSTALL.md for all options
sudo uaeg generate                           # key name defaults to the server hostname
sudo uaeg generate --name "my-agent"         # or an explicit name; secret printed once
```

`generate` prints the secret exactly once together with the server's detected
addresses — local IPv4 (LAN/VPN), public IPv4 and public IPv6 when available —
pre-detected at service startup and re-checked every minute in the background,
plus the matching MCP endpoint URL (a configured domain wins over raw
addresses; otherwise the best detected address is used).

Configure the hosted agent with:

- Server URL: `https://gw.example.com:3902/mcp`
- Header: `Authorization: Bearer <UAEG_AGENT_KEY>`

Verify from the VPS:

```bash
sudo uaeg status
sudo uaeg doctor
```

Then prove the FULL MCP path — the exact wire flow a hosted platform takes (official
MCP SDK client: initialize, all 13 tools, every credential presentation) — from the
VPS itself or any machine that can reach it
([`scripts/verify_mcp_access.py`](scripts/verify_mcp_access.py); exit code 0 means
"ready to wire into the platform"):

```bash
/opt/uaeg/.venv/bin/python scripts/verify_mcp_access.py \
    https://gw.example.com:3902/mcp --key <UAEG_AGENT_KEY>
# add --insecure for a self-signed certificate, --cacert ca.pem for a private CA
```

Fleet-scale reliability is a **required CI gate** on every push: 100 fully isolated
"server × client via uaeg" virtual environments (own config, data store, TLS
certificate, agent key and a real `uaeg serve` process each) are driven through the
full command battery by the official MCP SDK client — with 100% command execution
and zero failures enforced
([`scripts/fleet_simulation.py`](scripts/fleet_simulation.py);
[fleet report](report/FLEET_SIMULATION_100ENV_2026-12-18.md)).

Upgrading is one command with one file you download **once**: since v0.4.0 the release's
`install.sh` asset is a unified installer + verified upgrade bootstrap — it embeds the trusted
release keyring, fetches and Ed25519-verifies each release's signed manifest, then runs the
versioned safe-upgrade updater (auto-detect, backup, zero-data-loss verification, automatic
rollback), and also manages the service. Download it one time, then reuse the same local file
for every future release, even ones that change the upgrade implementation itself
([upgrade contract](docs/UPGRADE_CONTRACT.md) · [bootstrap design](docs/BOOTSTRAP.md)):

```bash
# one-time setup (verify the download, then):
sudo bash install.sh --domain gw.example.com   # fresh install
# every future upgrade AND service command: the same file
sudo bash install.sh                           # verified safe upgrade to the latest release
sudo bash install.sh --check                   # status + available update
sudo bash install.sh --rollback                # restore the latest upgrade backup
```

> **v1.0.0 note (live audit 2026-11-10, findings F1–F8):** security and reliability
> hardening from the first full live audit of a production deployment: the MCP tool layer
> is now fail-closed when a key identity cannot be resolved (F1), `uaeg doctor`/`status`
> report the real listener bind instead of the probe address (F2), the installer summary
> reads back the effective TLS mode on config-preserving upgrades (F3), self-updates
> started from inside the service re-exec into a transient systemd scope instead of being
> killed by their own `systemctl stop` (F4), background jobs run in per-job transient
> scopes and survive service restarts under systemd (F5, AT-11 verified live), plus log
> hygiene (F6/F7) and a branch-agnostic upgrade-contract harness (F8). Full audit trail:
> `report/UAEG_LIVE_FINDINGS_AND_FIXES.md` (and the live evidence pack under
> `report/evidence/live-audit-2026-11-10/`). Releases are signed with
> `uaeg-release-5` (keyring rotation 4→5 — the `uaeg-release-4` private key is
> no longer available to the publisher; same operator-visible procedure as every
> prior rotation, see `docs/BOOTSTRAP.md`; fresh downloads trust all five keys,
> historical manifests keep verifying).

> **v0.4.1 note (production-incident fix + release-key rotation 3→4):** the installer now
> refuses — before touching anything — to `--repair` from an older source tree over a newer
> installation (the 2026-11-08 `dashboard.tls` incident class), verifies the staged schema
> against the existing configuration pre-mutation, and runs every config-touching step with a
> sanitized interpreter. Releases are now signed with `uaeg-release-4` (keyring rotation;
> bootstraps downloaded during v0.3.4–v0.4.0 will refuse v0.4.1+ with an explicit
> "signature invalid / key rotation" error — that is the documented fail-closed behavior;
> re-download `install.sh` once ([docs/BOOTSTRAP.md](docs/BOOTSTRAP.md))).
> A bootstrap downloaded fresh (v0.4.1+) trusts all historical keys and needs no refresh.

The first tool an agent should call is `server_info`, which reports the execution context and
the advisory usage rules. Full walkthrough: [docs/USAGE.md](docs/USAGE.md).

## Requirements

- **Supported OS families** (auto-detected by the installer, [docs/OS_SUPPORT.md](docs/OS_SUPPORT.md)):
  - **Debian family**: Debian 12/13, Ubuntu 22.04+, Mint — apt-get, systemd
  - **RHEL family**: RHEL 8/9/10, Rocky, AlmaLinux, CentOS Stream, Fedora, Amazon Linux — dnf, systemd
  - **Alpine**: 3.19+ — apk, OpenRC (bash is installed automatically)
- Python 3.11 or newer (the installer auto-selects the interpreter, including RHEL
  AppStreams `python3.11`/`python3.12`/`python3.13` when the system default is older).
- Root access to a VPS dedicated to this purpose.
- A public domain pointed at the VPS (recommended — enables Let's Encrypt via certbot), or a
  public IP with an operator-provided trusted certificate.
- Inbound TCP on your chosen MCP port (default 3902) reachable through any firewall.

Windows (10/11) support is **in preparation** — see
[docs/WINDOWS_SUPPORT.md](docs/WINDOWS_SUPPORT.md) for the design and the WSL2 interim
path (UAEG refuses to run under Git Bash/MSYS with a clear message).

## MCP tools

| Tool | Purpose |
|------|---------|
| `server_info` | Execution context and advisory usage rules; the agent should call this first |
| `shell_exec` | Run a bash command synchronously, or launch it as a background job |
| `shell_open` | Open an interactive PTY session (persistent terminal) |
| `shell_input` | Send keystrokes (including control characters) to a PTY session |
| `shell_output` | Read new PTY output since a sequence cursor |
| `shell_resize` | Resize a PTY session's terminal dimensions |
| `shell_close` | Terminate a PTY session |
| `shell_sessions` | List live PTY sessions (used for reconnection) |
| `job_status` | Query a background job's state and exit code |
| `job_output` | Read a background job's captured output with offset/limit |
| `job_wait` | Wait (bounded) for a background job to finish |
| `job_cancel` | Cancel a running background job |
| `job_list` | List background jobs |

Parameter-level reference with worked examples: [docs/USAGE.md](docs/USAGE.md).

## CLI overview

| Command | Purpose |
|---------|---------|
| `uaeg serve` | Run the server in the foreground (used by the service manager) |
| `uaeg init` | Write a default config file (advanced/manual setups) |
| `uaeg pass` | Set or change the dashboard login password (interactive, hidden input, stored as a scrypt hash) |
| `uaeg generate` | Create an agent key; the secret is printed exactly once |
| `uaeg keys list` | List keys: ID, name, prefix, status, permissions, created, last used |
| `uaeg keys revoke <KEY_ID>` | Revoke a key (immediate) and terminate its live sessions/jobs; `--keep-processes` opts out |
| `uaeg keys rotate <KEY_ID>` | Issue a replacement secret for a key |
| `uaeg jobs list` / `status` / `output` / `cancel` | Inspect and control background jobs (cancel = SIGTERM/SIGKILL the process group) |
| `uaeg sessions list` / `kill` | Inspect recorded sessions and terminate live ones (SIGHUP/SIGKILL) |
| `uaeg status` | Service state, health check, port listeners, counts |
| `uaeg doctor` | Full diagnostics: config, data, DB (incl. integrity check), service, ports, TLS (incl. SAN), exec user |
| `uaeg doctor --json` | Machine-readable diagnostics (`uaeg.doctor/v1` schema) for automation |
| `uaeg update [--check\|--dry-run] [--version V] [--yes]` | Verified safe upgrade through the trusted release chain (signed manifest, verified updater, auto-rollback) |
| `uaeg repair [--dry-run]` | Verified re-installation of the current version, preserving data and configuration |
| `uaeg rollback [--backup ID]` | List recovery points; restore one with explicit confirmation |
| `uaeg service start\|stop\|restart\|status\|enable\|disable` | Init-system aware service management (systemd and OpenRC) |
| `uaeg db backup` / `check` | Consistent database snapshots and integrity checks |
| `uaeg config show` / `get` / `set` | Read and change configuration |
| `uaeg version` | Print the version |

Every command documents its full contract (purpose, arguments, defaults, side effects,
permissions, exit codes, examples) through `uaeg <command> --help`; the shared exit-code
table is documented in `uaeg --help` and [docs/USAGE.md](docs/USAGE.md).

## Platform compatibility

UAEG works with any hosted platform that lets you add an **external MCP server over
Streamable HTTP** and pass the agent key as the credential. The canonical
presentation is a custom `Authorization: Bearer <key>` header; since the
2026-12-16 key-acceptance fix the same valid key is ALSO accepted in the other
standard credential forms hosted clients actually send — the raw token in
`Authorization`, a doubled `Bearer Bearer <key>`, `X-API-Key`/`API-Key` headers,
HTTP Basic with the key as username (which is what `https://<key>@host/mcp`
userinfo becomes), and `?key=`/`?api_key=`/`?token=` query parameters (see
[docs/USAGE.md](docs/USAGE.md) and the
[fix report](report/KEY_ACCEPTANCE_FIX_2026-12-16.md)). The platform
must be able to reach a URL with an explicit port (`https://host:3902/mcp`) and trust the
server certificate.

Platforms that cannot add external MCP servers at all — stdio-only clients, locked integration
catalogs, clients that cannot pass any credential — are **unsupported**, and UAEG does not
claim compatibility with them (FR-006).

A platform's built-in terminal or filesystem tools are **not redirected to the VPS**; they
keep running on the platform. The agent must explicitly call UAEG tools for VPS operations.

## Documentation

| Document | Contents |
|----------|----------|
| [docs/INSTALL.md](docs/INSTALL.md) | Prerequisites per OS family, installer flags and examples, verified one-line install, upgrade, uninstall, firewall notes |
| [docs/OS_SUPPORT.md](docs/OS_SUPPORT.md) | Supported OS matrix (Debian/RHEL/Alpine), auto-detection, package and service mapping, Windows preparation status |
| [docs/UPGRADE_CONTRACT.md](docs/UPGRADE_CONTRACT.md) | Binding safe-upgrade contract (clauses U-1..U-16): one command, auto-backup, verify, auto-rollback — enforced by the CI upgrade-contract suite (in Bahasa Indonesia) |
| [docs/USAGE.md](docs/USAGE.md) | CLI reference, lifecycle operations (`update`/`repair`/`rollback`/`service`), exit codes, connecting a hosted agent, all 13 MCP tools with worked examples, job lifecycle, PTY cursors, dashboard guide |
| [docs/TLS.md](docs/TLS.md) | Complete TLS tutorial: X.509 certificates, private keys, matching pairs, PEM, fullchain vs cert, SAN validation, DNS vs IP certificates, permissions, expiry and renewal, troubleshooting |
| [docs/CONFIGURATION.md](docs/CONFIGURATION.md) | Full config schema, TLS modes, env overrides, path layout, persistence |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Process model, request flows, execution subsystems, data model, design decisions |
| [docs/SECURITY.md](docs/SECURITY.md) | Threat model, key handling, TLS guidance, hardening, recovery prerequisites |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | Symptom-to-fix tables, `uaeg doctor` walkthrough, documented recovery procedure |
| [docs/LIMITATIONS.md](docs/LIMITATIONS.md) | Honest list of known limitations and out-of-scope items |
| [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md) | AT-01..AT-19 acceptance runbook for a real VPS |
| [docs/PRD.md](docs/PRD.md) | Product requirements (authoritative spec) |
| [docs/PRODUCTION_DEPLOYMENT.md](docs/PRODUCTION_DEPLOYMENT.md) | Production deployment guide: dedicated-VPS requirement, ports, TLS, firewall, dashboard exposure, post-install verification |
| [docs/OPERATIONS_RUNBOOK.md](docs/OPERATIONS_RUNBOOK.md) | Operator runbook: service lifecycle, health monitoring, key management, certificate renewal, storage and retention |
| [docs/SECURITY_OPERATIONS.md](docs/SECURITY_OPERATIONS.md) | Security regime: key lifecycle, dashboard credentials, anomaly monitoring, audit-trail integrity limits |
| [docs/BACKUP_AND_RESTORE.md](docs/BACKUP_AND_RESTORE.md) | Backup scope, online DB backups, provider snapshots, tested-restore requirement, RPO/RTO targets |
| [docs/DISASTER_RECOVERY.md](docs/DISASTER_RECOVERY.md) | Recovery scenarios with exact commands: VPS loss, DB corruption, failed upgrade, credential compromise |
| [docs/UPGRADE_AND_ROLLBACK.md](docs/UPGRADE_AND_ROLLBACK.md) | Operator upgrade guide: the verified chain, update/repair/rollback commands, preservation and verification guarantees |
| [docs/MONITORING_AND_ALERTING.md](docs/MONITORING_AND_ALERTING.md) | Observability: health endpoints, doctor diagnostics, log inventory, alert recommendations, log forwarding |
| [docs/CAPACITY_PLANNING.md](docs/CAPACITY_PLANNING.md) | Resource model, storage growth, concurrency limits and their config keys, pressure symptoms |
| [docs/INCIDENT_RESPONSE.md](docs/INCIDENT_RESPONSE.md) | Incident playbooks with exact commands, severity classification, escalation template |
| [docs/PRODUCTION_ACCEPTANCE.md](docs/PRODUCTION_ACCEPTANCE.md) | Production acceptance checklist: gates, commands, pass criteria, sign-off table |

## Security and limitations

UAEG is deliberately a power tool with a thin safety story: authenticated agents get root
and soft restrictions are advisory. Since the 2026-12-13 audit, every non-loopback
dashboard bind requires a password (`sudo uaeg pass`) or the explicit, discouraged
`dashboard.allow_lan_no_password` opt-out — the service refuses to start otherwise.
Before deploying, read [docs/SECURITY.md](docs/SECURITY.md) (threat model and hardening)
and [docs/LIMITATIONS.md](docs/LIMITATIONS.md) (known limitations, out of scope).

## License

MIT — see [LICENSE](LICENSE). UAEG v1.0.0: every suite green and production-live-verified — but it still grants full root execution with no sandbox; treat it accordingly.
