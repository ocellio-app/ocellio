"""MCP parity wave 1 — v1 feature ports (Entscheidungsvorlage 2026-06-11).

Covers:
  #1 save_entity atomic link-on-create (part_of + related[], one transaction)
  #2 context_load: optional context, registries, identity, hint, body_preview_chars
  #3 search_entities: attributes / has_relation / body_preview_chars / cap 100 / is_eval
  #4 get_related as_of (shared temporal clause from ocellio.temporal)
  #5 handoff-fact validation (5a)
  #6 link_entities confidence + source
  #7 lint_graph audit-fact exception (audit_kind='tool-call')

Same end-to-end harness as test_read_tools: real testcontainer Postgres +
full MCP JSON-RPC over the streamable-http app, real bearer auth.
"""
from __future__ import annotations

import json
import uuid as uuid_mod
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import anyio
import httpx
import pytest
from httpx import ASGITransport
from uuid_extensions import uuid7

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token
from ocellio.embed.client import StubEmbedder
from ocellio.mcp.server import create_mcp_server
from mcp.server.transport_security import TransportSecuritySettings


# ---------------------------------------------------------------------------
# Harness (mirrors test_read_tools.py)
# ---------------------------------------------------------------------------


@asynccontextmanager
async def run_lifespan(app):
    startup_done = anyio.Event()
    shutdown_trigger = anyio.Event()
    scope = {"type": "lifespan", "asgi": {"version": "3.0"}}
    startup_sent = False

    async def receive():
        nonlocal startup_sent
        if not startup_sent:
            startup_sent = True
            return {"type": "lifespan.startup"}
        await shutdown_trigger.wait()
        return {"type": "lifespan.shutdown"}

    async def send(event):
        if event["type"] == "lifespan.startup.complete":
            startup_done.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(app, scope, receive, send)
        await startup_done.wait()
        try:
            yield
        finally:
            shutdown_trigger.set()


_JSONRPC_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


def _parse_response(resp: httpx.Response) -> dict:
    text = resp.text.strip()
    if not text:
        pytest.fail(f"empty response body (status={resp.status_code})")
    content_type = resp.headers.get("content-type", "")
    if "text/event-stream" in content_type or text.startswith("data:"):
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
        pytest.fail(f"no data: line in SSE response: {text!r}")
    return json.loads(text)


def _payload(result: dict) -> dict | None:
    rpc_result = result.get("result", {})
    if not isinstance(rpc_result, dict):
        return None
    for block in rpc_result.get("content", []):
        if block.get("type") == "text":
            try:
                return json.loads(block["text"])
            except (json.JSONDecodeError, KeyError):
                return {"_raw": block["text"]}
    return None


async def _mcp_call(client: httpx.AsyncClient, token: str | None, tool: str,
                    args: dict, *, req_id: int = 10) -> dict:
    headers = dict(_JSONRPC_HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    init_resp = await client.post("/", headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                   "clientInfo": {"name": "test", "version": "0.0.1"}}})
    assert init_resp.status_code in (200, 202)
    session_id = init_resp.headers.get("mcp-session-id")
    if session_id:
        headers["mcp-session-id"] = session_id
    notif = await client.post("/", headers=headers, json={
        "jsonrpc": "2.0", "method": "notifications/initialized"})
    assert notif.status_code in (200, 202)
    call_resp = await client.post("/", headers=headers, json={
        "jsonrpc": "2.0", "id": req_id, "method": "tools/call",
        "params": {"name": tool, "arguments": args}})
    assert call_resp.status_code == 200
    return _parse_response(call_resp)


@pytest.fixture
async def admin_token(pool):
    plaintext = generate_personal_token()
    await ensure_admin(pool, hash_token(plaintext))
    return plaintext


@pytest.fixture
async def dev_read_token(pool, admin_token):
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT id FROM users ORDER BY created_at LIMIT 1")
        plaintext = generate_personal_token()
        await create_personal_token(
            conn, user_id=row["id"], token_hash=hash_token(plaintext),
            scope=Scope(permission="read", contexts=["dev"], kinds=None),
            label="test-dev-read")
    return plaintext


@pytest.fixture
def mcp_app(pool):
    no_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    server = create_mcp_server(pool, StubEmbedder(), transport_security=no_security)
    return server.streamable_http_app()


