# V3 SOAK TEST RESULTS — UAEG

| Field | Value |
|---|---|
| Date | 2026-12-13 (UTC); readiness updated 2026-12-15 |
| Status | **NOT STARTED — BLOCKED** (no staging infrastructure in this execution environment) |

## 1. Result

**BLOCKED — the 14-day soak has NOT started.** Zero soak observations
exist. Per the mandate: never shorten a 14-day test and call it
complete; never manufacture observations. Nothing here may be read as
a PASS.

## 2. Readiness (what changed this round)

The prior round's plan claimed a prepared driver that did not exist
(reconciliation finding A7). The V3 round SHIPPED it; the closure round
(2026-12-14) revalidated the harness against its own contract and fixed
six defects the V3 round had shipped with (disabled TLS verification,
health transport errors escaping the recorder, a wrong error-budget
denominator, driver errors invisible to the evaluator, a long-lived PTY
workload that did not match the plan, and expired session identifiers
lingering in driver state — plus the evaluator's unimplemented §4
criteria #4/#5/#6/#7). An independent follow-up audit of PR #3
(2026-12-14) then found seven further HARNESS defects (F1–F7: the soak
clock started before preflight, a health-only run was possible, the
evaluator accepted elapsed time without evidence, restarts between
probes went undetected, reconciliation failed open on missing
databases, the /proc PPID field was misread, and the RSS window was
mislabeled). All seven are fixed in the harness remediation revision
details: [V3_SOAK_TEST_PLAN.md](V3_SOAK_TEST_PLAN.md) §5 and
[V3_SOAK_HARNESS_REMEDIATION_2026-12-14.md](V3_SOAK_HARNESS_REMEDIATION_2026-12-14.md).
A final residual audit (2026-12-15) then closed seven more evaluator/
reconciliation defects (A1–A7: explained-downtime double counting,
outages misclassified as restarts, fabricated identity zeros, incomplete
idle-closure population evidence, unvalidated doctor JSON, incomplete
storage rows counted as valid samples, and unreadable /proc entries
misread as dead) — see
[FINAL_RESIDUAL_CLOSURE_2026-12-15.md](FINAL_RESIDUAL_CLOSURE_2026-12-15.md).
The harness now has executable regression coverage (120 unit + 2
real-server e2e tests) in CI on every push, and the F1–F7 + A1–A7
series are MERGED to `main` (PR #3 merge `a1a7df7`; post-merge CI run
#60, 12/12 required jobs, API-verified 2026-12-15).

These are HARNESS-level acceptance levels only. In particular:

- **Harness implementation completed** — yes (this revision).
- **Unit + E2E tests passed** — yes, in CI on every push (harness
  paths; NOT soak evidence).
- **The actual 14-day staging soak** — NOT STARTED (Gate G9 remains
  BLOCKED; nothing in this repository's test results may be read as
  soak evidence).
- **External platform acceptance, penetration testing, DR drills,
  production approval** — NOT COMPLETE (owner actions #3, #4, #6).

- `tests/soak_driver.py` — workload, metrics, resume policy and the
  acceptance evaluator, exactly per [V3_SOAK_TEST_PLAN.md](V3_SOAK_TEST_PLAN.md).
- Functional smoke test against a live server: PASS (workload executed,
  metric files written, evaluator correctly refuses to judge before the
  duration elapses) — locked by
  `tests/test_e2e_soak_driver.py` instead of session-only evidence.

The remaining prerequisite is infrastructure, not engineering.

## 3. Blocker record

| Field | Value |
|---|---|
| Blocker | no staging VPS available to this execution environment |
| Responsible party | repository owner |
| Required action | provision the staging host per the plan (§ environment); run `tests/soak_driver.py` for 14 calendar days; evaluate on day 15 |
| Evidence needed to close | full metrics JSONL + evaluator PASS + daily doctor snapshots + journald excerpts; interruptions documented per the plan's resume policy |

## 4. Short-duration signals that exist today (explicitly NOT soak evidence)

- Restart recovery 2.43 s (measured, perf harness).
- 16-job cap enforced; 8 PTY sessions churned cleanly.
- Idle-session sweep verified functionally in unit tests (N2 fix).
- 291-check upgrade contract run (incl. restart/reconciliation paths).

These support confidence; they do not substitute for the 14-day run
(Gate G9 remains BLOCKED).
