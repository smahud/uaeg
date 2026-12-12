# Production-Readiness Re-Audit & Remediation Report — 2026-12-13 (second pass)

Baseline: `cc1f9f616bf88845b3d6bf73dd2b64a1e2673c49` (HEAD at re-audit start).
Scope: revalidation of the eight known findings (R-01..R-08), dependency
vulnerability remediation, and the regression discovered in the local gate
(T-01). Every status below is backed by a regression test or a recorded
verification run; nothing is claimed without evidence.

Statuses: **FIXED AND TESTED**, **VERIFIED ALREADY CORRECT**, **NOT
REPRODUCIBLE**, **ACCEPTED RISK**, **DEFERRED**, **BLOCKED**.

---

## 1. Findings register (re-audit)

| ID | Severity | Component | Root cause (verified) | Fix implemented | Regression test(s) | Status |
|----|----------|-----------|----------------------|-----------------|--------------------|--------|
| R-01 | High | `server.py` TLS runtime validation | `_resolve_tls_files()` invoked self-signed provisioning ONLY when cert/key files were missing — an existing mismatched/expired/wrong-SAN pair silently kept serving | Validation via `tlsutil.ensure_self_signed` on EVERY startup (reuse only when parseable + key match + SAN covers host + not near expiry; loud rotation otherwise); manual/certbot mode: fail-closed on unparseable/EXPIRED material, loud warning on SAN mismatch | `test_r01_*` (11 tests: missing→provisioned, valid→reused, SAN mismatch→rotated, expired→rotated, key mismatch→rotated, corrupted→rotated, IPv4/IPv6 typed SAN, manual valid/expired/unparseable/SAN-warn) | FIXED AND TESTED |
| R-01b | Medium | `tlsutil.py` rotation crash-safety | Two sequential renames are not atomic as a pair; no fsync; failures surfaced as raw `OSError` instead of the documented `TlsProvisionError` | Staged strategy: fsync both `.tmp` files before the renames, back-to-back renames, parent-dir fsync; every failure wrapped into `TlsProvisionError`; stale `.tmp` cleanup + self-healing (validation on every startup detects a pair split by an interruption and rotates) | `test_r01b_interrupted_rotation_self_heals`, `test_r01b_staged_rotation_leaves_no_tmp_files_and_recovers_stale` | FIXED AND TESTED |
| R-02 | High | `install.sh` hostname/cert consistency | Upgrade/reconfigure with `--self-signed` and no `--domain`/`--public-ip` minted the certificate for a freshly DETECTED address while the config silently kept its old `public_host` | On upgrade with an existing config and no explicit host, the existing configured `public_host` is read and used for certificate provisioning (SAN and `public_host` stay in agreement); explicit `--domain`/`--public-ip` still replaces the host | `tests/test_e2e_upgrade_hostname_consistency.py` (5 e2e tests: host preserved, cert covers the configured host, no address-SAN leak, explicit `--public-ip` still wins, data/keys preserved) | FIXED AND TESTED |
| R-03 | High | `cli.py` doctor TLS check | `check("TLS certificate", True, …)` was hardcoded True whenever the file existed — OpenSSL failures, expired, mismatched and wrong-SAN certificates all reported green | Rewritten through the shared `tlsutil` helpers: FAIL on missing cert, missing key, unparseable, EXPIRED, key/cert mismatch, SAN mismatch vs `public_host`, world-readable key; actionable per-mode remediation in every failure; expiring-within-30d stays a loud note | `test_r03_doctor_*` (8 tests covering each failure class + healthy + expiring-note) | FIXED AND TESTED |
| R-04 | Medium | `executor/pty.py` pending input | `write()` appended data to `_pending` BEFORE the cap check — repeated rejected writes grew the backlog past the cap anyway | Cap enforced BEFORE any mutation (projected size; single-write-over-cap rejected outright); all `_pending` mutations serialized under `_pending_lock` (event loop + termination workers) | `test_r04_rejected_writes_never_grow_the_backlog`, `test_r04_concurrent_writes_keep_the_backlog_bounded`, `test_r04_write_on_closed_session_is_a_clean_error` | FIXED AND TESTED |
| R-05 | High | `executor/jobs.py` PID identity | Identity verification was incomplete: watcher polling used liveness only; legacy rows without a start-time stamp were still signalled and re-attached | Watcher verifies (boot id, pid, `/proc/<pid>/stat` start time) on every poll — a recycled pid finalizes the job as interrupted without ever being signalled; `_pid_identity_matches` treats a missing stamp as UNPROVEN; `reattach()` marks legacy rows interrupted and attaches no watcher; `cancel()` never signals an unproven pid | `test_r05_legacy_row_without_identity_stamp_is_never_signalled`, `test_r05_legacy_row_is_not_reattached`, `test_r05_watcher_poll_detects_pid_recycling`, `test_r05_identity_check_strict_for_unstamped_pids` (existing C3 tests cover boot-id/start-time mismatch) | FIXED AND TESTED |
| R-06 | High | `server.py`/`jobs.py`/`db.py` retention | Retention ran ONLY at server startup — a continuously-running service grew without bounds; no concurrent-job cap; no total storage ceiling | `run_retention_pass` (audit-log trim + artifact cleanup + disk guard) at startup AND hourly (`_retention_loop`, to_thread, cancelled during graceful shutdown before the store closes); `exec.max_concurrent_jobs` spawn cap; `exec.max_total_job_bytes` oldest-first size ceiling (running jobs exempt + loudly reported); configurable `job_retention_days`/`job_retention_count`; PTY sessions already capped by `exec.max_sessions` | `test_r06_spawn_enforces_concurrent_job_cap`, `test_r06_cleanup_enforces_total_size_cap`, `test_r06_retention_pass_is_safe_and_complete`, `test_r06_retention_loop_cancels_promptly`, `test_r06_config_validates_new_bounds`, `test_r06_config_from_dict_backfills_new_fields` | FIXED AND TESTED |
| R-07 | High | `executor/jobs.py` env passthrough | `UAEG_JOB_OUTPUT_CAP` was set BEFORE caller-provided env vars were applied — callers could raise their own output cap (disabling a resource limit) | `build_job_env()`: caller values applied first with reserved internal names REFUSED (warning logged), internal settings applied LAST; PTY `open()` treats `UAEG_SESSION_ID` identically (`RESERVED_SESSION_ENV`) | `test_r07_caller_cannot_override_output_cap`, `test_r07_internal_cap_always_set`, `test_r07_spawn_env_uses_internal_cap`, `test_r07_session_env_reserved_constant` | FIXED AND TESTED |
| R-08 | High | `.github/workflows/release.yml` | The gate accepted a release if ANY single check-run on the SHA had succeeded — one green job authorized publishing untested code | New `release/verify_release_gate.py`: requires a completed+successful run of the required "CI" workflow (by name AND path) on the EXACT SHA, with EVERY required job (3.11/3.12/3.13 matrix, os-support, shellcheck, lint, deps-audit, upgrade-contract, installer) present and successful; missing/failed/cancelled/in-progress/stale-SHA all rejected; least-privilege `actions: read` + `contents: write` on the workflow, `contents: read` added to CI | `tests/test_unit_release_gate.py` (12 tests: the seven mandated negative scenarios + acceptance + workflow-identity/normalization guards) | FIXED AND TESTED |
| D-01 | Critical | dependency pins | `mcp==1.27.0` + `starlette==0.50.0` carried 21 known vulnerabilities (pip-audit, OSV: PYSEC-2026-3481/3482/3483, CVE-2026-59951, CVE-2026-116684/116685/116686/115563, PYSEC-2026-161/2280/2281/248/249) | Pinned `mcp==1.30.0` + `starlette==1.3.1` (fix versions of every advisory; mcp 1.30.0's `starlette>=0.27` constraint accepts 1.3.1); `pyproject.toml` + CI deps-audit line updated in lockstep; uvicorn 0.44.0 had no advisories and is unchanged | `pip-audit --skip-editable -r <new pins>` → "No known vulnerabilities found"; full unit+e2e suites green on 3.11/3.12/3.13 with the new pins | FIXED AND TESTED |
| T-01 | Medium | test race | `test_c2_pty_terminate_bounded` asserted `exit_code == 0` immediately after `open()` — under load the SIGHUP from `close()` legitimately raced (and killed) the not-yet-finished child → −1; this was the failure behind ALL THREE Python-matrix jobs failing in baseline run 49012839878 | Test now (1) bounded-waits the fast command's natural exit, then asserts its true exit code 0, and (2) closes a deliberately LIVE session and asserts the termination bound — the actual C2 contract. No assertion was weakened; the precondition is now explicit | `test_c2_pty_terminate_bounded` (rewritten, deterministic: passes in the full-suite run that failed before) | FIXED AND TESTED |

**Baseline CI run 49012839878 @ cc1f9f6** (verified via the GitHub API): failed
jobs = `Test (Python 3.11)`, `Test (Python 3.12)`, `Test (Python 3.13)`
(T-01), `Dependency audit (pip-audit)` (D-01). Both root causes are fixed and
tested above.

## 2. Dependency & supply-chain audit

- Direct deps at baseline: mcp 1.27.0, starlette 0.50.0, uvicorn 0.44.0.
- `pip-audit` at baseline: **21 known vulnerabilities in 2 packages**.
- Remediated pins: **mcp==1.30.0, starlette==1.3.1, uvicorn==0.44.0** →
  `pip-audit` output: `No known vulnerabilities found`.
- Compatibility verified, not assumed: full unit suite (295 tests) and the
  real-TLS/real-protocol e2e suites (smoke + dashboard-auth + hardening,
  32 tests) pass on Python **3.11.18, 3.12.16 and 3.13** with the new pins;
  the installer-repair and hostname-consistency e2e suites (full installs)
  also pass.
- No vulnerability suppressions, no `--ignore`d IDs, no unpinned production
  dependencies (exact pins retained for reproducibility).

## 3. CI verification (local, pre-commit gate)

Executed against the exact working tree, same commands the workflow runs:

| CI job | Local equivalent | Result |
|---|---|---|
| Test (3.11) | uv-managed CPython 3.11.18 venv, `pip install -e ".[dev]"`, unit suites + e2e smoke/dashboard/hardening | 295 unit PASS, 32 e2e PASS |
| Test (3.12) | 3.12.16 venv, identical commands | 295 unit PASS, 32 e2e PASS |
| Test (3.13) | uv-managed CPython 3.13 venv, identical commands | 295 unit PASS, 32 e2e PASS |
| os-support | `bash tests/test_os_support.sh` (host mode) | 56/56 PASS |
| shellcheck | shellcheck 0.11.0 `--severity=error` on install/upgrade/updater/uninstall | PASS |
| lint | `ruff check src/ tests/ --select F,E9 --ignore F841,F811` | PASS |
| deps-audit | `pip-audit --skip-editable -r <new pins>` | PASS (0 vulns) |
| upgrade-contract | `bash tests/test_upgrade_contract.sh` | See note (a) |
| installer + repair | `tests/test_e2e_installer_repair.py` (12) + `tests/test_e2e_upgrade_hostname_consistency.py` (5) | 17 PASS |

(a) The upgrade-contract suite fails when run against a DIRTY tree: its
initial install comes from the working tree (new config schema fields) while
its "remote" is cloned from the committed HEAD (old schema) — the installer's
P0 incompatibility guard correctly refuses to deploy old-schema source over
a new-schema configuration. The suite is defined against a committed tree;
it is re-run as the pre-push gate immediately after the commit (result
recorded in §5).

Alpine/RHEL container variants of os-support and the docker-based checks
could not run locally (no docker in this environment); they run in the
GitHub Actions `os-support` job on the pushed commit — verified remotely
after push.

## 4. Security posture summary (verified areas)

- Authentication/authorization: duplicate-Authorization rejection, DB-error
  fail-closed, key-scoped ownership on jobs/sessions, dashboard password
  login — covered by the existing 28-test dashboard-auth suite (runs in CI,
  explicitly listed) and re-run green in all three matrix venvs.
- TLS: no unsafe fallback (no no-SAN certificate is ever generated);
  fail-closed startup for unusable material in every mode; rotation is loud
  and crash-safe.
- Execution: privileged execution with the service account is the
  documented architecture (docs/LIMITATIONS.md) and is preserved; identity
  proven before ANY signal; unbounded buffers eliminated (input, output,
  storage, concurrency).
- Secrets: redaction suite `test_unit_security_redaction.py` green; the
  disposable operator PAT used for pushing was used only as a push
  credential and is not persisted anywhere in the repository, logs, or
  reports.

## 5. Push and remote verification

This report is committed as part of the remediation commit. The pre-push
gate re-runs the complete pipeline against the committed tree; the pushed
SHA's GitHub Actions run (full matrix + os-support + shellcheck + lint +
deps-audit + upgrade-contract + installer) is then verified via the API on
that exact SHA before the run is considered concluded. The release gate
(R-08) additionally prevents any tag from publishing from an unproven SHA.

