"""MCP proposals tool (S3-A) — scope/context enforcement, end-to-end over JSON-RPC.

Mirrors the harness in test_write_tools.py (real bearer auth, real Postgres).
"""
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
from ocellio.core.nodes import create_node
from ocellio.curator import proposals as P
from ocellio.domain.events import CreateNode
from ocellio.embed.client import StubEmbedder
from ocellio.mcp.server import create_mcp_server

_HEADERS = {"Content-Type": "application/json",
            "Accept": "application/json, text/event-stream"}


@asynccontextmanager
async def run_lifespan(app):
    startup_done = anyio.Event()
    shutdown = anyio.Event()
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "lifespan.startup"}
        await shutdown.wait()
        return {"type": "lifespan.shutdown"}

    async def send(event):
        if event["type"] == "lifespan.startup.complete":
            startup_done.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(app, {"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
        await startup_done.wait()
        try:
            yield
        finally:
            shutdown.set()


def _parse(resp: httpx.Response) -> dict:
    text = resp.text.strip()
    if "text/event-stream" in resp.headers.get("content-type", "") or text.startswith("data:"):
        for line in text.splitlines():
            if line.strip().startswith("data:"):
                return json.loads(line.strip()[5:].strip())
    return json.loads(text)


def _payload(result: dict) -> dict | None:
    for block in result.get("result", {}).get("content", []):
        if block.get("type") == "text":
            return json.loads(block["text"])
    return None


async def _call(client, token, tool, args, *, req_id=10) -> dict:
    headers = dict(_HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    init = await client.post("/", headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                   "clientInfo": {"name": "t", "version": "0"}}})
    sid = init.headers.get("mcp-session-id")
    if sid:
        headers["mcp-session-id"] = sid
    await client.post("/", headers=headers,
                      json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    resp = await client.post("/", headers=headers, json={
        "jsonrpc": "2.0", "id": req_id, "method": "tools/call",
        "params": {"name": tool, "arguments": args}})
    return _parse(resp)


def _mcp_app(pool):
    server = create_mcp_server(
        pool, StubEmbedder(),
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    return server.streamable_http_app()


@pytest.fixture
async def admin_token(pool):
    plaintext = generate_personal_token()
    await ensure_admin(pool, hash_token(plaintext))
    return plaintext


async def _token(pool, scope: Scope) -> str:
    async with pool.acquire() as conn:
        uid = (await conn.fetchrow("SELECT id FROM users ORDER BY created_at LIMIT 1"))["id"]
        plaintext = generate_personal_token()
        await create_personal_token(conn, user_id=uid, token_hash=hash_token(plaintext),
                                    scope=scope, label="t")
    return plaintext


async def _proposal(pool, context="dev"):
    a = await create_node(pool, CreateNode(title="Alpha", context=context), actor="t")
    b = await create_node(pool, CreateNode(title="Alpha dup", context=context), actor="t")
    return a, b, await P.create_proposal(
        pool, action_type="merge", payload={"into_id": a["id"], "from_id": b["id"]},
        confidence=0.95, proposed_by="consolidation",
        target_refs=[a["id"], b["id"]], context=context, rationale="dup")


@pytest.mark.asyncio
async def test_list_returns_pending(pool, admin_token):
    await _proposal(pool, "dev")
    read = await _token(pool, Scope(permission="read", contexts=None, kinds=None))
    app = _mcp_app(pool)
    async with run_lifespan(app):
        async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                     base_url="http://testserver") as c:
            out = _payload(await _call(c, read, "list_proposals", {}))
    assert out["returned"] == 1 and out["proposals"][0]["action_type"] == "merge"


@pytest.mark.asyncio
async def test_decide_read_token_denied(pool, admin_token):
    _, _, p = await _proposal(pool, "dev")
    read = await _token(pool, Scope(permission="read", contexts=None, kinds=None))
    app = _mcp_app(pool)
    async with run_lifespan(app):
        async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                     base_url="http://testserver") as c:
            out = _payload(await _call(c, read, "decide_proposal",
                                       {"proposal_id": str(p["id"]), "decision": "approve"}))
    assert out["error"]["domain_code"] == "permission_denied"


@pytest.mark.asyncio
async def test_decide_write_approves_and_merges(pool, admin_token):
    a, b, p = await _proposal(pool, "dev")
    write = await _token(pool, Scope(permission="write", contexts=["dev"], kinds=None))
    app = _mcp_app(pool)
    async with run_lifespan(app):
        async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                     base_url="http://testserver") as c:
            out = _payload(await _call(c, write, "decide_proposal",
                                       {"proposal_id": str(p["id"]), "decision": "approve"}))
    assert out["proposal"]["status"] == "approved"
    async with pool.acquire() as conn:
        brow = await conn.fetchrow("SELECT status, merged_into FROM nodes WHERE id=$1", b["id"])
    assert brow["status"] == "merged" and brow["merged_into"] == a["id"]


