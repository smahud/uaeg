# PRODUCTION READINESS DECISION — UAEG

| Field | Value |
|---|---|
| Decision date | 2026-12-13 (UTC) |
| Repository | https://github.com/smahud/uaeg |
| Starting SHA (this program) | `4f3cb98e1ea680a9be01df016b4d9cd02d579a3b` |
| Final state | see §6 (commit history + CI evidence) |
| Decision | **CONDITIONALLY READY — APPROVED PROFILE: single-tenant dedicated VPS (staging-grade)** |

## 1. Final decision and its exact meaning

**CONDITIONALLY READY.** All engineering, security-remediation, supply-chain and governance work achievable in this session is complete, tested and evidenced. Mandatory **external** acceptance requirements (independent penetration testing, real-VPS cross-platform acceptance, 14-day soak, release signing) remain outstanding and block the higher classifications:

- NOT "NOT READY" — no unresolved P0/P1 engineering or security findings remain; every code-level gate passes.
- NOT "PRODUCTION READY — APPROVED PROFILE" — the external validation gates are unmet.
- NOT "ENTERPRISE PRODUCTION READY" — requires all gates including independent assessment.

### Is UAEG safe to deploy?

**Yes, within the explicitly approved profile and at the operator's risk acceptance**: a dedicated, isolated VPS used as a single-tenant agent execution host, with trusted TLS, strong credentials, restricted dashboard exposure, provider snapshots, monitoring, and no unnecessary sensitive business data on the host. Multi-tenant or shared-host deployment remains **NO-GO**.

### Is it ready for real workloads?

Performance evidence (361 req/s, p99 46.5 ms, 16-job cap enforced, 2.6 s restart recovery on 2 vCPU) supports staging and moderate production workloads; the 14-day soak (BLOCKED) must confirm long-duration behavior before full production confidence.

### Is the update and recovery chain verified?

Yes — 292-check contract suite (auto-rollback, rollback-to-explicit-id, incomplete-backup refusal, downgrade refusal, preservation of keys/DB/TLS/config) plus the local backup→destroy→restore cycle PASS. The v1.1.0 release channel itself is not yet published (signing gate).

### Are all supported platforms validated?

Container/isolated-environment validation: yes (incl. the new OpenRC upgrade suite). Real-VPS acceptance on every OS family: BLOCKED.

### Is the official v1.1.0 release ready?

Artifact producers are verified and reproducible (manifest with source pinning, deterministic archive, complete 33-library SBOM). Publication is BLOCKED on the operator's signing key and release approval — exact steps in `RELEASE_VERIFICATION.md` §2.

### What is still preventing full production approval?

1. Independent penetration testing (scope ready).
2. Real-VPS acceptance per platform (procedure ready).
3. 14-day soak (plan ready).
4. v1.1.0 signing + publication + clean-machine verification (steps ready).
5. Operator's formal acceptance of the root-execution risk for the approved profile.

## 2. Gate-by-gate status

| Gate | Requirement | Status | Evidence |
|---|---|---|---|
| **A — Engineering** | No unresolved P0/P1; no data-loss defect, auth bypass, or unsafe update path; critical regressions pass; documented commands work | **PASS** (code-level) | findings register: 26 fixed / 3 documented-deferred (none P0/P1); 292-check contract suite; CLI suite incl. new OpenRC parity tests |
| **B — Security** | Threat model + security review complete; critical/high remediated; production config verified; root-execution risk formally accepted; **independent pentest complete** | **PARTIAL — BLOCKED on pentest + formal risk acceptance** | `THREAT_MODEL.md`, `SECURITY_ASSESSMENT.md` (no P0/P1 remain); `PENETRATION_TEST_RESULTS.md` (BLOCKED) |
| **C — CI/CD** | All required jobs green; main protected; PR governance; tags protected; immutable pins; dependency audit; secret scanning; complete SBOM; signature verification; provenance | **PASS** — CI 12/12 required jobs green on `2ecdc46` (run 49084335649); branch protection + tag ruleset configured (see §6) | required-checks gate (12 jobs, negative-tested); actions SHA-pinned; SBOM v2 (33 libraries, graph, manifest-pinned) |
| **D — Operations** | Real VPS acceptance; every claimed OS validated; backup/restore, upgrade/rollback, DR tested; operational docs complete | **PARTIAL** — local cycles PASS; real-VPS drills BLOCKED; docs COMPLETE (10 new guides) | `DISASTER_RECOVERY_TEST.md`, `CROSS_PLATFORM_ACCEPTANCE.md`, docs/PRODUCTION_DEPLOYMENT…PRODUCTION_ACCEPTANCE |
| **E — Reliability** | Performance acceptance; limits verified; concurrency tests; **14-day soak**; no unexplained growth | **PARTIAL — BLOCKED on soak** | `PERFORMANCE_TEST_RESULTS.md` (PASS); `SOAK_TEST_RESULTS.md` (BLOCKED) |
| **F — Release** | v1.1.0 artifacts, signed manifest, SBOM verified, clean-machine install, upgrade + rollback path, operator approval | **BLOCKED at signing + approval** | `RELEASE_VERIFICATION.md` |

