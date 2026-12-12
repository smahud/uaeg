"""ASGI application assembly for the public MCP listener (PRD FR-004, FR-005).

- FastMCP (official MCP SDK) provides the standards-compatible Streamable
  HTTP transport at ``/mcp`` with JSON responses and stateful sessions.
- ``/healthz`` and ``/`` are public, unauthenticated service info routes.
- ``BodyLimitMiddleware`` bounds EVERY request body (E1: no endpoint may
  silently accept an unbounded body - JSON-RPC requests are capped for
  both declared Content-Length and chunked/undelared bodies).
- ``BearerAuthMiddleware`` guards exactly the ``/mcp`` route.
"""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import __version__
from .auth import BearerAuthMiddleware
from .mcp_tools import MCP_INSTRUCTIONS, register_tools
from .runtime import Runtime

#: Hard cap on MCP request bodies (E1, audit 2026-12-13). A JSON-RPC message
#: carrying a shell command or terminal input stays far below this; the cap
#: exists so a hostile or buggy client cannot pin unbounded memory before
#: authentication even happens. Applied centrally so every current and
#: future route is covered automatically.
MCP_MAX_BODY_BYTES = 8 * 1024 * 1024


class BodyLimitMiddleware:
    """ASGI middleware: reject request bodies above ``max_bytes`` with 413.

    Enforces the cap for declared Content-Length values AND for streamed
    (chunked / missing Content-Length) bodies by counting bytes as they
    arrive and aborting the request the moment the limit is exceeded.
    Runs OUTSIDE the bearer auth so oversized unauthenticated bodies are
    dropped before any expensive parsing.
    """

    def __init__(self, app, max_bytes: int = MCP_MAX_BODY_BYTES):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        if scope.get("method", "GET").upper() in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return

        # 1) Declared length: reject before reading anything.
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    declared = int(value)
                except (TypeError, ValueError):
                    continue  # malformed header: let the framework reject it
                if declared > self.max_bytes:
                    await self._reject(send)
                    return
                break

        # 2) Streamed bodies (chunked or no Content-Length): count bytes and
        #    abort the request the moment the cumulative size exceeds the cap.
        state = {"seen": 0, "overflowed": False, "response_started": False}

        async def _receive():
            message = await receive()
            if message.get("type") == "http.request":
                state["seen"] += len(message.get("body", b""))
                if state["seen"] > self.max_bytes:
                    state["overflowed"] = True
                    raise _BodyOverflow()
            return message

        async def _send(event):
            if event.get("type") == "http.response.start":
                state["response_started"] = True
            await send(event)

        try:
            await self.app(scope, _receive, _send)
        except _BodyOverflow:
            pass  # the 413 response is sent below (if none was started)
        if state["overflowed"] and not state["response_started"]:
            await self._reject(send)

    async def _reject(self, send) -> None:
        body = (
            b'{"jsonrpc":"2.0","error":{"code":-32600,'
            b'"message":"Request body too large"},"id":null}'
        )
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


class _BodyOverflow(Exception):
    """Internal: body streaming exceeded the cap."""


def build_mcp_asgi_app(runtime: Runtime):
    mcp = FastMCP(
        name="UAEG",
        instructions=MCP_INSTRUCTIONS,
        json_response=True,          # plain application/json responses
        stateless_http=False,        # stateful sessions via Mcp-Session-Id
        streamable_http_path="/mcp",
        host=runtime.config.mcp.bind,
        port=runtime.config.mcp.port,
    )
    register_tools(mcp, runtime)
    # Report UAEG's own version in the MCP initialize result.
    mcp._mcp_server.version = __version__

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "service": "UAEG",
                "version": __version__,
                "uptime_seconds": round(runtime.uptime_seconds, 1),
            }
        )

    @mcp.custom_route("/", methods=["GET"])
    async def root(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "service": "UAEG",
                "version": __version__,
                "description": "Universal Agent Execution Gateway",
                "mcp_endpoint": runtime.mcp_url(),
                "health": "/healthz",
                "docs": "https://github.com/smahud/uaeg",
                "note": "Use an MCP client with a bearer agent key to access /mcp",
            }
        )

    app = mcp.streamable_http_app()
    # Order (outermost first): body cap -> bearer auth -> MCP transport.
    return BodyLimitMiddleware(BearerAuthMiddleware(app, runtime.store))
