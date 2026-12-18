#!/usr/bin/env python3
"""verify_mcp_access.py — one-command proof that a UAEG VPS is reachable over MCP.

Run this from ANY machine that can reach the VPS (the VPS itself, a laptop,
the CI of your platform glue) BEFORE wiring the endpoint into a hosted AI
agent, and whenever "the agent cannot connect" needs a definitive answer.
It exercises the exact paths a hosted MCP client takes, using the OFFICIAL
MCP Python SDK client (``ClientSession`` over Streamable HTTP) — the same
stack the pinned ``mcp`` dependency implements on the server side:

  1.  listener reachability        GET /healthz, GET /          (public info)
  2.  the canonical agent flow     initialize -> tools/list -> tools/call
                                   for every tool family (server_info,
                                   shell_exec, background job, PTY)
  3.  credential presentations     the same key as Bearer / raw token /
                                   ``Bearer Bearer`` / X-API-Key / API-Key /
                                   HTTP Basic / ?key= query (K-1)
  4.  negative control            no credential -> 401 (fail-closed proof)

Every check prints PASS/FAIL with a one-line cause. Exit code is 0 only when
every check passed — "100% reachable, no issues" has a machine-checkable
meaning.

Usage:
    python scripts/verify_mcp_access.py https://gw.example.com:3902/mcp \\
        --key uaeg_YOUR_AGENT_KEY

    # self-signed certificate (dev/throwaway VPS):
    python scripts/verify_mcp_access.py https://203.0.113.9:3902/mcp \\
        --key uaeg_YOUR_AGENT_KEY --insecure

    # private CA / manual certificate:
    python scripts/verify_mcp_access.py https://gw.example.com:3902/mcp \\
        --key uaeg_YOUR_AGENT_KEY --cacert ca.pem

The only imports are the MCP SDK and httpx — both are runtime dependencies
of UAEG, so the service venv (/opt/uaeg/.venv) can run this directly on the
VPS:   /opt/uaeg/.venv/bin/python scripts/verify_mcp_access.py ...
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import ssl
import sys
import uuid
from urllib.parse import urlsplit

import httpx

RESULTS: list[tuple[str, bool, str]] = []

#: The complete UAEG tool surface, for the tools/list comparison.
UAEG_TOOLS = {
    "server_info", "shell_exec", "shell_open", "shell_input", "shell_output",
    "shell_resize", "shell_close", "shell_sessions", "job_status",
    "job_output", "job_wait", "job_cancel", "job_list",
}

MCP_HEADERS_BASE = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


def build_ssl_context(args: argparse.Namespace) -> ssl.SSLContext:
    """TLS policy: --insecure (self-signed), --cacert (private CA), or the
    system trust store (Let's Encrypt / manual trusted certificates)."""
    if args.insecure:
        return ssl._create_unverified_context()  # noqa: S301 - explicit opt-in
    if args.cacert:
        return ssl.create_default_context(cafile=args.cacert)
    return ssl.create_default_context()


def build_http_client(args: argparse.Namespace) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        verify=build_ssl_context(args),
        timeout=httpx.Timeout(30.0, read=120.0),
    )


def listener_root(mcp_url: str) -> str:
    """https://host:3902/mcp -> https://host:3902 (health/root probes)."""
    parts = urlsplit(mcp_url)
    return f"{parts.scheme}://{parts.netloc}"


async def probe_public_endpoints(http: httpx.AsyncClient, mcp_url: str) -> None:
    root = listener_root(mcp_url)
    try:
        r = await http.get(f"{root}/healthz")
        ok = r.status_code == 200 and r.json().get("status") == "ok"
        record("GET /healthz (listener reachable, healthy)", ok,
               f"HTTP {r.status_code}" + (f" body={r.text[:120]}" if not ok else ""))
    except Exception as exc:  # noqa: BLE001 - report, don't crash the battery
        record("GET /healthz (listener reachable, healthy)", False, repr(exc)[:200])
        return
    try:
        r = await http.get(f"{root}/")
        ok = r.status_code == 200 and r.json().get("service") == "UAEG"
        record("GET / (service info)", ok, f"HTTP {r.status_code}")
    except Exception as exc:  # noqa: BLE001
        record("GET / (service info)", False, repr(exc)[:200])