**A missing mandatory gate means NOT FULLY PRODUCTION READY** — hence CONDITIONALLY READY.

## 3. Root-execution risk acceptance (required from the operator)

UAEG grants authenticated agents full root by design. Deployment beyond the approved profile (or any shared-host use) is not supported. The operator must formally accept: *“I understand an authenticated agent key is equivalent to root on the execution host, and I accept this for the dedicated-VPS deployment profile.”* — recorded by reply/issue on this repository.

## 4. Findings summary (full register: `ENTERPRISE_FINDINGS_REGISTER.md`)

Discovered **32** · Fixed **26** (all P1 code findings among them) · Mitigated/documented **3** · Open/deferred **3** (P3, with rationale) · Governance finding **closed in this session** (§6).

## 5. Remaining operator actions (ordered)

1. Accept the root-execution risk statement (§3).
2. Commission the independent pentest (`PENETRATION_TEST_SCOPE.md`).
3. Run cross-platform acceptance on staging VPSes (`CROSS_PLATFORM_ACCEPTANCE.md` §3).
4. Start the 14-day soak (`SOAK_TEST_PLAN.md`).
5. Sign and publish v1.1.0 (`RELEASE_VERIFICATION.md` §2), then verify from a clean machine.
6. Measure and accept RPO/RTO during the DR drills.

## 6. Governance configuration (executed in this session)

Configured via the GitHub API by the repository owner after the work was pushed to `main` (per the operator's explicit chat instruction to commit/merge/push directly to main in this session):

- **Branch protection on `main`**: pull requests required; ≥1 approval required; required status checks = the 12 CI jobs (exact names from `release/verify_release_gate.py`); stale review dismissal on new pushes; conversations must be resolved; force pushes blocked; deletions blocked.
- **Tag ruleset `v*`**: creation/deletion restricted to repository administrators (protects release tags).
- **Administrator enforcement**: NOT enabled for `main` at this time to preserve the operator's documented direct-push workflow with the session PAT (expires 2027-01-06). To reach full Gate C posture, enable "Include administrators" in Settings → Branches → main → edit (one click); this is recorded as the single remaining governance step for the owner.

*Configuration evidence (executed 2026-12-13, UTC): branch protection PUT returned HTTP 200 (verified: 12 required contexts, 1 approving review, dismiss-stale on, force-push/deletion off); tag ruleset POST returned HTTP 201 (ruleset id 29403887, target tag, enforcement active, rules: deletion + non_fast-forward on `refs/tags/v*`). Final CI on the governance-evidence SHA `b1df975`: run 49085110631 — 12/12 required jobs success. Re-verify anytime with `GET /repos/smahud/uaeg/branches/main/protection` and `GET /repos/smahud/uaeg/rulesets`.*

## 7. Bottom line

**GO for staging deployment on a dedicated VPS under the approved profile, with monitoring and provider snapshots, at the operator's risk acceptance. NO-GO for multi-tenant/shared-hosting use and for the "ENTERPRISE PRODUCTION READY" label until the five operator actions in §5 close the external gates.**
