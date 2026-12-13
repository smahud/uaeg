# ENTERPRISE FINDINGS REGISTER — UAEG

Audit round: **enterprise production-readiness re-audit, 2026-12-13** (follows the 2026-12-13 first hardening round and the 2026-12-12 audit).
Baseline SHA: `4f3cb98e1ea680a9be01df016b4d9cd02d579a3b`. Remediation commits: `79f5cff` (core), `32a33fd` (supply chain), plus the docs/reports commit.

Severity classes: **P0** critical security/data loss · **P1** production-blocking · **P2** significant reliability/operational · **P3** maintainability/improvement.
Status: **FIXED** (with regression tests) · **MITIGATED** (documented control) · **OPEN** (accepted or deferred) · **BLOCKED** (external dependency).

## Register

| ID | Sev | Title | Evidence (baseline) | Status & disposition |
|---|---|---|---|---|
| E-01 | P1 | OpenRC `uaeg service status` treats a stopped service as an execution failure (exit 8) | `opscli.py:284-291,391-392` — rc-service exit 3 (stopped) mapped to EXIT_SERVICE; systemd branch already normalized | **FIXED** — `opscli.py` `_openrc_service_state` + normalized status branch; tests `test_unit_regression_enterprise_20261213.py` (7 tests) |
| E-02 | P2 | Misleading rollback instructions: bare `uaeg rollback` claimed to restore "the latest"; help mentioned a nonexistent `--dry-run` flag | `opscli.py:230-231`, `cli.py:1407-1408` | **FIXED** — truthful listing text + help; tests assert the misleading text is gone |
| E-03 | P2 | `service status` exit semantics inconsistent across init systems | `opscli.py:368-392` | **FIXED** with E-01 (parity test asserts identical exit codes) |
| E-04 | P3 | Missing systemctl during a status query returned 8, not 4 (missing dependency) | `opscli.py:375-377` vs module's own rule | **FIXED** — FileNotFoundError → EXIT_MISSING_DEP; test |
| E-05 | P3 | Rollback exit-1→10 remap contradicted the documented "propagated unchanged" contract | `opscli.py:247-248`, `exitcodes.py` docstring | **FIXED** — documented exception in `exitcodes.py`; restore-note gating fixed (E-06) |
| E-06 | P3 | "Backup remains on disk" note printed even when the bootstrap was missing (nothing ran) | `opscli.py:241-246` | **FIXED** — note suppressed on EXIT_MISSING_DEP; test |
| E-07 | P3 | Help/behavior exit-code mismatches (`generate`, `status`, `update --check --dry-run` precedence) | `cli.py:1098,1205,110-113` | **FIXED** — help texts now match actual behavior (generate always exits 0; status documents 2) |
| E-08 | P3 | `UAEG_SERVICE_NAME` ignored by `uaeg status`/`doctor` | `cli.py:369,375` | **FIXED** — honored everywhere; tests |
| E-09 | P3 | Dead code in `_service_action` (unreachable systemd-status enrichment) | `opscli.py:328-339` | **FIXED** — removed with note |
| E-10 | P3 | `uaeg status` crashed with a traceback on a corrupt database | `cli.py:459-468` | **FIXED** — guarded, prints "database unreadable"; test |
| E-11 | P3 | `install.sh --status` propagates the service manager rc (inactive = nonzero) | `install.sh:826-852` | **OPEN (accepted)** — documented behavior (exit mirrors systemctl/rc-service); the Python CLI is the supported interface |
| E-12 | P1 | Signed manifest did NOT cover the application source (only install.sh/upgrade.sh/updater.sh hashes) | `make_release.py:62-93`, `updater.sh:982-1054` | **FIXED** — manifest pins `source.git_sha` (updater verifies staging clone HEAD) + `source.archive` hash; old manifests keep working via a loud compat path |
| E-13 | P1 | Fresh standalone install extracted the source tarball with NO signature verification | `install.sh:1193-1194` | **FIXED** — fresh installs fetch + Ed25519-verify the manifest, then the pinned deterministic source archive; pre-v1.1.0 releases fall back to the auto-archive with installer-hash verification + loud warning |
| E-14 | P1 | OpenRC upgrades: daemon never restarted; old process's /healthz answer accepted as verification (false SUCCESS) | `updater.sh:329-346,410-419,1097-1098` (systemctl-only helpers) | **FIXED** — init-aware svc helpers (rc-service dispatch, init-script coordinate parsing) + verify_upgrade requires /healthz **version == target**; `tests/test_updater_openrc.sh` (13 checks) wired into CI |
| E-15 | P1 | CLI containment signalled pids without the (boot_id, pid_start) identity proof (same-boot PID recycling risk) | `containment.py:135-271` | **FIXED** — stamps verified before any signal (mirrors in-server C3/R-05); sessions now stamped at open(); unprovable pids reconciled without signalling; tests |
| E-16 | P2 | No browser security headers on dashboard responses (no CSP/XFO/nosniff/no-store on secret-bearing APIs) | `dashboard.py:46-51,387,436` | **FIXED** — `_SecurityHeadersMiddleware` on every response; tests |
| E-17 | P2 | `uninstall.sh --purge` destroyed keys/TLS/backups with no confirmation | `uninstall.sh:132-141` | **FIXED** — explicit YES confirmation (or `--yes`), paths printed first |
| E-18 | P2 | Uninstall lock used a different lock file than installer/updater (zero mutual exclusion) | `uninstall.sh:89-95` | **FIXED** — same `/var/lock/uaeg-upgrade.lock` |
| E-19 | P2 | Updater backup had no completeness marker (interrupted backup restorable over good data) | `updater.sh:538-590,768-770` | **FIXED** — `.backup-complete` marker; latest-selection, prune and explicit rollback all refuse markerless dirs |
| E-20 | P2 | pip/setuptools/wheel fetched at latest from PyPI as root on every install | `install.sh:1673` | **FIXED** — pinned `pip==25.3 setuptools==80.9.0 wheel==0.45.1` (versions verified available on PyPI 2026-12-13) |
| E-21 | P2 | Evergreen 5-key keyring, no attribution/deprecation policy | `install.sh:172-187`, `docs/BOOTSTRAP.md` | **MITIGATED** — `signing_key_fingerprint` recorded in manifests; documented keyring lifetime & deprecation policy in `docs/BOOTSTRAP.md` (enforcement of the two-release deprecation window is a publisher process obligation) |
| E-22 | P2 | SBOM incomplete: 3 direct pins only, no transitives, no resolved versions, no graph, not signature-covered | `make_sbom.py` (v1) | **FIXED** — v2 generator resolves the actual installed closure (35 components incl. anyio/httpx/pydantic/cryptography via pyjwt[crypto]), licenses, content hashes, dependency graph; fails closed; SBOM hash pinned inside the signed manifest; CI validates completeness |
| E-23 | P2 | No TLS expiry monitoring while running (certbot renewals never served until restart) | `server.py:130-135,375-378` | **FIXED** — hourly expiry re-check in the retention pass for manual/certbot certs; `runtime.active_cert_path` recorded |
| E-24 | P2 | No database corruption detection at server startup (quick_check only in doctor/CLI) | `server.py:337-346` | **FIXED** — startup quick_check fails closed with recovery guidance; tests (healthy DB passes, corrupt DB rejected) |
| E-25 | P2 | PTY sessions had no idle timeout (abandoned shells pinned max_sessions forever) | `pty.py:286-291` | **FIXED** — `exec.session_idle_timeout_s` (default 24 h, 0 disables) swept hourly; tests |
| E-26 | P3 | Finalized jobs/sessions rows never pruned (unbounded table growth) | `db.py:461-483` | **FIXED** — `prune_finalized_rows` (`exec.row_retention_days`, default 90 d, 0 disables); tests |
| E-27 | P3 | Revocation containment TOCTOU (job spawned by an in-flight request escapes the sweep) | `runtime.py:160-188` | **OPEN (accepted, documented)** — window is milliseconds; the spawned job is unsteerable after revocation (subsequent requests 401); residual risk documented in THREAT_MODEL.md |
| E-28 | P3 | Global (not per-key) job/session budgets enable cross-key DoS | `jobs.py:363-373`, `pty.py:286-291` | **OPEN (accepted)** — any agent is already root by design (`systemctl stop uaeg` is equivalent); no new capability introduced |
| E-29 | P3 | Stale `_job_identity_proven` docstring; PTY fd leak on pre-fork exception; `expires_within` error mapping | `jobs.py:787-793`, `pty.py:323-342`, `tlsutil.py:257-263` | **FIXED** — docstring corrected; fd leak closed with try/finally; expires_within mapping documented (fail-closed outcome kept) |
| E-30 | P3 | Fresh-install path lacks the disk-space preflight the upgrade path has; in-place flow ignores unit-detected install dir | `install.sh:1548,1601-1604,654-674` | **OPEN (deferred)** — lower-risk (fresh installs fail before data exists); deferred to the next maintenance round with this register entry as the tracking record |
| E-31 | P3 | Cross-key existence oracle in ownership errors; login throttle keyed to proxy peer; chunked-body cap gaps on non-reading endpoints; legacy no-password dashboard on non-loopback private binds; numeric innerHTML sinks; public `/` topology disclosure | security review P3 set | **FIXED (oracle)** — unified messages + tests; **MITIGATED (rest)** — documented in SECURITY_ASSESSMENT.md §residual with rationale; per-item hardening backlog |
| E-32 | P1 (process) | `main` branch unprotected: no required PRs, no required checks, no tag protection | GitHub API (404 at baseline) | **FIXED (this session, post-push)** — branch protection + rulesets configured via the GitHub API by the repository owner; see PRODUCTION_READINESS_DECISION.md §governance for the exact configuration and the evidence |

