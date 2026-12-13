# V3 FINAL BASELINE AUDIT — UAEG

| Field | Value |
|---|---|
| Audit round | **V3 final enterprise production-readiness audit** (mandate: "final production readiness & official release execution") |
| Audit date | 2026-12-13 (UTC), starting ~11:10Z |
| Baseline SHA (audited tree) | `f5b60c37555d897f982f4efaa1a88a9bc2619b17` (HEAD at audit start; equals the historical audit baseline named in the mandate) |
| Repository state at baseline | single branch `main`; tags `v0.1.0`…`v1.0.0` (v1.1.0 NOT tagged); `release/manifests/` present for v0.3.3…v1.0.0 only; working tree clean |
| Remediation commits (this round) | `c588f3f` (core Python, N1–N10/F1–F7), `c57a8eb` (shell hardening N-1…N-18), `90d6d73` (supply chain A6 + harness + pentest package) — plus the reports commit carrying this file |
| Auditor | UAEG final release program (combined architect / security / SRE / release-manager role per the mandate), executing with repository-owner authorization |
| Companion documents | [V3_FINAL_FINDINGS_REGISTER.md](V3_FINAL_FINDINGS_REGISTER.md) · [V3_FINAL_INDEPENDENT_AUDIT.md](V3_FINAL_INDEPENDENT_AUDIT.md) |

## 1. Purpose and method

Revalidate EVERYTHING reported by the previous program rounds before
executing the final remediation: reconcile each claim against the actual
repository state, the GitHub API, and freshly executed local test runs.
No code was modified until the baseline was established (audit-before-
modification rule, mandate §3.1).

Method: full read of the Python package (~8,000 lines), the four
root-running shell scripts (~4,500 lines), both CI workflows, the
release tooling, the prior report set (79 files) and the evidence
directory; four parallel independent audit tracks (reliability,
shell, web/auth surface, report reconciliation) plus direct
verification of the highest-risk paths by the lead auditor.

## 2. Baseline verification (facts, freshly checked)

### 2.1 CI and tests at the baseline SHA

| Check | Result | Evidence |
|---|---|---|
| CI on `f5b60c3` (push) | completed / **success** — run 49085826031, created 2026-12-13T08:12:40Z, event `push`, workflow path `.github/workflows/ci.yml` | GitHub Actions API (authenticated) |
| Required checks (branch protection) | 12 contexts: Test (3.11/3.12/3.13), OS support, ShellCheck, ruff, pip-audit, gitleaks, SBOM, pre-commit, upgrade-contract, installer smoke | `GET /repos/smahud/uaeg/branches/main/protection` |
| Full unit suite on baseline | 444 tests, PASS (exit 0), run locally before any modification | `/tmp/pytest_unit.log` (this session) |
| e2e suites on baseline | 45 tests, PASS | `/tmp/pytest_e2e.log` |
| os-support / OpenRC suites | 56/56 and 13/13 PASS | this session |
| upgrade-contract suite on a **pristine worktree of the baseline** | **291 PASS / 0 FAIL** | `/tmp/contract_pristine.log` — note: 291, not the 292 claimed by prior reports (see §4) |
| ruff / ShellCheck / bash -n on baseline | clean (F,E9 − F841/F811; ShellCheck 0.11 severity=error) | this session |

### 2.2 Governance at the baseline (GitHub API, authenticated as owner)

| Setting | State at baseline | Comment |
|---|---|---|
| Pull requests required | yes, ≥1 approval, stale-review dismissal ON | verified via API |
| Required status checks | 12, strict ON | verified via API |
| Force pushes / deletions on `main` | blocked | verified via API |
| Tag ruleset `protect-release-tags` | active (creation/deletion restricted to admins) | verified via API |
| **Administrator enforcement** | **FALSE** | outstanding item #1 of the mandate — still open at baseline |
| **Required conversation resolution** | **FALSE** | contradicts PRODUCTION_READINESS_DECISION.md §6 which claims "conversations must be resolved" — a false claim in the prior report set |
| Repository permissions of the session credential | admin/maintain/push (owner account `smahud`) | allows completing the governance steps post-push |

### 2.3 Release state at the baseline

- Published releases: v0.1.0 … v1.0.0. **No v1.1.0 tag, no v1.1.0 manifest
  directory, no private signing key in the repository** (5 public keys
  only, `uaeg-release-1..5.pub.pem`) — publication and signing correctly
  gated on the owner.
- Package version already bumped to 1.1.0 (pyproject + `__version__`),
  with v1.1.0 regression tests present: main was the v1.1.0 candidate
  awaiting the final gates.

## 3. Baseline architecture review (summary)

