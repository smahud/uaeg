"""Enterprise re-audit security regression suite (2026-12-13, round 2).

Closes the security test-coverage gaps from the enterprise re-audit plus
regression tests for the round-2 fixes:

- AUTH-1: a database failure during bearer authentication must FAIL CLOSED
  (401), never 500/pass-through (auth.py:112-118 previously untested).
- AUTH-2: Bearer parsing edge cases (empty token, wrong scheme, tab
  separator, whitespace-only, case-insensitive scheme).
- HDR-1 (fix P2-1): every dashboard response carries nosniff, frame-deny
  (X-Frame-Options + CSP frame-ancestors), Referrer-Policy and
  Cache-Control: no-store - including the secret-bearing /api/whoami and
  key-create responses.
- XKEY-1 (fix P3-4): cross-key access errors are indistinguishable from
  unknown-id errors (no existence oracle).
"""

from __future__ import annotations

import httpx
import pytest

from conftest import write_test_config
from uaeg import dashauth
from uaeg.auth import extract_bearer_token
from uaeg.config import Config
from uaeg.dashboard import build_dashboard_asgi_app
from uaeg.db import Store
from uaeg.runtime import Runtime

PASSWORD = "correct-horse-battery-staple"


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------
def _set_password(env, password: str = PASSWORD):
    record = dashauth.hash_password(password)
    dashauth.save_password(record)
    return record


async def _client(app, base_url="http://testserver"):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=base_url
    )


async def _login(client, password: str = PASSWORD):
    return await client.post(
        "/login", json={"password": password}, headers={"Origin": "http://testserver"}
    )


@pytest.fixture()
def auth_app(env):
    _set_password(env)
    write_test_config(env)
    config = Config.load(env["config"])
    store = Store(env["data"] / "uaeg.db")
    runtime = Runtime(config, store)
    app = build_dashboard_asgi_app(runtime)
    try:
        yield {"app": app, "runtime": runtime, "store": store, "env": env}
    finally:
        store.close()


# ----------------------------------------------------------------------
# AUTH-1: DB failure during bearer auth fails CLOSED
# ----------------------------------------------------------------------
async def test_bearer_auth_db_failure_fails_closed_with_401(env):
    """The single most important missing negative test (enterprise re-audit
    gap 1): if the key lookup raises, the request must be REJECTED (401),
    never allowed through or turned into a 500."""
    from uaeg.auth import BearerAuthMiddleware

    calls: list[dict] = []

    async def inner(scope, receive, send):
        calls.append(scope)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict] = []

    async def send(event):
        sent.append(event)

    write_test_config(env)
    from unittest.mock import patch

    store = Store(env["data"] / "uaeg.db")
    try:
        app = BearerAuthMiddleware(inner, store)
        with patch.object(
            store,
            "find_active_key_by_verifier",
            side_effect=RuntimeError("simulated database corruption"),
        ):
            await app(
                {
                    "type": "http", "path": "/mcp", "method": "POST",
                    "headers": [(b"authorization", b"Bearer uaeg_somekey")],
                },
                receive, send,
            )
        assert sent[0]["status"] == 401, (
            "authentication must FAIL CLOSED on a database error, "
            f"got {sent[0]['status']}"
        )
        body = sent[1].get("body", b"").decode()
        assert "simulated database corruption" not in body
        assert calls == [], "the protected app must never see the request"
    finally:
        store.close()


# ----------------------------------------------------------------------
# AUTH-2: Bearer parsing edge cases
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Bearer abc", "abc"),                 # canonical
        ("bearer abc", "abc"),                 # case-insensitive scheme
        ("BEARER abc", "abc"),
        ("Bearer   abc  ", "abc"),             # inner/trailing whitespace stripped
        ("Bearer ", None),                     # empty token
        ("Bearer", None),                      # no token at all
        ("", None),                            # empty header
        ("  Bearer abc", None),                # leading whitespace -> rejected
                                               # (invalid per HTTP grammar)
        ("Basic dXNlcjpwYXNz", None),          # wrong scheme
        ("Bearer\tabc", None),                 # tab is NOT a separator
        ("Bearer a b", "a b"),                 # multi-token passes parsing but
                                               # fails the verifier lookup
    ],
)
def test_extract_bearer_token_edge_cases(raw, expected):
    assert extract_bearer_token({"authorization": raw}) == expected
    # starlette-style case-insensitive lookup also works
    assert extract_bearer_token({"Authorization": raw}) == expected


