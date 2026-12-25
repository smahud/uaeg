"""Bearer authentication for the public MCP endpoint (PRD FR-005).

- The ASGI middleware below guards ONLY the ``/mcp`` route; health and info
  routes stay public.
- Keys are verified per request, so revocation takes effect immediately,
  even for long-lived MCP sessions.
- Only SHA-256 verifiers are stored; the presented token is hashed and
  looked up - the secret itself never touches the database.
- Inside tools, ``request_key()`` re-reads the credentials from the
  live request (via MCP Context), giving accurate audit identity even when
  a session outlives a key rotation.

K-1 (key-acceptance fix, 2026-12-16): a valid agent key was accepted in
exactly ONE presentation - the literal ``Authorization: Bearer <token>``
header. The same valid, active key presented the way real hosted MCP
clients actually send credentials was rejected with 401 ("missing bearer
token") while the key, endpoint, TLS and service were all correct:

- the raw token in ``Authorization`` (platforms whose credential field is
  injected verbatim, without a scheme);
- a doubled scheme ``Authorization: Bearer Bearer <key>`` (a UI that
  prepends ``Bearer`` onto an operator-pasted full header);
- ``X-API-Key`` / ``API-Key`` headers (the de-facto API-key convention);
- HTTP Basic with the key as the username - which is also what an
  ``https://<key>@host/mcp`` URL userinfo becomes on the wire;
- query parameters ``?key=`` / ``?api_key=`` / ``?apikey=`` / ``?token=``
  (URL/key field style).

``candidate_tokens()`` resolves the token from every one of those
locations (in that priority order) and feeds each candidate into the SAME
``sha256`` verifier lookup - nothing about the stored verifier or the
secret scheme changes, so already-issued keys work the moment the update
lands and newly generated keys are exactly as safe as before. The
duplicate-Authorization anti-smuggling rejection (audit B, 2026-12-13),
the fail-closed-on-database-error semantics and the 401 reason strings
are all preserved verbatim.
"""

from __future__ import annotations

import base64
import logging
import re
from typing import Any
from urllib.parse import parse_qsl

from . import security
from .db import Store

log = logging.getLogger("uaeg.auth")

#: Header names (lowercase) that may carry the agent key directly.
_API_KEY_HEADERS = ("x-api-key", "api-key")

#: Query-string parameter names (in priority order) that may carry the key.
_KEY_QUERY_PARAMS = ("key", "api_key", "apikey", "token")

#: Upper bound on candidate tokens per request. Each candidate costs a hash
#: plus a database lookup BEFORE authentication, so an unauthenticated query
#: string full of ``key=`` parameters must not buy thousands of lookups.
#: Real clients present one credential (Basic auth contributes two).
MAX_CANDIDATE_TOKENS = 8


def _header_value(headers: Any, name: str) -> str | None:
    """Case-insensitive single header lookup (dict or starlette Headers)."""
    if headers is None:
        return None
    get = headers.get if hasattr(headers, "get") else None
    if get is not None:
        try:
            value = get(name)
        except Exception:  # noqa: BLE001 - starlette Headers never raises,
            value = None  # but a mapping-like object might
        if value is not None:
            return value
    for k, v in (headers.items() if hasattr(headers, "items") else []):
        if str(k).lower() == name:
            return v
    return None


def _strip_bearer_prefixes(token: str) -> str:
    """Remove REPEATED ``bearer`` scheme words (``Bearer Bearer <key>``).

    A UI that prepends ``Bearer`` to an operator-pasted full header value
    produces ``Bearer Bearer <key>``; the extra scheme words are stripped
    until the remainder no longer starts with the scheme. A plain
    ``Bearer <key>`` is unaffected; a multi-word token that merely happens
    to contain spaces is unaffected unless its words literally repeat the
    scheme from the front.
    """
    while True:
        lowered = token.lower()
        if lowered.startswith("bearer "):
            token = token[7:].strip()
            continue
        if lowered == "bearer":
            return ""
        return token


