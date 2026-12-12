# ENTERPRISE BASELINE AUDIT — UAEG

Date: 2026-12-13
Auditor: enterprise production-readiness program (session 2026-12-13)
Repository: https://github.com/smahud/uaeg
Branch: `main`
HEAD SHA at audit start: `8260b5530f4469032a91157138130c37ed26c22d`
Working tree: **clean** (no uncommitted or untracked changes; verified `git status --short` empty)
Latest release tag on this branch: `v1.0.0` (pyproject version: `1.1.0`, in development)
Existing audit trail: extensive prior audit reports under `report/` (COMPREHENSIVE_BASELINE_AUDIT, REMEDIATION_REAUDIT_2026-12-13, PRODUCTION_READINESS_AUDIT, and others) were **revalidated against the current code** before recording the findings below — every finding in this document was confirmed by direct inspection of the current tree, not inherited.

---

## 1. Repository identity and architecture (as found)

UAEG is an MCP-over-HTTPS gateway that lets a hosted AI agent execute native shell commands, manage background jobs and persistent PTY sessions on a remote Linux VPS.

Components (verified in tree):

| Component | Path | Notes |
|---|---|---|
| MCP server + ASGI assembly | `src/uaeg/server.py`, `app.py`, `mcp_tools.py` | uvicorn dual-listener (MCP public HTTPS + dashboard private), supervised shutdown |
| Bearer auth | `src/uaeg/auth.py` | per-request SHA-256 verifier lookup, duplicate-Authorization rejection, DB-failure denial |
| Dashboard auth | `src/uaeg/dashauth.py` | scrypt password hash, sessions with idle/absolute expiry, CSRF, login rate limiting |
| Executor | `src/uaeg/executor/{runner,jobs,pty}.py`, `_jobwrap.py` | process-group signalling, bounded output, retention |
| Containment | `src/uaeg/containment.py` | key revocation terminates the key's live sessions/jobs |
| Storage | `src/uaeg/db.py` | SQLite; online-backup API for consistent snapshots |
| TLS | `src/uaeg/tlsutil.py` | single source of truth: typed SANs, atomic generation, reuse/rotate policy, pair validation |
| CLI | `src/uaeg/cli.py` | serve/init/pass/generate/keys/jobs/sessions/status/doctor/config/db/version |
| Installer | `install.sh` (2,081 lines) | unified installer/bootstrap; OS auto-detection; systemd + OpenRC abstractions |
| Updater | `updater.sh` (1,755 lines) | versioned safe-upgrade engine: snapshot → staged clone → in-place upgrade → zero-data-loss verification → automatic rollback |
| Bootstrap | `upgrade.sh` | permanent operator bootstrap: resolves latest release, verifies Ed25519 signed manifest, verifies+runs the updater |
| Release tooling | `release/make_release.py`, `verify_release.py`, `verify_release_gate.py`, `release/manifests/`, `release/keys/` (5 public keys) | signed manifests, SHA-256 sidecars, strict release gate |
| CI | `.github/workflows/ci.yml` (8 jobs), `.github/workflows/release.yml` | Python 3.11/3.12/3.13 matrix, os-support (Alpine/Rocky containers), ShellCheck, ruff, pip-audit, upgrade-contract suite, installer smoke; release gate on exact SHA |
| Tests | 25 Python suites + 2 shell suites | unit, regression (v033→v110), e2e (smoke, dashboard auth, hardening, installer repair), installer CLI contract, release gate, security redaction |

**Security posture note (must be preserved in all documentation):** an authenticated agent receives unrestricted root execution capability by design. Advisory restricted paths are usage rules communicated to agents, NOT a security boundary. UAEG does not provide sandbox isolation. This is the documented product threat model (docs/SECURITY.md, docs/LIMITATIONS.md) and was verified to still be stated correctly.

## 2. Baseline test evidence (executed in this session, current tree)

| Suite | Result |
|---|---|
| `pytest tests/test_unit_*.py tests/test_dashboard_auth.py tests/test_installer_cli_contract.py` | 1 FAILED — `test_unit_regression_hardening_20261213.py::test_c2_pty_terminate_bounded` (test assertion bug, see E-1) |
| `pytest tests/test_e2e_smoke.py` | 9/9 passed |
| `pytest tests/test_e2e_dashboard_auth.py tests/test_e2e_hardening.py` | 23/23 passed |
| `pytest tests/test_e2e_installer_repair.py tests/test_e2e_upgrade_hostname_consistency.py` | 13/13 passed |
| `bash tests/test_os_support.sh` | 56/56 passed |
| `bash tests/test_upgrade_contract.sh` | 291/291 passed |
| `ruff check src/ tests/ --select F,E9 --ignore F841,F811` | clean |
| ShellCheck | NOT runnable in this sandbox (tool absent; CI runs it) |
| GitHub Actions CI (remote) | last recorded run on this SHA family: 9/9 green (per `report/RELEASE_VERIFICATION.md`); re-verification after changes is required before release |

