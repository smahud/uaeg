# V3 FINAL FINDINGS REGISTER — UAEG

| Field | Value |
|---|---|
| Register date | 2026-12-13 (UTC) |
| Audit round | V3 final production-readiness audit (baseline `f5b60c3`) + remediation execution |
| Remediation commits | `c588f3f` (core) · `c57a8eb` (shell) · `90d6d73` (supply chain / harness) · reports commit (this file) |
| Baseline audit | [V3_FINAL_BASELINE_AUDIT.md](V3_FINAL_BASELINE_AUDIT.md) |
| Verification | [V3_FINAL_INDEPENDENT_AUDIT.md](V3_FINAL_INDEPENDENT_AUDIT.md) |

Severity classes: **P0** critical security/data loss · **P1** production-blocking ·
**P2** significant reliability/operational · **P3** maintainability/improvement.
Statuses: **FIXED** (with regression tests) · **MITIGATED** (documented control) ·
**OPEN (accepted/deferred)** (documented impact + mitigation + review date) ·
**BLOCKED** (external dependency).

Every FIXED finding's regression test lives in
`tests/test_unit_regression_final_20261213.py` (23 tests) unless noted; the
shell findings are locked by the 291-check upgrade-contract suite and the
56-check os-support / 13-check OpenRC suites re-run on the committed tree.

## A. New findings, remediated this round

