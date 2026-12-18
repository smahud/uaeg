# Fleet Simulation — 100 Virtual Environments (server × client via uaeg) — 2026-12-18

Scope: simulate, inside one internal network (the verification sandbox), the
exact production condition UAEG ships for — **an operator VPS running UAEG and
a hosted AI agent connecting to it over MCP** — at **fleet scale**: 100 fully
isolated virtual environments running simultaneously, each an independent
"server × client via uaeg" pair, and require **100% of every command to be
executed by uaeg with zero failures and zero runtime defects**.

## What one virtual environment is

Each of the 100 environments is a complete, independent UAEG deployment —
nothing is shared between environments:

| Component | Per environment |
|---|---|
| Config | own `UAEG_CONFIG` (loopback binds, own TCP port pair: MCP 20000+2i, dashboard +1) |
| State | own data dir + own SQLite store (WAL) |
| TLS | own freshly generated self-signed certificate |
| Credential | own generated agent key (`uaeg_…`, own verifier) |
| Server | a REAL `uaeg serve` subprocess (uvicorn, TLS, bearer auth) |
| Client | the OFFICIAL MCP Python SDK client (`ClientSession` over Streamable HTTP, bearer-authenticated) — the exact stack a hosted agent platform runs |

The internal network is simulated faithfully: the client connects over real
HTTPS/TLS to the server's listener on its own loopback address and port —
the same wire protocol, certificate handling, bearer authentication and
session semantics a remote hosted client would exercise against a VPS.

## Command battery (per environment)

The client drives the full UAEG surface — 28 commands per environment,
800 commands per 25 environments, 2800 per fleet run:

1. `initialize` handshake (serverInfo UAEG, protocol negotiated);
2. `tools/list` — the exact 13-tool surface;
3. `server_info` — identity + version match against the running package;
4. `shell_exec` sync: stdout + exit code 0;
5. `shell_exec` environment injection (env vars reach the command);
6. `shell_exec` working directory honored (`cwd`);
7. `shell_exec` stderr captured + nonzero exit code propagated (exit 7);
8. `shell_exec` timeout kill enforced (`sleep 5` with 1 s timeout → killed);
9. background job spawn;
10. `job_status`;
11. `job_wait` → exit 0;
12. `job_output` captures both ordered markers;
13. `job_list` includes the job;
14. background `sleep 30` → `job_cancel`;
15. cancelled job reports `cancelled`;
16. `shell_open` (interactive bash PTY);
17. `shell_input` (typed command);
18. `shell_output` round-trip (the typed command's output is read back);
19. `shell_resize` (120×40);
20. `shell_sessions` lists the PTY;
21. `shell_close`;
22. client **reconnect**: a brand-new `ClientSession` after the first ended
    (network-blip recovery) — handshake + command execution;
23. **two concurrent clients** on the same server executing in parallel;
24. auth-isolation controls (fail-closed, raw HTTP): no credential → 401;
25. foreign key (a DIFFERENT environment's valid key) → 401;
26. garbage key → 401.

Cross-environment key isolation is exercised in wiring: environment *i* is
probed with environment *i+1*'s valid key — proving one environment can
never accept another environment's credential.

## Results — three full 100-environment fleet runs

| Run | Entry point | Environments | Commands executed | Auth-isolation controls | Wall clock | Result |
|---|---|---|---|---|---|---|
| 1 | `scripts/fleet_simulation.py --envs 100 --concurrency 10` | 100/100 OK | **2800/2800 (100.00%)** | 300/300 | 171.1 s | **PASS** |
| 2 (re-test) | `pytest tests/test_e2e_fleet_simulation.py` (the exact CI path; assertions enforce 100%) | 100/100 OK | **2800/2800 (100.00%)** | 300/300 | 174.5 s | **PASS** |
| 3 (re-run) | `scripts/fleet_simulation.py --envs 100 --concurrency 10` | 100/100 OK | **2800/2800 (100.00%)** | 300/300 | 173.8 s | **PASS** |

Evidence: [evidence/fleet_simulation_2026-12-18.json](evidence/fleet_simulation_2026-12-18.json)
(run 1) and [evidence/fleet_simulation_rerun_2026-12-18.json](evidence/fleet_simulation_rerun_2026-12-18.json)
(run 3) — full per-environment records (ports, key ids, boot times, wall
times, check counts; no secrets are recorded).

Aggregate across the three runs: **300 virtual environments, 8400/8400
commands executed by uaeg, 900/900 auth-isolation controls, zero failures,
zero bugs found.** Mean boot-to-healthy per environment 7.15–7.25 s (2-core
sandbox, waves of 10 concurrent servers); every environment completed the
battery in 9–19 s.

Full local suite alongside the fleet runs (2026-12-18):

| Suite | Result |
|---|---|
| All unit suites + dashboard auth + installer CLI contract | 635/635 PASS |
| e2e smoke + soak driver | 11/11 PASS |
| e2e official MCP SDK client | 14/14 PASS |
| e2e dashboard auth + hardening | 23/23 PASS |
| e2e installer repair + upgrade hostname consistency | 13/13 PASS |
| `tests/test_os_support.sh` (host) | PASS |
| `tests/test_updater_openrc.sh` | PASS |
| `tests/test_upgrade_contract.sh` (safe-upgrade contract) | 314 PASS / 0 FAIL |
| pre-commit (`--all-files`: hygiene + ruff + bash -n) | all hooks PASS |

## Deliverables

1. `scripts/fleet_simulation.py` — the operator/CI harness. Self-contained;
   parameters: `--envs`, `--concurrency`, `--env-timeout`, `--json`,
   `--base-dir`, `--keep`. Exit code 0 **only** when every environment
   completed, `commands_ok == commands_total` and every control behaved
   fail-closed — "100% executed, no bugs" has a machine-checkable meaning.
2. `tests/test_e2e_fleet_simulation.py` — the CI reliability gate: runs the
   harness as CI does (default 100 environments, concurrency 10) and
   asserts the 100% acceptance criteria; env-overridable
   (`UAEG_FLEET_ENVS`, `UAEG_FLEET_CONCURRENCY`) so operators can run larger
   fleets locally without editing the file.
3. `.github/workflows/ci.yml` — new required job **"Fleet simulation (100
   virtual environments)"**, and `release/verify_release_gate.py`
   `REQUIRED_JOBS` extended in lockstep, so no release can ever be cut
   again without the fleet gate being green on the exact release SHA.

## Design notes

- Ports are deterministic (20000 + 2·(i−1) MCP, +1 dashboard) and
  pre-checked before the fleet starts, so two fleet runs cannot collide.
- Server logs go to per-environment files (never pipes), so a wedged server
  cannot block the harness; failed environments automatically attach the
  server-log tail to their failure record.
- Every environment is destroyed when it passes (evidence lives in the JSON,
  not the filesystem); failed environments are kept for post-mortem.
- The negative controls are counted separately from commands: "100% commands
  executed" refers to the positive protocol operations; the fail-closed
  controls are an independent acceptance axis.
