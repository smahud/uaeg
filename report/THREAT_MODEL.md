# THREAT MODEL — UAEG

| Field | Value |
|---|---|
| Date | 2026-12-13 (UTC) |
| Repository | https://github.com/smahud/uaeg |
| Commit | remediation branch state at `32a33fd` + reports commit |
| Scope | UAEG 1.1.0 — MCP-over-HTTPS gateway granting authenticated agents full root execution on a dedicated Linux VPS |
| Method | STRIDE-per-trust-boundary over the reviewed implementation (evidence: `report/SECURITY_ASSESSMENT.md` code citations) |

## 1. System description

One server process, two TLS listeners: a **public MCP endpoint** (default :3902, bearer-key authenticated, JSON-RPC over streamable HTTP) and a **dashboard** (default :3903, private bind, password + session + CSRF). SQLite (WAL, 0600) stores key *verifiers*, job/session metadata and a redacted audit log. Commands execute as root via argv-list subprocesses, detached job shims (64 MiB/stream caps) and PTY sessions (bounded buffers). Updates flow through an Ed25519-signed manifest → hash-verified updater → full pre-mutation backup → staged install → zero-data-loss verification → automatic rollback.

## 2. Assets

| ID | Asset | Impact if lost/compromised |
|---|---|---|
| A1 | Agent bearer keys (`uaeg_*`, 256-bit) | Full root shell on the host |
| A2 | Dashboard operator session | A1 + key management (create/revoke, read logs/job output) |
| A3 | Dashboard password file (scrypt, 0600) | A2 |
| A4 | SQLite DB + job output (0600, 0700 dirs) | Key verifiers, audit evidence, output secrets |
| A5 | The host itself (root by design) | Total |
| A6 | TLS material + config | Impersonation, downgrade of controls |
| A7 | Release signing keys (publisher side) | Malicious "updates" to every deployment |

## 3. Actors and trust boundaries

```
Internet ──TB1──▶ MCP listener (TLS, bearer) ──▶ root execution ──TB4──▶ DB/journal (redaction)
LAN/Internet ──TB2──▶ Dashboard (bind policy + CIDR + password + CSRF/Origin + session)
Agent key A ──TB3──▶ Agent key B   (job/PTY ownership scoping)
Host boot ──TB5──▶ persisted jobs/sessions (boot_id + pid starttime identity proofs)
Publisher ──TB6──▶ operators (Ed25519 manifest → updater → staged source pinning)
```

- **Agent key holder** (partially trusted): entitled to root on the host *by design*; must NOT read other keys' jobs/sessions/outputs, must NOT reach the dashboard.
- **Network attacker** (untrusted): reaches TB1/TB2; goals: forge/steal a key, hijack an operator session, CSRF the operator, exhaust resources.
- **Malicious/compromised agent**: already root; residual goals: persist after revocation, access other agents' resources, exfiltrate secrets into operator-readable logs.
- **Dashboard operator** (trusted): key management and containment.
- **Local unprivileged user** (untrusted): must not read DB/WAL/job output (file permissions).

## 4. STRIDE analysis per boundary (with control evidence)

### TB1 — Internet → MCP listener
| Threat | Control (evidence) | Residual |
|---|---|---|
| Spoofing | 256-bit CSPRNG keys; SHA-256 verifiers at rest; constant-time compare; per-request verification (immediate revocation); duplicate Authorization headers rejected; **DB failure fails closed (401)** — tested | none known |
| Tampering | TLS ≥1.2 mandatory; plain HTTP only behind `UAEG_DEV_INSECURE_HTTP=1` + all-loopback guard (fail-closed startup) | dev escape hatch documented |
| Repudiation | redacted `exec_logs` audit trail (command + ≤4 KiB preview) | **local audit is NOT tamper-proof** (root agents can edit the DB) — external log forwarding is the stronger assurance; documented limitation |
| Information disclosure | `/healthz` exposes only status/service/version/uptime; error responses carry no stack traces or config; secrets never logged (redaction choke points at DB/journal/dashboard) | `/` discloses the MCP endpoint host:port (accepted, recon-only) |
| DoS | 8 MiB body cap **before auth** (declared + streamed); 16-job / 16-session caps; 1 MiB sync-output caps; per-stream 64 MiB job caps; hourly retention + row pruning | global (not per-key) budgets — accepted (a root agent has cheaper DoS paths); idle-PTY DoS closed by the 24 h idle sweep |

