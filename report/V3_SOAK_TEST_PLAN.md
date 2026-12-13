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
sessions; DB file + WAL size; job-storage bytes; disk free; request
latency + errors; health status; TLS expiry status; audit-log rows;
daily `uaeg doctor --json` snapshots.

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

## 5. Harness (SHIPPED — the difference from the prior plan)

`tests/soak_driver.py` implements this plan end-to-end:

- workload scheduler per §2 (with jitter), real MCP client, real PTY
  cycles, long-lived idle shells;
- metrics recorder per §3 (`process.jsonl`, `storage.jsonl`,
  `health.jsonl`, `errors.jsonl`, `days.jsonl`);
- resumable state: re-running continues the SAME soak and records the
  interruption gap (§6);
- `--evaluate` implements §4 verbatim (exit 0 PASS / 1 FAIL / 2 IN
  PROGRESS).

Run ON the staging host from a checkout (`pip install -e ".[dev]"` for
httpx):

    python3 tests/soak_driver.py \
        --base-url https://127.0.0.1:3902 \
        --key-file /root/soak-key.txt \
        --data-dir /var/lib/uaeg \
        --metrics-dir /var/lib/uaeg-soak \
        --duration-days 14

Functional smoke test against a live server (this session): PASS —
health/MCP/job/PTY workload executed, all metric files written, state
persisted, evaluator correctly reports IN PROGRESS before any duration
elapses.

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
