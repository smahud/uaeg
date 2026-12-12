# Comprehensive Baseline Audit — 2026-12-13

> Phase 0 deliverable of the comprehensive engineering, security & long-term
> reliability hardening program. All findings were re-verified against HEAD
> `d9eeb22193a758730857b56c3c88919e435a6a05` (main, working tree clean at
> audit start). The fix program and its evidence are described in
> [COMPREHENSIVE_FINAL_AUDIT.md](./COMPREHENSIVE_FINAL_AUDIT.md); this document
> records the state BEFORE any change was made.

## 1. Repository inventory

| Component | Files | LOC | Notes |
|---|---|---|---|
| Runtime package (`src/uaeg/`) | 23 | 13,962 | incl. executor/ (jobs 643, pty 717, runner 193), dashboard 788, dashboard_ui 993, cli 814, dashauth 486, db 520, mcp_tools 542, server 412 |
| Shell (root-executed) | 4 | 4,124 | install.sh 1,933 / updater.sh 1,616 / upgrade.sh 451 / uninstall.sh 123 |
| Tests | 21 | ~5,000 | 246 pytest functions + 57 OS-support checks + 58 upgrade-contract T-blocks (~282 assertions) |
| CI workflows | 2 | — | ci.yml (4 jobs), release.yml |
| Release tooling | 2 | — | make_release.py, verify_release.py (Ed25519 manifests, 5-key ring) |
| Reports / docs | 132 | — | Full historical audit trail since v0.3.0 |

**Baseline test status:** all 246 pytest functions PASS; both shell suites PASS
(upgrade-contract rc=0, os-support rc=0). ShellCheck and ruff were NOT part of
the baseline CI (added by this program).

## 2. Architecture map (verified against code)

One process, two listeners (`uaeg serve`): public MCP (uvicorn + FastMCP
streamable HTTP, bearer-auth middleware on `/mcp`) and dashboard (Starlette,
password login + CSRF + optional CIDR allowlist). Shared `Runtime` holds
`Store` (SQLite, WAL, serialized through an RLock), `JobManager` (detached
shim processes with boot-id stamps, transient systemd scopes under systemd),
`SessionManager` (native PTYs with bounded ring buffers and reapers).
Installer (`install.sh`) is the single public entrypoint: install, verified
upgrade (Ed25519 manifest + auto-backup + verification + rollback), service
management; `updater.sh` implements the safe-upgrade contract v3.

## 3. Findings summary (pre-fix state)

Severity counts of the hardening program's findings: **P1: 5 · P2: 12 · P3: 12**
(full register with root causes and fixes: [BUG_FIX_REGISTER.md](./BUG_FIX_REGISTER.md)).

### P1 (critical — security/data-loss)

| ID | Area | Finding (verified at baseline) |
|---|---|---|
| H-01 | TLS | Installer self-signed generation emits `subjectAltName=DNS:<host>,IP:<host>` — invalid for every host type; the fallback second openssl invocation produces a certificate with **no SAN at all** (rejected by all modern clients). Runtime and installer carried **two diverging implementations** |
| H-02 | TLS | Self-signed pairs are reused without validation: host changes and expiry silently leave a non-matching certificate in place |
| H-03 | HTTP | `UAEG_DEV_INSECURE_HTTP=1` served plain HTTP on **non-loopback binds** with only a log warning — bearer tokens over plaintext to the network |
| H-04 | Auth | Duplicate `Authorization` headers were silently collapsed (last-wins) — request-smuggling ambiguity on `/mcp` |
| H-05 | Data loss | `install.sh --repair` stale-file prune deleted **live database/keys** when `--data-dir`/`--config-dir` lives under `--install-dir` (supported layout); the updater path survived only by accident (keys-identical check → rollback) |

### P2 (major — reliability/supply chain), condensed