@asynccontextmanager
async def mcp_client(mcp_app):
    async with run_lifespan(mcp_app):
        transport = ASGITransport(app=mcp_app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://testserver") as client:
            yield client


async def _seed_node(pool, *, title, kind="concept", context="dev", body=None,
                     properties=None, status="active"):
    nid = str(uuid7())
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO nodes (id, kind, title, body, properties, context,
                                  status, last_event_seq)
               VALUES ($1::uuid,$2,$3,$4,$5::jsonb,$6,$7,0)""",
            nid, kind, title, body, json.dumps(properties or {}), context, status)
    return nid


async def _seed_edge(pool, src, dst, label="relates_to", context="dev"):
    eid = str(uuid7())
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO edges (id, src_id, dst_id, label, properties, context,
                                  source, last_event_seq)
               VALUES ($1::uuid,$2::uuid,$3::uuid,$4,'{}'::jsonb,$5,'test',0)""",
            eid, src, dst, label, context)
    return eid


# ---------------------------------------------------------------------------
# #1 save_entity — atomic link-on-create
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_save_entity_links_on_create(pool, mcp_app, admin_token):
    project = await _seed_node(pool, title="Project P", kind="project")
    peer = await _seed_node(pool, title="Peer doc", kind="document")
    async with mcp_client(mcp_app) as client:
        result = await _mcp_call(client, admin_token, "save_entity", {
            "title": "Linked on create", "context": "dev", "kind": "task",
            "part_of": project,
            "related": [{"to_id": peer, "relation": "mentions"}],
        })
    p = _payload(result)
    assert p and "node" in p, p
    assert len(p.get("edges", [])) == 2
    labels = sorted(e["label"] for e in p["edges"])
    assert labels == ["mentions", "part_of"]
    nid = p["node"]["id"]
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT label, dst_id FROM edges WHERE src_id=$1::uuid "
            "AND valid_to IS NULL ORDER BY label", nid)
    assert [r["label"] for r in rows] == ["mentions", "part_of"]
    assert str(rows[1]["dst_id"]) == project


@pytest.mark.asyncio
async def test_save_entity_link_failure_rolls_back_node(pool, mcp_app, admin_token):
    missing = str(uuid_mod.uuid4())
    async with mcp_client(mcp_app) as client:
        result = await _mcp_call(client, admin_token, "save_entity", {
            "title": "Must not survive", "context": "dev",
            "related": [{"to_id": missing, "relation": "mentions"}],
        })
    p = _payload(result)
    assert p and p.get("error"), p                      # link target missing
    async with pool.acquire() as conn:
        cnt = await conn.fetchval(
            "SELECT count(*) FROM nodes WHERE title = 'Must not survive'")
    assert cnt == 0                                     # atomic: nothing committed


# ---------------------------------------------------------------------------
# #5 handoff-fact validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handoff_requires_session_attributes(pool, mcp_app, admin_token):
    project = await _seed_node(pool, title="Project H", kind="project")
    async with mcp_client(mcp_app) as client:
        result = await _mcp_call(client, admin_token, "save_entity", {
            "title": "Handoff x", "context": "dev", "kind": "fact",
            "part_of": project,
            "properties": {"session_type": "handoff", "session_id": "s1",
                           "agent_id": "a1"},          # session_date missing
        })
    p = _payload(result)
    assert p and p.get("error", {}).get("domain_code") == "handoff_validation_failed", p
    assert "session_date" in p["error"]["message"]
    async with pool.acquire() as conn:
        cnt = await conn.fetchval("SELECT count(*) FROM nodes WHERE title='Handoff x'")
    assert cnt == 0


@pytest.mark.asyncio
async def test_handoff_requires_part_of_active_project(pool, mcp_app, admin_token):
    not_project = await _seed_node(pool, title="Just a doc", kind="document")
    args = {"title": "Handoff y", "context": "dev", "kind": "fact",
            "properties": {"session_type": "handoff", "session_id": "s1",
                           "agent_id": "a1", "session_date": "2026-06-11"}}
    async with mcp_client(mcp_app) as client:
        no_edge = _payload(await _mcp_call(client, admin_token, "save_entity", args))
        wrong_kind = _payload(await _mcp_call(
            client, admin_token, "save_entity", {**args, "part_of": not_project}))
    assert no_edge["error"]["domain_code"] == "handoff_validation_failed"
    assert "part_of" in no_edge["error"]["message"]
    assert wrong_kind["error"]["domain_code"] == "handoff_validation_failed"
    assert "project" in wrong_kind["error"]["message"]


@pytest.mark.asyncio
async def test_handoff_happy_path_creates_fact_with_edge(pool, mcp_app, admin_token):
    project = await _seed_node(pool, title="Project Z", kind="project")
    async with mcp_client(mcp_app) as client:
        result = await _mcp_call(client, admin_token, "save_entity", {
            "title": "Handoff ok", "context": "dev", "kind": "fact",
            "part_of": project,
            "properties": {"session_type": "handoff", "session_id": "s1",
                           "agent_id": "a1", "session_date": "2026-06-11"}})
    p = _payload(result)
    assert p and "node" in p, p
    assert len(p["edges"]) == 1 and p["edges"][0]["label"] == "part_of"


