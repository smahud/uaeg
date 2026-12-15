# V3 PRODUCTION GO / NO-GO — UAEG v1.1.0

| Field | Value |
|---|---|
| Decision date | 2026-12-13 (UTC); delivery/gate evidence updated 2026-12-15 (no decision change) |
| Candidate at decision time | `5d3728224024d52ecfe4deefe1dcbc21e959314e` (code state) + the final documentation commit; CI run 49111111823 — 12/12 required jobs success |
| Verified main state since (2026-12-15) | PR #3 MERGED at `a1a7df70473b4776bfeeeacae69ae69f5cbb6281` (the S1–S6 + F1–F7 closure series); post-merge CI run #60 (`49497530685`), 12/12 required jobs, API-verified; the 2026-12-15 residual harness closure (A1–A7) is delivered on top through the same PR flow — [FINAL_RESIDUAL_CLOSURE_2026-12-15.md](FINAL_RESIDUAL_CLOSURE_2026-12-15.md) |
| Approved deployment profile (only) | **dedicated, isolated, single-operator VPS/VM** |

## DECISION: **CONDITIONALLY READY — STAGING APPROVED**

**NO-GO for the official v1.1.0 production release and for production
deployment** until the external gates below close. Engineering is
complete and internally verified to the maximum extent possible without
external resources: all P1/P2 defects fixed with regression tests,
supply chain structurally hardened, CI 12/12 green on the exact
candidate SHA, branch protection complete with administrator
enforcement.

- NOT "NOT READY": no unresolved P0/P1/P2 engineering or code-level
  security finding exists; every internal gate passes.
- NOT "GO": the mandate forbids GO while independent penetration
  testing, real-VPS acceptance, the 14-day soak, release-signature
  verification and owner approval are missing — they are.

## Gate table (G1–G15)