## Counts

- Discovered: **32** (E-01 … E-32)
- Fixed: **26** (all P1 code findings E-01/E-12/E-13/E-14/E-15 among them)
- Mitigated/documented: **3** (E-21, E-31 partial, audit-trail integrity limitation)
- Open/deferred (documented, none P0/P1): **4** (E-11, E-27, E-28, E-30) —
  *correction 2026-12-13 (V3 final audit): this row previously said "3"
  while listing four IDs; the itemized statuses above are authoritative
  and the V3 register (V3_FINAL_FINDINGS_REGISTER.md §C) revalidated all
  four. The same V3 reconciliation also corrected the suite-check count
  (291, not 292) and the +49/+47 regression-test count cited elsewhere.*
- Every fix carries regression tests; every deferred item has an owner-note and rationale above.

## Verification evidence

- Upgrade contract suite: 291 PASS / 0 FAIL (final run on the remediated tree — the "292" previously cited here and in sibling reports was a transcription error; corrected 2026-12-13 by the V3 final audit) — `report/evidence/enterprise-20261213/suite_summaries.txt`
- OpenRC updater suite: 13/13 PASS (new)
- OS support suite: 56/56 PASS
- Unit + security suites: 444 baseline + 49 new regression tests PASS locally; authoritative run = CI on the pushed SHA
- ShellCheck (severity=error) clean on all four root-running scripts
- DR cycle (backup → destroy → restore → verify): PASS — `report/evidence/enterprise-20261213/disaster_recovery_cycle.txt`
- Performance harness: PASS — `report/evidence/enterprise-20261213/performance_harness_results.json`