| ID | Area | Finding |
|---|---|---|
| H-06 | Supply chain | Updater verified the updater-asset manifest but executed the staged `install.sh`/`upgrade.sh` **without comparing them to the signed pins** |
| H-07 | Updater | Post-upgrade dashboard probe hardcoded `127.0.0.1` → every LAN-bound dashboard install auto-rolled-back healthy upgrades |
| H-08 | Installer | `rm -rf live; mv backup` rollback could destroy the working tree using a **partial** backup (no completeness marker, no disk preflight) |
| H-09 | OpenRC | Generated init script lacked `supervisor="supervise-daemon"` → env vars (`UAEG_CONFIG`/`UAEG_DATA_DIR`) silently dropped on Alpine |
| H-10 | Updater | `restore_backup` restarted the service even when the **data restore failed** (documented "do not start" contradicted by code) |
| H-11 | Jobs | PID liveness alone trusted for reattach/cancel within the same boot (recycled pids could be signalled) |
| H-12 | Jobs | Background job stdout/stderr files grew **without bound**; no job-directory retention |
| H-13 | PTY | `shell_open` left an orphaned shell + registered session when the DB insert failed after fork |
| H-14 | CLI | `uaeg status`/`doctor` always called `systemctl` → bogus failure on OpenRC hosts |
| H-15 | IPv6 | Host:port formatting never bracketed IPv6 literals (URLs displayed/parsed malformed) |
| H-16 | Dashboard | `POST /api/keys/{id}/permissions` used uncapped `request.json()` (the one route bypassing the central body cap) |
| H-17 | MCP | No request-body limit on the MCP listener at all |
| H-18 | CI | `tests/test_dashboard_auth.py` (28 security-relevant tests) **never ran in CI** (name didn't match the unit glob) |

### P3 (minor)

Shell: `systemd/uaeg.service` reference copy missing `UMask=0027`; Debian package
list missing `iproute2`; installer summary URLs unbracketed for IPv6;
heredoc-interpolated paths break with whitespace; uninstall mixed-init/removal
gaps, no lock, renewal hook left behind; updater `--service-name` accepted but
never forwarded (spurious rollbacks); strict key-set equality rolled back
upgrades with in-window key creations; Python: `_service_state` string
assumptions; `dashboard_url` IPv6; doctor lacked a disk-space check; release
workflow asserted only 2 of 5 trusted keys and published tags with no CI
status gate.

## 4. What was already solid (not re-fixed)

Verified and intentionally preserved: fail-closed listener supervision
(a dying listener stops the whole service); key-scoped ownership on all MCP
tools with fail-closed identity resolution (F1, live audit 2026-11-10);
revocation containment (PTYs + jobs terminated on revoke); PTY non-blocking
master + input drain (B-1) and close-lock fd swap (B-7); job shim kill when
the DB insert fails (V-3) and zombie reap; boot-id job stamps (B-4);
dashboard auth chain (scrypt, generation-bound sessions, per-IP lockout,
CSRF + Origin checks, chunked-body 413 cap); secret redaction choke points;
signed-manifest Ed25519 verification with TOCTOU-free asset checks;
`restore_item` rename-aside; flock upgrade locking with parent→child
handoff; portable pure-bash version comparisons; ORIGINAL_ARGS re-exec
preservation; disk-space preflight in the updater (S10).

## 5. Baseline verification runs

| Suite | Result (baseline HEAD) |
|---|---|
| `pytest tests/` (all) | 246 passed, 0 failed |
| `tests/test_upgrade_contract.sh` | rc=0 (36 T-blocks) |
| `tests/test_os_support.sh` | rc=0 |
| `tests/test_e2e_installer_repair.py` (network) | 8 passed |

## 6. Compatibility matrix (documented target platforms)

| Platform | Init | Status at baseline | After this program |
|---|---|---|---|
| Debian 12/13, Ubuntu LTS | systemd | Supported | Supported (unchanged) |
| Rocky/RHEL family | systemd | Supported | Supported (iproute2 now explicit in Debian list; RHEL already listed) |
| Alpine 3.19+ | OpenRC | Supported, unit functionally broken for custom paths (H-09), CLI blind (H-14) | Fixed (supervisor line + init-aware CLI); unit-generation tested in `test_os_support.sh` |
| Windows | — | Preparation-only (unchanged) | Preparation-only |

Platform smoke-testing beyond the existing container suites (Alpine 3.20 /
Rocky 9 in CI) was **not executed** in this environment (no systemd/docker in
the sandbox); those jobs run in GitHub Actions.