# ----------------------------------------------------------------------
# HDR-1: dashboard security headers (fix P2-1)
# ----------------------------------------------------------------------
async def test_dashboard_login_page_carries_security_headers(env):
    _set_password(env)
    write_test_config(env)
    config = Config.load(env["config"])
    store = Store(env["data"] / "uaeg.db")
    runtime = Runtime(config, store)
    app = build_dashboard_asgi_app(runtime)
    try:
        async with await _client(app) as client:
            resp = await client.get("/login")
            assert resp.status_code == 200
            assert resp.headers["x-content-type-options"] == "nosniff"
            assert resp.headers["x-frame-options"] == "DENY"
            assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]
            assert resp.headers["referrer-policy"] == "no-referrer"
            assert "no-store" in resp.headers.get("cache-control", "")
    finally:
        store.close()


async def test_dashboard_api_responses_are_never_cacheable(env):
    """/api/whoami carries the session CSRF token; key-create carries the
    raw secret - neither may ever be cacheable."""
    _set_password(env)
    write_test_config(env)
    config = Config.load(env["config"])
    store = Store(env["data"] / "uaeg.db")
    runtime = Runtime(config, store)
    app = build_dashboard_asgi_app(runtime)
    try:
        async with await _client(app) as client:
            login = await _login(client)
            assert login.status_code == 200, login.text
            resp = await client.get("/api/whoami")
            assert resp.status_code == 200
            assert "no-store" in resp.headers.get("cache-control", ""), (
                "whoami returns the CSRF token and must never be cacheable"
            )
            assert resp.headers["x-content-type-options"] == "nosniff"

            # key creation response embeds the raw secret
            resp = await client.post(
                "/api/keys",
                headers={"Origin": "http://testserver", "X-CSRF-Token": resp.json()["csrf_token"]},
                json={"name": "header-test"},
            )
            assert resp.status_code in (200, 201), resp.text
            assert "no-store" in resp.headers.get("cache-control", ""), (
                "key-create returns the raw secret and must never be cacheable"
            )
    finally:
        store.close()


async def test_dashboard_unauthorized_responses_carry_security_headers(env):
    _set_password(env)
    write_test_config(env)
    config = Config.load(env["config"])
    store = Store(env["data"] / "uaeg.db")
    runtime = Runtime(config, store)
    app = build_dashboard_asgi_app(runtime)
    try:
        async with await _client(app) as client:
            resp = await client.get("/api/whoami")  # no session cookie
            assert resp.status_code in (303, 401)
            assert resp.headers["x-frame-options"] == "DENY"
            assert resp.headers["x-content-type-options"] == "nosniff"
    finally:
        store.close()


# ----------------------------------------------------------------------
# XKEY-1: no cross-key existence oracle (fix P3-4)
# ----------------------------------------------------------------------
async def test_cross_key_job_error_matches_unknown_job_error(env):
    from uaeg.executor.jobs import JobError, JobManager

    write_test_config(env)
    store = Store(env["data"] / "uaeg.db")
    try:
        mgr = JobManager(store)
        # a real job owned by key A
        job_a = mgr.spawn("sleep 5", key_id="key-a", key_name="A")
        with pytest.raises(JobError) as foreign:
            mgr._gate(job_a["job_id"], owner_key_id="key-b")
        with pytest.raises(JobError) as unknown:
            mgr._gate("job-does-not-exist-9999", owner_key_id="key-b")
        # the MESSAGE TEMPLATE must be identical (only the echoed id differs);
        # a probing key must not learn whether the job exists
        assert str(foreign.value).startswith("unknown job_id:"), str(foreign.value)
        assert str(unknown.value).startswith("unknown job_id:"), str(unknown.value)
        assert "belongs to a different" not in str(foreign.value)
        await mgr.cancel(job_a["job_id"])
    finally:
        store.close()


async def test_cross_key_session_error_matches_unknown_session_error(env):
    from uaeg.executor.pty import SessionManager, SessionError

    write_test_config(env)
    store = Store(env["data"] / "uaeg.db")
    try:
        mgr = SessionManager(store)
        info_a = mgr.open(command="sleep 5", key_id="key-a", key_name="A")
        sid = info_a["session_id"]
        with pytest.raises(SessionError) as foreign:
            mgr.get(sid, owner_key_id="key-b")
        with pytest.raises(SessionError) as unknown:
            mgr.get("sess-does-not-exist-9999", owner_key_id="key-b")
        # identical MESSAGE TEMPLATE (only the echoed id differs)
        assert str(foreign.value).startswith("unknown or expired session_id:"), str(foreign.value)
        assert str(unknown.value).startswith("unknown or expired session_id:"), str(unknown.value)
        assert "belongs to a different" not in str(foreign.value)
        await mgr.close(sid)
    finally:
        store.close()
