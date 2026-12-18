# Detected-Address Display in `uaeg generate` — 2026-12-18

Scope: when an operator creates a key (`uaeg generate`) or rotates one
(`uaeg keys rotate`), the output must show the server's real addresses —
the local IPv4 of the interface UAEG is deployed on, the public IPv4, and
the public IPv6 when the host has one — together with the MCP endpoint URL.
The addresses are pre-detected when the service starts, re-checked every
minute by a background thread, and the snapshot is persisted so key
creation renders them without probing anything itself.

## Design

| Piece | Behavior |
|---|---|
| `src/uaeg/netinfo.py` | New module. `NetInfo` snapshot (local IPv4, public IPv4, public IPv6, detected_at) + detection primitives + cache + background refresher. |
| Local IPv4 detection | UDP `connect` trick (the OS picks the route to a public target and reports the interface address; **no packet is ever sent**), falling back to hostname resolution. `0.0.0.0` and non-IP values are rejected — never displayed. |
| Public IPv4 / IPv6 detection | HTTPS echo endpoints dedicated to one family (`ipv4.icanhazip.com`, `api.ipify.org`, `ipv4.seeip.org` / `ipv6.icanhazip.com`, `api6.ipify.org`, `ipv6.seeip.org`), 3 s timeout each, tried in order. Every answer is validated with `ipaddress`: correct family AND global scope — private/loopback/garbage answers are rejected, never displayed. |
| Service runtime | `serve()` starts a daemon `NetInfoRefresher` thread: detects immediately at startup, re-checks every 60 s, atomically writes `<data_dir>/netinfo.json` each cycle. Stopped first in the shutdown path. Failures are logged, never fatal; a slow provider timeout can never block a request or startup (the thread is detached from the event loop). |
| CLI read path | `uaeg generate` / `keys rotate` read the snapshot if it is fresh (age ≤ 120 s = two refresh periods); otherwise they run one live one-shot detection (service down / first run). Display never raises and never blocks key creation. |
| Endpoint URL | Operator-pinned `public_host` (a real domain/address, i.e. anything but the `localhost` default) always wins — the certificate is issued for it. Otherwise the best DETECTED address is used: public IPv4 → public IPv6 → local IPv4, so a default install shows a usable URL instead of `https://localhost:3902/mcp`. IPv6 literals are bracketed (`https://[2001:db8::1]:3902/mcp`). |
| Unavailable families | Explicit placeholders, never blank, never guessed: `unavailable (no local IPv4 route)` / `unavailable (no outbound HTTPS)` / `unavailable (no IPv6 connectivity)`. |

Example output (default install, service running):

```text
Agent key created: my-agent  (k-1a2b3c4d5e6f)

  Secret (shown ONCE, store it now):
    uaeg_Qm7zK4pLxV2nR8tWcYb3HfDjS6gN1aEu5oPiT0hZqwe

  Local IPv4  : 192.16.90.111
  Public IPv4 : 103.109.100.111
  Public IPv6 : 1001:899:87fa::99
  MCP endpoint : https://103.109.100.111:3902/mcp
  Header       : Authorization: Bearer <secret>
  Permissions  : all
```

## Verification and results

| Battery | Result |
|---|---|
| New unit suite `tests/test_unit_netinfo.py` (49 tests: validation, fail-soft detection, cache roundtrip/staleness/corruption, effective-path preference, refresher lifecycle, CLI rendering, endpoint priority) | 49/49 PASS |
| Hermeticity: provider probes and sockets are monkeypatched in all unit paths; existing generate tests gained an autouse patch (`_current_netinfo → None`) | no network in unit tests |
| Full unit battery (CI glob `test_unit_*.py` + `test_dashboard_auth.py` + `test_installer_cli_contract.py`) | 684/684 PASS |
| e2e suites: smoke, soak driver, official MCP SDK client, dashboard auth, hardening, installer repair, upgrade-hostname consistency | all PASS, exit 0 |
| Fleet simulation gate (100 virtual environments, server × client via uaeg, 100% command execution required) | PASS (~4 min) |
| Live functional check: `uaeg serve` writes `<data>/netinfo.json` at startup (local IPv4 + public IPv4 detected, IPv6 correctly absent on an IPv6-less host); `uaeg generate` renders the snapshot values (cache proven by tamper test); SIGTERM shutdown clean (exit 0) |
| ruff lint contract (`F,E9` minus `F841,F811`) | clean |

## Residual risk (accepted)

- Public-address detection depends on outbound HTTPS to well-known echo
  services; an offline host degrades to explicit placeholders (and the local
  IPv4, which needs no network at all) — never a wrong address, never a
  crash, never a hang beyond the bounded 3 s probe timeout.
- The snapshot is advisory display data for the operator; the service's
  actual listener bind (config `mcp.bind`) is unchanged and unaffected.
