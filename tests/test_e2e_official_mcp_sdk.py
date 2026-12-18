"""E2E: the OFFICIAL MCP Python SDK client against a real UAEG server.

Why this suite exists (gap closed 2026-12-18): every prior e2e test drives
``/mcp`` with a hand-rolled JSON-RPC POST client (McpClient in
test_e2e_smoke.py and friends). That verifies the server's protocol logic
but NOT the transport contract with the reference client stack: the pinned
``mcp==1.30.0`` implements the whole server side, yet no test ever ran the
official ``ClientSession``/``streamablehttp_client`` against it. The 1.30.0
client contract is itself a live hazard: ``streamablehttp_client()`` now
passes credentials to the ``httpx_client_factory`` as kwargs
(``factory(headers=..., timeout=..., auth=...)``) — the deprecated
``headers=`` parameter alone is only honoured when the DEFAULT factory is
used. A future dependency bump that changes that contract again would pass
every existing test and break every real hosted client. This suite makes
that class of regression visible in CI.

Covered, over real TLS (self-signed) and real bearer auth, exactly like a
hosted agent platform connecting to a VPS:

- initialize / tools/list / tools/call through ``ClientSession``;
- the full 13-tool surface (server_info, shell_exec sync, background job
  lifecycle, PTY lifecycle) — one tool call per category minimum;
- the GET SSE listen stream (server-initiated messages): it opens with a
  valid session id and the server's ``: ping`` keepalive (15 s) arrives
  within a bounded window — a blocking full-body read would hang forever
  because the keepalives keep resetting any read timeout;
- credential presentation (K-1): the raw transport accepts the same key in
  Bearer / raw / Bearer Bearer / X-API-Key / API-Key / Basic(user|password) /
  query-parameter forms, mirroring what hosted clients actually send.
"""
from __future__ import annotations

import asyncio
import base64
import json
import ssl
import time
import uuid

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from conftest import Server, make_key, write_test_config

#: The MCP client sends Accept: application/json, text/event-stream.
MCP_HEADERS_BASE = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


def _sdk_http_client(secret: str) -> httpx.AsyncClient:
    """A pre-configured httpx client for ``streamable_http_client``.

    Mirrors the SDK default (MCP timeouts: 30 s connect/write/pool, 300 s
    read for long-lived SSE streams) but skips TLS certificate verification
    (self-signed test certificate) and carries the bearer key as a DEFAULT
    header so every transport request (POST, GET SSE, DELETE) is
    authenticated - exactly what a hosted platform's session client does.
    """
    ctx = ssl._create_unverified_context()
    return httpx.AsyncClient(
        verify=ctx,
        headers={"Authorization": f"Bearer {secret}"},
        timeout=httpx.Timeout(30.0, read=300.0),
        follow_redirects=True,
    )


@pytest.fixture()
def server(env):
    cfg = write_test_config(env)
    mcp_port = json.loads(cfg.read_text())["mcp"]["port"]
    dash_port = json.loads(cfg.read_text())["dashboard"]["port"]
    _, secret = make_key(env)
    srv = Server(env, mcp_port, dash_port)
    srv.secret = secret
    srv.start()
    yield srv
    srv.stop()


async def test_official_sdk_client_full_flow(server):
    """The canonical hosted-agent flow: one ClientSession, every tool family.

    initialize -> tools/list (13 tools) -> server_info -> shell_exec (sync)
    -> background job (exec/status/wait/output/list) -> PTY (open/output/
    input/resize/close). Uses ONLY the official SDK client on the wire.
    """
    url = f"https://127.0.0.1:{server.mcp_port}/mcp"
    async with streamable_http_client(url, http_client=_sdk_http_client(server.secret)) as (
        read, write, _get_session_id
    ):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            assert init.serverInfo.name == "UAEG"
            assert init.protocolVersion  # negotiated, not empty
            assert init.instructions, "server instructions must be present"

            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            assert names == {
                "server_info", "shell_exec", "shell_open", "shell_input",
                "shell_output", "shell_resize", "shell_close",
                "shell_sessions", "job_status", "job_output", "job_wait",
                "job_cancel", "job_list",
            }

            # server_info: the documented first tool call.
            si = await session.call_tool("server_info", {})
            assert not si.isError
            si_data = json.loads(si.content[0].text)
            assert si_data["service"] == "UAEG"

            # shell_exec (synchronous) with a unique marker.
            marker = f"sdk-e2e-{uuid.uuid4().hex[:8]}"
            se = await session.call_tool(
                "shell_exec", {"command": f"echo {marker} && id -u"}
            )
            assert not se.isError
            se_data = json.loads(se.content[0].text)
            assert marker in se_data["stdout"]

            # Background job lifecycle.
            bg = await session.call_tool(
                "shell_exec",
                {"command": f"echo bg-{marker}; sleep 1; echo done-{marker}",
                 "background": True},
            )
            assert not bg.isError
            job_id = json.loads(bg.content[0].text)["job_id"]
            await asyncio.sleep(0.3)
            js = await session.call_tool("job_status", {"job_id": job_id})
            assert not js.isError
            jw = await session.call_tool(
                "job_wait", {"job_id": job_id, "timeout_s": 10}
            )
            assert not jw.isError
            jw_data = json.loads(jw.content[0].text)
            assert jw_data.get("exit_code") == 0
            jo = await session.call_tool("job_output", {"job_id": job_id})
            assert not jo.isError
            jl = await session.call_tool("job_list", {})
            assert not jl.isError

            # PTY lifecycle.
            so = await session.call_tool("shell_open", {"command": "bash"})
            assert not so.isError
            pty_id = json.loads(so.content[0].text)["session_id"]
            try:
                sout = await session.call_tool(
                    "shell_output", {"session_id": pty_id}
                )
                assert not sout.isError
                sin = await session.call_tool(
                    "shell_input",
                    {"session_id": pty_id, "data": f"echo pty-{marker}",
                     "add_newline": True},
                )
                assert not sin.isError
                sres = await session.call_tool(
                    "shell_resize", {"session_id": pty_id, "cols": 100, "rows": 30}
                )
                assert not sres.isError
                ss = await session.call_tool("shell_sessions", {})
                assert not ss.isError
            finally:
                sc = await session.call_tool("shell_close", {"session_id": pty_id})
                assert not sc.isError