# ---------------------------------------------------------------------------
# #6 link_entities — confidence + source
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_link_entities_confidence_and_source(pool, mcp_app, admin_token):
    a = await _seed_node(pool, title="Src node")
    b = await _seed_node(pool, title="Dst node")
    async with mcp_client(mcp_app) as client:
        result = await _mcp_call(client, admin_token, "link_entities", {
            "src_id": a, "dst_id": b, "label": "depends_on", "context": "dev",
            "confidence": 0.7, "source": "llm-inferred"})
        bad = _payload(await _mcp_call(client, admin_token, "link_entities", {
            "src_id": a, "dst_id": b, "label": "blocks", "context": "dev",
            "source": "not-a-source"}))
    p = _payload(result)
    assert p and abs(p["edge"]["confidence"] - 0.7) < 1e-6, p  # real column
    assert p["edge"]["source"] == "llm-inferred"
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT confidence, source FROM edges WHERE id=$1::uuid",
            p["edge"]["id"])
    assert abs(row["confidence"] - 0.7) < 1e-6
    assert row["source"] == "llm-inferred"
    assert bad.get("error", {}).get("domain_code") == "invalid_argument", bad


# ---------------------------------------------------------------------------
# #4 get_related — as_of
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_related_as_of(pool, mcp_app, admin_token):
    a = await _seed_node(pool, title="Temporal src")
    b = await _seed_node(pool, title="Temporal dst")
    eid = await _seed_edge(pool, a, b, label="depends_on")
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE edges SET valid_from = now() - interval '3 days', "
            "valid_to = now() - interval '1 day' WHERE id=$1::uuid", eid)
    # as_of 2 days ago — inside the edge's [now-3d, now-1d] validity window,
    # computed RELATIVE to now so the assertion can't time-bomb. (Was a hardcoded
    # absolute timestamp that expired once the wall clock moved past the now()-based
    # window — it passed only within ~2 days of when the test was written.)
    as_of = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    async with mcp_client(mcp_app) as client:
        now = _payload(await _mcp_call(client, admin_token, "get_related",
                                       {"id": a}))
        past = _payload(await _mcp_call(client, admin_token, "get_related", {
            "id": a, "as_of": as_of}))
    assert now["returned"] == 0
    assert past["returned"] == 1
    assert past["edges"][0]["label"] == "depends_on"


# ---------------------------------------------------------------------------
# #2 context_load — optional context, registries, identity, hint, previews
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_context_load_optional_context_and_registries(pool, mcp_app,
                                                            admin_token):
    await _seed_node(pool, title="In dev", context="dev",
                     body="x" * 600)
    await _seed_node(pool, title="In work", context="work")
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO schema_registry (scope, name, observed_count, status) "
            "VALUES ('kind','concept',5,'established'), "
            "('relation','depends_on',3,'emerging') "
            "ON CONFLICT DO NOTHING")
    async with mcp_client(mcp_app) as client:
        p = _payload(await _mcp_call(client, admin_token, "context_load", {}))
    assert p and p["context"] == "all", p
    titles = {n["title"] for n in p["nodes"]}
    assert {"In dev", "In work"} <= titles               # cross-context
    assert any(k["name"] == "concept" for k in p["kinds"])
    assert any(r["name"] == "depends_on" for r in p["relations"])
    assert p["user"]["is_admin"] is True and p["user"]["name"]
    assert "body_preview" in p["hint"]


@pytest.mark.asyncio
async def test_context_load_scoped_token_omitted_context(pool, mcp_app,
                                                         dev_read_token):
    await _seed_node(pool, title="Dev visible", context="dev")
    await _seed_node(pool, title="Work hidden", context="work")
    async with mcp_client(mcp_app) as client:
        p = _payload(await _mcp_call(client, dev_read_token, "context_load", {}))
    titles = {n["title"] for n in p["nodes"]}
    assert "Dev visible" in titles
    assert "Work hidden" not in titles


@pytest.mark.asyncio
async def test_context_load_body_preview_chars(pool, mcp_app, admin_token):
    await _seed_node(pool, title="Long body", context="dev", body="a" * 500)
    async with mcp_client(mcp_app) as client:
        small = _payload(await _mcp_call(client, admin_token, "context_load",
                                         {"context": "dev",
                                          "body_preview_chars": 10}))
        zero = _payload(await _mcp_call(client, admin_token, "context_load",
                                        {"context": "dev",
                                         "body_preview_chars": 0}))
    node = next(n for n in small["nodes"] if n["title"] == "Long body")
    assert len(node["body_preview"]) <= 11               # 10 chars (+ellipsis ok)
    assert node["body_length"] == 500
    assert node["body_truncated"] is True
    z = next(n for n in zero["nodes"] if n["title"] == "Long body")
    assert z["body_preview"] is None
    assert z["body_length"] == 500