The previously-claimed architecture and hardening are genuinely present
and were spot-verified in code during this audit: bearer auth with
SHA-256 verifiers and per-request re-resolution; scrypt password login
with CSRF + Origin checks and per-IP throttling; security-headers
middleware; TLS fail-closed provisioning with SAN/IPv6 handling; the
job shim with (boot_id, pid_start) identity stamps and strict
never-signal-an-unproven-pid containment; WAL SQLite with 0600 sidecars
and online backup; hourly retention (idle sessions, finalized rows, job
artifacts); signed-release verified installs/upgrades with completeness-
marked backups; SHA-pinned actions and digest-pinned CI containers.

The baseline also carries REAL defects the previous rounds missed —
see the findings register. The most significant:

- **N1 (P1)**: a cancelled synchronous `shell_exec` (every service
  restart with an in-flight command) leaked the detached root process
  AND its audit row.
- **N2 (P2, two-part)**: the PTY idle sweep was **dead on real
  sessions** — it compared `time.monotonic()` against `time.time()`
  stamps (clock-domain mismatch) — and even with that fixed, its metric
  was refreshed by CHILD output, so `top`/`tail -f` sessions could never
  be swept. The prior regression test masked the clock bug by
  overwriting the field.
- **F1 (P2)**: a passwordless dashboard on a specific LAN bind handed
  every network-adjacent host the full operator API (agent-key creation
  = root execution) — the guard only covered wildcard binds.
- **N-1 (P2)**: the updater's `--no-service` smoke verification
  accepted the OLD instance's `/healthz` as proof the NEW code served.

## 4. Reconciliation of the previous report set (mandate §2)

Every material claim was checked. The external gates (pentest, real VPS
acceptance, 14-day soak, infrastructure DR, RPO/RTO acceptance, signing,
publication) were consistently reported BLOCKED in the prior set —
**no fabricated PASS found for any external gate** (honesty confirmed).
However, the NUMBERS and several internal claims do not reconcile:

| # | Prior claim | Reality (verified) | Disposition |
|---|---|---|---|
| 1 | "292/292" contract checks (5 reports) | the suite has **291** checks; 291/291 PASS on a pristine baseline worktree; the cited evidence file itself says 291 | corrected in all V3 documents |
| 2 | "+49 new regression tests" | the 3 new files contain **47** tests (evidence file says "444+47") | corrected |
| 3 | Findings register counts row: "Open/deferred: **3**" listing **four** IDs (E-11, E-27, E-28, E-30) | **4** open/deferred items exist | register corrected with a note; V3 register carries the reconciled status of all four |
| 4 | ENTERPRISE_BASELINE_2026 §3: "29 findings" vs register "Discovered: 32" | the register itemizes 32 (E-01…E-32) | 32 is authoritative |
| 5 | PENETRATION_TEST_RESULTS §3: scope has "17 categories" | scope §3 has **13** numbered categories | corrected |
| 6 | SOAK_TEST_PLAN §5: "the driver is prepared" | **no soak-driver file existed anywhere** | the V3 round SHIPS the driver (`tests/soak_driver.py`) — claim now true |
| 7 | Final-state SHA "b1df975" in ENTERPRISE_FINAL_AUDIT / PRODUCTION_READINESS_DECISION | HEAD was `f5b60c3` (one commit past) — SHA drift | all V3 documents pin the exact SHAs they reference |
| 8 | PRODUCTION_READINESS_DECISION §6: "conversations must be resolved" configured | API: `required_conversation_resolution: null` — **not set** | governance gap closed in THIS round (post-push, see V3 governance evidence) |
| 9 | Gate C "PASS … incl. provenance" while admin enforcement was off and no attestation/SLSA artifacts existed | overclaim | attestations added (A6); admin enforcement completed post-push |
| 10 | REQUIREMENT_TRACEABILITY.md is a v0.2.0-era artifact (dashboard "no login") contradicting the v1.1.0 feature set | stale historical document | marked historical; not rewritten (it accurately describes the v0.2.0 audit it belongs to) |

The prior findings register's individually-marked OPEN items were
revalidated: **E-11** (installer `--status` exit mirrors the service
manager; documented), **E-27** (revocation TOCTOU, milliseconds, TOCTOU
residual risk documented), **E-28** (global job/session budgets; no new
capability — any agent is root by design), **E-30** (fresh-install
disk-space preflight) — statuses and rationales confirmed; E-30's class
is now further mitigated by N-5 (clean JobError on output-file open
failure, e.g. ENOSPC).

## 5. Baseline conclusion

The baseline is an unusually well-hardened codebase whose previous
program was honest at the gate level but sloppy with numbers, and whose
remaining engineering defects — while narrow — included one P1 and
several P2s concentrated in lifecycle edge cases (cancellation,
containment completeness, verification asymmetry) and the passwordless
LAN dashboard. All are remediated in this round with regression tests;
the external acceptance gates remain open exactly as the mandate's
outstanding-requirements list predicted.

Proceed to [V3_FINAL_FINDINGS_REGISTER.md](V3_FINAL_FINDINGS_REGISTER.md)
for the full register, and [V3_FINAL_INDEPENDENT_AUDIT.md](V3_FINAL_INDEPENDENT_AUDIT.md)
for the post-remediation verification.
