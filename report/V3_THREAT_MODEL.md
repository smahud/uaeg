# V3 THREAT MODEL — UAEG

| Field | Value |
|---|---|
| Date | 2026-12-13 (UTC) — supersedes THREAT_MODEL.md (enterprise round) |
| Version under assessment | v1.1.0 candidate (remediation commits `c588f3f`/`c57a8eb`/`90d6d73` on `main`) |
| Companion | [V3_SECURITY_ASSESSMENT.md](V3_SECURITY_ASSESSMENT.md) · [V3_PENETRATION_TEST_RESULTS.md](V3_PENETRATION_TEST_RESULTS.md) |
| Status | INTERNAL review complete; INDEPENDENT verification BLOCKED (mandate Gate G4) |

## 1. System description (asset boundary)

UAEG is a single-tenant MCP-over-HTTPS gateway on a Linux VPS. Assets:

1. **The host itself (root)** — the primary asset. An authenticated agent
   key is, by design, equivalent to root on this host.
2. **Agent keys** (bearer secrets, `uaeg_…`, 256-bit) — grant asset 1.
3. **The dashboard operator API** — mints/revokes agent keys (= grants
   asset 1); password + session protected.
4. **The keys database** (SHA-256 verifiers only), TLS material, the
   dashboard password hash file, job output, audit logs.
5. **The release channel** — the signed manifest/SBOM/updater chain that
   future installs/upgrades trust.

## 2. Trust boundaries

- **Internet → MCP listener (TLS + bearer)**: any party that can reach
  port 3902. Authentication: bearer key, per-request, fail-closed on DB
  errors; revocation enforced per request and (since N4) on in-flight
  sync commands.
- **Network → dashboard listener**: password login (scrypt), CSRF +
  Origin checks, per-IP//64 throttle (F2), optional CIDR allowlist,
  non-loopback binds REQUIRE a password (F1 — previously the weakest
  boundary, now closed).
- **Agent → host**: THE major boundary. Authenticated agents receive
  **unrestricted root execution by design**. Advisory restricted paths
  are usage rules, NOT isolation. This is documented, deliberate, and
  the reason the only supported production profile is a **dedicated
  isolated single-operator VPS/VM**.
- **Repo → VPS (update chain)**: Ed25519-signed manifest pins the source
  commit + deterministic archive + SBOM hash; verification precedes any
  execution; TOCTOU-free (verified-on-disk bytes are the executed bytes);
  build provenance attestations bind published artifacts to the workflow
  (A6).
- **VPS → backups**: backups contain full key-DB copies; 0700 dirs,
  completeness markers, refuse-markerless restores.

## 3. Threat agents

1. **A compromised hosted-agent platform** (the agent key leaks) — full
   root on the execution host by design; blast radius = the whole host.
2. **Network attackers** (scanning, MITM, DoS) against the two listeners.
3. **Local privilege escalations** from the (root) service context.
4. **Supply-chain attackers** (PyPI, GitHub, tag/manifest tampering).
5. **Malicious/compromised agent commands** (the product's purpose —
   sandboxing is explicitly out of scope).

## 4. Threat catalog and controls (STRIDE-oriented)

