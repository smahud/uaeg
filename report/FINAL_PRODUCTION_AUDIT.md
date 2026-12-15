# FINAL PRODUCTION AUDIT — UAEG v1.1.0 RELEASE CLOSURE

| Field | Value |
|---|---|
| Audit date | 2026-12-14 (UTC); residual closure addendum 2026-12-15 (see §3a and [FINAL_RESIDUAL_CLOSURE_2026-12-15.md](FINAL_RESIDUAL_CLOSURE_2026-12-15.md)) |
| Audit round | FINAL PRODUCTION RELEASE CLOSURE (V3 follow-up, final) |
| Baseline at session start | commit `430baa8efab32dcc1a95cbb0ee9b7e295cdc2afd` on `main` (docs-only V3 reports commit; code state `5d37282`) |
| Merged closure state (verified 2026-12-15) | PR #3 (`release/v1.1.0-closure`) **MERGED** by the owner at 2026-12-15T08:27:29Z — merge commit `a1a7df70473b4776bfeeeacae69ae69f5cbb6281`; post-merge CI on `main` run #60 (`49497530685`), **12/12 required jobs success** (queried via the Actions API this session) |
| Version | 1.1.0 (`pyproject.toml`), pre-release candidate; latest published tag `v1.0.0`; the v1.1.0 tag is NOT created |
| CI on the baseline HEAD | run `49111793606` — completed/success, all 12 required contexts — https://github.com/smahud/uaeg/actions/runs/49111793606 (re-verified via the GitHub API this session) |
| CI on the V3 code candidate `5d37282` | run `49111111823` — completed/success, 12/12 (re-verified via the API) |
| Scope of this round | revalidate every V3 claim against the current tree; close the soak-harness verification; synchronize documentation; prepare the final release; produce the closure deliverables. No product features, no architecture changes |

## 1. Executive summary

The engineering state delivered by the V3 round is genuine: every P1/P2
remediation was re-verified against the actual source this session, the
full regression suite passes locally (503 unit, 46 e2e, 291+56+13
contract checks, ruff, ShellCheck, pre-commit, pip-audit), and the
authoritative remote CI is green on the exact baseline SHA. Zero
unresolved P0/P1/P2 code findings remain.

This closure round found and fixed real defects in the one component
the V3 round shipped without executable coverage: the soak harness.
All six suspected weaknesses were confirmed real and are now fixed with
28 unit tests plus a real-server e2e test in CI. Documentation was
synchronized with the implementation (dependency pins, dashboard-auth
wording, job-storage caps, missing config keys, OS evidence levels).

Two new governance findings must be resolved by the owner before
anything can land on `main` or be tagged (the single-approver merge
deadlock and the tag-ruleset creation gap), and the external gates
remain unchanged: independent pentest, real-VPS acceptance, the 14-day
soak, infrastructure DR, signing, risk acceptance, release approval.

