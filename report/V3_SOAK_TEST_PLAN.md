# V3 SOAK TEST PLAN — UAEG (14 calendar days)

| Field | Value |
|---|---|
| Date prepared | 2026-12-13 (UTC) — supersedes SOAK_TEST_PLAN.md; the harness claim is now LITERAL (the driver ships) |
| Duration | **minimum 14 days continuous** — PASS only after the full period |
| Environment | dedicated disposable STAGING VPS (never production), 2 vCPU / 4 GiB, Debian 12 recommended + one repeat on Alpine 3.20; installed from the release channel |
| Status | **PLAN + HARNESS READY — RUN NOT STARTED** (see [V3_SOAK_TEST_RESULTS.md](V3_SOAK_TEST_RESULTS.md)) |

## 1. Objectives

Prove the long-duration properties short suites cannot: no unexplained
resource growth (RSS, fd count, process count, DB size, job storage),
stable behavior across periodic restarts, retention effectiveness under
continuous load, PTY lifecycle hygiene over days — including the idle
sweep (whose clock bug N2 fixed this round: the sweep must demonstrably
fire on the staging host).

## 2. Workload profile (continuous)

| Component | Rate | Notes |
|---|---|---|
| Health checks | every 10 s | latency + status recorded |
| MCP workload | 6,000 requests/day (~1 per 14 s) | 80 % echo, 15 % output-heavy, 5 % intentional error paths |
| Background jobs | 200/day | 0.5–5 s sleeps; 5 %/day long-running (10 min) then cancelled |
| PTY lifecycle | 40 open/write/read/close cycles/day + 5 long-lived shells | ≥2 shells left idle to verify the 24 h idle sweep |
| Restarts | service restart daily 03:00; OS reboot day 7 | active jobs present during ≥2 restarts (interrupted reconciliation) |
| Retention | the continuous load above drives the hourly passes | verify pruning (jobs 14 d/400/4 GiB; rows 90 d) |

## 3. Monitored metrics (every 5 min, timestamped JSONL)

RSS, fd count, child process count of the server; active jobs / open
sessions; DB file + WAL size; job-storage bytes + `.truncated` marker
count; disk free; request latency + errors; health status; TLS expiry
status; audit-log rows; daily `uaeg doctor --json` snapshots. The
per-kind REQUEST ATTEMPT counts (health / MCP / jobs / PTY / long-shell)
are persisted in the driver state and are the error budget's
denominator. `sessions.jsonl` records the long-lived shell lifecycle
(open/close attribution) and `restarts.jsonl` records every observed
server restart with its reconciliation evidence.

## 4. Acceptance criteria (machine-checked by the driver's evaluator)

1. RSS drift ≤ 20 % from the day-1 baseline (after warm-up).
2. No fd-count growth trend over the final 72 h.
3. DB size not monotonically growing over the last 7 days.
4. Job storage within caps (`.truncated` markers when caps are hit).
5. Zero unexplained crashes; every restart recovers to healthy ≤ 30 s.
6. Interrupted jobs/sessions reconciled correctly after each restart.
7. Idle PTY sessions swept within 24 h + 1 h.
8. Error rate ≤ 0.1 % excluding intentional error-path probes.

A soak is **PASS only after the FULL 14 days have elapsed**; any earlier
state is IN PROGRESS (the evaluator enforces this and exits 2).

## 5. Harness (SHIPPED, closure-round revision 2, 2026-12-14)

`tests/soak_driver.py` implements this plan end-to-end:

- workload scheduler per §2 (with jitter), real MCP client, real PTY
  cycles, and a long-lived population of 3 ACTIVE shells (periodic
  keepalive input refreshes their idle clock) + 2 deliberately IDLE
  shells (never touched by the client), so the sweep both fires on the
  idle ones and demonstrably leaves the active ones alone;
- **TLS verification is never disabled**: the driver pins its trust
  anchor to the server's own certificate (default
  `<data-dir>/tls/self-signed.crt`, override with `--tls-ca`), fails
  closed when no anchor can be resolved, and records the anchor's
  SHA-256 in the soak state. Hostname checking is off (the anchor IS the
  pinned identity); chain/anchor verification is mandatory;
- **preflight before the clock (follow-up audit F1/F2)**: nothing is
  persisted and the soak clock is never started until (1) the TLS trust
  anchor resolves, (2) the SSL context validates it, (3) a valid
  `uaeg_` agent key is read from `--key-file`, and (4) the AUTHENTICATED
  MCP session initializes successfully. A failed preflight exits
  non-zero without creating `start_epoch`, appending interruption
  history or consuming soak duration, and a health-only run
  (`session=None`) is impossible: the authenticated workload is
  mandatory;