## 6. Known limitations / accepted risks (unchanged unless noted)

- SQLite sync-store on the event loop — accepted risk (documented; see
  BUG_FIX_REGISTER.md).
- The 24-hour soak and real-machine systemd/OpenRC smoke are NOT executed
  locally; the os-support container variants run in remote CI only.
- Let's Encrypt IP-certificate profile — deferred (unchanged).
- Windows support — preparation only (unchanged).
- Legacy background-job rows persisted before v1.1.1 are now marked
  `interrupted` at startup reconciliation (R-05 strictness): the process,
  if still running, is left to the operator rather than being signalled
  unproven. This is a deliberate, documented behavior change in the safe
  direction.

## 7. Final decision (at commit time)

**CONDITIONALLY READY** — every Critical/High finding in scope is FIXED AND
TESTED locally across the full Python matrix, with the sole remaining
condition being the green GitHub Actions run on the pushed SHA (which the
release gate now structurally requires for any release). Should that remote
run fail, the correct status is NOT PRODUCTION READY until the failure is
fixed and re-verified.

---

## Addendum — remote verification (final)

Pushed commits on `main`:

| Commit | Subject | Remote CI (run on that exact SHA) |
|---|---|---|
| `c05eb62` | fix(security): production-readiness re-audit remediation (R-01..R-08, deps, flaky matrix) | run 49023953372 — 6/9 jobs green; all three Python-matrix jobs failed on ONE test-isolation defect (the R-07 e2e env test's Popen fake lacked the context-manager protocol on systemd-cgroup runners, which locally have no `.service` cgroup) |
| `1ad03ba` | fix(test): R-07 env test isolation on systemd-cgroup hosts | run **49025702441 — 9/9 required jobs completed+success**: Test (3.11), Test (3.12), Test (3.13), OS support (incl. Alpine + Rocky containers), ShellCheck, lint, deps-audit, upgrade-contract, installer |

Release gate verification (live, against the real API): `python3
release/verify_release_gate.py smahud/uaeg 1ad03ba…` → "release gate
passed: 9/9 required jobs successful" (exit 0). A tag cut from this SHA
would clear the R-08 gate; an untested SHA cannot.

## Final decision

**PRODUCTION READY** — with the standing, previously-documented accepted
risks (BUG_FIX_REGISTER.md): the sync SQLite store, the un-run 24h soak,
the deferred Let's Encrypt IP profile, and the privileged-execution threat
model itself. No unresolved Critical/High finding remains; the complete
local matrix (3.11/3.12/3.13) and the complete remote CI (all nine
required jobs, container OS checks included) are green on the exact
delivered SHA `1ad03ba`.
