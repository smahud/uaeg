# SECURITY ASSESSMENT — UAEG (enterprise re-audit, round 2)

| Field | Value |
|---|---|
| Date | 2026-12-13 (UTC) |
| Repository / commit | https://github.com/smahud/uaeg — remediation state `32a33fd` + reports commit |
| Reviewers | Internal engineering security review (four-depth code review + runtime probes + full security-suite execution). **This is NOT independent penetration testing** — see `PENETRATION_TEST_RESULTS.md` (BLOCKED). |
| Result | No P0/P1 findings remain. 26 findings fixed with regression tests this round; 3 documented/accepted residuals. |

## 1. Verification performed

- Full security suites executed: `test_dashboard_auth.py` (28), `test_unit_server_hardening.py`, `test_unit_security_redaction.py`, `test_unit_containment.py`, `test_unit_regression_hardening_20261213.py` + `…20261213b.py`, e2e dashboard-auth + hardening suites — all green.
- New negative tests added this round: **auth fails closed (401) on DB failure**; 10 bearer-parsing edge cases; security-header assertions on login/whoami/key-create/unauthorized responses; cross-key no-oracle assertions; containment identity-proof matrix (matching/recycled/missing/cross-boot stamps); startup quick_check gate (healthy passes, corrupt rejected).
- Static: no `shell=True`/`os.system`/string-built commands anywhere (grep-verified); no CORS headers; no stack traces in error paths; no `-k`/`--insecure` downloads outside loopback probes.

## 2. Control evidence summary (verified in code)

### Authentication (agent keys)
- 256-bit CSPRNG secrets (`security.py:47-49`); **only SHA-256 verifiers at rest** (`security.py:62-64`, schema `db.py:51`); list paths never select verifiers.
- Per-request verification → revocation/rotation immediate, even for live sessions (`auth.py:73-136`); e2e-verified 401 after revoke.
- **DB failure during auth fails closed** — `auth.py:112-118` → 401 (regression-tested this round; the single most important missing negative test from the discovery phase).
- Duplicate Authorization headers rejected (400); Bearer parsing edge cases locked by parametrized tests (case-insensitive scheme, tab not a separator, empty token, wrong scheme).

### Dashboard
- scrypt N=32768 password hashing, salted, constant-time verify, atomic 0600 write; password never persisted/logged.
- Sessions: 256-bit server-side tokens; idle + absolute expiry on every lookup; generation binding (password change invalidates all sessions — tested); fail-closed on password-file deletion/corruption.
- CSRF: token + constant-time compare + Origin on all unsafe methods (incl. login); `Origin: null` blocked.
- Brute force: per-IP 5 fails/15 min lockout with Retry-After (no XFF spoofing).
- **NEW (E-16): every response carries `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, CSP `frame-ancestors 'none'`, `Referrer-Policy: no-referrer`, and `Cache-Control: no-store`** — the CSRF token (`/api/whoami`) and freshly minted key secrets (create/rotate) can no longer persist in any cache.

### Network/API
- Plain HTTP only via `UAEG_DEV_INSECURE_HTTP=1` **and** both binds loopback — non-loopback refused at startup (tested).
- Public dashboard requires explicit `allow_public` + dashboard TLS + actual password at serve time (fail-closed; e2e-tested).
- MCP body limit 8 MiB applied **before** auth (declared + streamed/chunked).
- No CORS; error responses leak no internals; `/healthz` carries only status/service/version/uptime.

### Privileged execution & isolation
- argv-list execution; command text reaches `bash -c` as a single argument by design (documented accepted surface).
- Job/PTY ownership per key on every tool; **cross-key errors unified with unknown-id errors (E-31a)** — no existence oracle.
- PID identity: (boot_id, pid, /proc starttime) proven before any signal — in-server AND (new, E-15) the CLI containment path with session stamping; unprovable pids never signalled (tested matrix).
- Revocation containment terminates the key's jobs + PTYs (in-server and CLI paths, both tested).
- Output bounding: 1 MiB sync caps; 64 MiB/stream job caps enforced at write time in the shim; 256 KiB PTY ring; 1 MiB input backlog cap pre-mutation; `.truncated` markers surfaced.
- **NEW (E-25): abandoned PTY sessions swept after `exec.session_idle_timeout_s` (default 24 h)** — 16 idle shells can no longer exhaust the session pool for every key.

### Secret redaction (persistence choke points)
Command text, audit `meta.command`/`output_preview`, journal lines and dashboard previews all pass `security.redact_secrets`; `uaeg_*` key shape masked; private keys/auth headers never logged (grep + suite verified).

## 3. Findings disposition (this round)

See `ENTERPRISE_FINDINGS_REGISTER.md` E-16, E-31 for the fixed items; the security-relevant P3 set retained as documented residuals:

| Residual | Why accepted | Backlog |
|---|---|---|
| Legacy no-password dashboard on non-wildcard private (LAN) binds | Backward compatibility; loud startup warning; public binds fail closed | Post-deprecation-window hard refusal |
| Login throttle keyed to socket peer (reverse-proxy collapse) | No spoofable XFF by design; deployment guidance documented | Optional `dashboard.trust_proxy_headers` opt-in |
| Chunked-body cap only inside body-reading endpoints for two non-reading POST routes | uvicorn stops reading when the app doesn't consume; impact negligible | Count bytes in middleware receive wrapper |
| Numeric innerHTML interpolations in dashboard UI (DB-written ints) | No injection path found; strings already escaped | Wrap in esc() for consistency |
| `/` discloses MCP endpoint (host:port) | Recon-only; `/healthz` is minimal | — |

## 4. Security regression suite coverage (post-round)

Covered: auth bypass, key revocation/rotation, invalid credentials, dashboard access control, CSRF, session expiry + invalidation, request flooding, oversized bodies (declared + chunked), TLS enforcement, DB errors (auth + startup), process identity mismatch, PID reuse, cross-key job/PTY access (incl. message unification), secret leakage (logs/JSON/redaction), resource exhaustion (job/session caps, output caps, idle sweep), containment identity proofs.

## 5. Conclusion

The authentication, session, CSRF, network-exposure and privileged-execution layers implement fail-closed behavior consistently; the round-2 fixes closed the last P1/P2 gaps (containment identity proofs, security headers, OpenRC verification honesty) with regression tests. Remaining residuals are documented and accepted at P3. **Independent penetration testing remains outstanding (BLOCKED)** and is a mandatory gate for ENTERPRISE PRODUCTION READY status — see `PRODUCTION_READINESS_DECISION.md`.