async def test_official_sdk_client_sse_listen_stream(server):
    """The GET SSE listen stream: 200 headers + a ``: ping`` keepalive.

    The official client opens this stream for server-initiated messages.
    The response body never ends (the server pings every 15 s), so the
    check must STREAM, not block on a full-body read: the keepalives keep
    resetting any read timeout and a naive client.get() would hang forever.
    """
    url = f"https://127.0.0.1:{server.mcp_port}/mcp"
    headers = {"Authorization": f"Bearer {server.secret}"}
    ctx = ssl._create_unverified_context()
    async with httpx.AsyncClient(verify=ctx, timeout=25.0) as c:
        r = await c.post(
            url,
            json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "sse-probe", "version": "1.0"},
                },
            },
            headers={**MCP_HEADERS_BASE, "Authorization": headers["Authorization"]},
        )
        assert r.status_code == 200
        sid = r.headers.get("mcp-session-id")
        assert sid, "initialize must return Mcp-Session-Id"

        deadline = time.monotonic() + 25.0
        async with c.stream(
            "GET", url, headers={**MCP_HEADERS_BASE, **headers,
                                  "Mcp-Session-Id": sid}
        ) as resp:
            assert resp.status_code == 200
            got_keepalive = False
            async for chunk in resp.aiter_raw():
                if b": ping" in chunk:
                    got_keepalive = True
                    break
                if time.monotonic() > deadline:  # pragma: no cover
                    break
        assert got_keepalive, "expected a : ping keepalive on the SSE stream"


@pytest.mark.parametrize(
    "label,auth_header,extra_headers,query",
    [
        ("bearer", "Bearer {secret}", None, ""),
        ("raw", "{secret}", None, ""),
        ("bearer-bearer", "Bearer Bearer {secret}", None, ""),
        ("x-api-key", None, {"X-API-Key": "{secret}"}, ""),
        ("api-key", None, {"API-Key": "{secret}"}, ""),
        ("basic-username", "Basic {basic_user}", None, ""),
        ("basic-password", "Basic {basic_pass}", None, ""),
        ("query-key", None, None, "key={secret}"),
        ("query-api-key", None, None, "api_key={secret}"),
        ("query-apikey", None, None, "apikey={secret}"),
        ("query-token", None, None, "token={secret}"),
    ],
)
async def test_official_transport_accepts_every_credential_presentation(
    server, label, auth_header, extra_headers, query
):
    """K-1 through the raw streamable transport: the same valid key is
    accepted in every standard presentation hosted clients actually send
    (all funnel into the identical SHA-256 verifier lookup).
    """
    secret = server.secret
    url = f"https://127.0.0.1:{server.mcp_port}/mcp"
    if query:
        url = f"{url}?{query.format(secret=secret)}"
    headers = dict(MCP_HEADERS_BASE)
    if auth_header:
        if "{basic_user}" in auth_header:
            auth_header = auth_header.format(
                basic_user=base64.b64encode(f"{secret}:".encode()).decode()
            )
        elif "{basic_pass}" in auth_header:
            auth_header = auth_header.format(
                basic_pass=base64.b64encode(f"user:{secret}".encode()).decode()
            )
        headers["Authorization"] = auth_header.format(secret=secret)
    for k, v in (extra_headers or {}).items():
        headers[k] = v.format(secret=secret)

    ctx = ssl._create_unverified_context()
    async with httpx.AsyncClient(verify=ctx, timeout=20.0) as c:
        r = await c.post(
            url,
            json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": f"k1-{label}", "version": "1.0"},
                },
            },
            headers=headers,
        )
        assert r.status_code == 200, r.text[:300]
        body = r.json()
        assert body["result"]["serverInfo"]["name"] == "UAEG"


async def test_official_sdk_client_rejects_invalid_key(server):
    """An invalid key must fail the initialize handshake with 401 (fail
    closed) — never a 5xx, never a hang. The SDK surfaces transport errors
    wrapped in an anyio ExceptionGroup; unwrap before asserting.
    """
    url = f"https://127.0.0.1:{server.mcp_port}/mcp"

    statuses: list[int] = []

    def _collect(exc: BaseException) -> None:
        if isinstance(exc, BaseExceptionGroup):
            for sub in exc.exceptions:
                _collect(sub)
        elif isinstance(exc, httpx.HTTPStatusError):
            statuses.append(exc.response.status_code)

    with pytest.raises(BaseException) as excinfo:
        async with streamable_http_client(
            url, http_client=_sdk_http_client("uaeg_not_a_real_key_0000000000000")
        ) as (read, write, _get_session_id):
            async with ClientSession(read, write) as session:
                await session.initialize()
    _collect(excinfo.value)
    assert 401 in statuses, f"expected a 401 in the transport errors, got {excinfo.value!r}"
