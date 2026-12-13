# V3 SOAK TEST RESULTS — UAEG

| Field | Value |
|---|---|
| Date | 2026-12-13 (UTC) |
| Status | **NOT STARTED — BLOCKED** (no staging infrastructure in this execution environment) |

## 1. Result

**BLOCKED — the 14-day soak has NOT started.** Zero soak observations
exist. Per the mandate: never shorten a 14-day test and call it
complete; never manufacture observations. Nothing here may be read as
a PASS.

## 2. Readiness (what changed this round)

The prior round's plan claimed a prepared driver that did not exist
(reconciliation finding A7). This round SHIPS it:

- `tests/soak_driver.py` — workload, metrics, resume policy and the
  acceptance evaluator, exactly per [V3_SOAK_TEST_PLAN.md](V3_SOAK_TEST_PLAN.md).
- Functional smoke test against a live server: PASS (workload executed,
  metric files written, evaluator correctly refuses to judge before the
  duration elapses).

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
