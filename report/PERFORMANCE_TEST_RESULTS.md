# PERFORMANCE TEST RESULTS — UAEG

| Field | Value |
|---|---|
| Date | 2026-12-13T07:14:24Z (run timestamp inside the results JSON) |
| Repository / commit | https://github.com/smahud/uaeg — remediation state `32a33fd` + reports commit |
| Harness | `tests/perf_harness.py` (boots a REAL server: self-signed TLS, loopback, isolated dirs) |
| Environment | Linux sandbox, Python 3.12.16, 2 vCPU, 4 GiB RAM — **single-host local evidence, not a production-VPS benchmark** |
| Raw results | `report/evidence/enterprise-20261213/performance_harness_results.json` |
| Status | **PASS** (all scenarios within the acceptance criteria below) |

## 1. Acceptance criteria (defined before the run)

| Scenario | Criterion |
|---|---|
| Boot | server healthy (healthz 200 "ok") within 30 s |
| Concurrent authenticated requests | 150 requests @ concurrency 10: 0 errors; p95 < 500 ms |
| Background jobs | 16 jobs (the documented `max_concurrent_jobs`) all reach `completed`; the 17th spawn is REFUSED (cap enforced) |
| PTY sessions | 8 sessions: open → write → read → close all succeed |
| Restart recovery | SIGTERM → serve → healthz OK within 30 s |
| Memory | child RSS footprint bounded (no leak signal in a single run; leak detection is the soak test's job) |

## 2. Results

| Metric | Value | Criterion | Verdict |
|---|---|---|---|
| Boot to healthy | **2.47 s** | < 30 s | PASS |
| MCP sessions established (one per lane) | 10 | 10 | PASS |
| Concurrent requests | 150 @ conc 10 | 150 | PASS |
| — throughput | **361.9 req/s** (wall 0.41 s) | — | — |
| — errors | **0** | 0 | PASS |
| — latency p50 / p95 / p99 / max | **23.6 / 43.6 / 46.5 / 46.9 ms** | p95 < 500 ms | PASS |
| Background jobs spawned / completed | 16 / 16 (spawn burst 0.27 s) | all completed | PASS |
| — concurrency cap enforcement | 17th spawn **refused** (`cap_enforced_beyond_limit: true`) | refused | PASS |
| — job throughput | 8.14 jobs/s (lifecycle incl. 0.5 s sleeps) | — | — |
| PTY sessions | 8 opened / 8 wrote+read / 8 closed in 0.53 s | all | PASS |
| Restart recovery (SIGTERM → healthy) | **2.63 s** | < 30 s | PASS |
| Max child RSS | **89.3 MiB** | bounded | PASS |

## 3. Operational limits verified server-side during the run

| Limit | Value | Config key | Observed |
|---|---|---|---|
| Max concurrent background jobs | 16 | `exec.max_concurrent_jobs` | ENFORCED (17th spawn refused) |
| Max live PTY sessions | 16 | `exec.max_sessions` | pool available (8 used) |
| MCP request body | 8 MiB (pre-auth) | hard-coded (`app.py`) | covered by security suite (413) |
| Sync exec output | 1 MiB/stream | `exec.max_output_bytes` | covered by unit suite |
| Background job output | 64 MiB/stream | `exec.max_job_output_bytes` | covered by contract/unit suites (`.truncated` markers) |
| PTY ring buffer / input backlog | 256 KiB / 1 MiB | `exec.pty_buffer_bytes` | covered by unit suite |
| PTY idle timeout | 24 h (0 disables) | `exec.session_idle_timeout_s` | covered by unit suite (E-25) |
| Row retention | 90 d (0 disables) | `exec.row_retention_days` | covered by unit suite (E-26) |

## 4. Method notes and limitations

- Requests are full MCP JSON-RPC round-trips (`tools/call` `shell_exec echo`) over TLS with bearer auth — not raw HTTP pings; each spawns a real subprocess.
- Latency numbers include Python subprocess fork/exec cost on a 2-vCPU host; production VPS results will differ.
- Long-duration behavior (memory growth, WAL growth, fd leaks under churn, retention under load, network interruptions, restart during active jobs) is the **soak test's** scope — see `SOAK_TEST_PLAN.md` (soak itself BLOCKED).
- Disk-exhaustion and CPU-pressure scenarios are not represented here (sandbox); the disk guard (<256 MiB warning) and caps are code-verified and unit-tested.

## 5. Conclusion

All defined acceptance criteria PASS with real measurements. The gateway sustains ~360 authenticated MCP round-trips/s with sub-50 ms p99 on a modest 2-vCPU host, enforces every configured bound, and recovers from restart in under 3 seconds. Production-scale validation remains subject to the soak test (BLOCKED) and real-VPS acceptance (BLOCKED).
