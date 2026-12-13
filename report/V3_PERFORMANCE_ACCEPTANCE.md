# V3 PERFORMANCE ACCEPTANCE — UAEG

| Field | Value |
|---|---|
| Date | 2026-12-13 (UTC) — fresh measurement (not carried over from prior rounds) |
| Version / commit | v1.1.0 candidate, committed tree (`c588f3f`/`c57a8eb`/`90d6d73`) |
| Harness | `tests/perf_harness.py` — boots a REAL UAEG server (self-signed TLS, loopback, isolated dirs), drives real MCP clients |
| Environment | sandbox: Debian 13, Python 3.12.16, 2 vCPU, 4 GiB (loopback TLS; not a production VPS — see §4) |
| Raw evidence | `report/evidence/final-20261213/performance_harness_results.json` |

## 1. Measured results (this round)

| Metric | Result | Prior-round result (same class of environment) |
|---|---|---|
| Concurrent requests | 150 @ concurrency 10 | 150 @ 10 |
| Throughput | **350.9 req/s** | 361.9 req/s |
| Latency p50 / p95 / p99 / max | **25.3 / 44.1 / 49.7 / 52.8 ms** | 23.6 / 43.6 / 46.5 / 46.9 ms |
| Errors | **0** (0.0 %) | 0 |
| Background jobs cap (16) | **enforced** (17th refused) | enforced |
| PTY sessions | 8/8 opened, wrote/read, closed (0.52 s wall) | 8/8 |
| Restart recovery (SIGTERM → healthy) | **2.43 s** | 2.63 s |
| Boot to healthy | 2.47 s | — |
| Max child RSS | **88.4 MiB** | 89.3 MiB |

Variation vs the prior round is within run-to-run noise for this
harness class; the RSA-3072 self-signed key (F7) added no measurable
cost to steady-state serving.

## 2. Conditions measured

- Normal: concurrent mixed requests (echo-heavy mix).
- Sustained/peak: the harness's full 150-request burst at concurrency
  10 with zero errors; background-job cap enforcement under attempted
  oversubscription; PTY churn under the session limit.
- Restart recovery: measured kill-to-healthy time with live state.
- Resource envelope: RSS of the serving process.

Not measurable meaningfully in this environment: multi-day growth
trends (that is the soak test's job — see V3_SOAK_TEST_RESULTS.md),
wide-area latency, and hardware-specific SLOs.

## 3. Production SLO proposal (NOT accepted — requires owner approval)

The mandate forbids inventing thresholds. Based on the measured
evidence, the following are PROPOSED for the dedicated-VPS profile
(2 vCPU class), for the owner to accept or amend:

| SLO (proposed) | Value | Basis |
|---|---|---|
| Availability (service-supervised) | 99.5 % monthly | supervision + fail-together listeners + systemd restart |
| MCP request error rate (excluding client errors) | ≤ 0.1 % | measured 0.0 % |
| Restart recovery | ≤ 30 s (measured 2.43 s) | 10× headroom |
| Latency p95 (loopback, single client host) | ≤ 100 ms | measured 44.1 ms |
| Throughput floor | ≥ 100 req/s on 2 vCPU | measured 350.9 |

**Status: NOT ACCEPTED — awaiting formal owner sign-off** (Gate G8).

## 4. Caveats

These are sandbox-loopback measurements with real TLS on 2 vCPU; they
are staging-grade evidence, not production-VPS SLOs. The prior rounds'
identical caveat applies and is preserved: numbers become SLOs only
after (a) owner acceptance of §3 and (b) re-measurement on the actual
production-class VPS during platform acceptance.
