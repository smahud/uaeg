# FINAL CHANGE SUMMARY — UAEG v1.1.0 RELEASE CLOSURE (updated 2026-12-15)

Two closure series delivered through the PR flow (the 2026-12-14
closure, PR #3 — MERGED 2026-12-15 at `a1a7df7` with post-merge CI run
#60, 12/12; and the 2026-12-15 residual closure, A1–A7 — see
[FINAL_RESIDUAL_CLOSURE_2026-12-15.md](FINAL_RESIDUAL_CLOSURE_2026-12-15.md)).
No product code was changed; every modification is release-assurance
tooling, CI wiring, documentation, or audit reporting.

## Modified files and reasons

| File | Change | Reason (finding) |
|---|---|---|
| `tests/soak_driver.py` | closure-round revision (S1–S6 + evaluator completeness) | disabled TLS verification (S1); `except OSError` missed httpx transport errors so failed health checks wrote no sample and were misclassified (S2); error budget divided by the health-sample count instead of real attempts (S3); driver errors and plan-§4 criteria #4/#5/#6/#7 were not implemented in the evaluator (S4); the long-lived PTY workload did not match the plan — all shells idle, dead `idle` parameter, keepalive missing, 30 s inline cancel sleep stalled the loop (S5); expired session identifiers were never pruned from driver state (S6) |
| `tests/test_unit_soak_driver.py` | NEW — 28 tests | regression coverage for every fix above; real TLS handshakes against a local TLS server, real SQLite (Store schema) for reconciliation evidence, the real evaluator over recorded evidence, including a full-PASS path |
| `tests/test_e2e_soak_driver.py` | NEW — 1 real-server e2e test | the same paths against a real UAEG server over the real MCP protocol: pinned-anchor TLS, per-kind counters, 3+2 long-shell population, a real restart with clean reconciliation evidence, and the real evaluator over the real recorded evidence |
| `.github/workflows/ci.yml` | e2e step 1 now lists `tests/test_e2e_soak_driver.py` explicitly | the CI-1 lesson: e2e files are never picked up by a glob |
| `docs/ARCHITECTURE.md` | mcp pin 1.27.0→1.30.0, starlette 0.50.0→1.3.1 (two places); dashboard-auth wording extended to the F1 rule | stale pins and pre-F1 wording (D-1) |
| `docs/PRD.md` | implementation-status notes on FR-015 and FR-018 | PRD contradicted the shipped (stricter) posture (D-1); original MVP text kept intact, delta auditable |
| `docs/LIMITATIONS.md` | item 13 rewritten | claimed background-job output was uncapped; capped since the 2026-12-13 round (`max_job_output_bytes` + `.truncated`, 4 GiB total, retention) (D-1) |
| `docs/CONFIGURATION.md` | `exec.session_idle_timeout_s` (86400) and `exec.row_retention_days` (90) added to the schema block and table | two shipped config keys were undocumented (D-1) |
| `docs/OS_SUPPORT.md` | evidence-level legend (CI / CI container / real VPS / production-validated) above the verified-behaviors table; "Full" disclaimed as not real-VPS-validated | OS claims must not read as production-validated without evidence (D-1) |
| `README.md` | security-warning bullet and the security-and-limitations paragraph updated to the F1 rule | pre-F1 wording (D-1) |
| `report/V3_SOAK_TEST_PLAN.md` | §3 metrics and §5 harness synchronized with the revised driver (TLS anchor, new evidence files, 3+2 workload, evaluator completeness); run instructions gained `--tls-ca` / `--jobs-cap-bytes` | doc–harness sync (D-1 family) |
| `report/V3_SOAK_TEST_RESULTS.md` | §2 readiness updated: the closure-round harness revision and its executable coverage | same |
| `report/FINAL_PRODUCTION_AUDIT.md`, `report/FINAL_ACCEPTANCE_REGISTER.md`, `report/FINAL_RELEASE_VERIFICATION.md`, `report/FINAL_CHANGE_SUMMARY.md`, `report/OWNER_ACTION_LIST.md` | NEW — the closure deliverables | the mandate's section 17 |

## Regression tests added

