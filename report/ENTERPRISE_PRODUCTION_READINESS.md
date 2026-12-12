# ENTERPRISE PRODUCTION READINESS — UAEG

Date: 2026-12-13
Program: enterprise production readiness (audit + remediation + CLI modernization + supply-chain hardening)
Baseline: `report/ENTERPRISE_BASELINE_AUDIT.md` (recorded before any modification)
Branch: `main` (per the operator's explicit instruction for this session; no release tag was created and nothing was deployed)

---

## 1. Executive summary

UAEG entered this program already substantially hardened by its earlier
audit trail (reports under `report/`, remediation re-audit 2026-12-13
R-01..R-08). This program's baseline audit revalidated the entire tree and
found **six remaining P1-class gaps** — health-check URL construction, the
installer's manual-TLS preflight, release-gate rerun semantics, CI
supply-chain pinning, the missing operator CLI, and the missing TLS
documentation — plus one baseline test bug. **All of them are fixed in this
program, with regression coverage for each.**

The operator CLI now exposes the complete lifecycle — `uaeg update`,
`uaeg repair`, `uaeg rollback`, `uaeg service`, `uaeg doctor --json` —
through strict delegation to the existing, verified bootstrap/updater chain
(no second updater implementation exists in Python). The installer
validates operator-provided TLS material fully, pre-mutation, through both
a portable bash preflight and the application's own `tlsutil` validator.
CI is supply-chain hardened (SHA-pinned actions, digest-pinned containers,
pyproject-derived dependency audit, secret scanning, SBOM, strict
authoritative-latest release gate).

**Decision: CONDITIONALLY READY.**
Engineering-wise every applicable gate is green (442 Python tests, 347
shell checks, ruff, pre-commit, structural CI validation). What keeps this
from a full PRODUCTION READY verdict is the set of external validations
that cannot be performed from this environment and have not been
commissioned: an external penetration test, a long-duration soak test, and
a real-VPS acceptance run of this exact tree. These are listed under
"Outstanding external validation" — they are not optional, and a
PRODUCTION READY decision requires them.

## 2. What this program changed (defects fixed)

| # | Baseline finding | Severity | Fix delivered |
|---|---|---|---|
| A-1 | Health-check URLs built inline in `status`/`doctor`: invalid for IPv6 literals, wrong scheme under the development HTTP mode, two diverging construction sites | P1 | `Config.health_probe_host()` + `Config.health_url()` — the single construction site (wildcard-aware, IPv6-bracketed, dev-HTTP-aware); both commands consume it; 26 regression tests over the host × TLS-mode matrix |
| A-2 | Manual TLS preflight validated only existence+parse, after destructive mutations | P1 | Full preflight at parse time + post-root pre-mutation (bash, openssl) and in the provisioning phase through `uaeg.tlsutil.validate_manual_pair` with the final resolved host (semantic IPv6 SAN). Mismatched pair / expired / wrong-SAN / unparseable / unreadable material are all refused BEFORE the service is stopped; graceful degradation when repairing historical releases without the validator; private-key bytes never printed; output states preflight ≠ service-startup verification. 24 new tests |
| A-3 | Release gate rejected reruns (older failed + newer successful) and never implemented authoritative-latest selection | P1 | `evaluate_gate` rewritten to authoritative-latest-run semantics; 10 new tests covering the full mandated matrix (rerun accepted, stale-green-never-beats-new-red, in-progress, cancelled, order independence, job verification on the authoritative run only) |
| A-4 | systemd-only operator guidance (CLI + 9 doc sites) | P2 | `_restart_hint()` (init-aware) in the CLI; both systemd and rc-service forms in CONFIGURATION/TROUBLESHOOTING/USAGE/ACCEPTANCE |
| A-5 | CI supply chain: mutable action pins, unpinned containers, duplicated dep list, no SBOM/secret scan | P1 | All actions SHA-pinned (verified via git ls-remote), containers digest-pinned, pip-audit derived from pyproject.toml, gitleaks secret scanning job, CycloneDX SBOM job + release asset, pre-commit job; REQUIRED_JOBS kept in lockstep via a dedicated test |
| B-1/B-3/B-4 | No operator CLI for the trusted lifecycle; no doctor --json; no exit-code contract | P1 | `uaeg update / repair / rollback / service` delegating to `/usr/local/sbin/uaeg-upgrade` (flag forwarding, propagated exit codes, missing-bootstrap recovery guidance, never download-and-execute); `uaeg doctor --json` (`uaeg.doctor/v1`, stdout-is-JSON-only, no secrets — tested with a real key in the store); documented exit-code table (`uaeg.exitcodes`) |
| B-1 | Help system one line per command | P1 | Two-layer help: global quick-reference + security posture + exit-code table; every command's `--help` documents purpose/args/defaults/preconditions/side effects/permissions/exit codes/examples (locked by tests) |
| B-2 | No TLS documentation | P1 | `docs/TLS.md` — the full certificate/key tutorial (X.509, PEM, fullchain vs cert, SAN semantics, DNS vs IP, permissions, expiry/renewal, Let's Encrypt/external-CA/self-signed recipes, troubleshooting table); installer `--help` carries the concise pointer |
| E-1 | Baseline test failure: PTY termination test excluded Python's `-9` signal convention | P2 | Assertion set corrected; C2's actual contract (bounded termination) unchanged |

New files: `src/uaeg/exitcodes.py`, `src/uaeg/opscli.py`,
`release/make_sbom.py`, `docs/TLS.md`, `.pre-commit-config.yaml`,
`report/ENTERPRISE_BASELINE_AUDIT.md`, this report; new test suites:
`test_unit_health_url.py` (26), `test_unit_tls_preflight.py` (14),
`test_unit_cli_ops.py` (42) plus extended
`test_unit_release_gate.py` (+10) and `test_installer_cli_contract.py` (+10).

## 3. Architecture assessment

- The one-execution-path requirement (B4) is satisfied by construction:
  the Python CLI contains no release resolution, no download, no signature
  verification and no backup logic — it executes exactly one file, the
  locally installed, installer-managed system bootstrap, and propagates
  its exit codes. All trusted-chain logic stays in `upgrade.sh` /
  `updater.sh` where the 291-check contract suite exercises it.
- The installer preflight degrades gracefully against historical releases
  (staged v0.4.1 has neither `tlsutil` nor `validate_manual_pair`) — the
  permanent-bootstrap compatibility property is preserved and covered by
  the e2e installer-repair suite (which stages v0.4.1 by design).
- `doctor` remains strictly non-mutating in both output modes.
- The health endpoint exposes only status/version/uptime (verified); no
  secrets in any diagnostics path (regression-tested with live key
  material in the store).

## 4. Security assessment

- Threat model preserved and restated everywhere relevant: an
  authenticated agent receives unrestricted root execution BY DESIGN;
  advisory restricted paths are not a boundary. No claim of sandboxing
  was introduced anywhere in this program.
- The security layer (bearer auth, scrypt, sessions, CSRF, rate limits,
  body caps, duplicate-Authorization rejection, containment, redaction)
  was revalidated as healthy at baseline — no new findings, and no
  regressions: the full auth/dashboard/security suites pass (94 tests in
  test_dashboard_auth + e2e hardening).
- Program-added security controls: the pre-mutation TLS preflight (A2),
  supply-chain pinning + secret scanning + SBOM (A5), the authoritative
  release gate (A3), and the CLI secret-redaction contract for
  `doctor --json`.
- Residual risks: unchanged and documented — root execution by design,
  key-holder trust, self-signed client rejection, single-host blast
  radius. See docs/SECURITY.md and docs/LIMITATIONS.md.

## 5. Reliability assessment

- Upgrade/rollback reliability is enforced by the existing contract suite
  (291 checks: tampered manifest/updater rejection, offline rollback,
  auto-rollback with retry, confirmation semantics, downgrade refusal,
  v0.3.5-baseline upgrade compatibility, dirty-tree safety, incident
  regressions) — all green on this tree.
- The installer's data-integrity behaviors (app backup completeness
  markers, disk preflight, config backup, rollback trap) are unchanged and
  covered; the new preflight runs strictly before all of them.
- The PTY/job lifecycle suites (including the corrected C2 test) pass.

## 6. Cross-platform verification (Phase F — honest labels)

| Verification | Debian/systemd | RHEL/systemd | Alpine/OpenRC |
|---|---|---|---|
| OS detection + package mapping (tests/test_os_support.sh, 56 checks) | SIMULATED (host logic) | SIMULATED | SIMULATED + CI container (Alpine 3.20, digest-pinned) |
| CI container run of the OS-support suite | n/a (runner is Ubuntu) | TESTED in CI (rockylinux:9 container) | TESTED in CI (alpine:3.20 container) |
| Init-system abstraction logic (systemd/OpenRC dispatch, unit writers) | SIMULATED (bash function tests) | SIMULATED | SIMULATED |
| Installer fresh-install/upgrade on real VMs for THIS tree | NOT TESTED here | NOT TESTED here | NOT TESTED here |

CI container verification of this exact tree will run on push (the
workflows are structurally validated; the runs on the pushed SHA are the
authoritative evidence and are recorded below in section 8). Real-VM
installation of this exact tree across all three families remains an
outstanding external item (as it was at baseline; prior releases carry
documented live evidence in `report/`).

## 7. Test results (executed in this environment, this tree)

| Gate | Result |
|---|---|
| `pytest tests/` (full tree: unit + regression + e2e smoke/dashboard/hardening/installer-repair/hostname-consistency) | **442 passed, 0 failed** (189s) |
| `bash tests/test_os_support.sh` | 56/56 passed |
| `bash tests/test_upgrade_contract.sh` | 291/291 passed |
| `ruff check src/ tests/ release/ --select F,E9 --ignore F841,F811` | clean |
| `pre-commit run --all-files` | all hooks passed (hygiene, yaml/toml/json, ruff, bash -n) |
| `python3 release/make_sbom.py` | 5 components, all pinned deps present (self-check) |
| `bash -n` on every shell entrypoint | clean |
| ShellCheck | NOT runnable in this sandbox (tool absent; runs in CI) |
| UAEG version parity checks | `uaeg --help`, every `uaeg <cmd> --help`, `doctor --json` verified manually + by tests |

## 8. CI evidence

- Workflows: `.github/workflows/ci.yml` (12 jobs: Python 3.11/3.12/3.13
  matrix, os-support with digest-pinned Alpine/Rocky containers,
  shellcheck, lint, deps-audit, secrets, sbom, pre-commit,
  upgrade-contract, installer) and `.github/workflows/release.yml`
  (strict release gate on the exact SHA, manifest verification, SBOM
  asset, ten documented assets + smoke check).
- Structural validation performed here: YAML parses; every `uses:` step
  SHA-pinned (40-hex enforced by script); REQUIRED_JOBS ↔ ci.yml job-name
  lockstep enforced by a unit test; the release-gate negative matrix is
  unit-tested with fabricated payloads.
- Runs on the exact pushed SHA: **VERIFIED — see the CI verification
  appendix below.**

## 9. Remaining risks

1. Root-execution architecture (by design; documented; not a defect to
   "fix" without an approved architecture change).
2. Key-holder trust: any valid agent key is full root capability; leakage
   of a key is a host compromise (mitigations: revocation with process
   containment, per-request verification, scrypt password, TLS required).
3. Self-signed mode remains unsuitable for hosted clients (loudly warned
   at install, startup and doctor).
4. `uaeg update` requires the system bootstrap; environments that removed
   `/usr/local/sbin/uaeg-upgrade` get actionable recovery guidance (exit
   4), not silent failure.
5. Repair through the release channel requires a published tag for the
   installed version — source installs must use `install.sh --repair`
   from their checkout (documented in `uaeg repair --help`).

## 10. Known limitations

- No sandboxing/isolation of executed commands (FR-020; docs/LIMITATIONS.md).
- Single-VPS scope: no clustering, no multi-tenant isolation.
- External platform compatibility constraints (docs/USAGE.md FR-006).
- Windows support is a plan document only (docs/WINDOWS_SUPPORT.md) — not
  an implemented feature and never described as one.
- `doctor`/`status` network probes do not verify certificate identity by
  design (reachability diagnostics; TLS material validated separately).

## 11. Release blockers

None open at the time of writing, contingent on the pushed CI runs being
green (section 8). No release tag is created by this program; publishing
requires the release gate on the exact SHA plus explicit operator
approval (out of scope for this session).

## 12. Outstanding external validation (mandatory for PRODUCTION READY)

| Item | Status | What completing it requires |
|---|---|---|
| External penetration test | OUTSTANDING | commission a third-party test against a production-shaped deployment |
| Long-duration soak testing | OUTSTANDING | run the service under sustained real traffic/job churn for ≥ 2 weeks with retention/budget verification |
| Real-VPS acceptance of THIS tree (fresh install, upgrade, rollback, uninstall) on Debian, RHEL-family and Alpine VMs | OUTSTANDING | three VMs, docs/ACCEPTANCE.md AT-01..AT-19 |
| Release tag + published release through the verified pipeline | NOT DONE (by instruction) | operator approval, tag, release gate on the exact SHA |

## 13. Decision

**CONDITIONALLY READY.**

Everything achievable and verifiable from an engineering environment has
been done and re-verified: all baseline P1/P2 findings fixed with tests,
all local quality gates green (442 + 56 + 291 checks), the trusted
update chain preserved and un-duplicated, supply-chain controls in CI,
documentation synchronized with the implementation. The decision withholds
the final PRODUCTION READY verdict precisely because the items in section
12 cannot be honestly claimed from here — and this program does not
manufacture evidence.

---

## Appendix A — CI verification on the pushed commit (authoritative evidence)

Program final commit: `46e30fea513097f03e8fd16c807b016511b35e8f` on `main`
(push `8260b55..46e30fe`, four logically grouped commits: core application,
installer preflight, supply-chain/gate, documentation + reports).

Remote CI run on this EXACT SHA: **run 49038467704 — completed, success,
12/12 jobs green**:

| Job | Result |
|---|---|
| Test (Python 3.11) | success |
| Test (Python 3.12) | success |
| Test (Python 3.13) | success |
| OS support tests (detection + package mapping) — incl. digest-pinned Alpine 3.20 + RockyLinux 9 containers | success |
| ShellCheck (installer, updater, uninstall) | success |
| Python lint (ruff) | success |
| Dependency audit (pip-audit, pyproject-derived) | success |
| Secret scanning (gitleaks) | success |
| SBOM generation (CycloneDX) | success |
| Pre-commit (hygiene + ruff + bash -n) | success |
| Safe-upgrade contract tests (bootstrap + updater) | success |
| Install script smoke (no-service mode) | success |

The strict release gate was executed against this exact SHA with real
GitHub API data:

```
release gate: release gate passed: 12/12 required jobs successful on
46e30fea5130 (authoritative run 49038467704)   [exit 0]
```

This also constitutes a LIVE verification of the new
authoritative-latest-run gate logic against production API payloads.

The decision in section 13 stands: **CONDITIONALLY READY** — with the
12/12-green CI evidence above recorded, the remaining conditions are
exactly the outstanding external validations of section 12 (external
penetration test, long-duration soak, real-VPS acceptance of this tree),
plus operator approval for tagging/publishing a release (which the release
gate above would authorize on this SHA once approved).