def extract_bearer_token(headers: Any) -> str | None:
    """Extract the bearer token from mapping-like headers (case-insensitive)."""
    if headers is None:
        return None
    value = _header_value(headers, "authorization")
    if not value:
        return None
    value = str(value)
    if not value.lower().startswith("bearer "):
        return None
    token = _strip_bearer_prefixes(value[7:].strip())
    return token or None


def _basic_candidates(value: str) -> list[str]:
    """Username/password components of an ``Authorization: Basic <b64>``.

    Hosted platforms that only offer a generic credential field - or a URL
    userinfo ``https://<key>@host/mcp``, which httpx turns into Basic auth -
    land here. Both the username and the password component are offered as
    candidate tokens (platforms disagree on which slot carries the key);
    the SHA-256 verifier lookup decides - nothing is accepted on shape.
    Malformed base64 or non-UTF-8 payloads yield no candidates.
    """
    payload = value[6:].strip()
    if not payload:
        return []
    try:
        decoded = base64.b64decode(payload, validate=False).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return []
    if ":" in decoded:
        user, _, password = decoded.partition(":")
        return [part.strip() for part in (user, password) if part.strip()]
    decoded = decoded.strip()
    return [decoded] if decoded else []


def candidate_tokens(headers: Any, query_string: str | bytes | None = None) -> list[str]:
    """Ordered, de-duplicated candidate agent-key tokens for one request.

    Priority order (first match wins at lookup time):

    1. ``Authorization: Bearer <key>`` (any scheme case, extra inner
       whitespace, repeated ``bearer`` scheme words tolerated);
    2. the raw ``Authorization: <key>`` value (no scheme at all);
    3. ``X-API-Key`` / ``API-Key`` headers;
    4. ``Authorization: Basic`` username, then password component;
    5. query-string parameters ``key`` / ``api_key`` / ``apikey`` / ``token``.

    Every candidate goes through the identical SHA-256 verifier lookup in
    ``resolve_key`` - presentation never weakens the credential: a wrong or
    foreign token simply fails the lookup. Duplicate Authorization HEADERS
    are not handled here (the middleware rejects them outright, audit B).
    """
    candidates: list[str] = []

    auth = _header_value(headers, "authorization")
    if auth:
        auth = str(auth)
        lowered = auth.lower()
        if lowered.startswith("bearer "):
            bearer = extract_bearer_token({"authorization": auth})
            if bearer:
                candidates.append(bearer)
        elif lowered.startswith("basic "):
            candidates.extend(_basic_candidates(auth))
        else:
            # raw credential without a scheme: offer it verbatim
            raw = auth.strip()
            if raw:
                candidates.append(raw)

    for name in _API_KEY_HEADERS:
        value = _header_value(headers, name)
        if value:
            value = str(value).strip()
            if value:
                candidates.append(value)

    if query_string:
        if isinstance(query_string, (bytes, bytearray)):
            query_string = bytes(query_string).decode("latin-1")
        try:
            params = parse_qsl(query_string, keep_blank_values=False)
        except ValueError:  # pragma: no cover - parse_qsl is total
            params = []
        for name, value in params:
            if name.lower() in _KEY_QUERY_PARAMS and value:
                candidates.append(value)

    out: list[str] = []
    seen = set()
    for token in candidates:
        if token and token not in seen:
            seen.add(token)
            out.append(token)
            if len(out) >= MAX_CANDIDATE_TOKENS:
                break
    return out


def count_authorization_headers(scope_headers: list[tuple[bytes, bytes]]) -> int:
    """Number of Authorization headers in a raw ASGI header list.

    ASGI header names are always lowercase bytes. A request carrying MORE
    THAN ONE Authorization header is ambiguous (request-smuggling
    vector): proxies and stacks disagree on which value wins. UAEG rejects
    the request outright instead of silently picking a winner (B, audit
    2026-12-13).
    """
    return sum(1 for name, _ in scope_headers if name == b"authorization")


def resolve_key(token: str | None, store: Store) -> dict[str, Any] | None:
    """Return the active key record for a bearer token, else None."""
    if not token:
        return None
    return store.find_active_key_by_verifier(security.verifier(token))


