"""Key-acceptance regression suite (finding K-1, fixed 2026-12-16).

Before K-1 a valid, active agent key was accepted in exactly ONE wire
presentation: the literal ``Authorization: Bearer <token>`` header. The
same key presented the way real hosted MCP clients actually send
credentials was rejected with 401 ("missing bearer token") even though
the key, endpoint, TLS and service were all correct - which is precisely
the operator-reported symptom: "the generated key is not accepted when
accessing MCP, everything is correct".

Accepted presentations after the fix (all resolve through the SAME
SHA-256 verifier lookup; no DB change, no secret-scheme change, so
already-issued keys work immediately and new keys are exactly as safe):

- ``Authorization: Bearer <key>`` (canonical; any scheme case),
- ``Authorization: Bearer Bearer <key>`` (doubled scheme words),
- ``Authorization: <key>`` (raw, scheme-less),
- ``X-API-Key: <key>`` / ``API-Key: <key>``,
- ``Authorization: Basic base64(<key>:<pw>)`` (username or password
  component - also what ``https://<key>@host/mcp`` URL userinfo becomes),
- query parameters ``?key=`` / ``?api_key=`` / ``?apikey=`` / ``?token=``.

Security properties that must NOT regress (locked here):
- duplicate Authorization headers are still rejected 400 (audit B),
- a database failure during resolution still DENIES (401, fail closed),
- a wrong value in any presentation is still 401,
- the tool-time ``request_key()`` identity resolves identically (a
  client that authenticated via ``X-API-Key`` must not be denied inside
  every tool call).
"""

from __future__ import annotations

import base64
import json

import pytest

from conftest import Server, make_key, write_test_config

MCP_HEADERS_BASE = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}

INIT = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "k1-suite", "version": "0"},
    },
}


# ----------------------------------------------------------------------
# candidate_tokens: presentation resolution contract
# ----------------------------------------------------------------------
def test_k1_bearer_canonical_still_first_class():
    from uaeg.auth import candidate_tokens

    out = candidate_tokens({"authorization": "Bearer uaeg_k1"})
    assert out == ["uaeg_k1"]


def test_k1_doubled_bearer_scheme_words_stripped():
    from uaeg.auth import extract_bearer_token

    assert extract_bearer_token(
        {"authorization": "Bearer Bearer uaeg_k1"}) == "uaeg_k1"
    assert extract_bearer_token(
        {"authorization": "BEARER bearer Bearer uaeg_k1"}) == "uaeg_k1"
    # a plain value is untouched (multi-word tokens still parse verbatim)
    assert extract_bearer_token({"authorization": "Bearer a b"}) == "a b"


@pytest.mark.parametrize(
    "headers,expected_first",
    [
        ({"authorization": "uaeg_k1"}, "uaeg_k1"),                       # raw
        ({"authorization": "Bearer Bearer uaeg_k1"}, "uaeg_k1"),        # doubled
        ({"x-api-key": "uaeg_k1"}, "uaeg_k1"),                          # X-API-Key
        ({"api-key": "uaeg_k1"}, "uaeg_k1"),                            # API-Key
        ({"X-API-Key": "uaeg_k1"}, "uaeg_k1"),                          # mixed case
    ],
)
def test_k1_header_presentations_resolve(headers, expected_first):
    from uaeg.auth import candidate_tokens

    assert candidate_tokens(headers)[0] == expected_first


def test_k1_basic_username_and_password_both_candidates():
    from uaeg.auth import candidate_tokens

    b64 = base64.b64encode(b"uaeg_k1:").decode()
    out = candidate_tokens({"authorization": f"Basic {b64}"})
    assert out == ["uaeg_k1"]

    b64_pw = base64.b64encode(b"agent:uaeg_k1").decode()
    out = candidate_tokens({"authorization": f"Basic {b64_pw}"})
    assert out == ["agent", "uaeg_k1"]