## 3. Confirmed findings (revalidated against current code)

Severity levels: P0 critical security/data-loss risk · P1 high security, reliability or production blocker · P2 important functional/operational defect · P3 maintainability/usability/documentation.

### A-1 (P1) Health-check URL construction is duplicated and unsafe for IPv6 / dev-HTTP
- `src/uaeg/cli.py` `cmd_status` (line ~441) and `cmd_doctor` (line ~562) build `https://{host}:{port}/healthz` inline.
- Failures confirmed by inspection:
  - IPv6 literal bind (e.g. `2001:db8::1`) produces an invalid URL (unbracketed IPv6 + port).
  - `UAEG_DEV_INSECURE_HTTP=1` (explicit development mode honored by `Config.mcp_url()`) is ignored — `uaeg status`/`uaeg doctor` report `health: unreachable` against a healthy HTTP listener (false negative).
  - Two independent construction sites — no single source of truth (`config.mcp_url()` covers `/mcp` only).
- No regression tests exist for health URL host/scheme matrix.
- Remediation: single `Config.health_url()`/`health_probe_host()` helper; both commands use it; tests for IPv4/IPv6/DNS/wildcard/loopback × https/dev-http.

### A-2 (P1) Manual TLS certificate/key installer preflight is incomplete and late
- `install.sh` manual TLS section (lines ~1710–1716) validates only: both flags given, files exist, cert parses, key parses.
- Missing: certificate/key PAIR match, expiry, SAN vs configured host, key permission/readability checks.
- The check also executes AFTER the service has been stopped and the application replaced (destructive mutations at lines ~1360/1453) — a mismatched pair passes the preflight and fails only at final service startup, leaving the operator with a rolled-back install and no pre-mutation diagnostic.
- The runtime itself would fail closed (`server.py` `_resolve_tls_files` loads the pair), so the defect is "late, disruptive failure + false confidence in installer output", not silent-insecure-start.
- Test matrix for the preflight (valid pair / mismatched key / invalid cert / invalid key / expired / wrong SAN / missing file / permission failure / `--no-service`) does not exist.
- Remediation: full preflight via openssl, staged pre-mutation (parse-time for knowable facts + post-root re-validation) and re-checked with the final resolved host in the TLS provisioning section; never expose private-key bytes; output states that preflight success does not imply service-startup verification.

### A-3 (P1) Release gate evaluates ALL matching runs instead of the authoritative latest run
- `release/verify_release_gate.py` `evaluate_gate` rejects when ANY matching run on the SHA is failed/in-progress. A re-run scenario (older failed run + newer successful run on the same SHA) is therefore incorrectly REJECTED; conversely the "authoritative latest run" concept the module documents is not actually implemented — job verification always runs against the newest *successful* run while the loop's verdict scans all runs.
- Required semantics (per gate contract): identify the authoritative latest run on the exact SHA (max run id); if it is in progress → reject; if failed/cancelled → reject; if success → require every required job present/completed/successful on THAT run. Older failed runs superseded by a newer successful run must not block; an older successful run must NEVER authorize when the latest failed.
- Missing tests: single failed run; older-failed+newer-success; older-success+newer-failed; newer in-progress; rerun behavior.
- Remediation: rewrite `evaluate_gate` to authoritative-latest semantics + extend `tests/test_unit_release_gate.py` with the full matrix (without weakening any existing assertion).

### A-4 (P2) systemd-only operator guidance in the CLI and four documents
- `src/uaeg/cli.py` prints `sudo systemctl restart uaeg` (config set note, TLS fix hint) regardless of the detected init system; OpenRC (Alpine) hosts receive misleading guidance. (`_detect_init_system`/`_service_state` are correct.)
- Same systemd-only instruction in `docs/CONFIGURATION.md` (5 sites), `docs/TROUBLESHOOTING.md` (2), `docs/USAGE.md` (1), `docs/ACCEPTANCE.md` (3).
- Remediation: init-system-aware hint in the CLI; docs show both `systemctl` and `rc-service` forms.

### A-5 (P1) CI supply-chain hardening gaps
- Third-party actions pinned to mutable refs: `actions/checkout@v4`, `actions/setup-python@v5` (tags), `ludeeus/action-shellcheck@master` (branch — worst case).
- Test containers pinned by tag only: `alpine:3.20`, `rockylinux:9` — no immutable digests.
- `pip-audit` job audits a **manually duplicated** dependency list (`printf 'mcp==1.30.0\nstarlette==1.3.1\nuvicorn==0.44.0\n'`) instead of deriving from `pyproject.toml` — the project's actual source of truth; a future dependency bump silently audits stale pins.
- No SBOM generation for release artifacts; no secret scanning; no license compliance check; static analysis limited to ruff F/E9 (deliberate — documented).
- Remediation: SHA-pin all actions (SHAs resolved via `git ls-remote` in this session), digest-pin containers, derive the audit input from pyproject, add gitleaks secret scanning, add CycloneDX SBOM + license report to the release workflow, update the release-gate REQUIRED_JOBS set to include the new mandatory CI jobs, keep the reproducible release verification intact.