# ---------------------------------------------------------------------------
# #3 search_entities — filters
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_attributes_filter(pool, mcp_app, admin_token):
    await _seed_node(pool, title="Zebra quokka high", properties={"priority": "high"})
    await _seed_node(pool, title="Zebra quokka low", properties={"priority": "low"})
    async with mcp_client(mcp_app) as client:
        p = _payload(await _mcp_call(client, admin_token, "search_entities", {
            "query": "zebra quokka", "rerank": False,
            "attributes": {"priority": "high"}}))
    titles = [h["node"]["title"] for h in p["hits"]]
    assert titles == ["Zebra quokka high"]


@pytest.mark.asyncio
async def test_search_has_relation_filter(pool, mcp_app, admin_token):
    linked = await _seed_node(pool, title="Wombat linked")
    await _seed_node(pool, title="Wombat loose")
    target = await _seed_node(pool, title="Wombat target")
    await _seed_edge(pool, linked, target, label="part_of")
    async with mcp_client(mcp_app) as client:
        p = _payload(await _mcp_call(client, admin_token, "search_entities", {
            "query": "wombat", "rerank": False,
            "has_relation": {"relation": "part_of", "direction": "out"}}))
        p_target = _payload(await _mcp_call(client, admin_token, "search_entities", {
            "query": "wombat", "rerank": False,
            "has_relation": {"relation": "part_of", "direction": "any",
                             "target_id": target}}))
    assert [h["node"]["title"] for h in p["hits"]] == ["Wombat linked"]
    assert [h["node"]["title"] for h in p_target["hits"]] == ["Wombat linked"]


@pytest.mark.asyncio
async def test_search_excludes_eval_by_default(pool, mcp_app, admin_token):
    await _seed_node(pool, title="Pangolin real")
    await _seed_node(pool, title="Pangolin eval", properties={"is_eval": True})
    async with mcp_client(mcp_app) as client:
        default = _payload(await _mcp_call(client, admin_token, "search_entities",
                                           {"query": "pangolin", "rerank": False}))
        included = _payload(await _mcp_call(client, admin_token, "search_entities", {
            "query": "pangolin", "rerank": False, "include_eval": True}))
    assert {h["node"]["title"] for h in default["hits"]} == {"Pangolin real"}
    assert {h["node"]["title"] for h in included["hits"]} == {"Pangolin real",
                                                              "Pangolin eval"}


@pytest.mark.asyncio
async def test_search_body_preview_chars_and_cap(pool, mcp_app, admin_token):
    await _seed_node(pool, title="Axolotl doc", body="b" * 900)
    async with mcp_client(mcp_app) as client:
        p = _payload(await _mcp_call(client, admin_token, "search_entities", {
            "query": "axolotl", "rerank": False, "limit": 100,
            "body_preview_chars": 20}))
    hit = p["hits"][0]["node"]
    assert len(hit["body_preview"]) <= 21
    assert hit["body_length"] == 900
    assert hit["body_truncated"] is True


# ---------------------------------------------------------------------------
# #7 lint_graph — audit-fact exception
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lint_excludes_tool_call_audit_facts_from_dups(pool, mcp_app,
                                                             admin_token):
    for _ in range(2):
        await _seed_node(pool, title="Cortex tool call: kg__get_entity",
                         kind="fact", properties={"audit_kind": "tool-call"})
    for _ in range(2):
        await _seed_node(pool, title="Genuine duplicate title")
    async with mcp_client(mcp_app) as client:
        p = _payload(await _mcp_call(client, admin_token, "lint_graph", {}))
    dup_titles = {d["title"] for d in p["duplicate_titles"]}
    assert "Genuine duplicate title" in dup_titles
    assert all("tool call" not in t for t in dup_titles)


# --- review-pass regressions (adversarial review 2026-06-11) -----------------