async def sdk_flow(mcp_url: str, secret: str, ctx: ssl.SSLContext) -> None:
    """The canonical hosted-agent flow with the OFFICIAL MCP SDK client."""
    try:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
    except ImportError as exc:
        record("MCP SDK import", False, f"{exc} - run inside the UAEG venv")
        return

    authed = httpx.AsyncClient(
        verify=ctx,
        headers={"Authorization": f"Bearer {secret}"},
        timeout=httpx.Timeout(30.0, read=300.0),
        follow_redirects=True,
    )
    try:
        async with streamable_http_client(mcp_url, http_client=authed) as (
            read, write, _get_session_id
        ):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                record(
                    "SDK client: initialize handshake",
                    init.serverInfo.name == "UAEG",
                    f"server={init.serverInfo.name} v{init.serverInfo.version} "
                    f"protocol={init.protocolVersion}",
                )

                tools = await session.list_tools()
                names = {t.name for t in tools.tools}
                record(
                    "SDK client: tools/list (all 13 UAEG tools)",
                    names == UAEG_TOOLS,
                    f"{len(names)} tools: {', '.join(sorted(names))}",
                )

                si = await session.call_tool("server_info", {})
                si_text = si.content[0].text if si.content else ""
                record("SDK client: tools/call server_info",
                       not si.isError and "UAEG" in si_text,
                       "" if not si.isError else str(si)[:200])

                marker = f"verify-{uuid.uuid4().hex[:10]}"
                se = await session.call_tool(
                    "shell_exec", {"command": f"echo {marker} && uname -s"}
                )
                se_text = se.content[0].text if se.content else ""
                record("SDK client: tools/call shell_exec (real execution)",
                       not se.isError and marker in se_text,
                       "" if not se.isError else str(se)[:200])

                bg = await session.call_tool(
                    "shell_exec",
                    {"command": f"echo job-{marker}; sleep 1; echo done-{marker}",
                     "background": True},
                )
                bg_text = bg.content[0].text if bg.content else ""
                bg_ok = not bg.isError and "job_id" in bg_text
                job_id = None
                if bg_ok:
                    job_id = json.loads(bg_text)["job_id"]
                    await asyncio.sleep(1.3)
                    jw = await session.call_tool(
                        "job_wait", {"job_id": job_id, "timeout_s": 10}
                    )
                    jw_data = json.loads(jw.content[0].text if jw.content else "{}")
                    bg_ok = jw_data.get("exit_code") == 0
                record("SDK client: background job lifecycle (exec/wait)",
                       bg_ok, f"job={job_id}" if job_id else str(bg)[:200])

                so = await session.call_tool("shell_open", {"command": "bash"})
                so_text = so.content[0].text if so.content else ""
                pty_ok = not so.isError and "session_id" in so_text
                if pty_ok:
                    pty_id = json.loads(so_text)["session_id"]
                    sc = await session.call_tool(
                        "shell_close", {"session_id": pty_id}
                    )
                    pty_ok = not sc.isError
                record("SDK client: PTY session lifecycle (open/close)", pty_ok)
    except Exception as exc:  # noqa: BLE001 - full battery report
        record("SDK client flow", False, repr(exc)[:300])
    finally:
        await authed.aclose()


async def raw_initialize(http: httpx.AsyncClient, mcp_url: str, secret: str,
                         headers: dict | None) -> tuple[int, str]:
    headers = {**MCP_HEADERS_BASE, **(headers or {})}
    payload = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "verify-mcp-access", "version": "1.0"},
        },
    }
    r = await http.post(mcp_url, json=payload, headers=headers)
    return r.status_code, r.text


