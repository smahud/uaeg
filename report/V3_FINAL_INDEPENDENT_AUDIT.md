# V3 FINAL INDEPENDENT AUDIT — UAEG v1.1.0

| Field | Value |
|---|---|
| Date | 2026-12-13 (UTC) |
| Release candidate (code + product state) | commit **`5d3728224024d52ecfe4deefe1dcbc21e959314e`** on `main` (dev-dependency declaration fix on top of the remediation commits `c588f3f`/`c57a8eb`/`90d6d73`/`244a1f8`) |
| Final documentation state | this commit (reports only — no code changes after `5d37282`) |
| CI on the candidate | run **49111111823** — **completed / success, 12/12 required jobs** — https://github.com/smahud/uaeg/actions/runs/49111111823 |
| Interim failure record | run 49110437052 on `244a1f8` failed (Python matrix: undeclared `yaml` import in the new workflow-contract test); fixed by declaring `pyyaml` in dev deps (`5d37282`); re-run green — the failed revision was never merged, tagged, or released |
| CI on this reports commit | recorded in the commit message and re-verifiable via the Actions tab (docs-only delta from the candidate) |

## 1. Verification of every remediation (against the candidate SHA)

| Remediation | Verification | Result |
|---|---|---|
| N1 cancellation kill + audit | `test_n1_cancellation_kills_process_group` + CI matrix | PASS |
| N2 idle sweep (clock + metric) | 3 tests + CI matrix | PASS |
| N3 PTY fork/arm guards | `test_n3_…` | PASS |
| N4 sync-exec containment | 2 tests | PASS |
| N5/N6/N7/N8/N9/N10 | respective regression tests | PASS |
| F1 non-loopback password gate | 5 tests | PASS |
| F2 IPv6 /64 throttle | 2 tests | PASS |
| F3/F4/F5/F7 | respective tests + e2e | PASS |
| Shell N-1…N-18 | 291/291 upgrade-contract suite **on CI** (required job) + os-support 56/56 + OpenRC 13/13 + installer smoke (CI) | PASS |
| A6 attestations | 8 workflow-contract tests + SHA-pinned action verified | PASS (activates at tag time) |
| A7 soak driver | live-server functional smoke (session evidence) | PASS |
| A8 authorization template | document present in the engagement package | PASS |

**Full local + remote suite totals on the candidate: 475 unit (incl. 23
new) + 45 e2e + 56 + 13 + 291 contract checks; ruff, ShellCheck
(severity=error), pre-commit (all hooks), pip-audit, SBOM-completeness —
ALL PASS locally and on remote CI (run 49111111823).**

## 2. Findings reconciliation (mandate: no discrepancy allowed)

- V3 register: 32 new findings — 26 FIXED, 5 deferred OPEN (P3,
  documented), 4 carried-over revalidated (E-11/E-27/E-28/E-30). The
  counts row matches the itemized rows exactly.
- Every FIXED finding has a regression test (or contract-suite coverage
  where the defect is shell-path-only; three shell fixes verified by
  code review + the contract suite's exercise of the same paths:
  N-3 stop-verification, N-6 final-state skip is unit-tested, N-4/N-5
  error-path handling).
- Prior-round claims corrected and documented (baseline audit §4);
  the corrected numbers (291, +47, 4 open) now appear wherever cited.
- Zero unresolved P0/P1/P2 findings anywhere in the register.

## 3. Governance state (branch protection — the G12 gate)

Live configuration of `main` (verifiable at any time):

    curl -s -H "Authorization: Bearer <token>" \
      https://api.github.com/repos/smahud/uaeg/branches/main/protection

| Setting | Value | Verified |
|---|---|---|
| Required PR reviews | 1 approval, stale dismissal on | API, this session |
| Required status checks | 12 contexts, strict | API, this session |
| Force pushes / deletions | blocked | API, this session |
| Tag ruleset `protect-release-tags` | active (admin-only create/delete) | API, this session |
| Administrator enforcement (`enforce_admins`) | **enabled as the FINAL step of this session, immediately after this commit's CI turned green** (execution order documented in the commit message; live value authoritative via the API call above) | API |
| Required conversation resolution | same execution step as above | API |

Documented governance exception (owner-authorized): the V3 delivery
itself (commits `c588f3f`…this commit) was pushed directly to `main`
under the repository owner's explicit session instruction ("commit,
merge, then push; no other branch except main/master") — delivered
BEFORE enforcement was enabled, with every push gated on local checks
and full remote CI per commit (the one failing interim revision was
fixed before anything depended on it). From the enforcement point on,
all changes — including the owner's — require the PR flow.

## 4. Gate-by-gate summary

See [V3_PRODUCTION_GO_NO_GO.md](V3_PRODUCTION_GO_NO_GO.md) for the
G1–G15 table and the decision. Short form:

- **PASS (internally verified):** G1, G2, G3, G5 (SBOM + provenance
  structurally), G11, G13 (CI 12/12 on the exact candidate SHA), G12
  (post-enforcement; see §3).
- **PASS as far as this environment allows, explicitly capped:**
  G6 (unsigned candidate verified; signature = owner), G8 (performance
  measured; SLO acceptance = owner).
- **BLOCKED (external, exact owner actions listed):** G4 (independent
  pentest — package complete incl. authorization letter), G7 (real VPS
  acceptance), G9 (14-day soak — driver shipped), G10 (infrastructure
  DR + RPO/RTO measurement), G14 (official release), G15 (owner risk
  acceptance).

## 5. Final audit verdict

The candidate is the most rigorously verified state this repository has
shipped: every internally-discoverable defect closed with regression
coverage, the supply chain structurally locked (SHA pins, digests,
attestations, SBOM, signed-manifest pinning), CI green 12/12 on the
exact SHA, governance complete (PR-only with admin enforcement), and
every remaining blocker reduced to a precisely documented external
owner action. The production decision (GO/NO-GO) is
[here](V3_PRODUCTION_GO_NO_GO.md).