| Threat | Vector | Control (current state) | Residual risk |
|---|---|---|---|
| Credential guessing/brute force (keys) | bearer brute force | 256-bit CSPRNG secrets; SHA-256 verifier lookup (no cross-key oracle); uniform 401s | negligible (offline brute force of 256-bit secret infeasible) |
| Key revocation escape | in-flight request / spawned process | per-request re-resolution; job spawn TOCTOU closed (N8); PTY+job+**in-flight sync** containment with (boot_id,pid_start) proof (N4/N7); millisecond auth-to-exec window remains (E-27, documented) | accepted (documented); window cannot steer already-running processes |
| Dashboard takeover | LAN bind without password | **F1 closed**: every non-loopback bind requires a password or explicit `allow_lan_no_password` opt-out (warned); wildcard binds additionally require allow_public+TLS+password | opt-out misuse is operator choice, loudly logged |
| Dashboard session attacks | XSS/CSRF/clickjacking/session theft | scrypt(N=32768) + CSPRNG tokens (256-bit) + generation-bound sessions with idle+absolute expiry; CSRF on every unsafe method + Origin check; security headers on EVERY response incl. CIDR 403 (F4); cookie Secure/HttpOnly/SameSite=lax | `unsafe-inline` CSP (F6, deferred: single-file SPA, all 14 sinks escape-verified); plain-HTTP LAN binds carry cookies in cleartext (documented posture) |
| Login brute force | password guessing | per-IP sliding window + lockout; **IPv6 /64 aggregation (F2)** | scrypt cost per attempt; global lockout DoS deliberately avoided |
| Transport attacks | TLS downgrade/MITM | TLS mandatory on the public MCP listener (dev escape hatch refuses non-loopback binds); cert/key correspondence + SAN (v4+v6) validated at startup; expiry re-checked hourly | self-signed mode relies on fingerprint pinning by the client platform (documented) |
| Supply-chain poisoning | malicious dependency/update | exact pins (`mcp==1.30.0`, `starlette==1.3.1`, `uvicorn==0.44.0`); pip-audit clean (2026-12-13); SHA-pinned actions; digest-pinned containers; Ed25519 manifest with source pinning; **artifact attestations (A6)** | transitive deps resolved at install time are pinned by the lockfile-free `==` strategy only for the direct set — SBOM records the full closure for review; independent verification of the full closure per-install remains a documented improvement path |
| Release-channel tampering | tag moves, swapped SBOM | manifest pins source.git_sha (updater verifies staging HEAD); SBOM hash pinned inside the signed manifest; tag ruleset admin-only; attestations bind digests | key custody (owner, offline); two-release deprecation window is a process obligation (E-21) |
| Availability | DoS, resource exhaustion | body caps (8 MiB MCP / 1 MiB dash / 64 KiB login, chunked-aware); job/session/output caps; per-stream truncation; rate of requests unthrottled (single-operator trust model) | no request rate limiting on MCP (accepted: the bearer key is the gate; any key holder is root anyway) |
| Data loss | DB corruption / failed upgrades | WAL + quick_check at startup (fail-closed); online backup API + verified restore cycle (PASS); completeness-marked backups; rename-aside restores; N-3 stop-verification before restore | operator backup discipline (RPO target 24 h — UNMEASURED until the DR drills run) |
| Audit evasion | cancelled requests | N1: cancelled sync execs are now killed AND audited (`interrupted` status) | none known |
| Process-identity abuse | pid recycling | strict (boot_id, pid_start) proofs before ANY signal in jobs, CLI containment, PTY (N7) and sync-exec containment (N4); unprovable ⇒ never signalled | none known |

## 5. The fundamental boundary (unchanged, restated per the mandate)

**An authenticated UAEG agent receives unrestricted root execution by
design.** Advisory path restrictions are NOT sandbox isolation. The
supported production profile is a dedicated, isolated, single-operator
VPS/VM. Multi-tenant or shared-host deployment is **NO-GO** without
genuine OS-level isolation plus authorization boundaries that are
implemented and independently verified — none exist in this product.

## 6. Threat-model changes this round

- F1 closed the "passwordless LAN dashboard" hole (previously: full
  operator API to any network neighbor).
- F2 closed IPv6 rotation around the login throttle.
- N4 closed the containment gap for in-flight synchronous commands.
- N8 closed the revocation TOCTOU for background job creation.
- A6 added build-provenance binding for release artifacts.
- N-11 removed the only `eval()` reachable from data in the root-running
  updater.
- N2 restored the idle-session sweep (dead clock) — resource-exhaustion
  posture now matches the documented design.

## 7. Verification status of this threat model

Internal: code-verified control-by-control (see V3_SECURITY_ASSESSMENT).
Independent adversarial verification: **BLOCKED** — the engagement
package (scope, RoE, authorization template) is ready; see
[V3_PENETRATION_TEST_RESULTS.md](V3_PENETRATION_TEST_RESULTS.md).
