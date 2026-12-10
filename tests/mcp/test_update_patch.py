"""F006(b) + F011 — update_entity(properties_patch=...) and its contract gate.

properties replaces the whole object; properties_patch merges top-level keys
into the stored one and a null value deletes its key. The merge itself lives
in core.update_node (tests/test_properties_patch.py pins its semantics, event
form, rebuild and revert); this file pins what an agent sees: the parameter,
its exclusivity with properties (invalid_argument), version_conflict, and the
tool description that is the only documentation agents read.

F011 (Task 06a7ef74): a property write runs the kind-contract warn gate on
the RESULTING properties, without required_edge_missing (an update carries no
edges); violations are contract_violation hints and the write persists.

Same end-to-end harness as test_properties_object: real testcontainer
Postgres + full MCP JSON-RPC over the streamable-http app, real bearer auth.
"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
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
from ocellio.mcp.server import create_mcp_server


# ---------------------------------------------------------------------------
# Harness (mirrors test_properties_object.py)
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


async def _call_raw(client: httpx.AsyncClient, token: str, tool: str,
                    args: dict[str, Any]) -> dict[str, Any]:
    """tools/call and return the decoded payload, error envelope included."""
    result = await _mcp_request(client, token, "tools/call",
                                {"name": tool, "arguments": args})
    for block in result.get("result", {}).get("content", []):
        if block.get("type") == "text":
            try:
                return json.loads(block["text"])
            except json.JSONDecodeError:
                # An exception escaping the tool reaches the client as plain
                # SDK text ("Error executing tool ..."), not as an envelope.
                pytest.fail(f"tool result is no JSON: {block['text']!r}")
    pytest.fail(f"no text content in MCP result: {result!r}")


async def _call(client: httpx.AsyncClient, token: str, tool: str,
                args: dict[str, Any]) -> dict[str, Any]:
    """tools/call and return the decoded payload; an error envelope fails."""
    payload = await _call_raw(client, token, tool, args)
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


async def _seed_node(pool: asyncpg.Pool, *, title: str, kind: str,
                     properties: dict[str, Any]) -> str:
    nid = str(uuid7())
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO nodes (id, kind, title, body, properties, context,
                                  status, last_event_seq)
               VALUES ($1::uuid,$2,$3,NULL,$4::jsonb,'dev','active',0)""",
            nid, kind, title, json.dumps(properties))
    return nid


_TASK = {"status": "open", "priority": "P1", "owner": "owner"}


# ---------------------------------------------------------------------------
# F006(b) — properties_patch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_entity_description_explains_replace_and_patch(
        mcp_app: ASGIApp, admin_token: str) -> None:
    """Agents only see the tool description and schema: both ways to write
    properties, and that they exclude each other, have to be stated there."""
    async with mcp_client(mcp_app) as client:
        listed = await _mcp_request(client, admin_token, "tools/list", {})
    [tool] = [t for t in listed["result"]["tools"] if t["name"] == "update_entity"]
    description = tool["description"]
    assert "properties REPLACES the whole object" in description
    assert "properties_patch MERGES" in description
    assert "a null value deletes its key" in description
    # {} is no no-op for the node: an agent that keeps its old
    # expected_version after it would run into version_conflict.
    assert ("{} leaves properties unchanged (the update still bumps the "
            "version)") in description
    assert "Pass properties or properties_patch, not both" in description
    assert "properties_patch" in tool["inputSchema"]["properties"]