### B-1 (P1) CLI operator surface is incomplete for production operation
- No `uaeg update` / `uaeg repair` / `uaeg rollback` / `uaeg service`; no `uaeg doctor --json`; no machine-readable diagnostics schema; no documented exit-code scheme (today: ad-hoc 0/1/2/130).
- The trusted delegation chain EXISTS and is mature (system bootstrap `/usr/local/sbin/uaeg-upgrade` installed by install.sh, refreshed by the updater; verified updater cache at `<data_dir>/upgrade/last-updater.sh`), but the installed application exposes none of it — operators must remember installer paths.
- Remediation: new CLI commands that DELEGATE to the existing verified bootstrap/updater (no second updater implementation in Python), init-system-aware `service` subcommands, `doctor --json` with a versioned schema, unified exit-code contract.

### B-2 (P1) TLS certificate/key documentation is insufficient
- No `docs/TLS.md`. The installer `--help` for `--cert/--key` is one line; no explanation of PEM, fullchain vs cert, SAN validation, DNS vs IP certs, expiry/renewal, Let's Encrypt reuse, external CA usage, permission requirements or common TLS error troubleshooting.
- Remediation: `docs/TLS.md` tutorial + CLI help pointer + installer help pointer.

### E-1 (P2) Flaky/incorrect test assertion in PTY termination test
- `tests/test_unit_regression_hardening_20261213.py::test_c2_pty_terminate_bounded` asserts the killed child's exit code is in `(-1, 137, None)`. The implementation (`pty.py::_set_exit_code` via `os.waitstatus_to_exitcode`) returns **`-9`** for a SIGKILL-terminated child (documented Python convention); the test's allowed set omits it, so the test fails whenever the SIGKILL timing lands before the grace poll observes a different value. Observed failing in this environment at baseline.
- Remediation: accept the Python signal convention (`-9`) in the allowed set — the C2 contract under test (bounded close) is unaffected.

### O-1 (P3) Documentation/consistency residuals
- `docs/WINDOWS_SUPPORT.md` and `docs/PRD.md` describe future/unimplemented work (acceptable as plans; must not be described as features).
- `report/` contains ~40 historical reports; several contain now-stale commands. Historical records are explicitly labeled by date; acceptable, but the new enterprise reports must supersede them in the README index.

## 4. Production blockers at baseline (summary)

1. A-1: false health diagnostics (IPv6/dev-HTTP) — P1.
2. A-2: TLS preflight not enforced pre-mutation — P1.
3. A-3: release-gate rerun semantics — P1.
4. A-5: supply-chain pinning gaps — P1.
5. B-1/B-2: operator CLI + TLS documentation gaps — P1/P1.
6. E-1: baseline test failure (test bug) — P2.

## 5. Non-findings (verified healthy — no action)

- Signed update chain: bootstrap verifies Ed25519 manifest signature + updater SHA-256 before execution; updater verifies staged assets against manifest pins; no unverified-download-and-execute path exists.
- Upgrade safety: automatic rollback on failure, zero-data-loss verification, upgrade lock, self-update cgroup guard, downgrade refusal.
- Auth/session layer: scrypt hashing, per-request key verification, immediate revocation with process containment, bounded bodies (8 MiB), duplicate-Authorization rejection, DB-failure denial.
- Retention/storage: periodic bounded retention, job output caps, disk-space guards, atomic config writes.
- init abstractions in installer and CLI detection: correct and tested (56 OS-support checks, 291 upgrade-contract checks, Alpine + Rocky containers in CI).

## 6. Remediation priority order (execution plan)

1. E-1 test fix (unblocks green baseline).
2. Phase A remediation (A-1, A-2, A-3, A-4, A-5) — protects the existing product.
3. Phase B CLI modernization (delegating to the trusted chain) — B-1..B-5.
4. Phase C installer/update UX verification and gap tests.
5. Documentation + observability sync (TLS.md, CLI reference, exit codes, quick-reference table).
6. Full local quality gates (pytest full tree, ruff, shell suites, bash -n; ShellCheck via CI), then `report/ENTERPRISE_PRODUCTION_READINESS.md` with an honest decision.
7. Commit (logically grouped) and push to `main` per the operator's explicit instruction for this session. No tag, no GitHub release, no deploy without separate approval.