def test_k1_basic_without_colon_is_username():
    from uaeg.auth import candidate_tokens

    b64 = base64.b64encode(b"uaeg_k1").decode()
    assert candidate_tokens({"authorization": f"Basic {b64}"}) == ["uaeg_k1"]


def test_k1_malformed_basic_yields_no_candidates():
    from uaeg.auth import candidate_tokens

    assert candidate_tokens({"authorization": "Basic !!!not-base64!!!"}) == []


def test_k1_query_params_accepted_in_priority_order():
    from uaeg.auth import candidate_tokens

    out = candidate_tokens(None, "key=uaeg_k1")
    assert out == ["uaeg_k1"]
    out = candidate_tokens(None, "api_key=uaeg_k1&apikey=uaeg_k2")
    assert out == ["uaeg_k1", "uaeg_k2"]
    out = candidate_tokens(None, "token=uaeg_k1")
    assert out == ["uaeg_k1"]
    # unrelated params are ignored
    assert candidate_tokens(None, "session=abc&foo=bar") == []


def test_k1_query_bytes_and_percent_encoding():
    from uaeg.auth import candidate_tokens

    out = candidate_tokens(None, b"key=uaeg_k1")
    assert out == ["uaeg_k1"]
    out = candidate_tokens(None, "key=uaeg%5Fk1")
    assert out == ["uaeg_k1"]


def test_k1_authorization_beats_other_locations():
    from uaeg.auth import candidate_tokens

    headers = {
        "authorization": "Bearer uaeg_primary",
        "x-api-key": "uaeg_secondary",
    }
    assert candidate_tokens(headers, "key=uaeg_tertiary") == [
        "uaeg_primary", "uaeg_secondary", "uaeg_tertiary",
    ]


def test_k1_no_credentials_no_candidates():
    from uaeg.auth import candidate_tokens

    assert candidate_tokens({}, "") == []
    assert candidate_tokens(None, None) == []
    assert candidate_tokens({}, "unrelated=1") == []


def test_k1_duplicates_removed_order_preserved():
    from uaeg.auth import candidate_tokens

    headers = {"authorization": "Bearer uaeg_k1", "x-api-key": "uaeg_k1"}
    assert candidate_tokens(headers, "key=uaeg_k1") == ["uaeg_k1"]


# ----------------------------------------------------------------------
# middleware: end-to-end acceptance + preserved security semantics
# ----------------------------------------------------------------------
def _middleware_store(env):
    from uaeg.db import Store

    return Store(env["data"] / "uaeg.db")


async def _run_auth(app, scope):
    sent: list[dict] = []

    async def send(event):
        sent.append(event)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    await app(scope, receive, send)
    return sent


async def _inner_recorder():
    calls: list[dict] = []

    async def inner(scope, receive, send):
        calls.append(scope)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    return inner, calls


@pytest.mark.parametrize(
    "raw_headers,query",
    [
        ([("authorization", "Bearer {secret}")], ""),              # canonical
        ([("authorization", "Bearer Bearer {secret}")], ""),     # doubled
        ([("authorization", "{secret}")], ""),                    # raw
        ([("x-api-key", "{secret}")], ""),                        # X-API-Key
        ([("api-key", "{secret}")], ""),                          # API-Key
        ([("authorization", "Basic {b64}")], ""),                  # Basic username
        ([], "key={secret}"),                                        # ?key=
        ([], "api_key={secret}"),                                    # ?api_key=
        ([], "token={secret}"),                                      # ?token=
    ],
)
async def test_k1_middleware_accepts_all_presentations(
    env, raw_headers, query
):
    from uaeg.auth import BearerAuthMiddleware

    key_id, secret = make_key(env, "K1Agent")
    b64 = base64.b64encode(f"{secret}:".encode()).decode()
    headers = [
        (name.encode("latin-1"), value.format(secret=secret, b64=b64).encode("latin-1"))
        for name, value in raw_headers
    ]
    query = query.format(secret=secret).encode("latin-1")

    store = _middleware_store(env)
    inner, calls = await _inner_recorder()
    app = BearerAuthMiddleware(inner, store)
    try:
        sent = await _run_auth(
            app,
            {
                "type": "http", "path": "/mcp", "method": "POST",
                "headers": headers, "query_string": query,
            },
        )
        assert sent[0]["status"] == 200, (
            f"valid key in presentation {headers or query} was rejected: "
            f"{sent[0].get('status')}"
        )
        assert calls, "the protected app must see the request"
        # LAST USED advances for the authenticated key
        row = store.get_key(key_id)
        assert row["last_used_at"] is not None
    finally:
        store.close()


