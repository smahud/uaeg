# ENTERPRISE BASELINE 2026 — UAEG

| Field | Value |
|---|---|
| Date | 2026-12-13 (UTC) |
| Repository | https://github.com/smahud/uaeg |
| Baseline commit (start of this program) | `4f3cb98e1ea680a9be01df016b4d9cd02d579a3b` |
| Implementation baseline | `46e30fea513097f03e8fd16c807b016511b35e8f` (CI 12/12 green, run 49038467704) |
| Version under remediation | 1.1.0 (dev), latest published release v1.0.0 |
| Test environment | Linux sandbox, Python 3.12.16, 2 vCPU, 4 GiB RAM; isolated UAEG_CONFIG/UAEG_DATA_DIR per test |
| Operator authorization | Repository owner (admin) authorized direct commits to `main` in this session (chat instruction 2026-12-13) |

## 1. Baseline commands and results (pre-remediation)

| Check | Command | Result |
|---|---|---|
| Unit + security suites | `python -m pytest tests/` | **442 passed, 0 failed** (192.6 s) |
| Lint | `ruff check src tests release --select F,E9 --ignore F841,F811` | PASS |
| Shell syntax | `bash -n install.sh upgrade.sh updater.sh uninstall.sh` | PASS |
| ShellCheck (severity=error) | `shellcheck -S error <scripts>` | PASS (local, v0.11.0) |
| Upgrade contract suite | `bash tests/test_upgrade_contract.sh` | **292/292 PASS** |
| OS support suite | `bash tests/test_os_support.sh` | 56/56 PASS |
| SBOM generation (v1 generator) | `python3 release/make_sbom.py` | 5 components (direct pins only — **incomplete**, see findings) |
| Dependency audit | pip-audit against `mcp==1.30.0 starlette==1.3.1 uvicorn==0.44.0` (CI gate) | PASS (no known advisories for the pinned set at audit time) |
| Branch protection (`GET /repos/smahud/uaeg/branches/main/protection`) | GitHub API | **404 — main NOT protected** |
| Repository rulesets | `GET /repos/smahud/uaeg/rulesets` | `[]` — none |
| Releases / tags | GitHub API | latest release v1.0.0; tags v0.3.3 … v1.0.0; no tag protection |
| Release signing material | `release/keys/uaeg-release-{1..5}.pub.pem` | 5 public keys committed; private keys NOT in repository (verified by gitleaks history scan in CI) |

## 2. Baseline architecture summary (verified by code inspection)

- **Server**: one process, two listeners — public MCP HTTPS (default 3902) + dashboard (default 3903, private bind); TLS mandatory (plain HTTP only behind `UAEG_DEV_INSECURE_HTTP=1` + all-loopback guard).
- **Auth**: agent keys are 256-bit CSPRNG `uaeg_*` secrets; only SHA-256 verifiers at rest; per-request verification (immediate revocation); duplicate Authorization headers rejected; DB failure fails closed.
- **Dashboard**: scrypt password, server-side sessions, CSRF tokens + Origin checks, per-IP login throttle; public bind requires password + TLS (fail-closed startup).
- **Execution**: argv-list subprocess (no `shell=True` string building), background jobs via detached shim with 64 MiB/stream output caps, PTY sessions with bounded ring buffers; (boot_id, pid, /proc starttime) identity proofs before any signal; per-key job/session ownership.
- **Storage**: SQLite WAL, 0600, online-backup API, retention passes hourly (audit log 20k rows, job artifacts 14d/400/4 GiB).
- **Update chain**: Ed25519-signed manifest → hash-verified versioned updater → staging clone → full pre-mutation backup → staged install → zero-data-loss verification → automatic rollback; exit-code contract 0/1/2/3/5.

## 3. Baseline findings (input to the findings register)

The re-audit discovery pass (four parallel deep reviews: CLI lifecycle, installer/update chain, application security, reliability) classified **29 findings** — see `ENTERPRISE_FINDINGS_REGISTER.md` for the full register with severities, file:line evidence and dispositions. Summary:

- **P0**: none found.
- **P1**: 5 (OpenRC service-status false failure; signature chain not covering application source; unsigned fresh-install source fetch; OpenRC upgrade false-success; CLI containment signalling unproven pids).
- **P2**: 9; **P3**: 15.

## 4. Environmental constraints identified at baseline (affecting scope)

| Constraint | Impact |
|---|---|
| No real VPS/VM access from the engineering sandbox | Cross-platform acceptance (Phase 5) prepared as executable procedures; execution BLOCKED |
| 14-day soak window exceeds session lifetime | Soak harness prepared; run status BLOCKED (never reported PASS) |
| No independent third-party tester | Penetration test scope prepared; results BLOCKED |
| Release signing private key not available in this session | v1.1.0 manifest can be generated but not signed; release publication BLOCKED at the signing gate |

Everything else in the enterprise program was executed and evidenced in this session.
