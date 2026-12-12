# Test Results — 2026-12-13 Hardening Program

Environment: Debian 13 (trixie) container, Python 3.12.16, bash 5.2.37,
openssl 3.x, pytest 8 + pytest-asyncio (auto mode). Repo: `smahud/uaeg`,
branch `main`, hardening commits on top of `d9eeb22`.

## 1. Summary

| Suite | Tests / blocks | Result | Duration |
|---|---|---|---|
| Full pytest suite (`tests/`, incl. network-dependent installer-repair) | **284 collected** | **ALL PASS** (exit 0) | ~150 s |
| — of which new hardening regression tests | 38 | ALL PASS | ~35 s |
| Upgrade contract suite (`tests/test_upgrade_contract.sh`) | 36 T-blocks (~282 assertions) | rc=0 | ~90 s |
| OS support suite (`tests/test_os_support.sh`) | ~57 checks | rc=0 | ~10 s |
| ShellCheck (all `.sh`, severity=error) | 4 scripts + 2 suites | clean | < 1 s |
| ruff (F, E9; F841/F811 excluded by documented policy) | src/ + tests/ | clean | < 1 s |
| Manual failure-injection reproductions | see §3 | as specified | — |

## 2. Coverage by hardening finding (all P1/P2 fixes have dedicated tests)

| Finding | Regression tests |
|---|---|
| H-01/H-02 TLS single source + lifecycle | `test_a_generate_self_signed_has_typed_san_and_key_perms`, `..._ipv6_san`, `test_a_validate_detects_key_cert_mismatch`, `..._host_mismatch_and_expiry`, `test_a_ensure_self_signed_reuse_and_rotation`, `test_a_expiry_warning_if_due` |
| H-03 dev-HTTP loopback guard | `test_a7_dev_http_guard_refuses_non_loopback` |
| H-04 duplicate Authorization / fail-closed auth | `test_b_duplicate_authorization_headers_rejected`, `test_b_single_authorization_still_flows` |
| H-11 PID identity | `test_c3_spawn_stamps_pid_start`, `test_c3_reattach_rejects_recycled_pid`, `test_c3_cancel_refuses_unproven_pid`, `test_c3_proc_start_time_matches_procfs` |
| H-12 bounded job output + retention | 7 tests (`test_c4_*`) incl. shim cap, cancel contract, retention, orphan dirs, marker surfacing, config validation, backward compat |
| H-13 PTY orphan cleanup | `test_c2_pty_open_failure_kills_child_no_orphan` |
| H-15 IPv6 URL formatting | `test_a_url_host_brackets_ipv6_literals`, `test_a_config_mcp_url_brackets_ipv6`, `test_a_runtime_dashboard_url_brackets_ipv6` |
| H-16 dashboard body cap | `test_e1_dashboard_permissions_endpoint_body_capped` |
| H-17 MCP body limit | 4 tests (`test_e1_mcp_body_limit_*`) |
| H-14 CLI init detection | `test_f3_*` (3 tests) |
| H-26 disk check | `test_d4_doctor_has_disk_space_check` |
| H-27 DB backup | `test_d3_store_backup_consistent_and_verified`, `test_d3_cli_db_backup_and_check` |
| H-05/H-07/H-08/H-10/H-25 (shell) | upgrade-contract suite end-to-end (rc=0) |
| H-09 OpenRC unit | os-support suite unit-writer assertions (updated) |

## 3. Failure injection (executed, with results)

| Scenario | Method | Result |
|---|---|---|
| DB insert fails after PTY fork | monkeypatched `insert_session` raise | clean `SessionError`; **no orphan shell** (pgrep-verified); registry empty |
| DB insert fails after job spawn | monkeypatched raise (pre-existing V-3 path) | shim killed, no unmanaged process (re-verified in suite) |
| PID recycling within the same boot | forged `pid_start` stamp vs a live sleeper | job marked `interrupted`, no watcher, **no signal sent** |
| Stale boot id (cross-boot row) | forged `boot_id` file | cancel refuses to signal; status `cancelled` |
| Oversized MCP body (declared) | crafted ASGI scope, CL=999999 | 413 before auth, app never invoked |
| Oversized MCP body (chunked) | 4 KiB streamed in 1 KiB chunks | 413 after cap+one chunk, never more than cap+chunk bytes delivered |
| Oversized dashboard body (chunked) | ASGI-level 2 MiB body | 413 |
| Duplicate Authorization headers | crafted ASGI scope | 400, protected app never invoked |
| Key store failure during auth | `store=None` middleware test | 401 deny, no crash |
| Cert key/cert mismatch | two generated pairs, swapped | detected by `validate_self_signed_pair` |
| Cert near expiry | 1-day certificate | rotation triggered, reason recorded |
| Job output beyond cap | real shim run, cap=4096, `seq 1 100000` | file capped, `.truncated` marker written, **real exit code 0 preserved** |
| Job cancelled mid-run | SIGTERM to real shim | **no exit file** (status stays `cancelled` — contract preserved) |
| High-volume job (2 MB output, real server flow) | `seq 1 300000` via JobManager | `completed`, full output on disk (regression for the shim relay bug found & fixed during the program) |
| Interrupted upgrade backup | `.backup-complete` marker absent | rollback refuses the partial backup, keeps live tree (code-path review + contract suite) |

## 4. Multi-OS verification

| Platform | Method | Status |
|---|---|---|
| Debian 12/13, Ubuntu LTS (systemd) | Full pytest + upgrade-contract + installer-repair (real v0.4.1 source from GitHub) | EXECUTED — PASS |
| Alpine 3.20 (container), Rocky 9 (container) | `tests/test_os_support.sh` in Docker (GitHub Actions job, unchanged) | NOT EXECUTED locally (no Docker in this environment) — runs in CI; unit-writer assertions updated for the OpenRC supervisor fix |
| systemd/OpenRC real-host install lifecycle | — | NOT EXECUTED (no systemd in sandbox); marked explicitly, no claims |

## 5. Skipped / not executed

- 24-hour soak with RSS/FD/task monitoring: **NOT EXECUTED** (environment has
  no long-lived systemd host). Retention/caps that the soak would monitor are
  covered by targeted unit tests and the bounded-resource table in
  [LONG_TERM_RELIABILITY_REPORT.md](./LONG_TERM_RELIABILITY_REPORT.md).
- pip-audit: gate added to CI; not run locally (no network dependency
  resolution performed in this sandbox beyond the installer-repair download).

## 6. How to reproduce

```bash
python -m pytest tests/                       # 284 tests
bash tests/test_upgrade_contract.sh           # rc=0
bash tests/test_os_support.sh                 # rc=0
shellcheck --severity error $(git ls-files '*.sh')
ruff check src/ tests/                        # policy: F, E9 (F841/F811 ignored)
```