async def test_k1_middleware_rejects_wrong_value_in_any_presentation(env):
    from uaeg.auth import BearerAuthMiddleware

    make_key(env, "K1Agent")
    for headers, query in (
        ([(b"authorization", b"Bearer uaeg_bogus")], b""),
        ([(b"x-api-key", b"uaeg_bogus")], b""),
        ([(b"authorization", b"Basic ")], b""),
        ([], b"key=uaeg_bogus"),
    ):
        if headers == [(b"authorization", b"Basic ")]:
            b64 = base64.b64encode(b"uaeg_bogus:").decode()
            headers = [(b"authorization", f"Basic {b64}".encode())]
        store = _middleware_store(env)
        inner, calls = await _inner_recorder()
        app = BearerAuthMiddleware(inner, store)
        try:
            sent = await _run_auth(
                app,
                {
                    "type": "http", "path": "/mcp", "method": "POST",
                    "headers": headers, "query_string": query,
                },
            )
            assert sent[0]["status"] == 401, headers or query
            assert not calls
            body = sent[1].get("body", b"").decode()
            assert "invalid or revoked" in body
        finally:
            store.close()


async def test_k1_middleware_duplicate_authorization_still_400(env):
    """Audit B semantics are untouched by K-1: two Authorization headers
    are rejected before any parsing, whatever the presentation."""
    from uaeg.auth import BearerAuthMiddleware

    make_key(env, "K1Agent")
    store = _middleware_store(env)
    inner, calls = await _inner_recorder()
    app = BearerAuthMiddleware(inner, store)
    try:
        sent = await _run_auth(
            app,
            {
                "type": "http", "path": "/mcp", "method": "POST",
                "headers": [
                    (b"authorization", b"Bearer uaeg_one"),
                    (b"authorization", b"Bearer uaeg_two"),
                ],
                "query_string": b"",
            },
        )
        assert sent[0]["status"] == 400
        assert not calls
    finally:
        store.close()


async def test_k1_middleware_db_failure_fails_closed_on_alt_presentation(env, caplog):
    """The fail-closed contract (audit B) covers the new presentations too."""
    from unittest.mock import patch

    from uaeg.auth import BearerAuthMiddleware

    make_key(env, "K1Agent")
    store = _middleware_store(env)
    inner, calls = await _inner_recorder()
    app = BearerAuthMiddleware(inner, store)
    try:
        with patch.object(
            store,
            "find_active_key_by_verifier",
            side_effect=RuntimeError("simulated database corruption"),
        ):
            sent = await _run_auth(
                app,
                {
                    "type": "http", "path": "/mcp", "method": "POST",
                    "headers": [(b"x-api-key", b"uaeg_anything")],
                    "query_string": b"",
                },
            )
        assert sent[0]["status"] == 401
        assert "stage=lookup" in caplog.text
        assert "invalid or revoked" not in caplog.text
        assert "simulated database corruption" not in caplog.text
        assert not calls
    finally:
        store.close()


async def test_k1_middleware_unauthenticated_still_missing(env):
    from uaeg.auth import BearerAuthMiddleware

    store = _middleware_store(env)
    inner, calls = await _inner_recorder()
    app = BearerAuthMiddleware(inner, store)
    try:
        sent = await _run_auth(
            app,
            {
                "type": "http", "path": "/mcp", "method": "POST",
                "headers": [], "query_string": b"",
            },
        )
        assert sent[0]["status"] == 401
        body = sent[1].get("body", b"").decode()
        assert "missing" in body
        assert not calls
    finally:
        store.close()


