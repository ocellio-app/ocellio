"""F042 — MCP returns node/edge properties as JSON objects, not JSON strings.

asyncpg hands jsonb columns back as text because the pool registers no codec
(on purpose — see ocellio.mcp.formatting.props_to_obj). Before the fix every
MCP formatter passed that text through, so agents received
``"properties": "{\\"status\\": \\"open\\"}"`` and had to parse it themselves
before they could send the full merged dict back to update_entity.

Covers:
  - unit: props_to_obj and the four row formatters (jsonb text / dict / None)
  - legacy rows: stored jsonb 'null' reads as {} (get_entity, search_entities),
    stored arrays/scalars pass through decoded
  - MCP: save_entity (node + edges), get_entity, list_entities, context_load,
    search_entities (lexical path), link_entities, get_related (edge + peer),
    update_entity
  - roundtrip get_entity -> update_entity(properties={**p, "status": "done"})
  - compatibility pin: update_entity still accepts properties as a JSON string
  - guard against a future pool-level jsonb codec (jsonb_typeof = 'object')

Same end-to-end harness as test_wave1_parity: real testcontainer Postgres +
full MCP JSON-RPC over the streamable-http app, real bearer auth.
"""
from __future__ import annotations

import json
import uuid as uuid_mod
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import anyio
import asyncpg
import httpx
import pytest
from httpx import ASGITransport
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Message, Scope
from uuid_extensions import uuid7

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.embed.client import StubEmbedder
from ocellio.mcp.formatting import (
    edge_to_dict,
    node_to_full,
    node_to_preview,
    node_to_write_result,
    props_to_obj,
)
from ocellio.mcp.server import create_mcp_server


# ---------------------------------------------------------------------------
# Harness (mirrors test_wave1_parity.py)
# ---------------------------------------------------------------------------


@asynccontextmanager
async def run_lifespan(app: ASGIApp) -> AsyncIterator[None]:
    startup_done = anyio.Event()
    shutdown_trigger = anyio.Event()
    scope: Scope = {"type": "lifespan", "asgi": {"version": "3.0"}}
    startup_sent = False

    async def receive() -> Message:
        nonlocal startup_sent
        if not startup_sent:
            startup_sent = True
            return {"type": "lifespan.startup"}
        await shutdown_trigger.wait()
        return {"type": "lifespan.shutdown"}

    async def send(event: Message) -> None:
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


def _parse_response(resp: httpx.Response) -> dict[str, Any]:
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


def _payload(result: dict[str, Any]) -> dict[str, Any]:
    """Decoded tool result. Fails the test instead of returning None, so a
    missing payload never masquerades as a properties assertion."""
    rpc_result = result.get("result", {})
    for block in rpc_result.get("content", []):
        if block.get("type") == "text":
            return json.loads(block["text"])
    pytest.fail(f"no text content in MCP result: {result!r}")


async def _mcp_request(client: httpx.AsyncClient, token: str, method: str,
                       params: dict[str, Any]) -> dict[str, Any]:
    headers = dict(_JSONRPC_HEADERS)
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
    resp = await client.post("/", headers=headers, json={
        "jsonrpc": "2.0", "id": 10, "method": method, "params": params})
    assert resp.status_code == 200
    return _parse_response(resp)


async def _call(client: httpx.AsyncClient, token: str, tool: str,
                args: dict[str, Any]) -> dict[str, Any]:
    """tools/call and return the decoded payload; an error envelope fails."""
    result = await _mcp_request(client, token, "tools/call",
                                {"name": tool, "arguments": args})
    payload = _payload(result)
    assert "error" not in payload, payload
    return payload


@pytest.fixture
async def admin_token(pool: asyncpg.Pool) -> str:
    plaintext = generate_personal_token()
    await ensure_admin(pool, hash_token(plaintext))
    return plaintext


@pytest.fixture
def mcp_app(pool: asyncpg.Pool) -> ASGIApp:
    no_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    server = create_mcp_server(pool, StubEmbedder(), transport_security=no_security)
    return server.streamable_http_app()


