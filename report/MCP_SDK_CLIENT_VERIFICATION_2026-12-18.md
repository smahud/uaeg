# MCP SDK Client Verification — 2026-12-18

Scope: prove that a VPS (or server) installing UAEG is reachable over MCP by
the **reference client stack** — the official MCP Python SDK client
(`ClientSession` over Streamable HTTP), the same `mcp` package UAEG pins and
runs server-side — with zero friction, and close the one real gap the
verification uncovered.

## Environment

Fresh sandbox simulating the operator flow: `pip install -e ".[dev]"` →
`uaeg init` → `uaeg generate` → `uaeg serve` (self-signed TLS, MCP listener
`https://…:3902/mcp`, bearer key auth) — the same path `install.sh` drives
on a real VPS.

## Verification battery and results

| Battery | Checks | Result |
|---|---|---|
| Official SDK client full flow (initialize, 13 tools, shell_exec, background job lifecycle, PTY lifecycle) | 6 | 6/6 PASS |
| Credential presentations (K-1) through the raw transport: Bearer, raw token, `Bearer Bearer`, X-API-Key, API-Key, Basic username, Basic password, `?key=`, `?api_key=`, `?apikey=`, `?token=` | 11 | 11/11 PASS |
| Negative controls (no credential, invalid key, doubled-scheme invalid key → 401) | 3 | 3/3 PASS |
| Protocol-version negotiation (2024-11-05, 2025-03-26, 2025-06-18, 2025-11-25 → each negotiated as sent) | 4 | 4/4 PASS |
| Public endpoints (GET /healthz, GET /) | 2 | 2/2 PASS |
| Transport edge cases (GET /mcp without session → 400 JSON-RPC error; GET with valid session → SSE listen stream with `: ping` keepalive at 15 s; Accept JSON only; invalid `Mcp-Session-Id` → clean 404 `Session not found`; same-session initialize → tools/list → notifications/initialized → DELETE; OPTIONS handled; oversized body → 413 JSON-RPC; `ping` on a live session) | 11 | 11/11 PASS |
| Service lifecycle (restart mid-session: old session → 404, fresh initialize immediate, background job survives restart honestly; key revocation → immediate 401) | 6 | 6/6 PASS |
| Operator script `scripts/verify_mcp_access.py` end-to-end against the live server | 18 | 18/18 PASS, exit 0 |
| Full repository pytest suite (including the new suite below) | 696 | 696/696 PASS |
| ruff (project lint contract `F,E9` minus `F841,F811`) | — | clean |

Total: **every check green** — a hosted platform connecting with the official
SDK client, any standard credential presentation, and any supported protocol
revision reaches the tools and executes real commands on the first try.

Notable behaviors confirmed on the wire (all conformant, none defects):

- The SSE listen stream (GET /mcp with a valid session) never ends and emits
  a `: ping` keepalive comment every 15 s — a naive blocking full-body read
  hangs forever because the keepalives reset read timeouts; clients must
  stream (the official client does).
- The transport emits an `mcp-session-id` header even on its error
  responses; harmless for conforming clients, which only adopt the header
  from a successful initialize.

## Gap found and closed

**No test in the repository exercised the official MCP SDK client.** Every
existing e2e suite drives `/mcp` with a hand-rolled JSON-RPC POST client
(`McpClient` in test_e2e_smoke.py and friends). That validates the server's
protocol logic but not the transport contract with the reference client
stack — while the pinned `mcp==1.30.0` implements the entire server
transport. The 1.30.0 client contract is a live hazard: `streamablehttp_client()`
now passes credentials to the `httpx_client_factory` as kwargs, and the
deprecated `headers=` parameter alone is only honoured when the default
factory is used (verified concretely during this session: a custom factory
that ignores the kwargs silently drops the Authorization header and every
request 401s). A future dependency bump changing that contract again would
pass every existing suite while breaking every real hosted client.

Closed with:

1. `tests/test_e2e_official_mcp_sdk.py` — 14 e2e tests over real TLS and
   bearer auth: the canonical full flow (one `ClientSession`, every tool
   family), the SSE listen stream with keepalive (streamed read, bounded
   window), the eleven K-1 credential presentations through the raw
   transport, and invalid-key rejection (401 through the SDK's
   ExceptionGroup). Wired into CI as its own step in
   `.github/workflows/ci.yml`.
2. `scripts/verify_mcp_access.py` — a one-command operator battery that
   proves a live endpoint end-to-end (official SDK client + credential
   presentations + fail-closed negative) from the VPS itself or any remote
   machine; exit 0 = "ready to wire into the platform". Documented in
   README.md (Quickstart) and docs/USAGE.md ("Verifying the endpoint before
   you wire it in").

## Known non-issues (unchanged, documented)

- Self-signed certificates: hosted platforms that verify TLS will reject
  them; the canonical answer remains a domain + Let's Encrypt (certbot) or
  trusted manual certificates (docs/TLS.md). The operator script surfaces
  this precisely with `--insecure` for dev/throwaway VPS and `--cacert` for
  private CAs.
- CORS/OPTIONS: `/mcp` answers a credential-less OPTIONS preflight with 401
  (fail-closed). Browser-embedded MCP clients are not a supported platform
  shape (FR-006 documents the platform requirements).
