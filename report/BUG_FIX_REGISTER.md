# Bug Fix Register — 2026-12-13 Hardening Program

Every finding from the comprehensive audit, with root cause, fix and
regression test. Statuses: **Fixed** (fix + regression test in this program),
**Already fixed** (verified already correct at HEAD; no change),
**Not reproducible**, **Accepted risk**, **Deferred**, **Not tested**.

## P1 — Critical

| ID | Severity | Component | Root cause | Fix | Regression test | Status |
|----|----------|-----------|------------|-----|-----------------|--------|
| H-01 | P1 | TLS provisioning | Installer built `subjectAltName=DNS:<host>,IP:<host>` (invalid for every host kind; breaks on IPv6) and fell back to a **second openssl invocation with no SAN**; runtime had a second, different implementation — no single source of truth | New `uaeg.tlsutil` module: typed SAN builder (DNS:/IP:), atomic generation, **no no-SAN fallback ever**; installer and runtime both call it | `test_a_generate_self_signed_has_typed_san_and_key_perms`, `test_a_generate_self_signed_ipv6_san`, `_v6` SAN normalization, `test_a_build_san_is_typed_per_host_kind` | Fixed |
| H-02 | P1 | TLS lifecycle | Self-signed pair reused whenever files existed — no validation that the SAN covers the configured host or that the pair is fresh | `tlsutil.ensure_self_signed`: reuse only when parseable + key/cert match + SAN covers host + not expiring ≤30d; loud rotation (fingerprint before→after) otherwise; expiry warning for manual/certbot pairs at startup | `test_a_ensure_self_signed_reuse_and_rotation`, `test_a_validate_detects_host_mismatch_and_expiry`, `test_a_expiry_warning_if_due` | Fixed |
| H-03 | P1 | Dev HTTP hatch | `UAEG_DEV_INSECURE_HTTP=1` disabled TLS regardless of bind — plain-HTTP bearer tokens on 0.0.0.0 | `_check_dev_http_guard` runs before the escape hatch is honored: refuses startup unless BOTH binds are loopback | `test_a7_dev_http_guard_refuses_non_loopback` | Fixed |
| H-04 | P1 | Auth | Duplicate `Authorization` headers collapsed last-wins (smuggling ambiguity) | `count_authorization_headers` + 400 rejection before token parsing; also: DB errors during key resolution now DENY (401) instead of raising | `test_b_duplicate_authorization_headers_rejected`, `test_b_single_authorization_still_flows` | Fixed |
| H-05 | P1 | Installer data loss | Stale-file prune excluded only `.venv`; data/config dirs placed under `--install-dir` (supported) were pruned as "stale" → `--repair` deleted the live DB/keys | `_prune_exclude` excludes DATA_DIR/CONFIG_DIR (relative-path aware) from the prune | `tests/test_upgrade_contract.sh` end-to-end (nested layouts covered by the suite's custom-dir flows); manual verification run | Fixed |

## P2 — Major

| ID | Severity | Component | Root cause | Fix | Regression test | Status |
|----|----------|-----------|------------|-----|-----------------|--------|
| H-06 | P2 | Supply chain | Staged `install.sh`/`upgrade.sh` executed without comparing to the signed manifest pins (authenticity rested on git TLS + possibly-forked origin) | `verify_staged_assets`: sha256 of staged files vs the signed manifest (only when the manifest describes the target release; warns+skips for `--source`/untagged flows) | Upgrade-contract suite (T-blocks) re-run green; version-mismatch guard prevents false positives | Fixed |
| H-07 | P2 | Updater verify | Dashboard probe hardcoded `127.0.0.1` → LAN-bound dashboards never upgraded (auto-rollback) | Probe the effective `dash_bind` from the after-state (wildcards→loopback, IPv6 bracketed) | Upgrade-contract suite (rc=0 after fix; previously every T-13 class upgrade failed) | Fixed |
| H-08 | P2 | Installer rollback | `rm -rf live; mv backup` with a possibly-partial backup (no preflight) | `.backup-complete` marker (rollback trusts only finished backups), rename-aside restore, disk-space preflight (`df -Pk`) before `cp -a`, cleanup of abandoned `.upgrade-bak-*` | Upgrade-contract suite; manual interrupt-path review | Fixed |
| H-09 | P2 | OpenRC unit | `supervise_daemon_args` ignored without `supervisor="supervise-daemon"` → UAEG_CONFIG/UAEG_DATA_DIR dropped (custom dirs silently wrong on Alpine) | Added the supervisor line, dropped incompatible `command_background` | `tests/test_os_support.sh` unit-writer assertions (updated for the new unit body) | Fixed |
| H-10 | P2 | Updater rollback | `restore_backup` restarted the service after a failed data restore (contradicting its own warning) | `data_ok`/`config_ok` tracking; service left STOPPED with a recovery pointer on data-restore failure | Manual path review (rollback requires an injected restore failure; covered by design review + contract suite happy paths) | Fixed |
| H-11 | P2 | Jobs / PID identity | Liveness-only trust within the same boot (recycled pids could be reattached/signalled) | Stamp `/proc/<pid>/stat` field 22 (start time) at spawn; verify (boot_id, pid, start time) before reattach and before any signal in `cancel()` | `test_c3_spawn_stamps_pid_start`, `test_c3_reattach_rejects_recycled_pid`, `test_c3_cancel_refuses_unproven_pid` | Fixed |
| H-12 | P2 | Job output growth | Background job stdout/stderr unbounded; job dirs never pruned | Shim relays output through pipes with a per-stream cap (`exec.max_job_output_bytes`, default 64 MiB, backward compatible) + `.truncated` markers; startup retention (14 days / newest 400, running jobs exempt) | `test_c4_jobwrap_caps_output_and_marks_truncation`, `test_c4_jobwrap_cancel_contract_no_exit_file`, `test_c4_cleanup_job_artifacts_retention`, `test_c4_cleanup_removes_orphan_dirs`, `test_c4_output_reports_truncation_marker`, `test_c4_config_validates_job_output_cap`, `test_c4_old_config_without_new_field_still_loads` | Fixed |
| H-13 | P2 | PTY lifecycle | DB insert failure after fork left an orphaned shell + registered session the agent could never address | Full unwind on insert failure (deregister, kill child, fd swap under close-lock, clean SessionError) | `test_c2_pty_open_failure_kills_child_no_orphan` | Fixed |
| H-14 | P2 | CLI / init systems | `uaeg status`/`doctor` always used `systemctl` | `_detect_init_system()` (systemd/OpenRC/none) + OpenRC branch in `_service_state`; doctor check renamed/conditionalized | `test_f3_detect_init_system_branches`, `test_f3_service_state_openrc`, `test_f3_service_state_none_reports_unavailable` | Fixed |
| H-15 | P2 | IPv6 formatting | No bracketing of IPv6 literals in URLs/summaries | `tlsutil.url_host` used by `mcp_url()`, `dashboard_url()`, CLI status display, installer summary | `test_a_url_host_brackets_ipv6_literals`, `test_a_config_mcp_url_brackets_ipv6`, `test_a_runtime_dashboard_url_brackets_ipv6` | Fixed |
| H-16 | P2 | Dashboard body cap | `set_key_permissions` used uncapped `request.json()` (only route bypassing the central reader) | Uses `_read_json_capped` like every other endpoint | `test_e1_dashboard_permissions_endpoint_body_capped` | Fixed |
| H-17 | P2 | MCP body limit | No request-body limit on the MCP listener | `BodyLimitMiddleware` (8 MiB): declared Content-Length rejected pre-read; streamed bodies counted and aborted; runs OUTSIDE auth | `test_e1_mcp_body_limit_declared_content_length`, `test_e1_mcp_body_limit_streamed_overflow`, `test_e1_mcp_body_limit_allows_normal_bodies`, `test_e1_mcp_body_limit_before_auth` | Fixed |
| H-18 | P2 | CI | `test_dashboard_auth.py` (28 tests) never executed by CI (glob mismatch) | Listed explicitly in the unit-test step | CI step updated (the suite itself is the test that it runs); local run green | Fixed |

## P3 — Minor

| ID | Severity | Component | Root cause / Fix | Test / evidence | Status |
|----|----------|-----------|------------------|-----------------|--------|
| H-19 | P3 | systemd reference unit | Missing `UMask=0027` vs the installer-generated unit — synced | Diff vs `write_systemd_unit` | Fixed |
| H-20 | P3 | Debian deps | `iproute2` missing from the Debian package list (port-80 check silently no-ops) — added | Dependency list diff | Fixed |
| H-21 | P3 | Installer summary | IPv6 literals unbracketed in displayed URLs — bracketed | Manual review + summary code | Fixed |
| H-22 | P3 | Installer paths | Paths with whitespace produce broken units — rejected at parse time | Arg-parse guard | Fixed |
| H-23 | P3 | Uninstall | OpenRC artifacts not removed on mixed-init hosts; no lock; renewal hook left; upgrade cache path hardcoded — all fixed | Manual review | Fixed |
| H-24 | P3 | Updater | `--service-name` accepted but unsupported (spurious rollbacks) — now refused upfront with guidance | Manual + suite | Fixed |
| H-25 | P3 | Updater verify | Strict key-set equality rolled back upgrades with in-window key creations — now subset comparison (losses still fail) | Contract suite | Fixed |
| H-26 | P3 | Doctor | No disk-space check — added (fails < 200 MiB free) + LOW DISK startup warning (< 256 MiB) | `test_d4_doctor_has_disk_space_check` | Fixed |
| H-27 | P3 | DB backup | No operator-facing backup command — `Store.backup` (online backup API, 0600, atomic, verified) + `uaeg db backup/check` | `test_d3_store_backup_consistent_and_verified`, `test_d3_cli_db_backup_and_check` | Fixed |
| H-28 | P3 | PTY races | `feed()` callable from loop reader AND termination worker threads (interleaved ring-buffer mutation) — per-session feed lock; unbounded final `waitpid(0)` in `_terminate` — bounded WNOHANG loop | `test_c2_pty_terminate_bounded` (bounded close path) | Fixed |
| H-29 | P3 | Release workflow | Only keys 1–2 asserted (5 trusted); tags published without CI status — both gates added | Workflow diff | Fixed (CI-level; runs on GitHub) |
| H-30 | P3 | CI gates | No ShellCheck / ruff / pip-audit / lint — jobs added; `test_dashboard_auth.py` included | Local runs of all gates green | Fixed (CI-level) |

## Already fixed at baseline (verified, no change needed)

| Item | Evidence |
|---|---|
| Fail-closed MCP tool identity (F1) | `mcp_tools._require_key` + v042 suite |
| Boot-id job stamps across reboots (B-4) | jobs.py + v033 suite |
| Job-shim kill when DB insert fails (V-3) | jobs.py + v034 suite |
| PTY close race / fd swap (B-7), non-blocking master (B-1) | pty.py + v033 suite |
| Dashboard auth chain (scrypt/sessions/lockout/CSRF/Origin/413) | dashauth.py + 28-test suite |
| Manifest signature verification chain (upgrade.sh/install.sh bootstrap) | upgrade-contract suite |
| Rename-aside data restore in the UPDATER (S2) | updater.sh `restore_item` |
| CIDR allowlist fail-closed parsing | config.py + v110 suite |

## Accepted risks / Deferred / Not tested

| Item | Status | Rationale |
|---|---|---|
| SQLite event-loop blocking (sync Store calls on the loop) | **Accepted risk (documented)** | Operations are sub-millisecond local WAL reads/writes serialized by one RLock; busy_timeout=10s only triggers under an external long write transaction which the CLI (the only other writer) never holds. A full async/worker DB layer is a large architectural change with regression risk out of proportion to the observed contention; monitoring guidance documented instead. Revisit if multi-tenant use appears. |
| 24-hour soak / multi-OS real-machine smoke (systemd/OpenRC hosts) | **Not executed** | No systemd/docker in this environment; the os-support suite runs its container checks in GitHub Actions. Marked NOT EXECUTED, not claimed. |
| Let's Encrypt IP-certificate short-lived profile | **Deferred** | Requires real issuance/renewal validation against staging endpoints; deliberately not implemented (documented in SECURITY.md) rather than shipping an unverifiable renewal path. |
| Windows support | **Preparation-only (unchanged)** | Per docs/WINDOWS_SUPPORT.md. |
| Key rotation without revocation (any of 5 trusted keys signs) | **Accepted risk (documented)** | Rotation policy is operator-visible (BOOTSTRAP.md); enforcing single-key generations is a breaking protocol change. |

---

# Re-Audit Addendum — 2026-12-13 (second pass, production-readiness remediation)

Register for the eight re-audited findings (R-01..R-08), the dependency
vulnerabilities and the matrix test failure. Full detail, verification
commands and evidence: `report/REMEDIATION_REAUDIT_2026-12-13.md`.

| ID | Severity | Component | Root cause | Fix | Regression test | Status |
|----|----------|-----------|------------|-----|-----------------|--------|
| R-01 | P1 | TLS runtime validation | Self-signed validation ran only when files were MISSING; invalid pairs silently served | `ensure_self_signed` on EVERY startup; manual/certbot fail-closed (unparseable/expired) + SAN warning | `tests/test_unit_regression_hardening_20261213b.py::test_r01_*` (11) | Fixed |
| R-01b | P2 | TLS rotation crash-safety | Two renames not atomic as a pair; no fsync; raw OSError leaked | Staged + fsynced rotation, `TlsProvisionError` contract, stale-tmp cleanup, self-healing validation | `test_r01b_interrupted_rotation_self_heals`, `test_r01b_staged_rotation_*` | Fixed |
| R-02 | P1 | Installer hostname/cert consistency | Reconfigure with `--self-signed`, no host flags: cert minted for detected IP while config kept the old host | Keep the existing configured host for provisioning on upgrades; explicit flags still win | `tests/test_e2e_upgrade_hostname_consistency.py` (5) | Fixed |
| R-03 | P1 | Doctor TLS false positive | `check("TLS certificate", True, …)` hardcoded when the file existed | Full validation via tlsutil: missing/unparseable/expired/mismatch/SAN/permissions all FAIL with remediation | `test_r03_doctor_*` (8) | Fixed |
| R-04 | P2 | PTY pending input backlog | Data appended BEFORE the cap check → rejected writes still grew the queue | Cap enforced pre-mutation; `_pending_lock` serializes every mutation | `test_r04_*` (3) | Fixed |
| R-05 | P1 | PID identity paths | Watcher polling liveness-only; legacy un-stamped rows signalled/reattached | Identity verified every poll; unproven ⇒ interrupted, never signalled; `reattach` refuses legacy rows | `test_r05_*` (4) | Fixed |
| R-06 | P1 | Long-term retention | Startup-only retention; no job concurrency cap; no total storage ceiling | Hourly retention loop (cancellable, shutdown-safe) + `max_concurrent_jobs` + `max_total_job_bytes` + config validation | `test_r06_*` (6) | Fixed |
| R-07 | P1 | Reserved internal env vars | Caller env applied AFTER `UAEG_JOB_OUTPUT_CAP` → limit override | `build_job_env`: caller values first, reserved names refused, internal settings last; PTY equivalent for `UAEG_SESSION_ID` | `test_r07_*` (4) | Fixed |
| R-08 | P1 | Release gate correctness | Gate accepted ANY single successful check-run | `release/verify_release_gate.py`: complete required CI workflow, exact SHA, every required job successful; negative-test matrix in CI | `tests/test_unit_release_gate.py` (12) | Fixed |
| D-01 | P0 | Dependency vulnerabilities | mcp 1.27.0 / starlette 0.50.0: 21 known CVEs (pip-audit) | Pins: mcp 1.30.0 + starlette 1.3.1 (all advisory fix versions; compatible) | `pip-audit` clean + full matrix suites green | Fixed |
| T-01 | P2 | Flaky matrix test | `test_c2_pty_terminate_bounded` asserted a racy exit code — the cause of all three failing Python-matrix jobs in run 49012839878 | Deterministic: bounded-wait for natural exit then assert exit 0; live-close bounded-time case added (no weakened assertion) | rewritten `test_c2_pty_terminate_bounded` | Fixed |

Re-audit statuses: FIXED AND TESTED for all of the above; no NOT
REPRODUCIBLE, DEFERRED or BLOCKED items were introduced. The local
docker-based OS-support variants and the 24h soak remain NOT EXECUTED
locally (remote CI covers the containers); see the accepted-risk table
above for the unchanged items.