@pytest.mark.parametrize(("delta", "expected"), [
    ({"status": "done", "reviewer": "laptop"},
     {**_TASK, "status": "done", "reviewer": "laptop"}),
    ({"owner": None}, {"status": "open", "priority": "P1"}),
    ({}, _TASK),
], ids=["merge-keeps-other-keys", "null-deletes-key", "empty-keeps-properties"])
@pytest.mark.asyncio
async def test_update_entity_properties_patch_merges(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str,
        delta: dict[str, Any], expected: dict[str, Any]) -> None:
    nid = await _seed_node(pool, title="Patch F006b", kind="task",
                           properties=_TASK)
    async with mcp_client(mcp_app) as client:
        updated = await _call(client, admin_token, "update_entity", {
            "id": nid, "expected_version": 1, "properties_patch": delta})
        after = await _call(client, admin_token, "get_entity", {"id": nid})
    assert updated["node"]["properties"] == expected
    assert after["properties"] == expected
    # Every accepted update bumps the version — {} included, like an update
    # that names no field.
    assert after["version"] == 2


@pytest.mark.asyncio
async def test_update_entity_rejects_properties_with_properties_patch(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    nid = await _seed_node(pool, title="Both F006b", kind="task",
                           properties=_TASK)
    async with mcp_client(mcp_app) as client:
        refused = await _call_raw(client, admin_token, "update_entity", {
            "id": nid, "expected_version": 1,
            "properties": {"status": "done"},
            "properties_patch": {"priority": "P2"}})
        after = await _call(client, admin_token, "get_entity", {"id": nid})
    assert refused["error"]["domain_code"] == "invalid_argument", refused
    assert "properties_patch" in refused["error"]["message"]
    assert (after["properties"], after["version"]) == (_TASK, 1)


@pytest.mark.asyncio
async def test_update_entity_properties_patch_with_stale_version_conflicts(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    nid = await _seed_node(pool, title="Stale F006b", kind="task",
                           properties=_TASK)
    async with mcp_client(mcp_app) as client:
        await _call(client, admin_token, "update_entity", {
            "id": nid, "expected_version": 1, "title": "moved on"})
        stale = await _call_raw(client, admin_token, "update_entity", {
            "id": nid, "expected_version": 1,
            "properties_patch": {"status": "done"}})
        after = await _call(client, admin_token, "get_entity", {"id": nid})
    assert stale["error"]["domain_code"] == "version_conflict", stale
    assert stale["error"]["data"]["current_version"] == 2
    assert after["properties"] == _TASK


@pytest.mark.asyncio
async def test_update_entity_patch_onto_non_object_is_invalid_operation(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    """A legacy row whose properties are no JSON object has no keys to merge
    into. core refuses loudly; the agent must get an actionable
    invalid_operation (send properties instead), not internal_error."""
    nid = await _seed_node(pool, title="Array F006b", kind="task",
                           properties={})
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE nodes SET properties = '[1, 2]'::jsonb WHERE id = $1::uuid",
            nid)
    async with mcp_client(mcp_app) as client:
        refused = await _call_raw(client, admin_token, "update_entity", {
            "id": nid, "expected_version": 1,
            "properties_patch": {"status": "open"}})
    assert refused["error"]["domain_code"] == "invalid_operation", refused
    assert "send the full object via properties" in refused["error"]["message"]


@pytest.mark.asyncio
async def test_update_entity_with_a_key_spent_on_another_event_is_invalid_operation(
        mcp_app: ASGIApp, admin_token: str) -> None:
    """A key already spent on a different event (here the node's own create)
    is no replay of this update. core refuses it loudly; since F006(b) the
    agent gets invalid_operation (use a fresh key) as in save_entity, where
    it used to be internal_error."""
    key = "f006b-spent-key"  # gitleaks:allow — synthetic idempotency key
    async with mcp_client(mcp_app) as client:
        saved = await _call(client, admin_token, "save_entity", {
            "title": "Key F006b", "kind": "task", "context": "dev",
            "properties": _TASK, "idempotency_key": key})
        nid = saved["node"]["id"]
        refused = await _call_raw(client, admin_token, "update_entity", {
            "id": nid, "expected_version": 1, "title": "never written",
            "idempotency_key": key})
        after = await _call(client, admin_token, "get_entity", {"id": nid})
    assert refused["error"]["domain_code"] == "invalid_operation", refused
    assert "already used for a different operation" in refused["error"]["message"]
    assert (after["title"], after["version"]) == ("Key F006b", 1)


# ---------------------------------------------------------------------------
# F011 — contract warn gate on the RESULTING properties
# ---------------------------------------------------------------------------


def _hint_fields(payload: dict[str, Any]) -> list[str]:
    hints = [h for h in payload["hints"] if h["kind"] == "contract_violation"]
    return sorted(h["field"] for h in hints)


@pytest.mark.asyncio
async def test_update_entity_description_mentions_contract_hints(
        mcp_app: ASGIApp, admin_token: str) -> None:
    async with mcp_client(mcp_app) as client:
        listed = await _mcp_request(client, admin_token, "tools/list", {})
    [tool] = [t for t in listed["result"]["tools"] if t["name"] == "update_entity"]
    assert "contract_violation hints" in tool["description"]


@pytest.mark.asyncio
async def test_patch_to_status_outside_the_enum_warns_and_persists(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    nid = await _seed_node(pool, title="Backlog F011", kind="task",
                           properties=_TASK)
    async with mcp_client(mcp_app) as client:
        updated = await _call(client, admin_token, "update_entity", {
            "id": nid, "expected_version": 1,
            "properties_patch": {"status": "backlog"}})
        after = await _call(client, admin_token, "get_entity", {"id": nid})
    [hint] = updated["hints"]
    assert (hint["kind"], hint["field"]) == ("contract_violation", "status")
    assert "'backlog'" in hint["message"]
    # Warn mode: the write goes through.
    assert (after["properties"]["status"], after["version"]) == ("backlog", 2)


@pytest.mark.asyncio
async def test_replace_with_off_contract_task_properties_gives_one_hint_each(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    nid = await _seed_node(pool, title="Off contract F011", kind="task",
                           properties=_TASK)
    off_contract = {"status": "backlog", "priority": "high"}
    async with mcp_client(mcp_app) as client:
        updated = await _call(client, admin_token, "update_entity", {
            "id": nid, "expected_version": 1, "properties": off_contract})
        after = await _call(client, admin_token, "get_entity", {"id": nid})
    assert _hint_fields(updated) == ["priority", "status"]
    assert after["properties"] == off_contract


@pytest.mark.parametrize("change", [
    {"properties": {"status": "in_progress", "priority": "P2"}},
    {"properties_patch": {"status": "done", "outcome": "shipped"}},
], ids=["replace", "patch"])
@pytest.mark.asyncio
async def test_conforming_task_update_has_no_hints(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str,
        change: dict[str, Any]) -> None:
    nid = await _seed_node(pool, title="Conforming F011", kind="task",
                           properties=_TASK)
    async with mcp_client(mcp_app) as client:
        updated = await _call(client, admin_token, "update_entity", {
            "id": nid, "expected_version": 1, **change})
    assert updated["hints"] == []


@pytest.mark.parametrize("change", [
    {"properties_patch": {"note": "x"}},
    {"properties": {"sha": "abc1234", "note": "x"}},
], ids=["patch", "replace"])
@pytest.mark.asyncio
async def test_commit_update_keeping_sha_has_no_hints(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str,
        change: dict[str, Any]) -> None:
    """An update carries no edges, so the commit contract's required
    implements edge would fire on every update — required_edge_missing is
    filtered. The patch case also shows the gate reads the resulting
    properties: the delta {"note"} alone lacks the required sha."""
    nid = await _seed_node(pool, title="Commit F011", kind="commit",
                           properties={"sha": "abc1234"})
    async with mcp_client(mcp_app) as client:
        updated = await _call(client, admin_token, "update_entity", {
            "id": nid, "expected_version": 1, **change})
    assert updated["hints"] == []


@pytest.mark.asyncio
async def test_commit_patch_removing_sha_warns_on_the_resulting_properties(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    nid = await _seed_node(pool, title="Commit no sha F011", kind="commit",
                           properties={"sha": "abc1234", "note": "x"})
    async with mcp_client(mcp_app) as client:
        updated = await _call(client, admin_token, "update_entity", {
            "id": nid, "expected_version": 1,
            "properties_patch": {"sha": None}})
    assert _hint_fields(updated) == ["sha"]
    assert updated["node"]["properties"] == {"note": "x"}


@pytest.mark.asyncio
async def test_patch_replay_returns_current_state_and_judges_it(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    """A retried patch (same idempotency_key) must not merge a second time:
    another writer moved status on in between, and the retry hands back that
    current state without a new event. The gate judges the state it returns,
    so the other writer's off-contract status is what the hint names."""
    nid = await _seed_node(pool, title="Replay F006b", kind="task",
                           properties=_TASK)
    retried = {"id": nid, "expected_version": 1,
               "properties_patch": {"status": "done"},
               "idempotency_key": "f006b-replay"}

    async def node_events() -> int:
        async with pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT count(*) FROM events WHERE target_id = $1::uuid", nid)

    async with mcp_client(mcp_app) as client:
        first = await _call(client, admin_token, "update_entity", retried)
        await _call(client, admin_token, "update_entity", {
            "id": nid, "expected_version": 2,
            "properties_patch": {"status": "backlog"}})
        events_before = await node_events()
        replay = await _call(client, admin_token, "update_entity", retried)
        events_after = await node_events()
    assert first["hints"] == []
    assert replay["node"]["properties"] == {**_TASK, "status": "backlog"}
    assert (replay["node"]["version"], events_after) == (3, events_before)
    [hint] = replay["hints"]
    assert (hint["kind"], hint["field"]) == ("contract_violation", "status")
    assert "'backlog'" in hint["message"]


@pytest.mark.asyncio
async def test_replay_onto_non_object_properties_hints_instead_of_crashing(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str) -> None:
    """A replay hands back the node as stored now, and the gate judges that.
    No writer stores non-object properties, but a legacy row edited by SQL
    can: validate_node_write would call .get on the list and the call would
    die with a bare SDK error. The gate names the shape as a hint instead."""
    nid = await _seed_node(pool, title="Commit legacy F011", kind="commit",
                           properties={"sha": "abc1234"})
    change = {"id": nid, "expected_version": 1,
              "properties": {"sha": "abc1234", "note": "x"},
              "idempotency_key": "f011-replay-non-object"}
    async with mcp_client(mcp_app) as client:
        await _call(client, admin_token, "update_entity", change)
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE nodes SET properties = '[1, 2]'::jsonb "
                "WHERE id = $1::uuid", nid)
        replay = await _call(client, admin_token, "update_entity", change)
    assert (replay["node"]["properties"], replay["node"]["version"]) == ([1, 2], 2)
    [hint] = replay["hints"]
    assert (hint["kind"], hint["field"]) == ("contract_violation", "properties")
    assert "not a JSON object" in hint["message"]


@pytest.mark.parametrize("change", [
    {"title": "Renamed F011"},
    {"properties_patch": {}},
], ids=["title-only", "empty-patch"])
@pytest.mark.asyncio
async def test_update_writing_no_properties_runs_no_gate(
        pool: asyncpg.Pool, mcp_app: ASGIApp, admin_token: str,
        change: dict[str, Any]) -> None:
    """The gate judges property writes (Task 06a7ef74: when properties is
    passed). A title-only update, and an empty patch that names no key, leave
    a node's legacy vocabulary untouched and stay silent."""
    nid = await _seed_node(pool, title="Legacy F011", kind="task",
                           properties={"status": "backlog"})
    async with mcp_client(mcp_app) as client:
        updated = await _call(client, admin_token, "update_entity", {
            "id": nid, "expected_version": 1, **change})
    assert updated["hints"] == []
