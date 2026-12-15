# FINAL ACCEPTANCE REGISTER — UAEG v1.1.0

| Field | Value |
|---|---|
| Register date | 2026-12-14 (UTC) |
| Registers the acceptance table of the closure mandate (section 16) | every row uses one of PASS / FAIL / BLOCKED / NOT APPLICABLE / UNVERIFIED |
| Evidence pointers | auditable files/commands in every row; nothing is marked PASS without executable or API-verified evidence |

| # | Requirement | Acceptance | Evidence |
|---|---|---|---|
| 1 | Original product objective preserved | **PASS** | simplest practical MCP↔Linux bridge; no feature added this round — delta is the soak harness, CI wiring, docs and reports (FINAL_CHANGE_SUMMARY.md); PRD §16 exclusions intact; dependency list unchanged |
| 2 | Architecture: no unnecessary expansion | **PASS** | still one process, two listeners, one SQLite store, one CLI, one service; runtime deps exactly `mcp==1.30.0`, `starlette==1.3.1`, `uvicorn==0.44.0` (pyproject.toml); no new runtime dependencies (httpx is test-only, already a dev dep) |
| 3 | P0/P1/P2 findings: zero unresolved | **BLOCKED** for release, **zero unresolved code findings** — 503→577 unit + 46 e2e (2026-12-14 rounds) + the 2026-12-15 residual harness closure (A1–A7, 26 more tests; full suite 642 green locally); remote CI green on the merged main HEAD (run #60, 12/12, API-verified). Governance findings CLOSED 2026-12-15: G-1 (tag-creation rule applied via the Rulesets API) and G-2 (resolved by the owner's merge of PR #3); see FINAL_PRODUCTION_AUDIT.md §3/§3a |
| 4 | Regression suite passes | **PASS** | 642 tests locally on the 2026-12-15 tree (503+113 unit/e2e across the 12-14 rounds plus the 26 residual-closure tests + the prior suites); 291/291 upgrade-contract, 56/56 os-support, 13/13 OpenRC; ruff, ShellCheck, pre-commit, pip-audit clean |
| 5 | Latest exact-SHA CI: all required jobs pass | **PASS** on the merged main HEAD | closure baseline `430baa8`: run 49111793606, all 12 required contexts, API-verified. PR #3 was MERGED 2026-12-15 (merge commit `a1a7df70473b4776bfeeeacae69ae69f5cbb6281`); the post-merge run on `main` is run #60 (`49497530685`) — completed/success, 12/12, API-verified 2026-12-15. The 2026-12-15 residual closure series is delivered through the same PR flow and its runs are recorded in [FINAL_RESIDUAL_CLOSURE_2026-12-15.md](FINAL_RESIDUAL_CLOSURE_2026-12-15.md) §4; the release gate re-verifies the exact tagged SHA fail-closed |
| 6 | Authentication verified | **PASS** | bearer auth ahead of MCP protocol handling; invalid/revoked keys rejected per request; verifier-only storage; rotation continuity — locked by test_unit_server_hardening, test_dashboard_auth, test_e2e_smoke/dashboard_auth/hardening suites (all green) |
| 7 | Root execution verified | **PASS** | root context is the documented product posture (SECURITY.md, LIMITATIONS.md §1); N1 cancellation containment, N4 sync-exec containment and N8 TOCTOU unwind locked by test_unit_regression_final_20261213.py (23/23 green); the real-VPS `whoami`/package legs are part of row 15 |
| 8 | PTY verified | **PASS** | N2/N3/N7 + the new S5/S6 harness behavior: test_unit_regression_final, test_unit_executor, test_e2e_smoke, test_e2e_soak_driver (real server) — all green |
| 9 | Background jobs verified | **PASS** | lifecycle, caps, retention, reconciliation, key-scoped access: test_unit_executor, test_unit_regression_v042/110 suites, contract suite T-family — green |
| 10 | Dashboard security verified | **PASS** | F1 non-loopback password gate, F2 IPv6 /64 throttling, CSRF/Origin, headers, CIDR 403 (F4): test_dashboard_auth (28 tests), test_e2e_dashboard_auth, test_e2e_hardening — green |
| 11 | Installer verified | **PASS** | 2476-line install.sh: shellcheck clean; installer smoke + CLI contract in CI; N-1..N-18 fixes locked by the 291-check contract suite |
| 12 | Upgrade verified | **PASS** (CI-class evidence) | 291/291 upgrade-contract suite including the v0.x→v1.1.0 matrix (T-56); smoke requires the NEW instance's healthz version (N-1). The REAL v1.0.0→v1.1.0 leg on a VPS is row 15 — not claimed here |
| 13 | Rollback verified | **PASS** (CI-class evidence) | contract suite rollback legs incl. stop-verification (N-3); same caveat as row 12 |
| 14 | Backup and restore verified | **PASS** (code/contract level) | `uaeg db backup` consistency, restore integrity, purge scope: unit + contract suites green; measured real-host recovery time is row 15 |
| 15 | Real Debian 13 VPS accepted | **BLOCKED** | no real VPS in this execution environment; per the mandate, container tests never substitute for real-VPS evidence. Procedure ready: docs/ACCEPTANCE.md (AT-01..AT-19), V3_PLATFORM_ACCEPTANCE.md, VPS_DEPLOYMENT_RUNBOOK.md; owner provisions the disposable host (OWNER_ACTION_LIST.md #3) |
| 16 | Documentation synchronized | **PASS** | this round: PRD (FR-015/FR-018 status notes), ARCHITECTURE (pins, F1 wording), SECURITY/LIMITATIONS consistent, CONFIGURATION (two missing keys), OS_SUPPORT (evidence levels), README (auth wording), V3_SOAK_TEST_PLAN/RESULTS (harness revision) — FINAL_CHANGE_SUMMARY.md lists every change |
| 17 | Release signature valid | **BLOCKED** | the Ed25519 private key belongs exclusively to the owner; never requested, never in the repository. Exact signing procedure: FINAL_RELEASE_VERIFICATION.md §3 |
| 18 | Release artifacts integrity verified | **BLOCKED** (produced at signing time) | the unsigned candidate dry-run at the V3 candidate verified all pins/hashes/interfaces (report/evidence/final-20261213/release_candidate_dryrun.txt); artifacts for the FINAL candidate are generated and re-verified during the owner's signing run (make_release pins `git rev-parse HEAD`), then the release workflow re-verifies signature, hashes, SBOM, source archive and attestations fail-closed before publishing |
| 19 | Owner risk acceptance recorded | **BLOCKED** | the root-execution risk statement (V3_PRODUCTION_GO_NO_GO.md §G15) awaits the owner's formal acceptance |
| 20 | Release approval explicitly granted | **BLOCKED** | no tag, no release, no manifest was created by this session; approval is the owner's final action after the gates close |

**Rows 3, 5, 15, 17–20 are the complete set of open blockers.** No row
was lowered, waived or relabeled silently; NOT APPLICABLE and UNVERIFIED
were not needed for any row this round (gitleaks is covered by the
authoritative CI run rather than a local claim, and is thereby part of
row 5's evidence).