| Gate | Requirement | Status | Evidence |
|---|---|---|---|
| G1 | Engineering defects closed | **PASS** | V3 register: 26 fixed (all P1/P2), 9 P3 residuals all documented with mitigation + review date |
| G2 | Full regression suite passes | **PASS** | 475 unit + 45 e2e + 56 + 13 + 291 contract at decision time (run 49111111823, 12/12); extended by the closure rounds to 642 tests locally on the 2026-12-15 tree, with the merged `main` verified by run #60 (12/12, API-verified) |
| G3 | Security assessment complete | **PASS (internal)** | V3_SECURITY_ASSESSMENT: no unresolved Critical/High; residuals P3-documented |
| G4 | Independent penetration test passed | **BLOCKED** | engagement package COMPLETE (scope + RoE + authorization template); no tester engaged — V3_PENETRATION_TEST_RESULTS |
| G5 | Supply chain and SBOM verified | **PASS** | pins exact; pip-audit clean; SBOM full closure validated; actions SHA-pinned; containers digest-pinned; N-11 eval removed |
| G6 | Signed release artifacts verified | **BLOCKED at signing** (unsigned candidate VERIFIED) | manifest pins candidate commit + archive + SBOM; signature requires the owner's Ed25519 key — V3_RELEASE_VERIFICATION §2 |
| G7 | Real VPS acceptance complete | **BLOCKED** | procedures ready; no real VPS in this environment — V3_PLATFORM_ACCEPTANCE |
| G8 | Performance SLO accepted | **PARTIAL** | fresh measurements recorded; proposed SLOs await formal owner acceptance — V3_PERFORMANCE_ACCEPTANCE §3 |
| G9 | Genuine 14-day soak passed | **NOT STARTED — BLOCKED** | driver SHIPPED and smoke-tested; no staging host — V3_SOAK_TEST_RESULTS |
| G10 | Disaster recovery verified | **BLOCKED (infra)** | local cycle PASS (reproducible script); VPS drills + measured RPO/RTO outstanding — V3_DISASTER_RECOVERY_RESULTS |
| G11 | Operations and monitoring accepted | **PASS** | docs verified against implementation; monitoring behaviors (TLS expiry re-check, retention sweeps, alerts guidance) present and tested |
| G12 | Branch protection and PR governance enforced | **PASS** | 12 strict checks, 1 approval + stale dismissal, no force-push/deletion, tag ruleset (`deletion` + `non_fast_forward` + `creation` since 2026-12-15, repository-admin bypass only), conversation resolution + admin enforcement enabled (live-verify via API; the G-2 delivery deadlock was resolved by the owner's merge of PR #3) |
| G13 | Exact-SHA release CI passed | **PASS** | run 49111111823 on `5d37282` (12/12) at decision time; since then: PR #3 merged at `a1a7df7` with the post-merge run #60 (12/12, API-verified 2026-12-15); the release workflow additionally enforces the authoritative-latest-run gate at tag time (unit-tested negative matrix) |
| G14 | Official release approved | **BLOCKED** | requires G6 signing + G4/G7/G9/G10 + explicit owner approval; no tag, no release created — V3_RELEASE_VERIFICATION |
| G15 | Owner production risk acceptance | **BLOCKED** | the root-execution risk statement (§3 below) must be formally accepted by the owner |

**No mandatory gate was skipped or silently waived.** Deferred items
are P3-only with documented impact, mitigation and review dates
(V3 register §B/§C).

## Is UAEG safe to deploy (staging)?

**Yes, within the approved profile and at the operator's risk
acceptance**: a dedicated, isolated VPS used as a single-tenant agent
execution host, with trusted TLS, a dashboard password on any
non-loopback bind, restricted dashboard exposure, provider snapshots
and monitoring — the same posture as the previous round's decision,
now with the F1/F2/N4 class closed. Multi-tenant / shared-host
deployment remains **NO-GO** (root-by-design; no OS-level isolation
exists).

## Owner actions to reach GO (ordered)

1. **Accept the risk statement** (G15): *"I understand an authenticated
   agent key is equivalent to root on the execution host, and I accept
   this for the dedicated-VPS deployment profile."*
2. **Commission the independent pentest** (G4): engage a qualified
   tester, sign [PENETRATION_TEST_AUTHORIZATION_TEMPLATE.md](PENETRATION_TEST_AUTHORIZATION_TEMPLATE.md),
   provision the PT host per [PENETRATION_TEST_SCOPE.md](PENETRATION_TEST_SCOPE.md).
   Zero unresolved Critical/High required.
3. **Run platform acceptance** (G7): one disposable VPS per platform
   (Debian 12/13, Ubuntu LTS, Rocky 9, Alpine 3.20), 20-step procedure
   per docs/ACCEPTANCE.md, incl. the v1.0.0 → v1.1.0 upgrade leg.
4. **Start the 14-day soak** (G9): `tests/soak_driver.py` on the
   staging VPS (plan: V3_SOAK_TEST_PLAN.md); evaluate on day 15.
5. **Run the infrastructure DR drills** (G10): total-loss, reboot,
   snapshot restore per docs/DISASTER_RECOVERY.md; measure RPO/RTO
   against the proposed 24 h / 1 h targets and accept them (G8
   completes the SLO acceptance too).
6. **Sign and publish v1.1.0** (G6/G14): exact procedure in
   [V3_RELEASE_VERIFICATION.md](V3_RELEASE_VERIFICATION.md) §2; verify
   from a clean machine; the release workflow enforces everything
   fail-closed.

## Bottom line

**CONDITIONALLY READY — STAGING APPROVED.** GO for staging deployment
on a dedicated VPS under the approved profile with monitoring and
provider snapshots, at the operator's risk acceptance. **NO-GO for the
official v1.1.0 release, for multi-tenant deployment, and for the
"production ready" label** until the six owner actions above close the
external gates — every one of them now has a ready procedure, harness
or template, and an exact evidence requirement.
