"""MCP list_skills + load_skill (parity C1) + seed runner — end-to-end JSON-RPC."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

import anyio
import httpx
import pytest
from httpx import ASGITransport
from mcp.server.transport_security import TransportSecuritySettings

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token
from ocellio.embed.client import StubEmbedder
from ocellio.mcp.server import create_mcp_server
from ocellio.seeds.seed_skills import seed_skills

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


# --------------------------------------------------------------------------- #
# seed runner
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_seed_skills_idempotent(pool):
    res1 = await seed_skills(pool, "dev")
    assert "5-whys" in res1["created"] and len(res1["created"]) == 9
    res2 = await seed_skills(pool, "dev")
    assert res2["created"] == [] and len(res2["skipped"]) == 9
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT body, properties FROM nodes WHERE kind='skill' "
            "AND properties->>'name'='5-whys' AND context='dev'")
    assert "Root Cause" in row["body"]  # markdown body persisted


# --------------------------------------------------------------------------- #
# list_skills / load_skill
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_list_skills_index_no_body(pool, admin_token):
    await seed_skills(pool, "dev")
    tok = await _read_token(pool)
    async with _client(pool) as c:
        out = await _call(c, tok, "list_skills", {"context": "dev"})
    assert out["count"] == 9
    names = {s["name"] for s in out["skills"]}
    assert {"5-whys", "stride", "pre-mortem"} <= names
    assert all("body" not in s for s in out["skills"])  # compact index, no body


@pytest.mark.asyncio
async def test_load_skill_by_name(pool, admin_token):
    await seed_skills(pool, "dev")
    tok = await _read_token(pool)
    async with _client(pool) as c:
        out = await _call(c, tok, "load_skill", {"query": "5-whys", "context": "dev"})
    assert out["match_tier"] == "name"
    assert out["skill"]["name"] == "5-whys" and "Root Cause" in (out["skill"]["body"] or "")


@pytest.mark.asyncio
async def test_load_skill_by_trigger(pool, admin_token):
    await seed_skills(pool, "dev")
    tok = await _read_token(pool)
    async with _client(pool) as c:
        out = await _call(c, tok, "load_skill", {"query": "Root Cause", "context": "dev"})
    assert out["match_tier"] == "trigger" and out["skill"]["name"] == "5-whys"


@pytest.mark.asyncio
async def test_load_skill_not_found(pool, admin_token):
    await seed_skills(pool, "dev")
    tok = await _read_token(pool)
    async with _client(pool) as c:
        out = await _call(c, tok, "load_skill", {"query": "zzz-no-such-skill", "context": "dev"})
    assert out["error"]["domain_code"] == "skill_not_found"
