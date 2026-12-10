"""a48, task 06aca122 (D06 + D07): the /mcp mount as it runs in production.

D06 — a failed MCP sign-in leaves a trace: one auth_events row per attempt
(event_type mcp_request, outcome failure, source mcp, client IP, reason).
Before a48 the tool-level auth raised McpAuthError before anything was
written, and the 401 challenge for a missing bearer wrote nothing either.

D07 — the mount is rate-limited per client IP: past the limit the request is
answered 429 before the challenge or any token lookup, and one rate_limit_hit
is logged per window, not one per blocked request.

The app under test is built by ocellio.mcp.guard.wrap_mcp_app, the same
composition api._lifespan mounts at /mcp.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from httpx import ASGITransport
from mcp.server.transport_security import TransportSecuritySettings

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.rate_limit import InProcessRateLimiter, ReportThrottle
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token, create_user
from ocellio.embed.client import StubEmbedder
from ocellio.mcp import guard
from ocellio.mcp.server import create_mcp_server
from test_write_tools import _mcp_call, _result_is_error, run_lifespan

CLIENT_IP = "203.0.113.7"
CF_EDGE = "162.158.0.10"   # inside Cloudflare's 162.158.0.0/15 (client_ip)


def _guarded_app(pool):
    server = create_mcp_server(
        pool, StubEmbedder(),
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    return guard.wrap_mcp_app(server.streamable_http_app(), pool)


def _client(app) -> httpx.AsyncClient:
    # The peer is a Cloudflare edge, so CF-Connecting-IP names the client.
    return httpx.AsyncClient(transport=ASGITransport(app=app, client=(CF_EDGE, 443)),
                             base_url="http://testserver",
                             headers={"CF-Connecting-IP": CLIENT_IP})


async def _events(pool, event_type: str) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT user_id, actor, ip, source, outcome, detail FROM auth_events "
            "WHERE event_type = $1 ORDER BY seq", event_type)
    return [{**dict(r), "ip": str(r["ip"]) if r["ip"] else None,
             "detail": json.loads(r["detail"])} for r in rows]


async def _expired_token(pool) -> str:
    plaintext = generate_personal_token()
    async with pool.acquire() as conn:
        user = await create_user(conn, name="Expired Bot", is_admin=False,
                                 email="expired-bot@x.test")
        await create_personal_token(
            conn, user_id=user["id"], token_hash=hash_token(plaintext),
            scope=Scope(permission="write", contexts=["dev"]), label="bot",
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    return plaintext


@pytest.mark.asyncio
async def test_three_failed_sign_ins_leave_three_events(pool):
    """AK 1: without a token, with an unknown token, with an expired token."""
    expired = await _expired_token(pool)
    app = _guarded_app(pool)
    async with run_lifespan(app):
        async with _client(app) as c:
            r = await c.post("/", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            assert r.status_code == 401  # RFC 9728 challenge, unchanged
            assert _result_is_error(await _mcp_call(c, "pt_" + "Z" * 32, "ping", {}))
            assert _result_is_error(await _mcp_call(c, expired, "ping", {}))
    failures = [e for e in await _events(pool, "mcp_request") if e["outcome"] == "failure"]
    assert [e["detail"]["reason"] for e in failures] == [
        "missing_bearer", "invalid_or_expired_token", "invalid_or_expired_token"]
    for e in failures:
        assert e["source"] == "mcp"
        assert e["ip"] == CLIENT_IP
        assert e["actor"] == "public" and e["user_id"] is None


@pytest.mark.asyncio
async def test_valid_token_leaves_no_failure(pool):
    token = generate_personal_token()
    await ensure_admin(pool, hash_token(token))
    app = _guarded_app(pool)
    async with run_lifespan(app):
        async with _client(app) as c:
            assert not _result_is_error(await _mcp_call(c, token, "ping", {}))
    events = await _events(pool, "mcp_request")
    assert events and all(e["outcome"] == "success" for e in events)


@pytest.fixture
def small_mcp_limit(monkeypatch):
    monkeypatch.setattr(guard, "_MCP_LIMIT",
                        InProcessRateLimiter(3, 60, count_blocked=False))
    monkeypatch.setattr(guard, "_MCP_REPORT", ReportThrottle(60))


@pytest.mark.asyncio
async def test_mount_is_rate_limited_per_ip(pool, small_mcp_limit):
    """AK 2: the fourth request inside the window is a 429 — before the
    challenge, so it does not add a missing_bearer event either."""
    app = _guarded_app(pool)
    async with run_lifespan(app):
        async with _client(app) as c:
            statuses = [(await c.post("/", json={})).status_code for _ in range(6)]
            other = await c.post("/", json={}, headers={"CF-Connecting-IP": "198.51.100.9"})
    assert statuses == [401, 401, 401, 429, 429, 429]
    assert other.status_code == 401  # another client keeps its own budget
    limited = await _events(pool, "rate_limit_hit")
    assert len(limited) == 1  # one row per window, not one per blocked request
    assert limited[0]["ip"] == CLIENT_IP
    assert limited[0]["source"] == "mcp" and limited[0]["outcome"] == "failure"
    assert limited[0]["detail"] == {"endpoint": "mcp", "bucket": "anon"}
    missing = [e for e in await _events(pool, "mcp_request")
               if e["detail"].get("reason") == "missing_bearer"]
    assert len(missing) == 4  # three for the first client, one for the other


@pytest.mark.asyncio
async def test_rate_limit_answer_is_json_with_retry_after(pool, small_mcp_limit):
    app = _guarded_app(pool)
    async with run_lifespan(app):
        async with _client(app) as c:
            for _ in range(3):
                await c.post("/", json={})
            r = await c.post("/", json={})
    assert r.status_code == 429
    assert r.headers["retry-after"] == "60"
    assert r.json() == {"error": "rate_limited",
                        "error_description": "Too many requests"}


@pytest.mark.asyncio
async def test_token_less_flood_does_not_block_a_valid_token(pool, small_mcp_limit):
    """Pre-merge review a48: claude.ai connectors arrive via shared proxy IPs.
    Strangers' token-less requests fill only the anon bucket of that IP; a
    valid token from the same IP keeps working."""
    token = generate_personal_token()
    await ensure_admin(pool, hash_token(token))
    app = _guarded_app(pool)
    async with run_lifespan(app):
        async with _client(app) as c:
            statuses = [(await c.post("/", json={})).status_code for _ in range(4)]
            result = await _mcp_call(c, token, "ping", {})  # three requests
    assert statuses == [401, 401, 401, 429]
    assert not _result_is_error(result)


@pytest.mark.asyncio
async def test_bearer_requests_have_their_own_limit(pool, small_mcp_limit):
    """A token spray from one IP is limited too — in the bearer bucket."""
    app = _guarded_app(pool)
    headers = {"Authorization": "Bearer pt_" + "Q" * 32}
    async with run_lifespan(app):
        async with _client(app) as c:
            statuses = [(await c.post("/", json={}, headers=headers)).status_code
                        for _ in range(4)]
    assert statuses[-1] == 429 and 429 not in statuses[:3]
    limited = await _events(pool, "rate_limit_hit")
    assert [e["detail"]["bucket"] for e in limited] == ["bearer"]


@pytest.mark.asyncio
async def test_made_up_bearers_do_not_block_a_known_valid_token(pool, small_mcp_limit):
    """Task 06aca2a7: strangers' made-up bearers from the same egress IP fill
    the shared bearer bucket; a bearer that already resolved has its own."""
    token = generate_personal_token()
    await ensure_admin(pool, hash_token(token))
    app = _guarded_app(pool)
    junk = {"Authorization": "Bearer pt_" + "Q" * 32}
    async with run_lifespan(app):
        async with _client(app) as c:
            first = await _mcp_call(c, token, "ping", {})   # 3 requests, then known
            statuses = [(await c.post("/", json={}, headers=junk)).status_code
                        for _ in range(3)]
            again = await _mcp_call(c, token, "ping", {})
    assert not _result_is_error(first)
    assert statuses == [429, 429, 429]          # the shared bucket is full
    assert not _result_is_error(again)          # the known token is not