- a health sample is written for EVERY attempt (transport failures
  included, status 0), so server outages appear as consecutive bad
  samples and driver downtime as sample gaps - never conflated. In
  addition every health probe observes the server's `(boot id, pid,
  start ticks)` identity and compares it with the persisted identity
  BEFORE overwriting it (follow-up audit F4): a restart that completes
  entirely between two probes - or during driver downtime - still
  records an explicitly typed restart event (`service-restart` vs
  `os-reboot` from the boot id);
- per-kind attempt counters persisted in the state file: the §4.8 error
  budget divides by REAL ATTEMPTS, and driver-level errors count in the
  numerator. The counters are per WORKLOAD ATTEMPT (one health probe,
  one MCP request, one background job, one PTY cycle), never per
  internal protocol subcall;
- restart reconciliation FAILS CLOSED (follow-up audit F5): each
  restart event carries a structured reconciliation status
  (`ok` / `db-unavailable` / `db-unreadable` / `db-corrupt` /
  `query-failed` / `identity-unproven`), a job only counts as survived
  when its persisted `(boot_id, pid_start)` stamps prove process
  identity (PID reuse is detected, never assumed away), and the
  evaluator treats every non-`ok` status as UNKNOWN - never as zero
  stale rows;
- metrics recorder per §3 (`process.jsonl`, `storage.jsonl`,
  `health.jsonl`, `errors.jsonl`, `days.jsonl`, `sessions.jsonl`,
  `restarts.jsonl`), with the daily `uaeg doctor --json` snapshot taken
  at the first loop pass of each new UTC day (in a worker thread, so the
  10 s health cadence never stalls);
- resumable state: re-running continues the SAME soak and records the
  interruption gap (§6); the long-shell registry and attempt counters
  survive driver restarts; expired session identifiers are pruned from
  the registry on closure;
- `--evaluate` implements §4 verbatim (exit 0 PASS / 1 FAIL / 2 IN
  PROGRESS), and now ALSO enforces the EVIDENCE the plan requires
  (follow-up audit F3), never elapsed time alone:
  - **workload coverage**: per-kind attempt counts against the §2
    rates (health 8,640/day, MCP 6,000/day, jobs 200/day, PTY 40/day)
    at a documented 95% floor - plus a non-zero long-shell workload;
  - **metric coverage**: timestamp-based coverage of the complete soak
    window AND every UTC calendar day, at the §3 rates (health 10 s,
    process/storage 5 min), with a maximum tolerated gap of 3× the
    interval - a hole is only accepted when a RECORDED driver
    interruption or restart window (capped at 15 min) explains it;
  - **daily doctor snapshots**: one `uaeg doctor --json` result (rc 0)
    per covered UTC calendar day;
  - **restart schedule**: a typed `service-restart` event for every full
    UTC day, an explicit `os-reboot` event (boot-id change - never
    inferred from a service restart) in the day-7 window, and active
    jobs present during ≥ 2 restarts; every event must carry `ok`
    reconciliation with zero stale rows;
  - **measurement windows**: the RSS drift criterion is measured over
    the timestamp-defined final 24 hours (not a fixed sample count) and
    the fd growth criterion over the final 72 hours, each requiring
    validated window coverage before the criterion applies;
  - malformed evidence lines are rejected explicitly.

Run ON the staging host from a checkout (`pip install -e ".[dev]"` for
httpx). The self-signed anchor resolves automatically from the service's
data directory; on certbot/manual deployments pass the deployed chain
explicitly (the driver refuses to run without a verifiable anchor):

    python3 tests/soak_driver.py \
        --base-url https://127.0.0.1:3902 \
        --key-file /root/soak-key.txt \
        --data-dir /var/lib/uaeg \
        --metrics-dir /var/lib/uaeg-soak \
        --duration-days 14
        # add: --tls-ca /etc/letsencrypt/live/<host>/fullchain.pem (certbot)
        # add: --jobs-cap-bytes <exec.max_total_job_bytes as configured>

Regression coverage for the harness itself (120 unit + 2 real-server e2e
tests, `tests/test_unit_soak_driver.py` /
`tests/test_e2e_soak_driver.py`) runs in CI on every push; the prior
round's "functional smoke" claim is now backed by executable tests
instead of session evidence, and every defect fixed in the closure
rounds (S1–S6, F1–F7 and the 2026-12-15 residual findings A1–A7) has
a named regression test.

## 6. Interruption / resume policy

Predefined: the driver's state file records the soak start and every
interruption; a restart continues the same soak (never resets the
14-day window) and the gap is logged as evidence. A total host loss
during the soak restarts the run (fresh state) and the partial data is
kept as an appendix, clearly marked not-counting.

## 7. Blocker record

| Field | Value |
|---|---|
| Blocker | no staging VPS available in this execution environment |
| Responsible party | repository owner |
| Required action | provision the staging VPS; install from the release channel; create a soak agent key; run the driver (14 days); run `--evaluate` on day 15 |
| Evidence needed to close | the metrics JSONL set + evaluator output (PASS) + daily doctor snapshots + journald excerpts |