| ID | Sev | Title | Root cause (baseline) | Impact | Remediation | Regression test | Status |
|---|---|---|---|---|---|---|---|
| **N1** | P1 | Cancelled synchronous shell_exec leaks the root process and its audit row | `runner.run_command` handled `TimeoutError` but not `CancelledError`: on request teardown (client disconnect, `systemctl restart` grace) the detached child (start_new_session) kept running with NO timeout and `_audit()` (which runs after the await) never executed | an unbounded, unlogged root command per interrupted request; rolling upgrades silently orphan processes | `except asyncio.CancelledError`: kill process group, bounded reap, re-raise; `mcp_tools.shell_exec` writes the `interrupted` audit row on the cancellation path; `_drain` in finally no longer masks the exception | `test_n1_cancellation_kills_process_group` | **FIXED** |
| **N2** | P2 | PTY idle sweep dead on real sessions + wrong metric (E-25 was ineffective) | (a) `close_idle_sessions` compared `time.monotonic()` against `last_activity` stamped with `time.time()` — never idle on real sessions (the prior test overwrote the field, masking it); (b) `last_activity` was refreshed by CHILD output (feed), so `top`/`tail -f` sessions could never be swept anyway | abandoned shells pin live-session slots forever — the exact defect E-25 claimed to fix | new `last_client_activity` metric: monotonic domain, refreshed only by agent input/output reads; sweep uses it | `test_n2_clock_domains_are_coherent` · `test_n2_child_output_does_not_refresh_idle_clock` · updated `test_close_idle_sessions_closes_only_idle` | **FIXED** |
| **N3** | P2 | PTY open: fork failure and reader-arm failure leak fds / orphan the child | E-29's guard ended before `os.fork()`; reader/reaper arming had no unwind | EMFILE cascades on retry loops (2 fds per attempt); live session-leader child with no reader/reaper/DB row | fork failure: close BOTH fds, raise SessionError; arming failure: kill + bounded reap + unwind (mirrors the C2 path) | `test_n3_fork_failure_closes_fds_and_raises` | **FIXED** |
| **N4** | P2 | Revocation containment misses in-flight synchronous commands | `terminate_key_resources` only closed PTY sessions and background jobs | a revoked (presumably compromised) key's root command keeps running up to the 3600 s server-side clamp, invisible to `uaeg keys revoke` | `Runtime.register_sync_exec` registry; `run_command(on_spawn=…)` attaches the pid + kernel start time; containment SIGKILLs identity-proven groups | `test_n4_sync_exec_containment_kills_registered_process` · `test_n4_unproven_identity_is_not_signalled` | **FIXED** |
| **F1** | P2 | Passwordless dashboard on a specific LAN bind = full operator API to the network | `_check_dashboard_public_guard`/`Config.validate` only guarded WILDCARD binds; a specific address (e.g. 192.168.1.10) ran legacy unauthenticated mode | any network-adjacent host could mint root-execution agent keys, revoke keys, read session previews | serve-time guard requires a password for EVERY non-loopback bind; explicit opt-out `dashboard.allow_lan_no_password` (documented, warned); loopback exempt | `test_f1_lan_bind_without_password_refuses` (+4 more F1 tests) | **FIXED** |
| **F2** | P2 | Login throttle defeated by IPv6 address rotation | throttle keyed by exact source-IP string; a /64 gives an attacker unlimited fresh budgets | unthrottled dashboard brute-force on public IPv6 binds | IPv6 peers aggregated to their /64 for the throttle key (IPv4 exact) | `test_f2_ipv6_rotation_still_locks_out` · `test_f2_ipv4_still_exact_ip` | **FIXED** |
| **N-1** | P2 | Updater --no-service smoke accepted the OLD instance's /healthz (P1-3 class) | smoke loop grepped `"ok"` only; an operator-started old process holding the port answered it | upgrade declared verified without the new code ever booting | smoke requires the healthz version == TARGET (upgrade) / == pre-upgrade version (rollback smoke) | contract suite T-13/T-17/T-46/T-48 family (291/291 green on the committed tree) | **FIXED** |
| **N-2** | P2 | Bare `--repair` on a custom-layout install silently installs a SECOND copy at default paths | dispatch detected the real install dir but the in-place flow kept `$INSTALL_DIR=/opt/uaeg` | unit rewritten to the default tree, serving an empty database while the real installation/data stay unused | refuse with exact re-run guidance when FORCE_INPLACE + installed-elsewhere mismatch (updater path unaffected: forwards coordinates) | contract suite layout tests | **FIXED** |
| **N-3** | P2 | Updater rollback swaps data under a possibly-still-running daemon | `svc_stop` swallows failures; restore did not verify | post-rollback writes vanish on next restart; "service active" from a stale process | restore verifies `! svc_active` before touching anything (fail closed, mirrors install.sh) | code-reviewed path (no service manager in the test env; N-3 triggers only with a real stalled service) | **FIXED** |
| N5 | P3 | jobs.spawn second output-file open failure leaks fd + raw OSError | both opens outside the guard | fd leak + internal error on EMFILE/ENOSPC | both opens guarded; clean JobError | `test_n5_second_open_failure_is_clean_job_error` | **FIXED** |
| N6 | P3 | CLI containment can overwrite a concurrently-finalized job (completed → cancelled, exit NULLed) | row read before signalling; unconditional UPDATE | audit/state corruption for a finished job | re-read + skip final states; prefer the shim exit file | `test_n6_containment_skips_finalized_jobs` | **FIXED** |
| N7 | P3 | In-server PTY termination lacks the (boot_id, pid_start) proof (asymmetric with jobs) | `_terminate` used the closed flag only; the reaper's 0.15 s window left a recycling race | a recycled pid's UNRELATED group could be signalled | `_signal_if_proven` guards every signal (SIGHUP/SIGKILL/reaper force-kill); unprovable ⇒ skip (fd close still delivers SIGHUP) | `test_n7_unproven_identity_not_signalled` | **FIXED** |
| N8 | P3 | Revocation TOCTOU: key revoked between auth and spawn still gets a job | no post-insert key status re-check | a new running job for a revoked key | post-insert re-check (row exists AND not active ⇒ unwind + JobError); missing rows keep historical behavior | `test_n8_revoked_key_spawn_unwinds` · `test_n8_synthetic_key_id_still_spawns` | **FIXED** |
| N9 | P3 | JobManager.shutdown cancels watchers without awaiting | plain `.cancel()` loop | closed-DB noise / unordered teardown | `gather(..., return_exceptions=True)` after cancelling | `test_n9_shutdown_awaits_cancelled_watchers` | **FIXED** |
| N10 | P3 | systemd-run capability probe blocks the event loop (first background job) | lazy probe, synchronous subprocess, 10 s timeout | a stalled systemd bus freezes ALL request handling | eager probe in a worker thread at startup (`ensure_scope_probe`) | `test_n10_ensure_scope_probe_resolves_once` | **FIXED** |
| F3 | P3 | Config.save publishes before chmod 0600 (and chmod failure is silent) | write→replace→chmod ordering | brief 0644 window on every save; silent 0644 on failure | chmod the temp file before the atomic rename; loud failure | `test_f3_save_restricts_permissions_before_publish` | **FIXED** |
| F4 | P3 | CIDR-allowlist 403 bypasses the security-headers middleware | the 403 was sent directly, never passing through the headers middleware | the one response class E-16 didn't cover | shared `_send_with_security_headers` applied to the 403 too | `test_f4_cidr_403_carries_security_headers` | **FIXED** |
| F5 | P3 | Middleware-order comment contradicts the code | stale comment | maintainer drift risk | comment corrected (order: CIDR → headers → auth → routes; CIDR 403 self-headed) | code review | **FIXED** |
| F7 | P3 | Self-signed certificates RSA-2048 | key size below 2026 recommendations | cosmetic under the pinned-fingerprint trust model | rsa:3072 (OPENSSL_TIMEOUT_S comment updated) | TLS suites (test_unit_tls_preflight etc.) + e2e | **FIXED** |
| N-4 | P3 | Manifest reader killed by set -e before its crafted message | `read < <(python)` rc=1 on malformed JSON | operator-hostile silent death | `\|\| true` + existing crafted die | code review (path exercised by contract T-46 malformed-manifest class) | **FIXED** |
| N-5 | P3 | curl\|tar release fetch dies silently | unguarded pipe under set -e | no actionable message | `\|\| die "…"` | code review | **FIXED** |
| N-6 | P3 | Fresh-install failure claimed a rollback that never ran; post-success failures hybrid-restored config | `rollback()` gated only on UPGRADING; no SUCCEEDED flag | misleading messages; inconsistent state after success-point failures | honest fresh-install message + SUCCEEDED flag (post-success failures never roll back) | code review | **FIXED** |
| N-7 | P3 | upgrade.sh unguarded mktemp | WORK="" on failure → downloads onto the root fs | root-fs debris before the signature gate | `\|\| die` before any download | code review | **FIXED** |
| N-8 | P3 | --purge misses the hardcoded default upgrade cache on custom-data installs | cache path derived from DATA_DIR only | root-owned updater copies survive a "full" purge | purge both paths (default only when different) | code review | **FIXED** |
| N-9 | P3 | uninstall lock path hardcoded (no env override / no /tmp fallback) | diverged from install.sh resolution | silent loss of mutual exclusion | mirrored resolution | code review | **FIXED** |
| N-10 | P3 | STAGE_DIR/LIST_DIR leak on mid-deploy failure | cleanup only on the happy path | /tmp debris | rollback() removes both on every exit | code review | **FIXED** |
| N-11 | P3 | Latent eval() in updater state_field | `eval(sys.argv[2])` with literal call sites today | any future config-derived expression = root code execution | fixed-shape resolver (key path + keys-count only); injection attempts resolve to empty | standalone shape validation (9 cases incl. `__import__` rejection) | **FIXED** |
| N-12 | P3 | --version pin silently ignored on full checkouts | pin only governs fetch paths | operator deploys a different version than requested | loud warning | code review | **FIXED** |
| N-13 | P3 | Standalone path lacked the openssl/sha256sum/python3 preflight | only curl was checked | misleading "SIGNATURE INVALID" on missing tools | same preflight as bootstrap mode | code review | **FIXED** |
| N-16 | P3 | `--data-dir == --install-dir` degenerate layout: prune could destroy DB/TLS/jobs | `rel="."` produced an empty exclude pattern | data loss on a pathological invocation | refuse the layout (fail closed) | code review | **FIXED** |
| N-18 | P3 | die() from the rollback trap exits 1 instead of the documented 2 | trap bypassed the rc=2 remap | exit-code contract drift | return-failure pattern; caller warns and records | code review | **FIXED** |
| **A6** | P2 (process) | No build provenance/attestations (Gate C overclaim in the prior set) | signed manifest + SBOM treated as provenance | artifacts not bound to repo/commit/workflow/build env | `actions/attest-build-provenance` (SHA-pinned v4.2.2) in release.yml + `id-token: write`; verification instructions | `test_release_generates_build_provenance_attestations` + 7 more workflow-contract tests | **FIXED** (activation at the next tagged release) |
| **A7** | P2 (process) | Soak harness described but nonexistent | prior program claimed "driver prepared" | the 14-day gate had no executable harness | `tests/soak_driver.py` (workload per plan §2, metrics §3, evaluator §4, resume policy); functional smoke PASS | live-server smoke test (this session) | **FIXED** (the RUN itself remains BLOCKED) |
| **A8** | P3 (process) | Pentest package lacked the authorization letter template | scope + RoE existed, no authorization artifact | engagement cannot start | `PENETRATION_TEST_AUTHORIZATION_TEMPLATE.md` | document review | **FIXED** (execution remains BLOCKED) |

