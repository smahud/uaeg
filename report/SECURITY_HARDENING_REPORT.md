# Security Hardening Report — 2026-12-13

Scope: the full 2026-12-13 comprehensive hardening program against
baseline HEAD `d9eeb22` (see [BUG_FIX_REGISTER.md](./BUG_FIX_REGISTER.md)
for the complete finding register).

## 1. Threat model (unchanged, restated for context)

UAEG deliberately grants **full root execution** to holders of a valid agent
key (PRD FR-010/FR-013). The security goal is therefore NOT to contain a
legitimate-keyed agent (impossible by design) but to:

1. make the **credentials** themselves hard to steal, brute-force or smuggle;
2. ensure **unauthenticated or unproven** parties can never reach execution;
3. keep the **transport** (bearer tokens, dashboard cookies) confidential and
   integrity-protected;
4. protect **operator data** (keys DB, TLS material, dashboard password) from
   loss during installation, upgrade and rollback;
5. keep the **distribution channel** (one-line installs, safe upgrades) tied
   to a signed manifest.

## 2. Attack surface (after this program)

| Surface | Before | After |
|---|---|---|
| MCP `/mcp` (public) | Bearer-only guard; duplicate Authorization collapsed; no body limit | + duplicate-header rejection (400), body cap 8 MiB pre-auth (413), auth fails closed on DB errors |
| MCP `/healthz`, `/` (public) | Static info | Unchanged (no secrets exposed) |
| Dashboard (private/public) | One endpoint (`POST /api/keys/{id}/permissions`) bypassed the body cap | Central capped reader everywhere; auth/CSRF/Origin/lockout unchanged (already strong) |
| Dev escape hatch (`UAEG_DEV_INSECURE_HTTP=1`) | Any bind, warning only | Loopback-only, fail-closed startup |
| Installer (root) | Prune could delete the data dir on nested layouts; rollback used partial backups; TLS material invalid for its host | Prune excludes operator dirs; marker-gated rename-aside rollback + disk preflight; typed-SAN certificates with validated reuse |
| Updater (root) | Staged scripts executed without pin verification; probe assumptions broke LAN installs | Staged `install.sh`/`upgrade.sh` sha256-verified against the signed manifest (when it covers the target release) |
| TLS | Self-signed certs could be SAN-less / stale | Single implementation (`uaeg.tlsutil`): typed SAN, atomic writes, validated reuse, loud rotation, expiry warnings |

## 3. Authentication & authorization

- Bearer authentication remains fail-closed per request (SHA-256 verifier
  lookup; only active keys resolve). **New:** a database error during key
  resolution now DENIES with 401 instead of raising (fail-closed, observable).
- **New:** more than one `Authorization` header on `/mcp` is rejected with
  400 — no reliance on stack-specific duplicate-header semantics.
- Key-scoped ownership (sessions/jobs invisible across keys) is unchanged and
  regression-tested since v0.3.4; the tool layer still fails CLOSED when the
  calling key cannot be resolved (never operator level).
- Dashboard: scrypt password file (0600, atomic writes, generation-bound
  server-side sessions, per-IP lockout, CSRF + Origin checks) — unchanged,
  now actually running in CI (H-18).

## 4. TLS

Single source of truth (`src/uaeg/tlsutil.py`) for self-signed provisioning,
shared by installer and runtime:

- **San never absent**: one correctly typed SAN per host (`DNS:` name,
  `IP:` for IPv4/IPv6 literals). Generation failure is an error — there is no
  certificate-without-SAN fallback path in the code anymore.
- **Reuse proven, not assumed**: parse + key/cert match + SAN covers
  `public_host` + ≥30-day validity, else loud rotation with fingerprint
  before/after in the log. Client trust changes are never silent.
- **Atomicity**: tmp-file generation + rename; a crash cannot split a pair.
- **Expiry observability**: startup warning for manual/certbot pairs within
  30 days of expiry; `uaeg doctor` continues to report subject/SAN/expiry.
- IPv6 literals are bracketed in every displayed URL (`https://[fd00::1]:3902/mcp`).

## 5. Process execution

- **PID identity before force**: a background job's pid is only trusted
  (reattached, signalled) when the stamped boot id AND the process start time
  (`/proc/<pid>/stat` field 22) both match. A recycled pid is never signalled
  — the honest statuses `interrupted`/`cancelled` are recorded instead.
- **Bounded artifacts**: per-stream job output cap (default 64 MiB, config
  `exec.max_job_output_bytes`) with on-disk truncation markers; startup
  retention of finished job dirs (14 days / newest 400; running jobs exempt).
- **No orphans**: a PTY session whose DB insert fails is fully unwound (child
  killed, fd closed, registry clean) — mirroring the existing job-shim rule.

## 6. Database

- 0600 DB + WAL/SHM sidecars, 0700 data dir, restrictive umask at connect —
  unchanged (C1) and now matched by the reference systemd unit (`UMask=0027`).
- **New:** `uaeg db backup` — consistent snapshots via the SQLite online
  backup API (safe while serving), 0600, atomic, integrity-verified before
  reporting success; restore procedure documented.

## 7. Dashboard

- All 19 routes use the shared capped JSON reader (the single uncapped
  endpoint was fixed).
- Legacy no-password mode remains loopback-private only (guard chain:
  config validation → serve-time password check → runtime fail-closed on
  password-file deletion) — unchanged.

## 8. Supply chain

- Release channel: Ed25519-signed manifest, 5-key public ring; signature
  verified before ANY bootstrap execution (unchanged), and the manifest's
  `install.sh`/`upgrade.sh` pins are now ALSO verified against the actually
  staged files by the updater (H-06) — closing the git-remote-trust gap.
- Fresh-install standalone source fetch still relies on GitHub TLS (P3,
  documented): extending the manifest to cover the source archive is a
  release-process change deferred with rationale (BUG_FIX_REGISTER.md).
- Release workflow: full keyring presence check + tagged commits must carry
  successful CI check-runs before publishing.
- CI gates: ShellCheck (all `.sh`), ruff (F/E9), pip-audit on the pinned
  runtime deps; `test_dashboard_auth.py` now runs in CI.
- No signing key material exists in the repository (verified: only
  `release/keys/*.pub.pem`).

## 9. Remaining security risks (post-program)

| Risk | Severity | Handling |
|---|---|---|
| Any valid key = full root (by design) | Inherent | Documented (README, SECURITY, LIMITATIONS); mitigation: dedicated VPS, per-agent keys, revocation containment |
| Agent can stop/destroy UAEG itself | Inherent (FR-020) | Provider snapshot + recovery runbook; revocation terminates the key's processes |
| Source archive outside the signed manifest | Medium | Deferred with rationale; digest sidecars exist for humans; future: sign the source tree hash |
| Key ring rotation without revocation | Medium | Operator-visible policy; documented |
| SQLite calls run synchronously on the event loop | Low | Accepted risk (bounded by RLock + WAL + sub-ms ops); documented; revisit for multi-tenant |
| Self-signed certs are untrusted by hosted platforms | By design | Fingerprint displayed; certbot/manual modes recommended |
