# SOAK TEST PLAN — UAEG

| Field | Value |
|---|---|
| Date prepared | 2026-12-13 (UTC) |
| Repository / version | https://github.com/smahud/uaeg — v1.1.0 remediation state |
| Duration | **minimum 14 days continuous** |
| Environment | dedicated disposable STAGING VPS (never production), 2 vCPU / 4 GiB, Debian 12 (repeat on Alpine 3.20 recommended), installed from the release channel |
| Status | **PLAN PREPARED — RUN NOT STARTED** (see SOAK_TEST_RESULTS.md) |

## 1. Objectives

Prove the long-duration properties that short suites cannot: no unexplained resource growth (RSS, fd count, process count, DB size, job storage), stable behavior across periodic restarts, retention effectiveness under continuous load, and PTY lifecycle hygiene over days.

## 2. Workload profile (continuous)

| Component | Rate | Notes |
|---|---|---|
| Health checks | every 10 s | record latency + status |
| MCP workload | 6,000 requests/day (≈1 per 14 s) | mix: shell_exec echo (80%), output-heavy (15%), error paths (5%) |
| Background jobs | 200/day | 0.5–5 s sleeps; 5%/day long-running (10 min) then cancelled |
| PTY lifecycle | 40 open/write/read/close cycles/day + 5 long-lived shells | at least 2 shells left idle to verify the 24 h idle sweep |
| Restarts | service restart daily at 03:00; OS reboot at day 7 | active jobs present during ~2 restarts (interrupted reconciliation) |
| Retention | continuous load above drives daily passes | verify hourly passes prune (14 d/400/4 GiB; 90 d rows) |

## 3. Monitored metrics (sampled every 5 min, stored timestamped)

RSS (server), fd count (`/proc/<pid>/fds`), child process count, active jobs/sessions (DB), DB file + WAL size, job storage total bytes, request latency p50/p95 (rolling), error rate, uptime, disk free, TLS expiry status, audit-log row count.

## 4. Acceptance criteria (PASS only after the FULL 14 days elapsed)

1. No unexplained RSS growth (allow ≤ 20 % drift from the day-1 baseline after warm-up).
2. No fd leak (count returns to baseline after churn windows; no monotonic growth over 72 h).
3. DB file size bounded by retention (no monotonic growth over the last 7 days).
4. Job storage within caps; `.truncated` markers present when caps are hit.
5. Zero unexplained service crashes; every restart recovers to healthy ≤ 30 s.
6. Interrupted jobs/sessions correctly reconciled after each restart (audit trail).
7. Idle PTY sessions swept within 24 h + 1 h (sweep granularity).
8. Error rate ≤ 0.1 % excluding intentional error-path probes.

## 5. Harness

`tests/perf_harness.py` provides the request/job/PTY building blocks; the soak driver wraps them with the schedule above plus a metrics recorder (cron + a small Python sampler writing JSONL). The driver is prepared as part of this program's harness work; running it requires the staging VPS the sandbox cannot provide.

## 6. Evidence handling

Timestamped JSONL per metric + daily snapshots of `uaeg doctor --json`, journald excerpts, and `du` of data dirs. A soak is **PASS only after the entire 14-day duration has elapsed** and every criterion is met; any earlier state is IN PROGRESS.