@asynccontextmanager
async def mcp_client(mcp_app: ASGIApp) -> AsyncIterator[httpx.AsyncClient]:
    async with run_lifespan(mcp_app):
        transport = ASGITransport(app=mcp_app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://testserver") as client:
            yield client


async def _seed_node(pool: asyncpg.Pool, *, title: str, kind: str = "concept",
                     context: str = "dev",
                     properties: dict[str, Any] | None = None) -> str:
    nid = str(uuid7())
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO nodes (id, kind, title, body, properties, context,
                                  status, last_event_seq)
               VALUES ($1::uuid,$2,$3,NULL,$4::jsonb,$5,'active',0)""",
            nid, kind, title, json.dumps(properties or {}), context)
    return nid


_PROPS = {"status": "open", "n": 1, "tags": ["a", "b"]}


# ---------------------------------------------------------------------------
# Unit — props_to_obj and the row formatters
# ---------------------------------------------------------------------------


_JSONB_TEXT = '{"status": "open", "tags": ["a"]}'
_JSONB_OBJ = {"status": "open", "tags": ["a"]}

_FORMATTERS: list[Callable[[dict[str, Any]], dict[str, Any]]] = [
    node_to_preview, node_to_full, node_to_write_result, edge_to_dict]


def _row(properties: dict[str, Any] | str | None) -> dict[str, Any]:
    """One row shape that serves node and edge formatters alike (they read
    their fields with .get)."""
    return {"id": uuid_mod.uuid4(), "kind": "task", "title": "t", "body": "b",
            "properties": properties, "context": "dev", "status": "active",
            "version": 1, "src_id": uuid_mod.uuid4(),
            "dst_id": uuid_mod.uuid4(), "label": "part_of"}


def test_props_to_obj_parses_jsonb_text() -> None:
    assert props_to_obj(_JSONB_TEXT) == _JSONB_OBJ


def test_props_to_obj_keeps_dict_as_is() -> None:
    props = {"status": "open"}
    assert props_to_obj(props) is props


def test_props_to_obj_none_is_empty_object() -> None:
    assert props_to_obj(None) == {}


def test_props_to_obj_fails_loudly_on_invalid_text() -> None:
    # jsonb text is always valid JSON — a parse error is a real defect and
    # must surface, never be papered over with {}.
    with pytest.raises(json.JSONDecodeError):
        props_to_obj("{not json")


def test_props_to_obj_stored_json_null_is_empty_object() -> None:
    # The columns are NOT NULL without a jsonb_typeof CHECK, so legacy rows
    # can hold jsonb 'null' — the JSON spelling of "no properties". It has
    # to read like SQL NULL, not leak "properties": null to agents.
    assert props_to_obj("null") == {}


@pytest.mark.parametrize(("raw", "expected"), [
    ("[1, 2]", [1, 2]), ('"x"', "x"), ("3", 3)],
    ids=["array", "string", "number"])
def test_props_to_obj_passes_stored_non_objects_through_decoded(
        raw: str, expected: Any) -> None:
    # Only "absent" becomes {}. Stored data is shown as stored and never
    # swapped for an invented object that would hide it.
    assert props_to_obj(raw) == expected


@pytest.mark.parametrize("formatter", _FORMATTERS, ids=lambda f: f.__name__)
@pytest.mark.parametrize(("raw", "expected"), [
    (_JSONB_TEXT, _JSONB_OBJ), (_JSONB_OBJ, _JSONB_OBJ), (None, {})],
    ids=["jsonb-text", "dict", "none"])
def test_formatter_returns_properties_as_object(
        formatter: Callable[[dict[str, Any]], dict[str, Any]],
        raw: dict[str, Any] | str | None, expected: dict[str, Any]) -> None:
    out = formatter(_row(raw))
    assert isinstance(out["properties"], dict), out["properties"]
    assert out["properties"] == expected


# ---------------------------------------------------------------------------
# MCP — every tool that returns node or edge properties
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_save_entity_returns_node_and_edge_properties_as_objects(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    project = await _seed_node(pool, title="Project F042", kind="project")
    peer = await _seed_node(pool, title="Peer F042", kind="document")
    async with mcp_client(mcp_app) as client:
        p = await _call(client, admin_token, "save_entity", {
            "title": "Saved F042", "context": "dev", "kind": "concept",
            "properties": _PROPS, "part_of": project,
            "related": [{"to_id": peer, "relation": "mentions"}]})
    assert p["node"]["properties"] == _PROPS
    assert len(p["edges"]) == 2
    for edge in p["edges"]:
        assert edge["properties"] == {}, edge


@pytest.mark.asyncio
async def test_get_entity_returns_properties_as_object(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    nid = await _seed_node(pool, title="Get F042", properties=_PROPS)
    async with mcp_client(mcp_app) as client:
        p = await _call(client, admin_token, "get_entity", {"id": nid})
    assert p["properties"] == _PROPS


@pytest.mark.asyncio
async def test_list_entities_returns_properties_as_object(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    await _seed_node(pool, title="List F042", kind="document", properties=_PROPS)
    async with mcp_client(mcp_app) as client:
        p = await _call(client, admin_token, "list_entities",
                        {"kind": "document", "context": "dev"})
    [entity] = p["entities"]
    assert entity["properties"] == _PROPS


@pytest.mark.asyncio
async def test_context_load_returns_properties_as_object(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    await _seed_node(pool, title="Context F042", properties=_PROPS)
    async with mcp_client(mcp_app) as client:
        p = await _call(client, admin_token, "context_load", {"context": "dev"})
    node = next(n for n in p["nodes"] if n["title"] == "Context F042")
    assert node["properties"] == _PROPS


@pytest.mark.asyncio
async def test_search_entities_returns_properties_as_object(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    await _seed_node(pool, title="Capybara lexical hit", properties=_PROPS)
    async with mcp_client(mcp_app) as client:
        p = await _call(client, admin_token, "search_entities",
                        {"query": "capybara", "rerank": False})
    [hit] = p["hits"]
    # Seeded rows carry no embedding, so the hit comes from the lexical leg
    # (retrieval/lexical.py hands back raw rows — jsonb as text).
    assert hit["lexical_rank"] is not None
    assert hit["node"]["properties"] == _PROPS


@pytest.mark.asyncio
async def test_link_entities_and_get_related_return_properties_as_objects(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    src = await _seed_node(pool, title="Link src F042")
    dst = await _seed_node(pool, title="Link dst F042", properties=_PROPS)
    async with mcp_client(mcp_app) as client:
        linked = await _call(client, admin_token, "link_entities", {
            "src_id": src, "dst_id": dst, "label": "depends_on",
            "context": "dev", "properties": {"why": "x"}})
        related = await _call(client, admin_token, "get_related", {"id": src})
    assert linked["edge"]["properties"] == {"why": "x"}
    [edge] = related["edges"]
    assert edge["properties"] == {"why": "x"}
    assert edge["peer"]["properties"] == _PROPS


@pytest.mark.asyncio
async def test_update_entity_returns_properties_as_object(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    nid = await _seed_node(pool, title="Update F042", properties=_PROPS)
    async with mcp_client(mcp_app) as client:
        p = await _call(client, admin_token, "update_entity", {
            "id": nid, "expected_version": 1,
            "properties": {**_PROPS, "status": "done"}})
    assert p["node"]["properties"] == {**_PROPS, "status": "done"}


@pytest.mark.asyncio
async def test_get_then_update_roundtrip_merges_one_key(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    """The F006 workflow agents are told to follow: read the whole object,
    change one key, send the full merged dict back. Before F042 the read
    step handed out a string, so ``{**p, ...}`` was impossible."""
    async with mcp_client(mcp_app) as client:
        saved = await _call(client, admin_token, "save_entity", {
            "title": "Roundtrip F042", "context": "dev", "kind": "concept",
            "properties": _PROPS})
        nid = saved["node"]["id"]
        p = (await _call(client, admin_token, "get_entity", {"id": nid}))["properties"]
        await _call(client, admin_token, "update_entity", {
            "id": nid, "expected_version": 1,
            "properties": {**p, "status": "done"}})
        after = await _call(client, admin_token, "get_entity", {"id": nid})
    assert after["properties"] == {**_PROPS, "status": "done"}
    assert after["version"] == 2


@pytest.mark.asyncio
async def test_update_entity_still_accepts_properties_as_json_string(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    """Compatibility pin: clients that learned to send the string form keep
    working. The tolerance comes from the MCP SDK (pre_parse_json in
    fastmcp func_metadata), not from ocellio — an SDK upgrade that drops it
    must show up here, not in production."""
    nid = await _seed_node(pool, title="String F042", properties=_PROPS)
    async with mcp_client(mcp_app) as client:
        await _call(client, admin_token, "update_entity", {
            "id": nid, "expected_version": 1,
            "properties": '{"status": "done"}'})
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT jsonb_typeof(properties) AS t, properties->>'status' AS s "
            "FROM nodes WHERE id = $1::uuid", nid)
    assert (row["t"], row["s"]) == ("object", "done")


@pytest.mark.asyncio
async def test_writes_store_jsonb_objects_not_encoded_strings(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    """Guard against fixing F042 with a jsonb codec on the pool: the write
    paths send json.dumps(...)::jsonb, which a codec would encode a second
    time into a jsonb *string* — jsonb_typeof 'string', ->> NULL."""
    project = await _seed_node(pool, title="Project guard", kind="project")
    async with mcp_client(mcp_app) as client:
        p = await _call(client, admin_token, "save_entity", {
            "title": "Guard F042", "context": "dev", "kind": "concept",
            "properties": _PROPS, "part_of": project})
    nid = p["node"]["id"]
    async with pool.acquire() as conn:
        node = await conn.fetchrow(
            "SELECT jsonb_typeof(properties) AS t, properties->>'status' AS s "
            "FROM nodes WHERE id = $1::uuid", nid)
        edge_t = await conn.fetchval(
            "SELECT jsonb_typeof(properties) FROM edges WHERE src_id = $1::uuid",
            nid)
        event = await conn.fetchrow(
            "SELECT jsonb_typeof(payload) AS t, "
            "jsonb_typeof(payload->'properties') AS pt FROM events "
            "WHERE event_type = 'node_created' AND target_id = $1::uuid", nid)
    assert (node["t"], node["s"]) == ("object", "open")
    assert edge_t == "object"
    assert (event["t"], event["pt"]) == ("object", "object")


async def _seed_json_null_node(pool: asyncpg.Pool, title: str) -> str:
    """A legacy row holding jsonb 'null' — unreachable through today's
    writers (CreateNode.properties is a dict), so it is set by SQL."""
    nid = await _seed_node(pool, title=title)
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE nodes SET properties = 'null'::jsonb WHERE id = $1::uuid", nid)
    return nid


@pytest.mark.asyncio
async def test_get_entity_reads_stored_json_null_as_empty_object(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    nid = await _seed_json_null_node(pool, "Legacy null get")
    async with mcp_client(mcp_app) as client:
        p = await _call(client, admin_token, "get_entity", {"id": nid})
    assert p["properties"] == {}


@pytest.mark.asyncio
async def test_search_entities_survives_stored_json_null(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    """The default is_eval filter calls .get on the decoded properties; a
    jsonb 'null' row used to crash the whole search with
    "'NoneType' object has no attribute 'get'"."""
    await _seed_json_null_node(pool, "Wombat legacy null")
    async with mcp_client(mcp_app) as client:
        p = await _call(client, admin_token, "search_entities",
                        {"query": "wombat", "rerank": False})
    [hit] = p["hits"]
    assert hit["node"]["properties"] == {}


# ---------------------------------------------------------------------------
# F006(a) — update_entity says that properties is replaced as a whole
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_entity_description_states_replace_semantics(
        mcp_app: ASGIApp, admin_token: str) -> None:
    """Agents only see the tool description. "Patch title/body/properties"
    read like a key-level merge and cost several sessions their properties
    (F006); the description has to say that properties is replaced whole."""
    async with mcp_client(mcp_app) as client:
        listed = await _mcp_request(client, admin_token, "tools/list", {})
    [tool] = [t for t in listed["result"]["tools"] if t["name"] == "update_entity"]
    description = tool["description"]
    assert "properties REPLACES the whole object" in description
    assert "read it first (get_entity)" in description
    assert "{} clears all keys" in description


@pytest.mark.parametrize(("change", "expected"), [
    ({"properties": {"status": "done"}}, {"status": "done"}),
    ({"title": "Renamed F006a"}, _PROPS),
    ({"properties": {}}, {}),
], ids=["partial-replaces-whole", "omitted-keeps", "empty-clears"])
@pytest.mark.asyncio
async def test_update_entity_properties_behave_as_described(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str,
        change: dict[str, Any], expected: dict[str, Any]) -> None:
    """The description is a contract agents act on, so its three promises are
    pinned as behaviour, not only as wording. "empty-clears" hangs on
    core.update_node keeping {} in the patch (``v is not None``); a
    truthiness filter there would turn {} into a silent no-op."""
    nid = await _seed_node(pool, title="Replace F006a", properties=_PROPS)
    async with mcp_client(mcp_app) as client:
        await _call(client, admin_token, "update_entity",
                    {"id": nid, "expected_version": 1, **change})
        after = await _call(client, admin_token, "get_entity", {"id": nid})
    assert after["properties"] == expected
    assert after["version"] == 2