# ----------------------------------------------------------------------
# tool-time identity: request_key must resolve the same presentations
# ----------------------------------------------------------------------
class _FakeRequest:
    def __init__(self, headers: dict, query: str = ""):
        self.headers = headers
        self.url = type("U", (), {"query": query})()


class _FakeRequestContext:
    def __init__(self, request):
        self.request = request


class _FakeCtx:
    def __init__(self, request):
        self.request_context = _FakeRequestContext(request)


def test_k1_request_key_resolves_api_key_presentation(env):
    from uaeg.auth import request_key
    from uaeg.db import Store

    key_id, secret = make_key(env, "K1ToolAgent")
    store = Store(env["data"] / "uaeg.db")
    try:
        ctx = _FakeCtx(_FakeRequest({"x-api-key": secret}))
        key = request_key(ctx, store)
        assert key is not None and key["key_id"] == key_id

        ctx = _FakeCtx(_FakeRequest({}, query=f"key={secret}"))
        key = request_key(ctx, store)
        assert key is not None and key["key_id"] == key_id
    finally:
        store.close()


def test_k1_request_key_none_when_unresolvable(env):
    from uaeg.auth import request_key
    from uaeg.db import Store

    make_key(env, "K1ToolAgent")
    store = Store(env["data"] / "uaeg.db")
    try:
        ctx = _FakeCtx(_FakeRequest({"x-api-key": "uaeg_bogus"}))
        assert request_key(ctx, store) is None
    finally:
        store.close()


# ----------------------------------------------------------------------
# e2e: the operator-reported scenario, end to end against a live server
# ----------------------------------------------------------------------
@pytest.fixture()
def server(env):
    cfg = write_test_config(env)
    mcp_port = json.loads(cfg.read_text())["mcp"]["port"]
    dash_port = json.loads(cfg.read_text())["dashboard"]["port"]
    srv = Server(env, mcp_port, dash_port)
    srv.start()
    yield srv
    srv.stop()


async def test_k1_e2e_cli_generated_key_accepted_in_all_presentations(
    server, env
):
    """The reported bug, verbatim: ``uaeg generate`` produces the key; the
    hosted agent platform presents it in a standard credential form; MCP
    access must succeed."""
    import os
    import ssl
    import subprocess
    import sys

    import httpx

    proc = subprocess.run(
        [sys.executable, "-m", "uaeg", "generate", "--name", "ReportedAgent"],
        capture_output=True, text=True, timeout=120, env={**os.environ},
    )
    secret = next(
        (l.strip() for l in proc.stdout.splitlines()
         if l.strip().startswith("uaeg_")), "")
    assert secret, proc.stdout + proc.stderr

    ctx = ssl._create_unverified_context()
    url = f"https://127.0.0.1:{server.mcp_port}/mcp"
    b64 = base64.b64encode(f"{secret}:".encode()).decode()
    presentations = {
        "canonical bearer": {**MCP_HEADERS_BASE,
                              "Authorization": f"Bearer {secret}"},
        "doubled bearer": {**MCP_HEADERS_BASE,
                            "Authorization": f"Bearer Bearer {secret}"},
        "raw authorization": {**MCP_HEADERS_BASE,
                              "Authorization": secret},
        "x-api-key": {**MCP_HEADERS_BASE, "X-API-Key": secret},
        "basic username": {**MCP_HEADERS_BASE,
                            "Authorization": f"Basic {b64}"},
    }
    async with httpx.AsyncClient(verify=ctx, timeout=10) as client:
        for label, headers in presentations.items():
            resp = await client.post(url, json=INIT, headers=headers)
            assert resp.status_code == 200, (
                f"{label}: valid generated key rejected "
                f"(HTTP {resp.status_code}: {resp.text[:200]})"
            )
        for query_label, query in (
            ("?key=", f"?key={secret}"),
            ("?api_key=", f"?api_key={secret}"),
            ("?token=", f"?token={secret}"),
        ):
            resp = await client.post(url + query, json=INIT,
                                     headers=MCP_HEADERS_BASE)
            assert resp.status_code == 200, (
                f"{query_label}: valid generated key rejected "
                f"(HTTP {resp.status_code}: {resp.text[:200]})"
            )


