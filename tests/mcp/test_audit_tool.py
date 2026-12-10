"""MCP auth_events tool (C5) — admin-only read of the auth/security log."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

import anyio
import httpx
import pytest
from httpx import ASGITransport
from mcp.server.transport_security import TransportSecuritySettings

from ocellio.auth.auth_events import emit
from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token
from ocellio.embed.client import StubEmbedder
from ocellio.mcp.server import create_mcp_server

_HEADERS = {"Content-Type": "application/json",
            "Accept": "application/json, text/event-stream"}


@asynccontextmanager
async def run_lifespan(app):
    done, shut, sent = anyio.Event(), anyio.Event(), False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "lifespan.startup"}
        await shut.wait()
        return {"type": "lifespan.shutdown"}

    async def send(e):
        if e["type"] == "lifespan.startup.complete":
            done.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(app, {"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
        await done.wait()
        try:
            yield
        finally:
            shut.set()


def _payload(result: dict):
    for b in result.get("result", {}).get("content", []):
        if b.get("type") == "text":
            return json.loads(b["text"])
    return None


async def _call(client, token, tool, args):
    h = dict(_HEADERS)
    if token:
        h["Authorization"] = f"Bearer {token}"
    init = await client.post("/", headers=h, json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                   "clientInfo": {"name": "t", "version": "0"}}})
    if init.headers.get("mcp-session-id"):
        h["mcp-session-id"] = init.headers["mcp-session-id"]
    await client.post("/", headers=h, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    resp = await client.post("/", headers=h, json={
        "jsonrpc": "2.0", "id": 9, "method": "tools/call",
        "params": {"name": tool, "arguments": args}})
    text = resp.text.strip()
    if text.startswith("data:") or "text/event-stream" in resp.headers.get("content-type", ""):
        for line in text.splitlines():
            if line.strip().startswith("data:"):
                return _payload(json.loads(line.strip()[5:].strip()))
    return _payload(json.loads(text))


@asynccontextmanager
async def _client(pool):
    s = create_mcp_server(pool, StubEmbedder(),
                          transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    app = s.streamable_http_app()
    async with run_lifespan(app):
        async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                     base_url="http://testserver") as c:
            yield c


@pytest.fixture
async def admin_token(pool):
    pt = generate_personal_token()
    await ensure_admin(pool, hash_token(pt))
    return pt


async def _read_token(pool):
    async with pool.acquire() as conn:
        uid = (await conn.fetchrow("SELECT id FROM users ORDER BY created_at LIMIT 1"))["id"]
        pt = generate_personal_token()
        await create_personal_token(conn, user_id=uid, token_hash=hash_token(pt),
                                    scope=Scope(permission="read", contexts=None, kinds=None), label="r")
    return pt


@pytest.mark.asyncio
async def test_audit_tool_admin_reads_and_filters(pool, admin_token):
    await emit(pool, event_type="login_success", actor="x", source="web")
    await emit(pool, event_type="login_failure", actor="public", source="web",
               outcome="failure", detail={"reason": "verify_failed"})
    async with _client(pool) as c:
        all_ = await _call(c, admin_token, "auth_events", {})
        fails = await _call(c, admin_token, "auth_events", {"outcome": "failure"})
    types = {e["event_type"] for e in all_["events"]}
    assert {"login_success", "login_failure"} <= types
    assert all(e["outcome"] == "failure" for e in fails["events"])
    assert {e["event_type"] for e in fails["events"]} == {"login_failure"}


@pytest.mark.asyncio
async def test_audit_tool_denied_for_non_admin(pool, admin_token):
    await emit(pool, event_type="login_success", actor="x")
    tok = await _read_token(pool)
    async with _client(pool) as c:
        out = await _call(c, tok, "auth_events", {})
    assert out["error"]["domain_code"] == "permission_denied"