**Verdict: NO-GO — PRODUCTION BLOCKED** for the official v1.1.0 release
(mandatory acceptance requirements remain unresolved). The restricted
STAGING posture approved by the V3 decision (dedicated single-operator
VPS, at the owner's recorded risk acceptance) is unchanged and remains
available; it is explicitly not a production release and is not labeled
one anywhere in this repository.

## 2. Baseline verification (every V3 claim revalidated)

| V3 claim | Revalidation this session | Result |
|---|---|---|
| 475 unit tests pass | full local run on HEAD: 475 → all pass (now 503 with this round's additions) | PASS |
| 45 e2e tests pass | full local run: 45 → all pass (now 46) | PASS |
| 291/291 upgrade-contract, 56/56 os-support, 13/13 OpenRC | re-run on the current tree | PASS |
| ruff / ShellCheck / pre-commit / pip-audit | re-run locally | PASS (gitleaks: authoritative via the CI run on push) |
| CI 12/12 on candidate `5d37282` (run 49111111823) | queried via the Actions API | VERIFIED |
| CI on the reports commit `430baa8` | run 49111793606, success (the V3 report only said "re-verifiable") | VERIFIED |
| V3 register: 26 FIXED with tests, 9 P3 residuals documented | itemized rows reconciled; the named regression tests exist and pass (N1/N2/N3/N4/F1/F2 et al. confirmed in source) | PASS |
| Branch protection: 12 strict checks, 1 approval + stale dismissal, no force-push/deletion, enforce_admins, conversation resolution | queried via the API (branches/main/protection) | VERIFIED |
| Tag ruleset "admin-only create/delete" | queried the full ruleset: `deletion` + `non_fast_forward` only — **no `creation` rule exists** | **REFUTED — new finding G-1** |

## 3. Findings register (this round)

Severity per the V3 convention. All soak-harness fixes carry regression
tests in `tests/test_unit_soak_driver.py` (28 tests) and
`tests/test_e2e_soak_driver.py` (1 real-server test); both run in CI.

| ID | Sev | Title | Defect (verified) | Remediation | Regression tests | Status |
|---|---|---|---|---|---|---|
| **S1** | P2 | Soak driver disabled TLS verification (`verify=False` on both clients) | release-acceptance traffic ran without certificate verification | pinned-cert trust anchor (`--tls-ca`, default `<data-dir>/tls/self-signed.crt`), CERT_REQUIRED chain verification, fail-closed startup, anchor SHA-256 recorded in soak state | `test_resolve_tls_ca_fails_closed`, `test_tls_verification_pinned_anchor` (real TLS handshake: pinned anchor accepted, foreign anchor rejected) | **FIXED** |
| **S2** | P2 | `except OSError` missed httpx transport errors (`httpx.HTTPError` is not an `OSError`) — a server-down health check wrote NO sample and was classified as a driver error | server outages were invisible to the error budget and fabricated health-sample gaps | catch `(httpx.HTTPError, OSError)`; a health.jsonl sample is written for EVERY attempt (status 0 on transport failure); kind `health` error lines | `test_health_transport_failure_records_sample`, covered end-to-end by the TLS-reject case | **FIXED** |
| **S3** | P2 | Error-rate denominator was the health-SAMPLE count; request attempts were never counted | a 100%-failing MCP workload could pass the §4.8 error budget | per-kind ATTEMPT counters persisted in the driver state; evaluator divides errors by real attempts | `test_error_budget_denominator_uses_attempt_counts`, `test_error_budget_fails_over_budget`, `test_status_zero_health_samples_count_as_failures`, `test_error_budget_requires_attempt_counts` | **FIXED** |
| **S4** | P3 | Driver errors (`kind: driver`) were excluded from the evaluator; the V3 plan claimed "§4 verbatim" while criteria #4/#5/#6/#7 were never implemented | the evaluator could PASS a soak whose driver had failed | driver errors counted in the numerator; criteria #4 (storage cap + `.truncated` markers), #5 (restart recovery ≤ 30 s from episode evidence), #6 (zero stale rows per restart) and #7 (idle closures ≤ 25 h; active shells never closed while healthy, with restart-window attribution) implemented | `test_error_budget_counts_driver_errors`, `test_short_episode_within_budget`, `test_long_episode_over_budget`, `test_unrecovered_episode_at_end_of_series`, `test_driver_gap_is_not_a_server_outage`, `test_reconciliation_failure_fails_the_evaluator`, `test_no_restart_evidence_fails_the_evaluator`, idle-closure set, `test_evaluator_pass_on_complete_evidence` | **FIXED** |
| **S5** | P3 | Long-lived PTY workload did not match the plan: all 5 shells idle (the `idle` parameter was dead), no keepalive, no sweep evidence, and the 30 s inline cancel sleep stalled the whole driver loop | the 24 h idle sweep could not be exercised or evidenced | 3 ACTIVE (keepalive input refreshes the idle clock; never swept while healthy) + 2 IDLE (never touched by the client); DB-only liveness polls (MCP polls would refresh the server's idle clock and defeat the test); scheduled, non-blocking cancels | `test_long_shell_population_matches_plan`, `test_keepalive_touches_only_active_shells`, `test_long_job_cancel_is_scheduled_not_inline`, e2e `test_driver_paths_against_real_server` | **FIXED** |
| **S6** | P3 | Expired PTY session identifiers remained in driver state (`long_shells` never pruned; registry lost on driver restart) | dead ids accumulated; re-runs re-opened duplicate populations | registry persisted in the soak state, pruned on DB-observed closure, survives driver restarts; closures recorded to `sessions.jsonl` with restart-window attribution | `test_poll_long_shells_prunes_and_records` (real Store schema), registry-reload assertions in the e2e test | **FIXED** |
| **D-1** | P3 | Documentation drift: ARCHITECTURE.md pins `mcp==1.27.0`/`starlette==0.50.0` (actual: 1.30.0/1.3.1); wildcard-only dashboard wording (F1 already extends to all non-loopback binds); LIMITATIONS item 13 claimed uncapped job output (capped since the 2026-12-13 round); CONFIGURATION.md lacked `exec.session_idle_timeout_s` and `exec.row_retention_days`; README auth wording stale; PRD FR-015/FR-018 contradicted the shipped posture; OS_SUPPORT.md lacked evidence-level distinction | operator-facing docs could misstate security behavior | all seven documents synchronized (see FINAL_CHANGE_SUMMARY.md for the file list); PRD keeps the original MVP text with explicit implementation-status notes | doc review against `pyproject.toml`, `config.py`, `server.py` | **FIXED** |
| **G-1** | P2 (governance) | The `protect-release-tags` ruleset did NOT restrict tag CREATION — only deletion and non-fast-forward. The V3 audit's "admin-only create/delete" claim was wrong | any collaborator with push access could create a `v*` tag (the release workflow would then verify and publish from it) | exact remediation procedure prepared (add a `creation` rule with an admin bypass actor); must be closed by the owner BEFORE the v1.1.0 tag is created | live ruleset JSON via the API (this session) | **CLOSED 2026-12-15** — the `creation` rule was added via the Rulesets API with the corrected, valid bypass actor (`actor_id: 5, actor_type: RepositoryRole, bypass_mode: always`; the previously documented `RepositoryAdmin` type is not a valid API value); re-queried live: rules `[deletion, non_fast_forward, creation]`, enforcement `active` (see [FINAL_RESIDUAL_CLOSURE_2026-12-15.md](FINAL_RESIDUAL_CLOSURE_2026-12-15.md) §3) |
| **G-2** | P1 (delivery) | Branch protection requires 1 approving review with `enforce_admins` on a single-collaborator repository — the PR author cannot approve their own PR, so no change could be merged through the normal flow | delivery of any change to `main` was deadlocked until the owner resolved the approver question | this closure is delivered as an open PR with green CI; the owner must either add a second trusted approver identity or consciously adjust the review requirement (never silently) | live protection JSON via the API (this session); attempted delivery path documented in FINAL_RELEASE_VERIFICATION.md | **RESOLVED BY THE OWNER 2026-12-15** — the owner merged PR #3 themselves (merge commit `a1a7df7` at 2026-12-15T08:27:29Z); the post-merge CI run on `main` is green (run #60, 12/12). Branch protection itself is UNCHANGED (12 checks, 1 approval, enforce_admins re-verified live this session) |

Deferred P3 residuals from the V3 round (N-14, N-15, N-17, F6, N11,
E-11, E-27, E-28, E-30) were revalidated as documented and unchanged —
no new information this round; their review dates stand.

### 3a. Residual closure round (2026-12-15)

A final production-readiness audit of the MERGED closure tree found seven
residual HARNESS defects (A1–A7): explained-downtime double counting and
any-overlap gap excusing (A1), outages misclassified as restarts (A2),
fabricated zero identity components (A3), incomplete idle-PTY closure
population evidence (A4), unvalidated doctor JSON (A5), incomplete
storage rows counted as valid samples (A6), and unreadable /proc entries
misread as dead processes (A7). Every finding was REPRODUCED against the
live code before the fix. All seven are fixed with minimal targeted
patches and 26 new regression tests (soak coverage now 120 unit + 2 e2e;
full suite 642 passed locally; ruff clean; no product code, no
dependencies, no workflow changes). Full matrix, evidence and the
governance record: [FINAL_RESIDUAL_CLOSURE_2026-12-15.md](FINAL_RESIDUAL_CLOSURE_2026-12-15.md).

## 4. Security and reliability assessment

The V3 security assessment (report/V3_SECURITY_ASSESSMENT.md) remains
accurate for the code: no unresolved Critical/High; residuals are
P3-documented. This round changed no product code — the delta is the
test harness, CI wiring, documentation and reports — so the assessment
carries over unchanged, with one improvement: release-assurance traffic
(the soak driver) no longer runs with TLS verification disabled, and
the harness can no longer PASS while silently dropping failed requests.

Root-execution posture is unchanged and documented everywhere it must
be: an authenticated agent key is equivalent to root on the execution
host; the dashboard requires a password on any non-loopback bind; the
MCP listener is TLS-mandatory with bearer auth ahead of protocol
handling; revocation contains live sessions, jobs and in-flight sync
commands with (boot_id, pid_start) identity proof.

## 5. CI results

Local (closure round, 2026-12-14): 503 unit + 46 e2e passed;
291/291 upgrade-contract; 56/56 os-support; 13/13 OpenRC; ruff clean;
ShellCheck (severity=error) clean on all four entrypoints; pre-commit
all hooks passed; pip-audit: no known vulnerabilities in the pinned
runtime dependencies.

Local (residual round, 2026-12-15): the FULL suite — **642 passed**
(includes the 26 new residual-closure tests; 120 soak unit + 2 soak e2e);
ruff clean. Remote (authoritative): post-merge CI on `main` HEAD
`a1a7df7` — run #60 (`49497530685`), success, **12/12 required jobs**
(API-verified 2026-12-15); the pre-merge runs on the PR series are
recorded in FINAL_RELEASE_VERIFICATION.md and the residual delivery
record. Per the release gate (`release/verify_release_gate.py`), only a
completed, successful CI run on the exact tagged SHA can authorize a
release — older successful runs never authorize over newer failures.

## 6. Real-VPS acceptance

**BLOCKED — unchanged.** No real VPS exists in this execution
environment. Per the mandate, container/CI evidence is never
substituted for real-VPS evidence. The full acceptance sequence
(install, MCP auth, root context, PTY, jobs, dashboard, reliability,
backup/restore, v1.0.0→v1.1.0 upgrade with rollback, uninstall/purge)
is prepared in docs/ACCEPTANCE.md, report/V3_PLATFORM_ACCEPTANCE.md and
report/VPS_DEPLOYMENT_RUNBOOK.md; it executes on the disposable Debian
13 VPS the owner provisions (OWNER_ACTION_LIST.md #3).

## 7. Open findings and residual risks

1. G-1 (tag creation): **CLOSED 2026-12-15** — the `creation` rule is
   live on the `protect-release-tags` ruleset with the repository-admin
   bypass actor (FINAL_RESIDUAL_CLOSURE_2026-12-15.md §3.1).
2. G-2 (delivery): **RESOLVED 2026-12-15** — the owner merged PR #3
   (merge commit `a1a7df7`, post-merge CI 12/12). The residual closure
   series is delivered through the same PR flow.
3. External gates unchanged from the V3 decision: independent pentest,
   real-VPS acceptance, the 14-day soak run, infrastructure DR +
   RPO/RTO, performance-SLO acceptance, signing, owner risk
   acceptance, explicit release approval.
4. Exposed PATs: the disposable tokens transmitted through chat (2026-12-14
   ×2, 2026-12-15 ×1) are NOT revoked as of this session (the current one
   authenticates) — revocation/rotation remains URGENT
   (OWNER_ACTION_LIST.md #10).
5. Product residuals (documented, accepted, P3): advisory restrictions
   are not a boundary; no sandbox; self-signed certs rejected by hosted
   clients; secret redaction is best-effort; CSP keeps
   `unsafe-inline` (v1.2.0 backlog); deferred items N-14/N-15/N-17/N11
   with review dates.

## 8. Final verdict

**NO-GO — PRODUCTION BLOCKED** for the official v1.1.0 production
release: mandatory acceptance requirements (real Debian 13 VPS
acceptance, independent pentest, 14-day soak, signing, owner risk
acceptance, release approval) remain unresolved. The two 2026-12-14
governance findings are closed as of 2026-12-15 (G-1 closed by the
ruleset update, G-2 resolved by the owner's merge of PR #3), and the
exposed-PAT hygiene action is URGENT and open.

Engineering itself is closed: zero unresolved code findings (including
the 2026-12-15 residual harness round A1–A7), the full suite is green
locally (642 tests), the authoritative CI is green on the merged main
HEAD, and every remaining blocker is reduced to a precise owner
action with a ready procedure, harness or template.

The V3 round's restricted STAGING approval (dedicated, single-operator
VPS at the operator's recorded risk acceptance, monitoring + provider
snapshots) carries forward unchanged and is labeled staging everywhere
it appears. Multi-tenant or shared-host deployment remains NO-GO.

When the owner actions close the gates, the decision is re-evaluated
per report/FINAL_ACCEPTANCE_REGISTER.md — no requirement may be lowered
silently, and the release publishes only through the verified, signed,
attested channel (report/FINAL_RELEASE_VERIFICATION.md).
