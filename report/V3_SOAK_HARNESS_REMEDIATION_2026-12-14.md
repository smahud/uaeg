# V3 SOAK HARNESS REMEDIATION — follow-up audit round (2026-12-14)

| Field | Value |
|---|---|
| Date | 2026-12-14 (UTC) |
| Scope | `tests/soak_driver.py`, its regression tests, its e2e tests, affected documentation only |
| Trigger | Independent follow-up audit of PR #3 at HEAD `9feb177930febb05b47df518255c131b19741649` (7 harness findings, F1–F7) |
| Status | **HARNESS REMEDIATION MERGED — the series landed on `main` through PR #3 (merge commit `a1a7df7`, 2026-12-15); post-merge CI run #60 (`49497530685`) 12/12 required jobs green (API-verified). A further residual audit (A1–A7) was closed on top on 2026-12-15: [FINAL_RESIDUAL_CLOSURE_2026-12-15.md](FINAL_RESIDUAL_CLOSURE_2026-12-15.md)** |

This record covers the HARNESS only. It does not change the acceptance
state of the soak itself (the 14-day staging run is still NOT STARTED) or
of any external gate. See [V3_SOAK_TEST_PLAN.md](V3_SOAK_TEST_PLAN.md)
§5 for the revised harness contract.

## 1. Remediation matrix

| Finding | Implementation | Regression tests |
|---|---|---|
| F1 — soak clock starts before preflight (P1) | `run_driver()` restructured: TLS anchor resolution → TLS context validation → key-file validation → authenticated MCP initialize, and ONLY THEN `state.start()` / interruption bookkeeping / deadline calculation. A failed preflight exits 2 without touching the state file (a previous valid soak state stays byte-identical). Resumability preserved (existing `start_epoch` never reset; the driver gap is recorded). | `test_preflight_missing_tls_anchor_never_touches_the_clock`, `test_preflight_invalid_tls_anchor_never_touches_the_clock`, `test_preflight_key_problems_are_fatal`, `test_preflight_success_starts_the_clock_exactly_once`, `test_preflight_success_resumes_existing_soak`, `test_failed_preflight_does_not_modify_existing_state`, e2e `test_run_driver_preflight_success_and_failure` |
| F2 — authenticated workload optional (P1) | `read_key_file()` validates `--key-file` (missing/absent/empty/no-`uaeg_` token are fatal) BEFORE any client is created; MCP initialize failure (including rejected authentication) is fatal, closes the HTTP client, exits 2, never logs the secret. `session=None` is no longer reachable — a health-only soak is impossible. | `test_read_key_file_validation`, `test_preflight_key_problems_are_fatal`, `test_preflight_mcp_failure_closes_client_and_leaves_clock`, `test_preflight_rejected_authentication_is_fatal`, `test_preflight_never_logs_the_secret`, e2e `test_run_driver_preflight_success_and_failure` |
| F3 — evaluator accepts incomplete evidence (P1) | The evaluator now enforces, on top of the §4 criteria: (a) per-kind attempt floors derived from the §2 rates (health 8,640/day, MCP 6,000/day, jobs 200/day, PTY 40/day; 95% documented floor; long-shell workload required non-zero); (b) timestamp-based metric coverage of the whole window and every UTC day at the §3 rates, with a max tolerated gap of 3× the interval, holes accepted only when a RECORDED interruption or restart window (capped 15 min) explains them, plus start/end edge checks and explicit rejection of malformed lines; (c) one `uaeg doctor --json` snapshot (rc 0) per covered UTC day; (d) a typed `service-restart` event per full UTC day, an explicit `os-reboot` event in the day-7 window (never inferred from a service restart), active jobs during ≥ 2 restarts, and `ok` reconciliation with zero stale rows for every event; (e) the FD check now requires timestamp-complete final-72h coverage (the old 24-sample threshold accepted ~2 h of data). | `test_complete_small_scale_evidence_passes`, `test_evaluator_pass_on_complete_evidence` (14-day, full plan rates: 120,960 health samples, 84,000 MCP attempts), `test_evaluator_rejects_missing_process_metrics`, `..._missing_storage_metrics`, `..._insufficient_health_attempts`, `..._insufficient_mcp_requests`, `..._insufficient_job_attempts`, `..._insufficient_pty_attempts`, `..._missing_doctor_snapshots`, `..._missing_mid_soak_doctor_snapshot`, `..._failing_doctor_snapshot`, `..._missing_reboot_evidence`, `..._missing_daily_restart_evidence`, `..._restarts_without_active_jobs`, `..._excessive_sample_gaps`, `test_recorded_interruption_explains_a_sample_gap`, `test_evaluator_rejects_incomplete_final_72h_coverage`, `..._malformed_evidence_lines`, `test_pty_cycle_records_one_attempt_not_protocol_subcalls` |
| F4 — restarts missed between probes (P1) | Every health probe now also observes the server's `(boot id, pid, start ticks)` identity (`ServerRestartTracker`) and compares it with the persisted identity BEFORE overwriting it: PID change, start-time change or boot-id change each produce an explicitly typed restart event with timestamp, recovery evidence and reconciliation — even when every sampled health check returned HTTP 200, between 5-minute metric samples, or during driver downtime (`note_restart_during_downtime`). Unavailable identity keeps the previous identity. | `test_identity_pid_change_records_restart_between_probes`, `test_identity_same_pid_new_start_time_records_restart`, `test_identity_boot_id_change_is_an_os_reboot`, `test_restart_shorter_than_health_interval_is_detected`, `test_identity_change_detected_between_metric_samples`, `test_unavailable_server_identity_keeps_previous`, `test_restart_during_driver_downtime_is_recorded`, `test_downtime_restart_with_bad_tail_defers_to_episode_path`, `test_identity_change_during_episode_recovery_recorded_once`, e2e `test_driver_paths_against_real_server` (real server, real MCP) |
| F5 — reconciliation fails open (P1) | `stale_counts()` replaced by `reconcile()` returning an explicit status (`ok` / `db-unavailable` / `db-unreadable` / `db-corrupt` / `query-failed` / `identity-unproven`) and never converting evidence errors into zero stale rows. PID-reuse protection mirrors UAEG's own strict rule: a 'running' job only counts as survived when its persisted `(boot_id, pid_start)` stamps prove the live process's identity; an unstamped live pid is UNKNOWN, a mismatched start time is a recycled pid (stale), a different boot is a recycled pid. The evaluator rejects every non-`ok` status as UNKNOWN. | `test_reconcile_missing_db_is_unknown`, `..._corrupt_db_is_unknown`, `..._unreadable_db_is_unknown`, `..._missing_tables_is_a_query_failure`, `..._wrong_columns_is_a_query_failure`, `..._dead_pid_is_stale`, `..._recycled_pid_is_stale`, `..._surviving_process_is_not_stale`, `..._unstamped_live_pid_is_unknown`, `..._sessions_and_zero_stale_ok`, `..._clean_db_is_ok`, `test_unknown_reconciliation_evidence_fails_the_evaluator`, `test_reconciliation_failure_fails_the_evaluator` |
| F6 — process metric inaccurate (P2) | `parse_stat_fields()` splits `/proc/<pid>/stat` after the LAST `)` (comm may contain spaces and parentheses); the children counter now matches PPID at index 1 (was 3 = session id); RSS converts statm pages with `os.sysconf("SC_PAGE_SIZE")` (was a hardcoded 4 KiB); disappearing processes and malformed entries are skipped per-entry, never fatal. | `test_parse_stat_fields_state_ppid_session`, `..._comm_with_spaces`, `..._comm_with_parentheses`, `..._malformed`, `test_proc_metric_children_counts_real_children`, `..._counts_children_with_weird_names`, `..._missing_process`, `..._skips_malformed_proc_entries`, `..._uses_the_actual_page_size`, `test_identity_changed_semantics` |
| F7 — RSS window label mismatch (P2) | The RSS drift criterion is measured over the timestamp-defined FINAL 24 HOURS of the soak (was `proc[-96:]` ≈ 8 h of 5-minute data, mislabeled "last-day max"), requires validated window coverage before the criterion applies, and the day-1 baseline is preserved; output text says "final-24h max". | `test_rss_growth_inside_final_24h_window_fails`, `..._outside_final_24h_window_not_reported`, `test_rss_window_boundary_is_inclusive`, `..._rejects_8h_only_coverage`, `..._rejects_sparse_samples` |