- `tests/test_unit_soak_driver.py` — 28 tests (TLS fail-closed + real
  pinned-anchor/foreign-anchor handshakes, transport-failure sampling,
  the error-budget denominator and driver-error inclusion, episode vs
  driver-gap semantics, stale-count reconciliation against the real
  Store schema, idle-closure budget/attribution, job-storage caps,
  registry pruning/persistence, scheduled non-blocking cancels,
  keepalive scope, and a full evaluator PASS path).
- `tests/test_e2e_soak_driver.py` — 1 real-server test covering the
  same paths end-to-end, including a real restart.

## Tests executed (this session, on the closure tree)

| Suite | Result |
|---|---|
| Unit (`test_unit_*` + `test_dashboard_auth` + installer contract) | 503 passed |
| E2E (smoke + soak-driver + dashboard auth + hardening + installer repair + hostname) | 46 passed |
| Upgrade contract | 291/291 PASS |
| OS support | 56/56 PASS |
| OpenRC updater | 13/13 PASS |
| ruff (`F,E9` minus F841/F811) | clean |
| ShellCheck (severity=error, four entrypoints) | clean |
| pre-commit (all hooks) | passed |
| pip-audit (pinned runtime deps) | no known vulnerabilities |
| Remote CI on baseline HEAD `430baa8` | run 49111793606, success, 12/12 (API-verified) |

## Unresolved limitations

1. G-2 (P1, delivery): **RESOLVED 2026-12-15** — the owner merged PR #3
   (merge commit `a1a7df7`, post-merge CI 12/12).
2. G-1 (P2, governance): **CLOSED 2026-12-15** — the `creation` rule is
   live on `protect-release-tags` (repository-admin bypass; corrected,
   valid Rulesets API values).
3. External gates unchanged: pentest, real-VPS acceptance, 14-day soak,
   infrastructure DR + RPO/RTO, SLO acceptance, signing, risk
   acceptance, release approval (OWNER_ACTION_LIST.md #3–#9).
4. Exposed PATs: three chat-transmitted disposable tokens; the current
   one is verifiably still active — revocation urgent
   (OWNER_ACTION_LIST.md #10).
5. Deferred P3 residuals (documented, unchanged): N-14, N-15, N-17, F6,
   N11, E-11, E-27, E-28, E-30 — review dates as recorded in the V3
   register.

## 2026-12-15 residual closure (A1–A7)

| File | Change | Reason (finding) |
|---|---|---|
| `tests/soak_driver.py` | targeted corrective patches: merged explained-downtime intervals + unexplained-residual gap judgment; identity-based restart classification (`outage`/`unknown` preserved separately); fail-closed server identity (no fabricated zeros); doctor-snapshot validation against the real uaeg.doctor/v1 contract; storage-metric completeness (None ≠ 0); `_job_survival` UNKNOWN for missing stamps/unreadable /proc | the seven residual audit findings A1–A7 (each reproduced before the fix) |
| `tests/test_unit_soak_driver.py` | +26 regression tests; fixtures updated to the corrected contract (real doctor documents, the full two-session idle population, complete storage rows); `test_identity_changed_semantics` updated to the corrected identity rule | regression coverage for every A-fix; discriminating tests fail on the pre-fix code |
| `report/FINAL_RESIDUAL_CLOSURE_2026-12-15.md` | NEW — the residual-round record (findings matrix, evidence, governance actions) | the mandated documentation of the corrective work |
| `report/FINAL_PRODUCTION_AUDIT.md`, `report/FINAL_ACCEPTANCE_REGISTER.md`, `report/FINAL_RELEASE_VERIFICATION.md`, `report/FINAL_CHANGE_SUMMARY.md`, `report/OWNER_ACTION_LIST.md`, `report/V3_SOAK_TEST_RESULTS.md`, `report/V3_SOAK_HARNESS_REMEDIATION_2026-12-14.md`, `report/V3_SOAK_TEST_PLAN.md`, `report/V3_PRODUCTION_GO_NO_GO.md` | synchronized with the actual repository state: PR #3 MERGED (`a1a7df7`, run #60 12/12), F1–F7 merged, the A1–A7 round recorded, G-1/G-2 closed, test counts current | documentation-consistency corrections (no fabricated acceptance) |

Tests executed this round (local, on the fixed tree): the FULL suite
642 passed (soak coverage 120 unit + 2 e2e); `ruff check .` clean;
the new A-tests verified to FAIL against the pre-fix driver.
Runtime dependencies, product code, and the CI workflow: unchanged.