### TB2 — Network → Dashboard
| Threat | Control | Residual |
|---|---|---|
| Spoofing/brute force | scrypt (N=32768) password; 5 fails/15 min per-IP lockout with Retry-After; session tokens 256-bit server-side; idle+absolute expiry; generation binding (password change kills all sessions); fail-closed on password-file deletion/corruption | throttle keyed to socket peer — behind a reverse proxy all clients share one bucket (documented: direct exposure or trusted-proxy with real-IP required) |
| Tampering (CSRF) | per-session CSRF token (constant-time compare) + Origin check on all unsafe methods incl. login; `Origin: null` blocked; SameSite=Lax cookie | none known |
| Session hijacking | HttpOnly + Secure cookies; no-store on all responses (middleware, 2026-12-13); TLS mandatory for public binds | — |
| Clickjacking / sniffing | X-Frame-Options DENY + CSP `frame-ancestors 'none'`; nosniff; Referrer-Policy (2026-12-13 middleware) | — |
| Unauthorized access | public bind requires password AND dashboard TLS (fail-closed startup) | legacy no-password mode remains available on non-wildcard private binds (compat; loud startup warning; hardening backlog) |

### TB3 — Agent key A ↔ key B
Ownership enforced at the manager for every tool (`_gate`, `SessionManager.get`); **cross-key errors are indistinguishable from unknown-id errors** (no existence oracle, 2026-12-13); tested cross-key for status/output/wait/cancel/resize/close.

### TB4 — Root execution → persistence
Commands spawn via argv lists (no string-built shell commands); reserved internal env (`UAEG_JOB_OUTPUT_CAP`, `UAEG_SESSION_ID`) cannot be overridden by callers; output/PTY caps enforced before unbounded growth; truncation markers surfaced.

### TB5 — Restart/reboot → persisted process identities
(boot_id, pid, /proc starttime) triple proven before **any** signal — in-server since C3/R-05; **CLI containment path since the 2026-12-13 re-audit** (E-15) with session stamping; unprovable pids are never signalled; interrupted PTYs are SIGHUP'd by master-fd closure and reconciled `interrupted`.

### TB6 — Publisher → operators (supply chain)
Ed25519-signed manifest verified by an embedded 5-key keyring; versioned updater hash-pinned by the manifest; staged `install.sh`/`upgrade.sh` hash-pinned; **since the 2026-12-13 re-audit: the manifest pins the exact source commit (git_sha) and a deterministic source archive** — the updater verifies the staging clone's HEAD and fresh installs verify the archive hash (E-12/E-13); the SBOM hash is pinned inside the signed manifest; TOFU on the first download is documented with the one-time checksum sidecar; keyring deprecation policy documented. Residual: first-download TOFU (inherent to the curl-once model; mitigated by TLS + same-origin sidecar + published fingerprints).

## 5. Highest-risk property (explicit)

**An authenticated agent has full root on the host by design.** This is an architectural property, not a defect. Consequently:

- The supported production profile is a **dedicated, isolated VPS/VM** with no shared hosting and no unnecessary sensitive business data; network restrictions; trusted certificates; provider snapshots; explicit owner risk acceptance.
- Advisory "restricted" permission modes are NOT a sandbox and must not be described as one.
- **Multi-tenant or shared-host deployment remains NO-GO** absent real OS-level isolation, authorization boundaries and independent validation.
- Root-execution risk must be formally accepted by the system owner for the approved profile (see `PRODUCTION_READINESS_DECISION.md`).

## 6. Accepted residual risks (owner-visible)

| Risk | Rationale |
|---|---|
| Local audit trail is modifiable by a root agent | Inherent to single-host root architecture; external log forwarding recommended (documented in SECURITY_OPERATIONS.md) |
| Revocation TOCTOU (millisecond window, E-27) | Spawned job is unsteerable after revocation; full closure would require per-request serialization |
| Global concurrency budgets (E-28) | A root agent has cheaper DoS paths (`systemctl stop`); per-key quotas add no real security |
| Login throttle behind a reverse proxy | Direct exposure or trusted-proxy deployment documented |
| First-download TOFU | Inherent to the bootstrap model; checksum sidecar + fingerprint publication mitigate |

See also: `report/SECURITY_ASSESSMENT.md` (full control evidence), `docs/SECURITY.md`, `docs/LIMITATIONS.md`.
