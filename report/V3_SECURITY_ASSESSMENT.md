# V3 SECURITY ASSESSMENT — UAEG

| Field | Value |
|---|---|
| Date | 2026-12-13 (UTC) — supersedes SECURITY_ASSESSMENT.md (enterprise round) |
| Version assessed | v1.1.0 candidate (`c588f3f`/`c57a8eb`/`90d6d73`) |
| Method | full-code review (4 parallel audit tracks + lead verification), control-by-control; runtime verification via the test suites; NO independent adversarial testing (see V3_PENETRATION_TEST_RESULTS.md — BLOCKED) |
| Result | **No unresolved Critical/High findings.** 5 P3 residuals + 4 carried-over P3s, all documented in [V3_FINAL_FINDINGS_REGISTER.md](V3_FINAL_FINDINGS_REGISTER.md) |

## 1. Authentication & authorization

| Area | Finding (this round) | Status |
|---|---|---|
| Bearer auth | SHA-256 verifier lookup; per-request re-resolution; fail-closed on DB error; duplicate-header rejection; uniform 401s (no cross-key oracle — re-verified) | sound |
| Key lifecycle | CSPRNG 256-bit; secret printed exactly once; revocation sets status (rows never deleted — N8 relies on this, verified); rotation is non-destructive | sound |
| Revocation containment | PTY sessions + background jobs + **in-flight sync execs (new, N4)**, all with (boot_id, pid_start) identity proof; job-spawn TOCTOU closed (N8) | sound (E-27 millisecond window documented) |
| Dashboard auth | scrypt N=32768/r=8/p=1, 16-byte salt, `hmac.compare_digest`; sessions 256-bit CSPRNG, generation-bound, idle+absolute expiry; CSRF constant-time + Origin on every unsafe method; `Secure/HttpOnly/SameSite=lax` cookies | sound |
| Dashboard exposure | **F1 FIXED**: non-loopback binds require a password (or explicit, warned opt-out); wildcard additionally requires allow_public + TLS + password; CIDR allowlist fail-closed on parse errors | sound |
| Login brute force | per-IP window + lockout; **IPv6 /64 aggregation (F2)** | sound |

## 2. Request handling & web surface

- Body caps: MCP 8 MiB, dashboard 1 MiB, login 64 KiB — enforced on
  chunked bodies pre-auth (re-verified).
- Security headers on EVERY dashboard response including the CIDR 403
  (F4 fix); CSP remains `script-src 'unsafe-inline'` (F6, deferred — all
  14 innerHTML sinks escape-verified this round: strings via `esc()`,
  raw injection only numerics/literal enums).
- Middleware order verified: CIDR (outermost) → headers → auth → routes.
- XSS surface re-audited in `dashboard_ui.py`: no unescaped
  agent-controlled string reaches a sink.
- Error responses: no stack traces or internals leak (re-verified).

## 3. TLS

- Mandatory TLS on the public MCP listener; the dev plain-HTTP hatch
  refuses non-loopback binds at startup.
- Cert/key correspondence validated twice (openssl pubkey match +
  live startup probe); typed SANs incl. IPv6; expiry fail-closed at
  startup; hourly re-check with `runtime.active_cert_path`.
- Self-signed: SANs for host+localhost+127.0.0.1+::1; RSA-3072 now (F7);
  loud fingerprint logging; renewal window rotation.
- Residual (documented): self-signed trust relies on client-side
  fingerprint pinning; plain-HTTP LAN dashboard binds carry session
  cookies in cleartext (operator choice, warned).

## 4. Process execution & containment

- Root-by-design boundary: documented, unchangeable without a product
  redesign; the single-tenant VPS profile is the only supported one.
- Job shim: reserved env vars; bounded output with truncation markers;
  exit files; (boot_id, pid_start) stamps; strict identity proofs
  before signals (jobs, CLI containment, PTY — N7, sync execs — N4).
- **N1 fixed**: cancelled sync execs are killed and audited.
- **N2 fixed**: idle-session sweep actually sweeps now (dead clock fixed
  + child output no longer refreshes the metric).
- **N3 fixed**: PTY fork/arm failures leak nothing and orphan nothing.

## 5. Data protection at rest

- Keys: SHA-256 verifiers only, never plaintext.
- DB + WAL + SHM 0600 (verified under restrictive umask); config 0600
  **before** publication (F3); job dirs 0700; TLS keys 0600; dashboard
  password file 0600-atomic with fail-closed runtime deletion handling.
- Backup copies of the key DB: 0700 dirs, completeness markers,
  markerless restores refused.
- Secret redaction: high-confidence shapes masked at every persistence
  choke point (re-verified); job OUTPUT files unredacted by documented
  design.

## 6. Supply chain

- Direct deps exactly pinned; pip-audit **clean** (2026-12-13,
  `report/evidence/final-20261213/pip_audit.txt`).
- Full-closure CycloneDX 1.5 SBOM (35 components, 33 libraries, graph,
  hashes) — validated this round; pinned inside the signed manifest.
- All actions SHA-pinned; test containers digest-pinned; **artifact
  attestations added** (A6) — locked by 8 workflow-contract tests.
- The updater's latent `eval()` removed (N-11) — shape-validated with
  injection attempts resolving to empty.

## 7. Residual risks (documented, accepted/deferred — all P3)

1. F6 CSP `unsafe-inline` (defense rests on escape discipline).
2. E-27 revocation auth-to-exec millisecond window.
3. E-28 global (not per-key) job/session budgets (any key is root
   anyway).
4. Plain-HTTP LAN dashboard option (documented operator choice).
5. N-14/N-15/N-17 shell P3s (cosmetic/edge-path).
6. E-21 keyring deprecation window = publisher process obligation.
7. Unthrottled MCP request rate (single-operator trust model).

## 8. Independent verification status

**BLOCKED.** Internal review cannot substitute for the independent
penetration test (mandate §3.4 / Gate G4). The engagement package is
complete: scope (13 categories), rules of engagement, deliverables
requirements, and — new this round — the written authorization template
([PENETRATION_TEST_AUTHORIZATION_TEMPLATE.md](PENETRATION_TEST_AUTHORIZATION_TEMPLATE.md)).
Until a qualified independent tester executes it against a disposable
staging host and clears all Critical/High findings, the security gate
remains PARTIAL. See [V3_PENETRATION_TEST_RESULTS.md](V3_PENETRATION_TEST_RESULTS.md).
