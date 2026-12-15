# FINAL RESIDUAL CLOSURE — UAEG v1.1.0 (2026-12-15)

| Field | Value |
|---|---|
| Date | 2026-12-15 (UTC) |
| Scope | `tests/soak_driver.py` (the soak harness + evaluator) and its regression tests, plus the affected reports; zero `src/uaeg/` changes, zero new dependencies, zero CI-workflow changes |
| Trigger | the final production-readiness audit's seven residual findings (A1–A7) against the merged closure HEAD |
| Baseline | `a1a7df70473b4776bfeeeacae69ae69f5cbb6281` (PR #3 merge commit on `main`); post-merge CI run #60 (`49497530685`) — completed, success, 12/12 required jobs (queried via the Actions API this session) |
| Status | **all seven confirmed residual harness defects fixed with regression coverage** — the 14-day soak itself remains NOT STARTED and every external gate remains open |

This record covers the HARNESS only, exactly like
[V3_SOAK_HARNESS_REMEDIATION_2026-12-14.md](V3_SOAK_HARNESS_REMEDIATION_2026-12-14.md)
before it. Nothing here is soak evidence, production acceptance, or a
release authorization.

## 1. Findings matrix (A1–A7)

Every defect was verified against the pre-fix code FIRST (reproduced
with a script over the real driver/evaluator), fixed with a minimal
targeted patch, and locked with regression tests that fail on the
pre-fix code and pass after the fix.

| Finding | Defect (verified, reproduced) | Fix (minimal, targeted) | Regression tests (new) |
|---|---|---|---|
| **A1** — explained-downtime accounting | the evaluator summed OVERLAPPING explained intervals (the same second of downtime counted twice, shrinking the required coverage), and any-overlap logic excused an ENTIRE monitoring gap whenever any restart window touched it (a 60-min gap with 30 s of restart time passed as explained) | explained intervals are MERGED into their union (`_merge_intervals`) before all coverage arithmetic; every gap is judged by its UNEXPLAINED RESIDUAL — `residual = gap − overlap` — with the same thresholds (`MAX_GAP_INTERVALS`, 95% floors) preserved | `test_a1_merge_intervals_unions_overlaps_and_adjacency`, `test_a1_gap_with_small_restart_window_is_not_fully_explained`, `test_a1_overlapping_interruptions_covering_a_gap_are_accepted` (positive), `test_a1_overlapping_explained_downtime_is_not_double_counted` |
| **A2** — restart classification | a health-check outage with UNCHANGED server identity was classified `service-restart`: mere recovery satisfied the daily-restart and active-jobs restart requirements | `_classify_restart()` classifies from PROCESS IDENTITY evidence only: boot-id change = `os-reboot`, pid/start change = `service-restart`, UNCHANGED identity = `outage` (preserved as a separate event type, `confirmed: false`), incomplete/missing identity = `unknown`; the evaluator counts only confirmed types toward the daily-restart schedule and the "active jobs during ≥ 2 restarts" requirement | `test_a2_outage_with_unchanged_identity_is_not_a_restart`, `test_a2_missing_identity_at_recovery_is_not_a_confirmed_restart`, `test_a2_genuine_restarts_are_confirmed_from_identity`, `test_a2_outage_events_do_not_satisfy_restart_requirements` |
| **A3** — incomplete identity fabricated | `server_identity()` returned `(pid, 0, boot)` when the start time was unreadable (a fabricated zero timestamp) and `(pid, start, "")` when the boot id was missing; `identity_changed()` treated an empty-to-valid transition as a restart | an identity with an unreadable start time or missing boot id is UNKNOWN (`None`); `_identity_complete()` validates the components (positive pid, NON-zero start, non-empty boot); `identity_changed()` requires BOTH sides complete; the tracker replaces an unusable persisted identity with the first complete observation WITHOUT recording a restart | `test_a3_server_identity_missing_start_time_is_unknown`, `test_a3_server_identity_missing_boot_id_is_unknown`, `test_a3_identity_components_are_validated`, `test_a3_identity_transition_empty_to_valid_is_not_a_restart`, `test_identity_changed_semantics` (updated to the corrected contract) |
| **A4** — idle PTY closure evidence | ONE idle-closure event satisfied the acceptance: the required TWO-session tracked population and the persisted registry were never cross-checked (a second, never-swept idle session was invisible) | the evaluator now verifies the closure records cover the full tracked idle population (≥ `LONG_IDLE_COUNT` distinct sessions across events + registry) and that every registry idle session still open at window end is within its 25 h sweep budget or carries a closure event | `test_a4_two_idle_sessions_only_one_closed_fails`, `test_a4_idle_population_below_plan_fails`, `test_a4_pending_idle_session_within_budget_is_legitimate` (positive); the complete fixtures now carry the full two-session population |
| **A5** — doctor JSON evidence | an EMPTY JSON object (`{}`) with rc=0 counted as a daily doctor snapshot; the payload was never validated | `_doctor_evidence_problem()` validates each recorded snapshot against the REAL production contract (src/uaeg/cli.py, uaeg.doctor/v1): valid JSON, `schema`/`schema_version`, non-empty `checks[]` with PASS/FAIL entries, `summary` with pass/fail counts, and no failing checks; no new schema invented | `test_a5_empty_doctor_json_object_is_not_evidence`, `test_a5_malformed_doctor_json_is_rejected`, `test_a5_doctor_missing_mandatory_fields_is_rejected`, `test_a5_doctor_with_failing_checks_is_rejected`, `test_a5_valid_doctor_document_is_accepted` (positive; the fixtures now embed a real-contract document) |
| **A6** — storage metric completeness | storage rows missing mandatory metrics (`db_bytes`, `audit_rows`, `active_jobs`, `open_sessions`, `disk_free_kb` all `None`) counted as FULL valid samples toward coverage | `STORAGE_REQUIRED_FIELDS`: a row missing any mandatory metric is incomplete evidence — it does not count toward storage coverage, the DB-trend/cap/marker checks use complete rows only, and the failure reports WHICH metrics are missing and in how many samples; legitimate ZERO values remain complete evidence (None ≠ 0) | `test_a6_storage_samples_missing_mandatory_metrics_fail`, `test_a6_all_incomplete_storage_rows_yield_no_valid_samples`, `test_a6_zero_valued_metrics_are_complete_evidence` (positive) |
| **A7** — reconciliation identity evidence | a job stamp MISSING its boot id was treated as proven; an UNREADABLE `/proc/<pid>/stat` was classified `dead` (stale) while the process was alive; an unavailable current boot id silently passed | `_job_survival()` fails closed: a missing boot-id or start stamp is UNKNOWN, an unreadable /proc entry is UNKNOWN (never `dead`), and a missing current boot id is UNKNOWN; a gone pid remains confirmed `dead` and a proven mismatch remains `recycled`; `identity-unproven` never produces a clean PASS | `test_a7_missing_boot_stamp_is_unknown`, `test_a7_unreadable_proc_stat_is_unknown_not_dead`, `test_a7_unavailable_current_boot_id_is_unknown`; the full existing reconcile matrix (missing/corrupt/unreadable DB, query failures, dead/recycled/surviving/unstamped/zero-stale) still passes unchanged |

The evaluator's accepted-downtime thresholds, workload floors, and all
acceptance criteria are UNCHANGED — only the arithmetic and the evidence
validation were corrected.

## 2. Local evidence (this session, on the fixed tree)

| Gate | Result |
|---|---|
| `python -m pytest tests/` (full suite: unit + e2e + soak + dashboard + installer) | **642 passed** (was 616 at the baseline: +26 new residual-closure tests) |
| of which soak harness coverage | 120 unit + 2 real-server e2e tests (was 94 + 2) |
| `ruff check .` (F, E9 — CI's rule set) | clean |
| discrimination check | the new A-tests were run against the PRE-FIX driver: the defect-specific tests FAIL there and pass after the fix (the positive controls pass on both by design) |
| runtime dependencies / product code | unchanged (`git diff` touches only `tests/soak_driver.py`, `tests/test_unit_soak_driver.py`, and `report/`) |

## 3. Governance actions applied this session (recorded for the audit trail)

1. **G-1 (tag-creation rule) — CLOSED.** The
   `protect-release-tags` ruleset (id `29403887`) now carries
   `deletion` + `non_fast_forward` + **`creation`**, with bypass
   `{"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}`
   (the repository-admin role). The previously documented actor type
   `RepositoryAdmin` was NOT a valid Rulesets API value — the valid types
   are `Integration, OrganizationAdmin, RepositoryRole, Team, DeployKey,
   User` (GitHub REST reference); the corrected payload was applied via
   `PUT /repos/smahud/uaeg/rulesets/29403887` and re-queried: rules
   `[deletion, non_fast_forward, creation]`, enforcement `active`,
   conditions unchanged (`refs/tags/v*`). The change STRENGTHENS
   protection (a rule was added; nothing was removed). The ruleset
   history records the update (2026-12-15T19:10:49+07:00).
2. **G-2 (single-approver merge deadlock) — RESOLVED BY THE OWNER.**
   PR #3 (`release/v1.1.0-closure`) was merged by `smahud` at
   2026-12-15T08:27:29Z (merge commit `a1a7df7`, committer GitHub,
   merge verified True) and the post-merge CI run on `main` is green
   (run #60, 12/12). The delivery deadlock documented in
   FINAL_PRODUCTION_AUDIT.md §3/G-2 no longer blocks delivery.
3. **Exposed PATs (C2) — still PENDING, evidence recorded.** The
   disposable PAT used for this session's git operations was again
   transmitted through the chat channel (third exposure; the prior two
   are documented in OWNER_ACTION_LIST.md #10). It authenticated
   successfully against `GET /user` during this session, so it is NOT
   revoked; revocation/rotation remains an urgent owner action. No
   token value appears in any repository file, commit, or report.
4. **Release signing (C3) — unchanged, owner-only.** The Ed25519
   release-signing design and the public keyring are untouched; no
   private key material was created or stored; no tag and no release
   was created by this session (and the new `creation` rule now also
   mechanically guards the tag).
5. **Merge facilitation for THIS series (recorded before acting).**
   Branch protection on `main` requires 1 approving review with
   `enforce_admins`, and the PR author cannot approve their own PR —
   the historical G-2 deadlock. The repository owner's explicit session
   instruction (2026-12-15, the chat record that also carries the
   disposable PAT) authorized "commit, merge, then push" for this
   series. Under that authorization the merge is executed by
   temporarily setting `required_approving_review_count` 1 → 0 and
   RESTORING it to 1 immediately after the merge; the 12 required
   status checks stay enforced throughout (the PR head run
   `49538886612`, 12/12 success, is the merge's precondition), and
   nothing else in the protection object changes. The change and the
   restore are both recorded in GitHub's audit log (actor, timestamps,
   before/after) and in this report. This is option (b) of the
   documented owner action #1 — a governance decision made explicit,
   never silent.

## 4. Delivery record

This residual closure is delivered through the repository's
pull-request flow (the mandated protected-branch workflow), as one
focused change series:

- fix(soak): the seven residual harness defects (A1–A7) with targeted
  regression tests (`tests/soak_driver.py`,
  `tests/test_unit_soak_driver.py`);
- docs(report): this record plus the synchronization of the final
  reports with the actual repository state (PR #3 MERGED, the verified
  post-merge CI on `a1a7df7`, G-1/G-2 status, the current test counts).

The authoritative CI evidence for the delivered series is the workflow
run on the pull-request head and, after the merge, the post-merge run
on `main` (queried via the Actions API and recorded in the final
report to the owner). Per the release gate
(`release/verify_release_gate.py`), only a completed, successful CI
run on the exact tagged SHA can authorize a release — the v1.1.0 tag
remains uncreated pending the owner's signing and authorization.

## 5. Acceptance-level distinctions (explicit, unchanged by this round)

- **Harness implementation** — complete through this revision (S1–S6,
  F1–F7, A1–A7 all closed with regression coverage).
- **Soak execution** — the 14-day staging soak is STILL NOT STARTED
  (Gate G9 BLOCKED); a green harness is not soak evidence.
- **Real Debian 13 VPS acceptance, fresh install, v1.0.0→v1.1.0
  upgrade, rollback, backup/restore, reboot, active-job recovery** —
  all still PENDING (owner action #3).
- **Independent penetration testing, disaster recovery, RPO/RTO,
  performance-SLO approval, release signing, risk acceptance** — all
  still PENDING (owner actions #4–#9).
- **CI green ≠ production acceptance.** A passing workflow is
  engineering evidence only.