@pytest.mark.asyncio
async def test_save_entity_malformed_target_is_clean_error(pool, mcp_app, admin_token):
    """Non-UUID / v1-style ids must yield a clean envelope, not a 500."""
    async with mcp_client(mcp_app) as client:
        a = _payload(await _mcp_call(client, admin_token, "save_entity", {
            "title": "Bad part_of", "context": "dev", "part_of": "entities:abc"}))
        b = _payload(await _mcp_call(client, admin_token, "save_entity", {
            "title": "Bad related", "context": "dev",
            "related": [{"to_id": "not-a-uuid", "relation": "mentions"}]}))
    assert a and a.get("error"), a
    assert b and b.get("error"), b
    async with pool.acquire() as conn:
        cnt = await conn.fetchval(
            "SELECT count(*) FROM nodes WHERE title IN ('Bad part_of','Bad related')")
    assert cnt == 0


@pytest.mark.asyncio
async def test_save_entity_secret_target_is_not_found_for_non_admin(
        pool, mcp_app, admin_token):
    secret = await _seed_node(pool, title="Vault node", kind="secret")
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT id FROM users ORDER BY created_at LIMIT 1")
        from ocellio.auth.users import create_personal_token
        from ocellio.auth.scope import Scope as _S
        wtok = generate_personal_token()
        await create_personal_token(conn, user_id=row["id"],
                                    token_hash=hash_token(wtok),
                                    scope=_S(permission="write", contexts=None, kinds=None),
                                    label="w")
    async with mcp_client(mcp_app) as client:
        p = _payload(await _mcp_call(client, wtok, "save_entity", {
            "title": "Tries secret link", "context": "dev",
            "related": [{"to_id": secret, "relation": "mentions"}]}))
    # secret existence must be indistinguishable from "not found"
    assert p["error"]["domain_code"] == "not_found", p
    assert "Vault node" not in json.dumps(p)


@pytest.mark.asyncio
async def test_search_has_relation_malformed_target_is_clean_error(
        pool, mcp_app, admin_token):
    await _seed_node(pool, title="Numbat thing")
    async with mcp_client(mcp_app) as client:
        p = _payload(await _mcp_call(client, admin_token, "search_entities", {
            "query": "numbat", "rerank": False,
            "has_relation": {"relation": "part_of", "target_id": "nope"}}))
    assert p["error"]["domain_code"] == "invalid_argument", p


@pytest.mark.asyncio
async def test_link_entities_default_confidence_is_one(pool, mcp_app, admin_token):
    a = await _seed_node(pool, title="Conf src")
    b = await _seed_node(pool, title="Conf dst")
    async with mcp_client(mcp_app) as client:
        p = _payload(await _mcp_call(client, admin_token, "link_entities", {
            "src_id": a, "dst_id": b, "label": "relates_to", "context": "dev"}))
    assert p["edge"]["confidence"] == 1.0                # v1 read-side default


@pytest.mark.asyncio
async def test_context_load_kind_scope_intersection_empty(pool, mcp_app, admin_token):
    """A kinds filter disjoint from the token scope returns nothing, never all."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT id FROM users ORDER BY created_at LIMIT 1")
        from ocellio.auth.users import create_personal_token
        from ocellio.auth.scope import Scope as _S
        ktok = generate_personal_token()
        await create_personal_token(conn, user_id=row["id"],
                                    token_hash=hash_token(ktok),
                                    scope=_S(permission="read", contexts=None,
                                             kinds=["task"]),
                                    label="k")
    await _seed_node(pool, title="A concept", kind="concept")
    await _seed_node(pool, title="A task", kind="task")
    async with mcp_client(mcp_app) as client:
        p = _payload(await _mcp_call(client, ktok, "context_load", {
            "kinds": ["concept"]}))                      # disjoint from scope kind 'task'
    assert p["returned"] == 0
    assert all(n["kind"] != "concept" for n in p["nodes"])


@pytest.mark.asyncio
async def test_handoff_rejects_nonstring_git_branch(pool, mcp_app, admin_token):
    project = await _seed_node(pool, title="Proj GB", kind="project")
    async with mcp_client(mcp_app) as client:
        p = _payload(await _mcp_call(client, admin_token, "save_entity", {
            "title": "Handoff gb", "context": "dev", "kind": "fact",
            "part_of": project,
            "properties": {"session_type": "handoff", "session_id": "s1",
                           "agent_id": "a1", "session_date": "2026-06-11",
                           "git_branch": 123}}))
    assert p["error"]["domain_code"] == "handoff_validation_failed", p
    assert "git_branch" in p["error"]["message"]


@pytest.mark.asyncio
async def test_get_related_invalid_as_of_errors(pool, mcp_app, admin_token):
    a = await _seed_node(pool, title="Temporal strict")
    async with mcp_client(mcp_app) as client:
        p = _payload(await _mcp_call(client, admin_token, "get_related",
                                     {"id": a, "as_of": "garbage"}))
    assert p["error"]["domain_code"] == "invalid_argument", p
