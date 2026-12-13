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

## 5. Harness (SHIPPED, closure-round revision 2026-12-14)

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
- a health sample is written for EVERY attempt (transport failures
  included, status 0), so server outages appear as consecutive bad
  samples and driver downtime as sample gaps - never conflated;
- per-kind attempt counters persisted in the state file: the §4.8 error
  budget divides by REAL ATTEMPTS, and driver-level errors count in the
  numerator;
- metrics recorder per §3 (`process.jsonl`, `storage.jsonl`,
  `health.jsonl`, `errors.jsonl`, `days.jsonl`, `sessions.jsonl`,
  `restarts.jsonl`);
- resumable state: re-running continues the SAME soak and records the
  interruption gap (§6); the long-shell registry and attempt counters
  survive driver restarts; expired session identifiers are pruned from
  the registry on closure;
- `--evaluate` implements §4 verbatim (exit 0 PASS / 1 FAIL / 2 IN
  PROGRESS), now including criteria #4 (job-storage cap + markers), #5
  (restart recovery ≤ 30 s), #6 (restart reconciliation: zero stale
  rows per restart) and #7 (idle closures within 24 h + 1 h; active
  shells never closed while the server was healthy).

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

Regression coverage for the harness itself (28 unit + 1 real-server e2e
test, `tests/test_unit_soak_driver.py` / `tests/test_e2e_soak_driver.py`)
runs in CI on every push; the prior round's "functional smoke" claim is
now backed by executable tests instead of session evidence.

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