@pytest.mark.asyncio
async def test_decide_revert_undoes_merge(pool, admin_token):
    a, b, p = await _proposal(pool, "dev")
    write = await _token(pool, Scope(permission="write", contexts=["dev"], kinds=None))
    app = _mcp_app(pool)
    async with run_lifespan(app):
        async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                     base_url="http://testserver") as c:
            ap = _payload(await _call(c, write, "decide_proposal",
                                      {"proposal_id": str(p["id"]), "decision": "approve"}))
            assert ap["proposal"]["status"] == "approved"
            rv = _payload(await _call(c, write, "decide_proposal",
                                      {"proposal_id": str(p["id"]), "decision": "revert"},
                                      req_id=11))
    assert rv["proposal"]["status"] == "reverted"
    async with pool.acquire() as conn:
        brow = await conn.fetchrow("SELECT status, merged_into FROM nodes WHERE id=$1", b["id"])
    assert brow["status"] == "active" and brow["merged_into"] is None


@pytest.mark.asyncio
async def test_decide_revert_requires_applied(pool, admin_token):
    _, _, p = await _proposal(pool, "dev")  # still pending, never applied
    write = await _token(pool, Scope(permission="write", contexts=["dev"], kinds=None))
    app = _mcp_app(pool)
    async with run_lifespan(app):
        async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                     base_url="http://testserver") as c:
            out = _payload(await _call(c, write, "decide_proposal",
                                       {"proposal_id": str(p["id"]), "decision": "revert"}))
    assert out["error"]["domain_code"] == "invalid_input"


@pytest.mark.asyncio
async def test_decide_alias_non_admin_is_permission_denied(pool, admin_token):
    # context-unrestricted but NON-admin write token: passes check_context for '_schema'
    # and require_write, then the alias admin-guard refuses → permission_denied (not apply_failed)
    p = await P.create_proposal(
        pool, action_type="alias",
        payload={"scope": "kind", "surface_form": "privat", "canonical": "private"},
        confidence=0.9, proposed_by="schema-evolution", target_refs=[],
        context="_schema", target_strings=["s:kind", "privat", "private"])
    write = await _token(pool, Scope(permission="write", contexts=None, kinds=None))
    app = _mcp_app(pool)
    async with run_lifespan(app):
        async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                     base_url="http://testserver") as c:
            out = _payload(await _call(c, write, "decide_proposal",
                                       {"proposal_id": str(p["id"]), "decision": "approve"}))
    assert out["error"]["domain_code"] == "permission_denied"


async def _promote_proposal(pool):
    return await P.create_proposal(
        pool, action_type="promote",
        payload={"scope": "kind", "name": "idea", "from_status": "emerging",
                 "to_status": "established", "observed_count": 10},
        confidence=0.5, proposed_by="promotion", target_refs=[],
        context="_schema", target_strings=["kind", "idea"])


@pytest.mark.asyncio
async def test_decide_promote_non_admin_is_permission_denied(pool, admin_token):
    # Mirror of the alias gate: context-unrestricted NON-admin write token passes
    # check_context for '_schema' and require_write, then the promote admin-guard
    # refuses → permission_denied (not apply_failed).
    p = await _promote_proposal(pool)
    write = await _token(pool, Scope(permission="write", contexts=None, kinds=None))
    app = _mcp_app(pool)
    async with run_lifespan(app):
        async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                     base_url="http://testserver") as c:
            out = _payload(await _call(c, write, "decide_proposal",
                                       {"proposal_id": str(p["id"]), "decision": "approve"}))
    assert out["error"]["domain_code"] == "permission_denied"


@pytest.mark.asyncio
async def test_list_exposes_target_strings_for_schema_proposals(pool, admin_token):
    # promote/alias proposals have no target_refs — target_strings is what makes
    # the row reviewable over MCP.
    await _promote_proposal(pool)
    read = await _token(pool, Scope(permission="read", contexts=None, kinds=None))
    app = _mcp_app(pool)
    async with run_lifespan(app):
        async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                     base_url="http://testserver") as c:
            out = _payload(await _call(c, read, "list_proposals", {}))
    assert out["returned"] == 1
    assert out["proposals"][0]["target_strings"] == ["kind", "idea"]


@pytest.mark.asyncio
async def test_decide_cross_context_answers_like_unknown_proposal(pool, admin_token):
    """Task 06abbce9: no permission_denied naming the foreign context."""
    _, _, p = await _proposal(pool, "other")  # proposal in 'other'
    write = await _token(pool, Scope(permission="write", contexts=["dev"], kinds=None))
    app = _mcp_app(pool)
    async with run_lifespan(app):
        async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                     base_url="http://testserver") as c:
            out = _payload(await _call(c, write, "decide_proposal",
                                       {"proposal_id": str(p["id"]), "decision": "approve"}))
    assert out["error"]["domain_code"] == "not_found"
    assert out["error"]["message"].endswith("proposal not found") and "other" not in out["error"]["message"]
