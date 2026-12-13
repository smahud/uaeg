# PENETRATION TEST SCOPE — UAEG

| Field | Value |
|---|---|
| Date prepared | 2026-12-13 (UTC) |
| Repository / version | https://github.com/smahud/uaeg — v1.1.0 remediation state |
| Status | **SCOPE PREPARED — EXECUTION BLOCKED** (no independent qualified tester engaged in this session; see PENETRATION_TEST_RESULTS.md) |
| Authorization | Testing must be authorized in writing by the system owner and executed ONLY against the dedicated disposable staging environment defined below. Non-destructive where marked; destructive techniques only against the PT-host clone. |

## 1. Rules of engagement

- **Target environment**: a freshly provisioned disposable VPS (staging), installed from the pinned release archive; NOT the production host, NOT third-party systems.
- **Evidence**: every finding must carry a reproduction (commands/HTTP traces), severity (CVSS-lite), and affected file/endpoint.
- **Retest**: critical/high findings must be fixed and retested before any GO decision.
- **Out of scope**: attacks against GitHub infrastructure, the publisher's signing environment, shared/production hosts, and any system other than the PT host.

## 2. Environment under test

| Component | Configuration |
|---|---|
| OS | Debian 12 (systemd) AND Alpine 3.20 (OpenRC) — both families must be tested |
| UAEG | fresh install from the release channel; default ports 3902/3903 |
| TLS | self-signed (default) + one run with manual CA-signed material |
| Keys | ≥2 agent keys created; one dashboard password set |
| Network | the PT host is internet-reachable on 3902 only; dashboard on a LAN bind |

## 3. Test categories and cases

### 3.1 External network exposure (TB1/TB2)
- Port/service scan; TLS version/cipher audit (expect ≥TLS 1.2); certificate chain validation; HSTS absence noted.
- Plain-HTTP reachability on public binds (expect refusal).
- Slowloris / connection-flood behavior on both listeners (bounded degradation expected, no crash).

### 3.2 TLS configuration
- `sslyze`/`testssl.sh` grade; renegotiation, compression, session tickets; certificate SAN vs host; expired/near-expiry behavior (startup fail-closed; hourly warnings); private-key-in-log inspection.

### 3.3 MCP authentication (TB1)
- Missing/malformed/duplicate Authorization headers; case/whitespace/tab edge cases (expect 400/401 per contract).
- Bearer brute force feasibility (verifier is SHA-256 of a 256-bit secret — expect infeasible; verify no oracle leaks key validity across keys).
- Revoked key: immediate 401 including on an open streamable-HTTP session; running jobs of the revoked key terminated.
- Session-id confusion: resume key B's `Mcp-Session-Id` with key A's bearer (expect no cross-key access).

### 3.4 API key lifecycle
- Verifier-only storage (DB inspection: no recoverable secret); rotation (old secret dead immediately); duplicate prefix collisions; per-key job/PTY isolation (probing ids must be indistinguishable from unknown).

### 3.5 Dashboard authentication (TB2)
- Password brute force (expect lockout + Retry-After); timing side channels (constant-time verify).
- Session token entropy/expiry/invalidation on password change; cookie flags (HttpOnly/Secure/SameSite).
- CSRF: unsafe methods without token/with foreign Origin (expect 403); `Origin: null`.
- Security headers on every response (nosniff/DENY/no-store/CSP frame-ancestors).
- Legacy no-password mode on a LAN bind (documented residual — verify the loud startup warning and that public binds refuse).

### 3.6 Authorization boundaries (TB3)
- Cross-key access on every tool (status/output/wait/cancel for jobs; output/input/resize/close for PTYs); operator-level dashboard visibility expected.

### 3.7 Session management (MCP + dashboard)
- Session fixation (client-chosen cookie/token must never authenticate); idle/absolute expiry; concurrent session limits.

### 3.8 Request validation & DoS
- Oversized declared + chunked bodies (>8 MiB expect 413 pre-auth); malformed JSON; header flooding; concurrent job/session pool exhaustion (expect bounded, actionable errors); output-cap enforcement (64 MiB/stream job, 1 MiB sync, 256 KiB PTY ring) with `.truncated` markers.

### 3.9 Privileged execution boundaries
- Verify the *documented* contract honestly: an authenticated key DOES get root (by design) — the PT validates there is no *unintended* escalation (e.g. pre-auth RCE, injection into the updater chain).
- Env-var override attempts (`UAEG_JOB_OUTPUT_CAP`, `UAEG_SESSION_ID`) — expect refusal.
- Command redaction: submit a command embedding a `uaeg_*` key; verify masked in DB/logs/dashboard.

### 3.10 Process ownership & database
- PID reuse / cross-boot identity (signal a recycled pid — expect no kill); job artifact path traversal via crafted job ids (expect unknown-id); DB file permissions (0600/0700); WAL sidecar permissions.

### 3.11 Installer integrity & update chain (TB6)
- Tampered manifest (signature must fail); moved tag (git_sha pin must fail); tampered archive (hash must fail); downgrade refusal (exit 5); interrupted upgrade (auto-rollback; `.backup-complete` markerless dirs never restorable); `--purge` confirmation enforcement.

### 3.12 Supply-chain trust
- Keyring substitution attempt; SBOM-vs-installed comparison (transitives present); pinned-action verification in workflows (immutable SHAs).

### 3.13 Information exposure
- Error responses (no stack traces/config); `/healthz` fields; `/` endpoint disclosure; log grep for secrets across all subsystems; dashboard JSON previews redacted.

## 4. Deliverables expected from the tester

1. Executive summary with GO/NO-GO input per category.
2. Findings register (severity, evidence, reproduction, fix recommendation).
3. Raw scan/tool output archives.
4. Retest confirmation for any critical/high finding after remediation.

## 5. Separation of assurance activities

| Activity | Provider | Status |
|---|---|---|
| Internal code review | This program | DONE (`SECURITY_ASSESSMENT.md`) |
| Automated security scanning (gitleaks, pip-audit, ShellCheck, ruff, CodeQL-equivalent static gates in CI) | CI | DONE (required jobs) |
| External independent penetration testing | Third party | **BLOCKED — must be commissioned by the operator** |