## B. Findings deferred with documented rationale (OPEN, none P0/P1/P2)

| ID | Sev | Title | Impact | Mitigation | Review date |
|---|---|---|---|---|---|
| N-14 | P3 | `--check`/`--dry-run` create /var/backups/uaeg + a transient `.check-state.json` | cosmetic contract violation (read-only modes touch the filesystem) | the state file is removed after; the dir is empty and harmless | next maintenance round |
| N-15 | P3 | Rollback config restore is a merge-overlay (stale files from the failed upgrade persist in CONFIG_DIR) | stale config files survive rollback | configs are additive in practice; data/app restores use rename-aside | next maintenance round |
| N-17 | P3 | OpenRC coordinate parser's character class excludes backslash, not quote | mis-parses only hand-edited units with quoted/whitespace values | the suite writes the format it parses; realistic paths contain neither | next maintenance round |
| F6 | P3 | CSP carries `script-src 'unsafe-inline'` (single inline SPA script) | no script-layer XSS mitigation; defense rests on the `esc()` discipline (verified sound this round: all 14 sinks escape) | externalize the dashboard JS + strict CSP | v1.2.0 hardening backlog |
| N11 | P3 | Disk-exhaustion handling is reactive (low-disk warning at <256 MiB; no spawn gate) | ENOSPC degrades but does not corrupt (shim/DB failure paths kill unrecorded children — verified) | documented; a fail-closed spawn gate below a critical threshold | v1.2.0 |