async def test_k1_e2e_sdk_style_session_flow_via_x_api_key(server, env):
    """A full MCP session (initialize + tool call) authenticating with the
    X-API-Key presentation: the tool-time identity must also resolve."""
    import ssl

    import httpx

    key_id, secret = make_key(env, "XKeySession")
    ctx = ssl._create_unverified_context()
    url = f"https://127.0.0.1:{server.mcp_port}/mcp"
    headers = {**MCP_HEADERS_BASE, "X-API-Key": secret}
    async with httpx.AsyncClient(verify=ctx, timeout=30) as client:
        resp = await client.post(url, json=INIT, headers=headers)
        assert resp.status_code == 200, resp.text[:200]
        session_id = resp.headers.get("mcp-session-id")

        tools = {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "server_info", "arguments": {}},
        }
        h = dict(headers)
        if session_id:
            h["Mcp-Session-Id"] = session_id
        resp = await client.post(url, json=tools, headers=h)
        assert resp.status_code == 200, resp.text[:200]
        body = resp.json()
        assert "error" not in body, body
        # the tool resolved the calling key from the X-API-Key request
        text = body["result"]["content"][0]["text"]
        assert key_id in text, text


async def test_mcp_last_used_failure_denies_then_recovers(env, caplog):
    """An unavailable audit write must not escape ASGI or leave a writer lock."""
    import sqlite3

    from uaeg.auth import BearerAuthMiddleware

    key_id, secret = make_key(env, "UsageWrite")
    store = _middleware_store(env)
    inner, calls = await _inner_recorder()
    app = BearerAuthMiddleware(inner, store)
    scope = {
        "type": "http", "path": "/mcp", "method": "POST",
        "headers": [(b"authorization", f"Bearer {secret}".encode())],
    }
    other = sqlite3.connect(env["data"] / "uaeg.db", timeout=0.2)
    try:
        other.execute(
            "CREATE TRIGGER reject_usage BEFORE UPDATE OF last_used_at ON keys "
            "BEGIN SELECT RAISE(ABORT, 'private storage detail'); END"
        )
        sent = await _run_auth(app, scope)
        assert sent[0]["status"] == 401
        assert not calls
        assert store.get_key(key_id)["last_used_at"] is None
        assert "last_used" in caplog.text
        for sensitive in (secret, "private storage detail"):
            assert sensitive not in caplog.text
            assert sensitive.encode() not in sent[1]["body"]
        other.execute("DROP TRIGGER reject_usage")
        retry = await _run_auth(app, scope)
        assert retry[0]["status"] == 200
        assert len(calls) == 1
        assert store.get_key(key_id)["last_used_at"] is not None
    finally:
        other.close()
        store.close()


async def test_rejected_key_diagnostics_are_local_only(env, caplog):
    from uaeg import security
    from uaeg.auth import BearerAuthMiddleware

    make_key(env, "Diagnostic")
    store = _middleware_store(env)
    inner, calls = await _inner_recorder()
    app = BearerAuthMiddleware(inner, store)
    try:
        responses = []
        for candidate, expected in ((security.generate_secret(), True), ("placeholder", False)):
            caplog.clear()
            sent = await _run_auth(app, {
                "type": "http", "path": "/mcp", "method": "POST",
                "headers": [(b"authorization", f"Bearer {candidate}".encode())],
            })
            assert sent[0]["status"] == 401
            assert f"generated_format={expected}" in caplog.text
            assert candidate not in caplog.text
            assert b"generated_format" not in sent[1]["body"]
            responses.append(sent)
        assert responses[0] == responses[1]
        assert not calls
    finally:
        store.close()