Every finding was verified against the OLD code before the fix (the old
`stale_counts()` returns zeros on a missing DB; the old evaluator accepts
24 samples as the "final 72h"; the old children counter reads the session
id as PPID), so each test reproduces the original failure mode.

## 2. Test and gate evidence (local, this round)

| Gate | Result |
|---|---|
| `python -m pytest tests/test_unit_soak_driver.py` | 93 passed |
| `python -m pytest tests/test_e2e_soak_driver.py` | 2 passed (real TLS + real MCP + real server restarts) |
| Full CI unit glob (`tests/test_unit_*.py tests/test_dashboard_auth.py tests/test_installer_cli_contract.py`) | 568 passed |
| E2E suites (smoke+soak, dashboard auth+hardening, installer repair+upgrade hostname) | 11 + 23 + 13 passed |
| `ruff check src/ tests/ release/ --select F,E9 --ignore F841,F811` | clean |
| `pre-commit run --all-files` | all hooks passed |
| `bash tests/test_os_support.sh`, `bash tests/test_updater_openrc.sh`, `bash tests/test_upgrade_contract.sh` | 0 |
| `pip-audit` on the pinned runtime deps | no known vulnerabilities |
| `release/make_sbom.py` | SBOM generates |

NOT run in this environment (CI-only or runner-specific): the GitHub
Actions workflow itself, the ShellCheck action binary, the Alpine/RHEL
digest-pinned container verifications, and gitleaks (the diff contains
no credentials; the only `uaeg_` string in the diff is a deliberately
fake token used by the secret-leak regression test).

## 3. Acceptance-level distinctions (updated 2026-12-15)

- Harness implementation: COMPLETE (this revision; extended by the
  2026-12-15 residual closure A1–A7).
- Harness unit + e2e regression coverage: COMPLETE, green (93 unit + 2
  e2e at this revision; 120 unit + 2 e2e after the residual round).
- Remote CI on the remediation commits: COMPLETE — the series merged
  through PR #3 (`e7f1f63` → `923f26d` → merge `a1a7df7`); the
  branch runs #58 (failure on the freshly-booted-host issue) → #59
  (`923f26d`, success) are superseded by the post-merge run #60 on
  `main` (12/12 required jobs, API-verified 2026-12-15).
- The actual 14-day staging soak: NOT STARTED — Gate G9 remains BLOCKED.
- External platform acceptance / penetration test / DR drills / release:
  NOT COMPLETE (owner actions #3, #4, #6, #8).

Nothing in this record may be read as soak evidence or as production
approval.

## 4. Security notes

- TLS verification remains mandatory and fail-closed; no `verify=False`
  was introduced anywhere in the driver.
- Authentication remains mandatory (F2); the key is never logged.
- No runtime code (`src/uaeg/`) was modified; no new dependencies were
  added (the only new import is the stdlib `math`).
- The exposed-PAT owner action (#10) was updated: revocation is now
  required IMMEDIATELY, not after merge.