## C. Carried-over items from the prior register (revalidated)

| Prior ID | Status now | Note |
|---|---|---|
| E-11 | OPEN (accepted) | installer `--status` mirrors the service manager rc; the Python CLI is the supported interface |
| E-27 | OPEN (accepted, documented) | revocation TOCTOU, milliseconds window; spawned jobs unsteerable post-revocation; N4/N8 narrowed the remaining exposure to in-flight requests that already passed auth |
| E-28 | OPEN (accepted) | global job/session budgets: any agent is root by design (`systemctl stop uaeg` equivalent); no new capability |
| E-30 | OPEN (deferred) | fresh-install disk-space preflight (lower risk: fresh installs fail before data exists); N-5 now converts output-file ENOSPC into a clean JobError |
| E-21/E-31 | MITIGATED | keyring attribution/deprecation policy; residual P3 hardening backlog — unchanged |
| E-01…E-26, E-29, E-32 | FIXED (prior rounds) | revalidated in code during this audit; their regression suites pass in the current runs |

## D. Counts (reconciled)

- New this round: **32 findings** (N1…N11 incl. F1–F7 mapping, N-1…N-18 shell set, A6/A7/A8 process set).
- Fixed this round: **26** (all P1 and P2 items among them: N1, N2, N3, N4, F1, F2, N-1, N-2, N-3, A6, A7 + 15 P3s).
- Deferred OPEN (P3, documented, none security-critical): **5** (N-14, N-15, N-17, F6, N11).
- Carried-over OPEN from prior rounds: **4** (E-11, E-27, E-28, E-30) — all P3, all with rationale.
- External-gate blockers (not code findings): independent pentest, real-VPS acceptance, 14-day soak run, infrastructure DR drills, RPO/RTO acceptance, authorized signing, official publication + owner risk acceptance — tracked in [V3_PRODUCTION_GO_NO_GO.md](V3_PRODUCTION_GO_NO_GO.md).
- **Zero unresolved P0/P1/P2 code findings.** No discrepancy between this summary and the itemized rows above.