class BearerAuthMiddleware:
    """ASGI middleware: require a valid agent key on the MCP route."""

    def __init__(self, app, store: Store, protected_path: str = "/mcp"):
        self.app = app
        self.store = store
        self.protected_path = protected_path

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path != self.protected_path:
            await self.app(scope, receive, send)
            return

        raw_headers = list(scope.get("headers", []))

        # Duplicate Authorization headers are ambiguous (request smuggling):
        # different stacks pick different values. Reject the request instead
        # of silently collapsing the duplicates (fail closed).
        if count_authorization_headers(raw_headers) > 1:
            log.warning(
                "rejected MCP request with %d Authorization headers (ambiguous)",
                count_authorization_headers(raw_headers),
            )
            await _send_json(
                send,
                400,
                {
                    "jsonrpc": "2.0",
                    "error": {
                        "code": -32600,
                        "message": "Bad Request: multiple Authorization headers",
                    },
                    "id": None,
                },
            )
            return

        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in raw_headers
        }
        query = scope.get("query_string", b"")
        if isinstance(query, (bytes, bytearray)):
            query = bytes(query).decode("latin-1")
        candidates = candidate_tokens(headers, query)

        key = None
        stage = "lookup"
        store_failed = False
        try:
            for token in candidates:
                key = resolve_key(token, self.store)
                if key is not None:
                    stage = "last_used"
                    self.store.touch_key_last_used(key["key_id"])
                    break
        except Exception:  # noqa: BLE001 - B (audit 2026-12-13): a database
            # failure during authentication must DENY, never crash the
            # listener or fall back to an unauthenticated pass.
            # Keep the public denial uniform. Avoid logging exception text,
            # SQL, credential material or a misleading invalid-key warning.
            store_failed = True
            log.error("MCP authentication store failure (stage=%s)", stage)
            key = None
        if key is None:
            reason = "missing" if not candidates else "invalid or revoked"
            await _send_json(
                send,
                401,
                {
                    "jsonrpc": "2.0",
                    "error": {"code": -32001, "message": f"Unauthorized: {reason} bearer token"},
                    "id": None,
                },
                extra_headers=[(b"www-authenticate", b'Bearer error="invalid_token"')],
            )
            if candidates and not store_failed:
                # Diagnostic only. Never gate verification on token shape.
                generated_format = any(
                    re.fullmatch(re.escape(security.SECRET_PREFIX) + r"[A-Za-z0-9_-]{43}", value)
                    for value in candidates
                )
                log.warning(
                    "rejected MCP request with %s bearer token (generated_format=%s)",
                    reason, generated_format,
                )
            return

        await self.app(scope, receive, send)


async def _send_json(send, status: int, payload: dict, extra_headers=None) -> None:
    import json as _json

    body = _json.dumps(payload).encode("utf-8")
    headers = [(b"content-type", b"application/json")]
    if extra_headers:
        headers.extend(extra_headers)
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": headers,
        }
    )
    await send({"type": "http.response.body", "body": body})


def request_key(ctx, store: Store) -> dict[str, Any] | None:
    """Best-effort identity resolution from inside a tool call.

    Prefers the live HTTP request (fresh per call) using the SAME
    credential-resolution contract as the middleware (K-1: every accepted
    presentation must resolve identity, not just ``Authorization: Bearer``
    - otherwise a client that authenticated via ``X-API-Key`` would pass
    the middleware yet be denied inside every tool). Falls back to None
    when no request context is available (e.g. direct programmatic
    invocation).
    """
    try:
        request = getattr(ctx, "request_context", None)
        request = getattr(request, "request", None) if request else None
        if request is not None:
            headers = getattr(request, "headers", None)
            query = None
            url = getattr(request, "url", None)
            if url is not None:
                query = getattr(url, "query", None)
            for token in candidate_tokens(headers, query):
                key = resolve_key(token, store)
                if key is not None:
                    return key
    except Exception:  # noqa: BLE001 - identity is best-effort
        log.debug("request_key fallback failed", exc_info=True)
    return None
