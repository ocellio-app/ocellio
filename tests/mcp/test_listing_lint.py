"""MCP list_entities + lint_graph (parity C2/C3) — end-to-end over JSON-RPC."""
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
from ocellio.core.edges import create_edge
from ocellio.core.nodes import create_node
from ocellio.domain.events import CreateEdge, CreateNode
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


def _app(pool):
    s = create_mcp_server(pool, StubEmbedder(),
                          transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    return s.streamable_http_app()


@asynccontextmanager
async def _client(pool):
    """One app instance, lifespan running, bound to the HTTP client (the MCP session
    manager must run on the SAME app the client talks to)."""
    app = _app(pool)
    async with run_lifespan(app):
        async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                     base_url="http://testserver") as c:
            yield c


@pytest.fixture
async def admin_token(pool):
    pt = generate_personal_token()
    await ensure_admin(pool, hash_token(pt))
    return pt


async def _read_token(pool, contexts=None, kinds=None):
    async with pool.acquire() as conn:
        uid = (await conn.fetchrow("SELECT id FROM users ORDER BY created_at LIMIT 1"))["id"]
        pt = generate_personal_token()
        await create_personal_token(conn, user_id=uid, token_hash=hash_token(pt),
                                    scope=Scope(permission="read", contexts=contexts, kinds=kinds), label="r")
    return pt


async def _n(pool, title, kind=None, context="dev"):
    return await create_node(pool, CreateNode(title=title, kind=kind, context=context), actor="t")


# --------------------------------------------------------------------------- #
# list_entities
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_list_entities_by_kind_and_excludes_secret(pool, admin_token):
    await _n(pool, "F1", "fact")
    await _n(pool, "F2", "fact")
    await _n(pool, "N1", "note")
    await _n(pool, "S1", "secret")
    tok = await _read_token(pool)
    async with _client(pool) as c:
        facts = await _call(c, tok, "list_entities", {"kind": "fact"})
        all_ = await _call(c, tok, "list_entities", {})
    assert facts["count"] == 2
    titles = {e["title"] for e in all_["entities"]}
    assert "S1" not in titles and {"F1", "F2", "N1"} <= titles


@pytest.mark.asyncio
async def test_list_entities_context_scoped_token(pool, admin_token):
    await _n(pool, "DevNode", "fact", context="dev")
    await _n(pool, "OtherNode", "fact", context="other")
    tok = await _read_token(pool, contexts=["dev"])
    async with _client(pool) as c:
        out = await _call(c, tok, "list_entities", {})
    titles = {e["title"] for e in out["entities"]}
    assert "DevNode" in titles and "OtherNode" not in titles


@pytest.mark.asyncio
async def test_list_entities_has_relation(pool, admin_token):
    a = await _n(pool, "Src", "fact")
    b = await _n(pool, "Dst", "fact")
    await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=b["id"], label="rel", context="dev"), actor="t")
    tok = await _read_token(pool)
    async with _client(pool) as c:
        out = await _call(c, tok, "list_entities", {"has_relation": {"relation": "rel", "direction": "out"}})
    titles = {e["title"] for e in out["entities"]}
    assert titles == {"Src"}


# --------------------------------------------------------------------------- #
# lint_graph
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_lint_orphans_weak_and_secret_excluded(pool, admin_token):
    a = await _n(pool, "A", "fact")
    b = await _n(pool, "B", "fact")
    await _n(pool, "Lonely", "fact")          # orphan
    await _n(pool, "SecretLonely", "secret")  # orphan but secret → excluded
    await create_edge(pool, CreateEdge(src_id=a["id"], dst_id=b["id"], label="rel", context="dev"), actor="t")
    tok = await _read_token(pool)
    async with _client(pool) as c:
        out = await _call(c, tok, "lint_graph", {})
    orphan_titles = {o["title"] for o in out["orphans"]}
    weak_titles = {w["title"] for w in out["weak"]}
    assert orphan_titles == {"Lonely"}            # secret orphan excluded
    assert weak_titles == {"A", "B"}              # each has exactly one edge


@pytest.mark.asyncio
async def test_lint_duplicate_titles_adr_version_distinct(pool, admin_token):
    await _n(pool, "Postgres tuning", "note")
    await _n(pool, "Postgres tuning", "note")      # dup
    await _n(pool, "ADR v1: caching", "decision")
    await _n(pool, "ADR v2: caching", "decision")  # version-distinct → NOT a dup
    tok = await _read_token(pool)
    async with _client(pool) as c:
        out = await _call(c, tok, "lint_graph", {})
    dup_titles = {d["title"] for d in out["duplicate_titles"]}
    assert "Postgres tuning" in dup_titles
    assert not any("caching" in t for t in dup_titles)


@pytest.mark.asyncio
async def test_lint_honors_kind_scoped_token(pool, admin_token):
    await _n(pool, "ConceptOrphan", "concept")
    await _n(pool, "NoteOrphan", "note")
    tok = await _read_token(pool, kinds=["concept"])  # token may only see 'concept'
    async with _client(pool) as c:
        out = await _call(c, tok, "lint_graph", {})
    orphans = {o["title"] for o in out["orphans"]}
    assert "ConceptOrphan" in orphans
    assert "NoteOrphan" not in orphans  # out-of-kind node must not leak


@pytest.mark.asyncio
async def test_lint_stale(pool, admin_token):
    n = await _n(pool, "Old", "fact")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET updated_at = now() - interval '60 days' WHERE id=$1", n["id"])
    tok = await _read_token(pool)
    async with _client(pool) as c:
        out = await _call(c, tok, "lint_graph", {"stale_days": 30})
    assert {s["title"] for s in out["stale"]} == {"Old"}