async def probe_credential_presentations(mcp_url: str, secret: str,
                                         http: httpx.AsyncClient) -> None:
    """K-1: the same valid key in every presentation hosted clients send."""
    basic_user = base64.b64encode(f"{secret}:".encode()).decode()
    basic_pass = base64.b64encode(f"user:{secret}".encode()).decode()
    variants = [
        ("Bearer (canonical)", {"Authorization": f"Bearer {secret}"}),
        ("raw token (no scheme)", {"Authorization": secret}),
        ("Bearer Bearer (doubled)", {"Authorization": f"Bearer Bearer {secret}"}),
        ("X-API-Key", {"X-API-Key": secret}),
        ("API-Key", {"API-Key": secret}),
        ("Basic (key as username)", {"Authorization": f"Basic {basic_user}"}),
        ("Basic (key as password)", {"Authorization": f"Basic {basic_pass}"}),
        ("query ?key=", None),
        ("query ?token=", None),
    ]
    for label, headers in variants:
        url = mcp_url
        if label.startswith("query"):
            param = "key" if "key" in label else "token"
            url = f"{mcp_url}?{param}={secret}"
            headers = {}
        try:
            status, body = await raw_initialize(http, url, secret, headers)
            ok = status == 200 and "serverInfo" in body
            record(f"credential: {label}", ok, f"HTTP {status}" if ok else f"HTTP {status} body={body[:160]}")
        except Exception as exc:  # noqa: BLE001
            record(f"credential: {label}", False, repr(exc)[:200])


async def probe_negative(mcp_url: str, http: httpx.AsyncClient) -> None:
    """No credential must be rejected 401 (fail-closed proof)."""
    try:
        status, body = await raw_initialize(http, mcp_url, None, {})
        ok = status == 401
        record("negative: no credential -> 401 (auth enforced)", ok,
               f"HTTP {status}" + ("" if ok else f" body={body[:160]}"))
    except Exception as exc:  # noqa: BLE001
        record("negative: no credential -> 401 (auth enforced)", False, repr(exc)[:200])


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify that a UAEG server/VPS is reachable over MCP "
                    "with a given agent key, through the official MCP SDK "
                    "client. Exit 0 = every check passed.",
    )
    parser.add_argument("mcp_url",
                        help="MCP endpoint, e.g. https://gw.example.com:3902/mcp")
    parser.add_argument("--key", required=True,
                        help="the UAEG agent key secret (uaeg_...)")
    parser.add_argument("--insecure", action="store_true",
                        help="skip TLS verification (self-signed certificate)")
    parser.add_argument("--cacert", default=None,
                        help="trust this CA bundle (private/manual certificates)")
    args = parser.parse_args(argv)

    print("=" * 70)
    print(f"UAEG MCP access verification: {args.mcp_url}")
    print("=" * 70)
    ctx = build_ssl_context(args)
    http = build_http_client(args)
    try:
        await probe_public_endpoints(http, args.mcp_url)
        await sdk_flow(args.mcp_url, args.key, ctx)
        await probe_credential_presentations(args.mcp_url, args.key, http)
        await probe_negative(args.mcp_url, http)
    finally:
        await http.aclose()

    print("=" * 70)
    failed = [r for r in RESULTS if not r[1]]
    print(f"TOTAL: {len(RESULTS)} checks | PASS: {len(RESULTS) - len(failed)} | FAIL: {len(failed)}")
    if failed:
        print("FAILED CHECKS:")
        for name, _, detail in failed:
            print(f"  - {name}: {detail}")
        print("\nTroubleshooting: https://github.com/smahud/uaeg/blob/main/docs/TROUBLESHOOTING.md")
        return 1
    print("RESULT: the endpoint is fully reachable over MCP - ready to wire into the platform.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
