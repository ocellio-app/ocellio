"""
Task 3 — Read tools integration tests.

Tools covered:
  context_load, search_entities, get_entity, get_related,
  list_kinds, list_relations

All tests use a real testcontainer Postgres + full MCP JSON-RPC protocol.

Test matrix:
  - admin token: unrestricted read over all contexts.
  - context-scoped token (contexts=["dev"]): cannot read "other" context.
  - read-only token: no context restriction, but cannot write.
  - secret entities are NEVER returned by any read tool for non-admin.

No mocking of resolve_request_scope — real bearer auth end-to-end.
"""
from __future__ import annotations

import json
import pytest
import httpx
import anyio
from contextlib import asynccontextmanager
from httpx import ASGITransport

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_personal_token
from ocellio.embed.client import StubEmbedder
from ocellio.mcp.formatting import PREVIEW_LEN
from ocellio.mcp.server import create_mcp_server
from mcp.server.transport_security import TransportSecuritySettings


# ---------------------------------------------------------------------------
# ASGI lifespan helper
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


# ---------------------------------------------------------------------------
# JSON-RPC helpers
# ---------------------------------------------------------------------------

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


def _extract_tool_payload(result: dict) -> dict | None:
    rpc_result = result.get("result", {})
    if not isinstance(rpc_result, dict):
        return None
    content = rpc_result.get("content", [])
    for block in content:
        if block.get("type") == "text":
            try:
                return json.loads(block["text"])
            except (json.JSONDecodeError, KeyError):
                return {"_raw": block["text"]}
    return None


def _result_is_error(result: dict) -> bool:
    if "error" in result:
        return True
    rpc_result = result.get("result", {})
    if isinstance(rpc_result, dict) and rpc_result.get("isError"):
        return True
    return False


async def _mcp_call(
    client: httpx.AsyncClient,
    token: str | None,
    tool: str,
    args: dict,
    *,
    req_id: int = 10,
) -> dict:
    headers = dict(_JSONRPC_HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"

    init_resp = await client.post(
        "/",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0.0.1"},
            },
        },
    )
    assert init_resp.status_code in (200, 202), (
        f"init failed {init_resp.status_code}: {init_resp.text}"
    )

    session_id = init_resp.headers.get("mcp-session-id")
    if session_id:
        headers["mcp-session-id"] = session_id

    notif_resp = await client.post(
        "/",
        headers=headers,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert notif_resp.status_code in (200, 202)

    call_resp = await client.post(
        "/",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        },
    )
    assert call_resp.status_code == 200, (
        f"call failed {call_resp.status_code}: {call_resp.text}"
    )
    return _parse_response(call_resp)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def admin_token(pool):
    """Bootstrap a fresh admin pt_ token."""
    plaintext = generate_personal_token()
    token_hash = hash_token(plaintext)
    await ensure_admin(pool, token_hash)
    return plaintext


@pytest.fixture
async def read_token(pool, admin_token):
    """Read-only token — no context/kind restriction."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id FROM users ORDER BY created_at LIMIT 1"
        )
        user_id = row["id"]
        plaintext = generate_personal_token()
        await create_personal_token(
            conn,
            user_id=user_id,
            token_hash=hash_token(plaintext),
            scope=Scope(permission="read", contexts=None, kinds=None),
            label="test-read-only",
        )
    return plaintext


@pytest.fixture
async def dev_write_token(pool, admin_token):
    """Write token scoped strictly to context 'dev'."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id FROM users ORDER BY created_at LIMIT 1"
        )
        user_id = row["id"]
        plaintext = generate_personal_token()
        await create_personal_token(
            conn,
            user_id=user_id,
            token_hash=hash_token(plaintext),
            scope=Scope(permission="write", contexts=["dev"], kinds=None),
            label="test-dev-write",
        )
    return plaintext


@pytest.fixture
async def dev_read_token(pool, admin_token):
    """Read-only token scoped to context 'dev' only."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id FROM users ORDER BY created_at LIMIT 1"
        )
        user_id = row["id"]
        plaintext = generate_personal_token()
        await create_personal_token(
            conn,
            user_id=user_id,
            token_hash=hash_token(plaintext),
            scope=Scope(permission="read", contexts=["dev"], kinds=None),
            label="test-dev-read",
        )
    return plaintext


def _make_mcp_app(pool):
    embedder = StubEmbedder()
    no_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    server = create_mcp_server(pool, embedder, transport_security=no_security)
    return server.streamable_http_app()


@pytest.fixture
def mcp_app(pool):
    return _make_mcp_app(pool)


# ---------------------------------------------------------------------------
# context_load — Task 3 specific coverage
# ---------------------------------------------------------------------------


class TestContextLoadReadTools:
    """Task 3: context_load — scope isolation + secret count transparency."""

    @pytest.mark.asyncio
    async def test_total_active_counts_before_secret_drop(
        self, pool, admin_token, mcp_app
    ):
        """
        total_active counts ALL active nodes including secrets.
        returned counts only non-secret nodes.
        The delta tells the agent how many are hidden by the secret gate.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                # Create 2 visible + 1 secret node in the same context.
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Visible1", "context": "dev", "kind": "fact"},
                )
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Visible2", "context": "dev", "kind": "concept"},
                )
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "HiddenSecret", "context": "dev", "kind": "secret"},
                )
                result = await _mcp_call(
                    client, admin_token, "context_load",
                    {"context": "dev"},
                )

        payload = _extract_tool_payload(result)
        assert payload is not None
        assert not _result_is_error(result)

        # total_active includes the secret; returned excludes it.
        total = payload["total_active"]
        returned = payload["returned"]
        assert total == 3, f"expected 3 total (2 visible + 1 secret), got {total}"
        assert returned == 2, f"expected 2 returned (secrets dropped), got {returned}"
        assert total > returned, "delta must be positive (hidden count > 0)"

        # The secret title must not appear in the node list.
        titles = [n["title"] for n in payload["nodes"]]
        assert "HiddenSecret" not in titles
        assert "Visible1" in titles
        assert "Visible2" in titles

    @pytest.mark.asyncio
    async def test_context_load_kinds_filter(self, pool, admin_token, mcp_app):
        """Passing kinds= restricts context_load results to those kinds."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "FactNode", "context": "dev", "kind": "fact"},
                )
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "ConceptNode", "context": "dev", "kind": "concept"},
                )
                result = await _mcp_call(
                    client, admin_token, "context_load",
                    {"context": "dev", "kinds": ["fact"]},
                )

        payload = _extract_tool_payload(result)
        assert payload is not None
        titles = [n["title"] for n in payload["nodes"]]
        assert "FactNode" in titles
        assert "ConceptNode" not in titles

    @pytest.mark.asyncio
    async def test_context_load_dev_token_cannot_read_other_context(
        self, pool, admin_token, dev_read_token, mcp_app
    ):
        """
        A token scoped to context='dev' must get a permission error
        when loading context='other'.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, dev_read_token, "context_load",
                    {"context": "other"},
                )

        payload = _extract_tool_payload(result)
        assert payload is not None
        assert "error" in payload, (
            f"expected permission error for out-of-scope context, got: {payload}"
        )

    @pytest.mark.asyncio
    async def test_context_load_dev_token_can_read_own_context(
        self, pool, admin_token, dev_read_token, mcp_app
    ):
        """A token scoped to 'dev' can successfully load context='dev'."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                # Admin creates a node in 'dev'
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "DevNode", "context": "dev", "kind": "fact"},
                )
                result = await _mcp_call(
                    client, dev_read_token, "context_load",
                    {"context": "dev"},
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        assert payload is not None
        titles = [n["title"] for n in payload["nodes"]]
        assert "DevNode" in titles


# ---------------------------------------------------------------------------
# search_entities — Task 3 specific coverage
# ---------------------------------------------------------------------------


class TestSearchEntitiesReadTools:
    """Task 3: search_entities — scope.contexts injection + secret filtering."""

    @pytest.mark.asyncio
    async def test_search_scoped_token_cannot_see_other_context(
        self, pool, admin_token, dev_read_token
    ):
        """
        A token with scope.contexts=['dev'] must NOT see nodes from 'other' context
        even without an explicit context parameter in the search call.
        The MCP tool must inject scope.contexts automatically.
        """
        from ocellio.embed.worker import run_once

        # Create a node in the out-of-scope context 'other'.
        app1 = _make_mcp_app(pool)
        async with run_lifespan(app1):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app1),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {
                        "title": "OutOfScopeNode xyzunique",
                        "context": "other",
                        "kind": "fact",
                    },
                )
                other_node_id = _extract_tool_payload(cr)["node"]["id"]

        # Embed the node.
        await run_once(pool, StubEmbedder())

        # Search with dev-scoped token — must not find the 'other' context node.
        app2 = _make_mcp_app(pool)
        async with run_lifespan(app2):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app2),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, dev_read_token, "search_entities",
                    {"query": "OutOfScopeNode xyzunique", "rerank": False},
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        assert payload is not None
        ids = [h["node"]["id"] for h in payload.get("hits", [])]
        assert other_node_id not in ids, (
            "context-scoped token must not see nodes from out-of-scope context"
        )

    @pytest.mark.asyncio
    async def test_search_scoped_token_sees_own_context(
        self, pool, admin_token, dev_read_token
    ):
        """A token scoped to 'dev' CAN find nodes in 'dev' via search."""
        from ocellio.embed.worker import run_once

        app1 = _make_mcp_app(pool)
        async with run_lifespan(app1):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app1),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {
                        "title": "DevContextVisible xyzdev",
                        "context": "dev",
                        "kind": "fact",
                    },
                )
                dev_node_id = _extract_tool_payload(cr)["node"]["id"]

        await run_once(pool, StubEmbedder())

        app2 = _make_mcp_app(pool)
        async with run_lifespan(app2):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app2),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, dev_read_token, "search_entities",
                    {"query": "DevContextVisible xyzdev", "rerank": False},
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        ids = [h["node"]["id"] for h in payload.get("hits", [])]
        assert dev_node_id in ids, (
            "context-scoped token must see nodes from its own context"
        )

    @pytest.mark.asyncio
    async def test_search_out_of_scope_explicit_context_param_denied(
        self, pool, admin_token, dev_read_token, mcp_app
    ):
        """
        Passing context='other' explicitly with a dev-scoped token must
        return a permission error, not results.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, dev_read_token, "search_entities",
                    {"query": "anything", "context": "other", "rerank": False},
                )

        payload = _extract_tool_payload(result)
        assert payload is not None
        assert "error" in payload, (
            f"expected permission error for explicit out-of-scope context, got: {payload}"
        )

    @pytest.mark.asyncio
    async def test_search_secret_never_returned_by_read_token(
        self, pool, admin_token, read_token
    ):
        """Secret node is silently absent from search results for read token."""
        from ocellio.embed.worker import run_once

        app1 = _make_mcp_app(pool)
        async with run_lifespan(app1):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app1),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {
                        "title": "SecretSearchTarget xyzpass",
                        "context": "dev",
                        "kind": "secret",
                    },
                )
                secret_id = _extract_tool_payload(cr)["node"]["id"]

        await run_once(pool, StubEmbedder())

        app2 = _make_mcp_app(pool)
        async with run_lifespan(app2):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app2),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, read_token, "search_entities",
                    {"query": "SecretSearchTarget xyzpass", "rerank": False},
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        ids = [h["node"]["id"] for h in payload.get("hits", [])]
        assert secret_id not in ids, "secret node must never appear in read-token search results"

    @pytest.mark.asyncio
    async def test_search_rerank_false_returns_results(
        self, pool, admin_token
    ):
        """search_entities with rerank=False returns results without calling sidecar."""
        from ocellio.embed.worker import run_once

        app1 = _make_mcp_app(pool)
        async with run_lifespan(app1):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app1),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {
                        "title": "NoRerankTest xyznorerank",
                        "context": "dev",
                        "kind": "fact",
                    },
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

        await run_once(pool, StubEmbedder())

        app2 = _make_mcp_app(pool)
        async with run_lifespan(app2):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app2),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, admin_token, "search_entities",
                    {"query": "NoRerankTest xyznorerank", "rerank": False},
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        assert payload is not None
        # Should succeed and return the node.
        ids = [h["node"]["id"] for h in payload.get("hits", [])]
        assert node_id in ids


# ---------------------------------------------------------------------------
# get_entity — Task 3 specific coverage
# ---------------------------------------------------------------------------


class TestGetEntityReadTools:
    """Task 3: get_entity — context scope + secret leak-free gate."""

    @pytest.mark.asyncio
    async def test_get_entity_context_scoped_token_denied_for_other_context(
        self, pool, admin_token, dev_read_token, mcp_app
    ):
        """
        A token scoped to context='dev' must get a permission error
        when fetching a node in context='other'.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                # Admin creates a node in 'other' context.
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "OtherContextNode", "context": "other", "kind": "fact"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                # dev_read_token tries to get it — must fail.
                gr = await _mcp_call(
                    client, dev_read_token, "get_entity",
                    {"id": node_id},
                )

        payload = _extract_tool_payload(gr)
        assert payload is not None
        assert "error" in payload, (
            f"expected permission error for out-of-scope context, got: {payload}"
        )

    @pytest.mark.asyncio
    async def test_get_entity_secret_returns_not_found_for_read_token(
        self, pool, admin_token, read_token, mcp_app
    ):
        """Secret node is indistinguishable from missing for a non-admin token."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "SecretGetTest", "context": "dev", "kind": "secret"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                gr = await _mcp_call(
                    client, read_token, "get_entity", {"id": node_id},
                )

        payload = _extract_tool_payload(gr)
        assert payload is not None
        # Must return an error (not_found — no leak of existence).
        assert "error" in payload
        assert payload["error"].get("domain_code") == "not_found"

    @pytest.mark.asyncio
    async def test_get_entity_secret_returned_to_admin(
        self, pool, admin_token, mcp_app
    ):
        """Admin token can read secret nodes via get_entity."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "AdminSecretAccess", "context": "dev", "kind": "secret"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                gr = await _mcp_call(
                    client, admin_token, "get_entity", {"id": node_id},
                )

        assert not _result_is_error(gr)
        payload = _extract_tool_payload(gr)
        assert payload is not None
        assert payload["kind"] == "secret"
        assert payload["id"] == node_id

    @pytest.mark.asyncio
    async def test_get_entity_returns_full_body_not_preview(
        self, pool, admin_token, mcp_app
    ):
        """get_entity is the only tool that returns the untruncated body."""
        long_body = "C" * (PREVIEW_LEN + 100)
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "FullBodyNode", "context": "dev", "body": long_body},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                gr = await _mcp_call(
                    client, admin_token, "get_entity", {"id": node_id},
                )

        assert not _result_is_error(gr)
        payload = _extract_tool_payload(gr)
        assert payload is not None
        # Full body — NOT truncated to PREVIEW_LEN.
        assert payload["body"] == long_body
        assert len(payload["body"]) > PREVIEW_LEN

    @pytest.mark.asyncio
    async def test_get_entity_dev_token_can_read_dev_node(
        self, pool, admin_token, dev_read_token, mcp_app
    ):
        """Sanity: dev-scoped token CAN read a node in 'dev' context."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "DevReadable", "context": "dev", "kind": "fact"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                gr = await _mcp_call(
                    client, dev_read_token, "get_entity", {"id": node_id},
                )

        assert not _result_is_error(gr)
        payload = _extract_tool_payload(gr)
        assert payload is not None
        assert payload["title"] == "DevReadable"


# ---------------------------------------------------------------------------
# get_related — Task 3 specific coverage
# ---------------------------------------------------------------------------


class TestGetRelatedReadTools:
    """Task 3: get_related — secret peer exclusion + out-of-scope peer exclusion."""

    @pytest.mark.asyncio
    async def test_get_related_drops_peer_in_out_of_scope_context(
        self, pool, admin_token, dev_read_token, mcp_app
    ):
        """
        Peer nodes in a context outside the token's scope are silently dropped
        from the edge list (no error, just absent).
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                # Source node in 'dev' (in scope).
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "DevSource", "context": "dev"},
                )
                # Peer node in 'other' (out of scope for dev_read_token).
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "OtherPeer", "context": "other"},
                )
                src_id = _extract_tool_payload(r1)["node"]["id"]
                other_peer_id = _extract_tool_payload(r2)["node"]["id"]

                # Admin links them across contexts.
                await _mcp_call(
                    client, admin_token, "link_entities",
                    {
                        "src_id": src_id,
                        "dst_id": other_peer_id,
                        "label": "relates_to",
                        "context": "dev",
                    },
                )

                # dev_read_token fetches related — must NOT see the 'other' peer.
                gr = await _mcp_call(
                    client, dev_read_token, "get_related",
                    {"id": src_id},
                )

        assert not _result_is_error(gr)
        payload = _extract_tool_payload(gr)
        assert payload is not None
        peer_ids = [e["peer"]["id"] for e in payload.get("edges", [])]
        assert other_peer_id not in peer_ids, (
            "peer in out-of-scope context must be silently dropped"
        )

    @pytest.mark.asyncio
    async def test_get_related_includes_in_scope_peers(
        self, pool, admin_token, dev_read_token, mcp_app
    ):
        """
        Peers in 'dev' ARE included for the dev-scoped token.
        Ensures the out-of-scope filter doesn't accidentally drop everything.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "SrcDev", "context": "dev"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "DstDev", "context": "dev"},
                )
                src_id = _extract_tool_payload(r1)["node"]["id"]
                dst_id = _extract_tool_payload(r2)["node"]["id"]

                await _mcp_call(
                    client, admin_token, "link_entities",
                    {
                        "src_id": src_id,
                        "dst_id": dst_id,
                        "label": "depends_on",
                        "context": "dev",
                    },
                )

                gr = await _mcp_call(
                    client, dev_read_token, "get_related",
                    {"id": src_id},
                )

        assert not _result_is_error(gr)
        payload = _extract_tool_payload(gr)
        peer_ids = [e["peer"]["id"] for e in payload.get("edges", [])]
        assert dst_id in peer_ids, (
            "in-scope peer must appear in get_related for dev-scoped token"
        )

    @pytest.mark.asyncio
    async def test_get_related_secret_peer_dropped_for_read_token(
        self, pool, admin_token, read_token, mcp_app
    ):
        """Secret peers are silently absent for non-admin read tokens."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "PublicSource", "context": "dev", "kind": "fact"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "SecretTarget", "context": "dev", "kind": "secret"},
                )
                src_id = _extract_tool_payload(r1)["node"]["id"]
                secret_peer_id = _extract_tool_payload(r2)["node"]["id"]

                await _mcp_call(
                    client, admin_token, "link_entities",
                    {
                        "src_id": src_id,
                        "dst_id": secret_peer_id,
                        "label": "relates_to",
                        "context": "dev",
                    },
                )

                gr = await _mcp_call(
                    client, read_token, "get_related",
                    {"id": src_id},
                )

        payload = _extract_tool_payload(gr)
        peer_ids = [e["peer"]["id"] for e in payload.get("edges", [])]
        assert secret_peer_id not in peer_ids, (
            "secret peer must be silently dropped for non-admin read token"
        )

    @pytest.mark.asyncio
    async def test_get_related_direction_out_only(
        self, pool, admin_token, mcp_app
    ):
        """direction='out' returns only edges where source_id is the src."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "CenterNode", "context": "dev"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Child", "context": "dev"},
                )
                r3 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Parent", "context": "dev"},
                )
                center_id = _extract_tool_payload(r1)["node"]["id"]
                child_id = _extract_tool_payload(r2)["node"]["id"]
                parent_id = _extract_tool_payload(r3)["node"]["id"]

                # center → child (out edge from center)
                await _mcp_call(
                    client, admin_token, "link_entities",
                    {"src_id": center_id, "dst_id": child_id, "label": "has_child", "context": "dev"},
                )
                # parent → center (in edge at center)
                await _mcp_call(
                    client, admin_token, "link_entities",
                    {"src_id": parent_id, "dst_id": center_id, "label": "has_child", "context": "dev"},
                )

                # direction='out' should only return center→child, not parent→center.
                gr = await _mcp_call(
                    client, admin_token, "get_related",
                    {"id": center_id, "direction": "out"},
                )

        payload = _extract_tool_payload(gr)
        assert payload is not None
        edges = payload.get("edges", [])
        directions = [e["direction"] for e in edges]
        assert all(d == "out" for d in directions), (
            f"direction='out' should only return outgoing edges, got: {directions}"
        )
        peer_ids = [e["peer"]["id"] for e in edges]
        assert child_id in peer_ids, "child (out-edge peer) must appear"
        assert parent_id not in peer_ids, "parent (in-edge) must NOT appear with direction='out'"

    @pytest.mark.asyncio
    async def test_get_related_direction_in_only(
        self, pool, admin_token, mcp_app
    ):
        """direction='in' returns only edges where source_id is the dst."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "CenterIn", "context": "dev"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "ChildIn", "context": "dev"},
                )
                r3 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "ParentIn", "context": "dev"},
                )
                center_id = _extract_tool_payload(r1)["node"]["id"]
                child_id = _extract_tool_payload(r2)["node"]["id"]
                parent_id = _extract_tool_payload(r3)["node"]["id"]

                await _mcp_call(
                    client, admin_token, "link_entities",
                    {"src_id": center_id, "dst_id": child_id, "label": "has_child", "context": "dev"},
                )
                await _mcp_call(
                    client, admin_token, "link_entities",
                    {"src_id": parent_id, "dst_id": center_id, "label": "has_child", "context": "dev"},
                )

                gr = await _mcp_call(
                    client, admin_token, "get_related",
                    {"id": center_id, "direction": "in"},
                )

        payload = _extract_tool_payload(gr)
        edges = payload.get("edges", [])
        directions = [e["direction"] for e in edges]
        assert all(d == "in" for d in directions), (
            f"direction='in' should only return incoming edges, got: {directions}"
        )
        peer_ids = [e["peer"]["id"] for e in edges]
        assert parent_id in peer_ids, "parent (in-edge peer) must appear"
        assert child_id not in peer_ids, "child (out-edge) must NOT appear with direction='in'"


# ---------------------------------------------------------------------------
# list_kinds — Task 3 specific coverage
# ---------------------------------------------------------------------------


class TestListKindsReadTools:
    """Task 3: list_kinds — context filter + secret exclusion + scope check."""

    @pytest.mark.asyncio
    async def test_list_kinds_context_filter_narrows_results(
        self, pool, admin_token, mcp_app
    ):
        """
        When context='dev' is passed, only kinds observed in 'dev' are returned.
        A kind only seen in 'other' must be absent.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                # Create a node of kind 'fact' in 'dev'.
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "DevFact", "context": "dev", "kind": "fact"},
                )
                # Create a node of kind 'task' ONLY in 'other'.
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "OtherTask", "context": "other", "kind": "task"},
                )

                # list_kinds with context='dev' — 'task' must NOT appear.
                result = await _mcp_call(
                    client, admin_token, "list_kinds",
                    {"context": "dev"},
                )

        payload = _extract_tool_payload(result)
        assert payload is not None
        assert not _result_is_error(result)
        names = [k["name"] for k in payload["kinds"]]
        assert "fact" in names, "fact was created in dev, must appear"
        assert "task" not in names, "task was only in 'other', must not appear with context='dev'"

    @pytest.mark.asyncio
    async def test_list_kinds_secret_never_included(
        self, pool, admin_token, mcp_app
    ):
        """'secret' kind must never appear in list_kinds output regardless of token scope."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "PrivateData", "context": "dev", "kind": "secret"},
                )
                # Admin token — even admin must not see 'secret' in list_kinds.
                result = await _mcp_call(
                    client, admin_token, "list_kinds", {},
                )

        payload = _extract_tool_payload(result)
        names = [k["name"] for k in payload["kinds"]]
        assert "secret" not in names, "secret kind must never appear in list_kinds"

    @pytest.mark.asyncio
    async def test_list_kinds_context_out_of_scope_denied(
        self, pool, admin_token, dev_read_token, mcp_app
    ):
        """dev-scoped token cannot call list_kinds with context='other'."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, dev_read_token, "list_kinds",
                    {"context": "other"},
                )

        payload = _extract_tool_payload(result)
        assert payload is not None
        assert "error" in payload, (
            f"expected permission error for out-of-scope context, got: {payload}"
        )

    @pytest.mark.asyncio
    async def test_list_kinds_without_context_returns_all_observed(
        self, pool, admin_token, mcp_app
    ):
        """Without context filter, all non-secret kinds across all contexts are returned."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "F1", "context": "dev", "kind": "fact"},
                )
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "C1", "context": "other", "kind": "concept"},
                )
                result = await _mcp_call(
                    client, admin_token, "list_kinds", {},
                )

        payload = _extract_tool_payload(result)
        names = [k["name"] for k in payload["kinds"]]
        assert "fact" in names
        assert "concept" in names


# ---------------------------------------------------------------------------
# list_relations — Task 3 specific coverage
# ---------------------------------------------------------------------------


class TestListRelationsReadTools:
    """Task 3: list_relations — context filter + scope check."""

    @pytest.mark.asyncio
    async def test_list_relations_context_filter_narrows_results(
        self, pool, admin_token, mcp_app
    ):
        """
        When context='dev' is passed, only edge labels observed in 'dev' are returned.
        A label only used in 'other' must be absent.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                # Create two nodes in 'dev' and link them with 'part_of'.
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "D1", "context": "dev"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "D2", "context": "dev"},
                )
                n1 = _extract_tool_payload(r1)["node"]["id"]
                n2 = _extract_tool_payload(r2)["node"]["id"]
                await _mcp_call(
                    client, admin_token, "link_entities",
                    {"src_id": n1, "dst_id": n2, "label": "part_of", "context": "dev"},
                )

                # Create two nodes in 'other' and link with 'depends_on'.
                r3 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "O1", "context": "other"},
                )
                r4 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "O2", "context": "other"},
                )
                n3 = _extract_tool_payload(r3)["node"]["id"]
                n4 = _extract_tool_payload(r4)["node"]["id"]
                await _mcp_call(
                    client, admin_token, "link_entities",
                    {"src_id": n3, "dst_id": n4, "label": "depends_on", "context": "other"},
                )

                # list_relations for 'dev' only — 'depends_on' must be absent.
                result = await _mcp_call(
                    client, admin_token, "list_relations",
                    {"context": "dev"},
                )

        payload = _extract_tool_payload(result)
        assert payload is not None
        assert not _result_is_error(result)
        names = [r["name"] for r in payload["relations"]]
        assert "part_of" in names, "part_of was used in 'dev', must appear"
        assert "depends_on" not in names, "depends_on was only in 'other', must be absent"

    @pytest.mark.asyncio
    async def test_list_relations_context_out_of_scope_denied(
        self, pool, admin_token, dev_read_token, mcp_app
    ):
        """dev-scoped token cannot call list_relations with context='other'."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, dev_read_token, "list_relations",
                    {"context": "other"},
                )

        payload = _extract_tool_payload(result)
        assert payload is not None
        assert "error" in payload, (
            f"expected permission error for out-of-scope context, got: {payload}"
        )

    @pytest.mark.asyncio
    async def test_list_relations_dev_token_can_query_own_context(
        self, pool, admin_token, dev_read_token, mcp_app
    ):
        """dev-scoped token CAN call list_relations with context='dev'."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "LR1", "context": "dev"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "LR2", "context": "dev"},
                )
                n1 = _extract_tool_payload(r1)["node"]["id"]
                n2 = _extract_tool_payload(r2)["node"]["id"]
                await _mcp_call(
                    client, admin_token, "link_entities",
                    {"src_id": n1, "dst_id": n2, "label": "relates_to", "context": "dev"},
                )

                result = await _mcp_call(
                    client, dev_read_token, "list_relations",
                    {"context": "dev"},
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        assert payload is not None
        names = [r["name"] for r in payload.get("relations", [])]
        assert "relates_to" in names


# ---------------------------------------------------------------------------
# FIX C — scope.kinds enforcement on read tools
# ---------------------------------------------------------------------------


@pytest.fixture
async def fact_kinds_read_token(pool, admin_token):
    """Read token scoped to kinds=['fact'] only."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id FROM users ORDER BY created_at LIMIT 1"
        )
        user_id = row["id"]
        plaintext = generate_personal_token()
        await create_personal_token(
            conn,
            user_id=user_id,
            token_hash=hash_token(plaintext),
            scope=Scope(permission="read", contexts=None, kinds=["fact"]),
            label="test-fact-kinds-read",
        )
    return plaintext


class TestScopeKindsEnforcement:
    """FIX C: scope.kinds must be injected/enforced on every read tool."""

    @pytest.mark.asyncio
    async def test_search_kinds_scoped_token_only_returns_allowed_kinds(
        self, pool, admin_token, fact_kinds_read_token
    ):
        """A token with kinds=['fact'] must NOT receive 'task' nodes in search."""
        from ocellio.embed.worker import run_once

        app1 = _make_mcp_app(pool)
        async with run_lifespan(app1):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app1),
                base_url="http://testserver",
            ) as client:
                cr_fact = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "FactKindVisible xyzkinds1", "context": "dev", "kind": "fact"},
                )
                cr_task = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "TaskKindHidden xyzkinds1", "context": "dev", "kind": "task"},
                )
                fact_id = _extract_tool_payload(cr_fact)["node"]["id"]
                task_id = _extract_tool_payload(cr_task)["node"]["id"]

        await run_once(pool, StubEmbedder())

        app2 = _make_mcp_app(pool)
        async with run_lifespan(app2):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app2),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, fact_kinds_read_token, "search_entities",
                    {"query": "xyzkinds1", "rerank": False},
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        ids = [h["node"]["id"] for h in payload.get("hits", [])]
        assert fact_id in ids, "fact node must appear for kinds=['fact'] token"
        assert task_id not in ids, "task node must be excluded for kinds=['fact'] token"

    @pytest.mark.asyncio
    async def test_search_kinds_scoped_empty_intersection_returns_empty(
        self, pool, admin_token, fact_kinds_read_token, mcp_app
    ):
        """
        A kinds=['fact'] token requesting kinds=['task'] explicitly should get
        an empty result (intersection is empty).
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, fact_kinds_read_token, "search_entities",
                    {"query": "anything", "kinds": ["task"], "rerank": False},
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        assert payload is not None
        assert payload["returned"] == 0, (
            "empty kind intersection must return 0 results, not a permission error"
        )

    @pytest.mark.asyncio
    async def test_context_load_kinds_scoped_only_returns_fact_nodes(
        self, pool, admin_token, fact_kinds_read_token, mcp_app
    ):
        """context_load for a kinds=['fact'] token must only return fact nodes."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "CL_FactNode xyzkinds2", "context": "dev", "kind": "fact"},
                )
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "CL_TaskNode xyzkinds2", "context": "dev", "kind": "task"},
                )
                result = await _mcp_call(
                    client, fact_kinds_read_token, "context_load",
                    {"context": "dev"},
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        assert payload is not None
        kinds_seen = {n["kind"] for n in payload["nodes"]}
        assert "task" not in kinds_seen, (
            "task nodes must not appear for a kinds=['fact'] token"
        )
        titles = [n["title"] for n in payload["nodes"]]
        assert any("CL_FactNode" in t for t in titles), "fact node must appear"

    @pytest.mark.asyncio
    async def test_get_entity_kinds_scoped_task_node_returns_not_found(
        self, pool, admin_token, fact_kinds_read_token, mcp_app
    ):
        """A kinds=['fact'] token must get not_found for a 'task' node."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "OutOfKindTask", "context": "dev", "kind": "task"},
                )
                task_id = _extract_tool_payload(cr)["node"]["id"]

                gr = await _mcp_call(
                    client, fact_kinds_read_token, "get_entity",
                    {"id": task_id},
                )

        payload = _extract_tool_payload(gr)
        assert payload is not None
        assert "error" in payload, (
            f"expected not_found for out-of-kinds node, got: {payload}"
        )
        assert payload["error"].get("domain_code") == "not_found", (
            "must return not_found (not permission_denied) to prevent kind existence leak"
        )

    @pytest.mark.asyncio
    async def test_get_entity_kinds_scoped_fact_node_succeeds(
        self, pool, admin_token, fact_kinds_read_token, mcp_app
    ):
        """A kinds=['fact'] token CAN read a 'fact' node."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "InKindFact", "context": "dev", "kind": "fact"},
                )
                fact_id = _extract_tool_payload(cr)["node"]["id"]

                gr = await _mcp_call(
                    client, fact_kinds_read_token, "get_entity",
                    {"id": fact_id},
                )

        assert not _result_is_error(gr)
        payload = _extract_tool_payload(gr)
        assert payload is not None
        assert payload["kind"] == "fact"

    @pytest.mark.asyncio
    async def test_get_related_drops_out_of_kinds_peers(
        self, pool, admin_token, fact_kinds_read_token, mcp_app
    ):
        """
        Peers whose kind is outside token's scope.kinds are silently dropped
        from get_related results.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "FactSource", "context": "dev", "kind": "fact"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "TaskPeer", "context": "dev", "kind": "task"},
                )
                src_id = _extract_tool_payload(r1)["node"]["id"]
                task_peer_id = _extract_tool_payload(r2)["node"]["id"]

                await _mcp_call(
                    client, admin_token, "link_entities",
                    {
                        "src_id": src_id,
                        "dst_id": task_peer_id,
                        "label": "relates_to",
                        "context": "dev",
                    },
                )

                gr = await _mcp_call(
                    client, fact_kinds_read_token, "get_related",
                    {"id": src_id},
                )

        assert not _result_is_error(gr)
        payload = _extract_tool_payload(gr)
        peer_ids = [e["peer"]["id"] for e in payload.get("edges", [])]
        assert task_peer_id not in peer_ids, (
            "task peer must be silently dropped for kinds=['fact'] token"
        )


# ---------------------------------------------------------------------------
# FIX D — cross-context existence leak: not_found (not permission_denied)
# ---------------------------------------------------------------------------


class TestCrossContextExistenceLeak:
    """FIX D: out-of-scope context must return not_found, not permission_denied."""

    @pytest.mark.asyncio
    async def test_get_entity_out_of_context_returns_not_found(
        self, pool, admin_token, dev_read_token, mcp_app
    ):
        """
        dev-scoped token fetching a node in 'other' context must get not_found,
        NOT permission_denied — so the caller cannot tell the node exists.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "OtherContextLeak", "context": "other", "kind": "fact"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                gr = await _mcp_call(
                    client, dev_read_token, "get_entity",
                    {"id": node_id},
                )

        payload = _extract_tool_payload(gr)
        assert payload is not None
        assert "error" in payload, f"expected error, got: {payload}"
        assert payload["error"].get("domain_code") == "not_found", (
            "cross-context node must return not_found (not permission_denied) "
            "to prevent existence leakage"
        )

    @pytest.mark.asyncio
    async def test_get_related_out_of_context_source_returns_not_found(
        self, pool, admin_token, dev_read_token, mcp_app
    ):
        """
        get_related on a source node in 'other' context must also return not_found
        (not permission_denied) for a dev-scoped token.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "OtherSourceLeak", "context": "other", "kind": "fact"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                gr = await _mcp_call(
                    client, dev_read_token, "get_related",
                    {"id": node_id},
                )

        payload = _extract_tool_payload(gr)
        assert payload is not None
        assert "error" in payload, f"expected error, got: {payload}"
        assert payload["error"].get("domain_code") == "not_found", (
            "get_related on cross-context source must return not_found"
        )


# ---------------------------------------------------------------------------
# FIX F — context_load secret handling: LIMIT-before-filter + count-delta leak
# ---------------------------------------------------------------------------


class TestContextLoadSecretHandling:
    """FIX F: secrets must be excluded in SQL so they don't eat limit slots."""

    @pytest.mark.asyncio
    async def test_context_load_secrets_dont_consume_limit_slots(
        self, pool, admin_token, dev_read_token, mcp_app
    ):
        """
        With limit=2 and 2 secrets + 2 visible nodes, a non-admin token must
        still receive 2 visible nodes (secrets don't eat limit slots).
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                # Create 2 secrets + 2 visible nodes.
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Secret1", "context": "dev", "kind": "secret"},
                )
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Secret2", "context": "dev", "kind": "secret"},
                )
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "VisibleA", "context": "dev", "kind": "fact"},
                )
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "VisibleB", "context": "dev", "kind": "concept"},
                )

                result = await _mcp_call(
                    client, dev_read_token, "context_load",
                    {"context": "dev", "limit": 2},
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        assert payload is not None
        assert payload["returned"] == 2, (
            f"non-admin must receive limit=2 visible nodes (not fewer due to secrets eating slots); "
            f"got returned={payload['returned']}"
        )
        titles = [n["title"] for n in payload["nodes"]]
        assert "Secret1" not in titles
        assert "Secret2" not in titles

    @pytest.mark.asyncio
    async def test_context_load_total_active_does_not_leak_secret_count_for_non_admin(
        self, pool, admin_token, dev_read_token, mcp_app
    ):
        """
        For a non-admin token, total_active must equal returned (both exclude
        secrets), so total_active - returned == 0 and the secret count is not
        revealed.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "SecLeak1", "context": "dev", "kind": "secret"},
                )
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "SecLeak2", "context": "dev", "kind": "secret"},
                )
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "NonSecretA", "context": "dev", "kind": "fact"},
                )

                result = await _mcp_call(
                    client, dev_read_token, "context_load",
                    {"context": "dev"},
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        assert payload is not None
        total = payload["total_active"]
        returned = payload["returned"]
        # For non-admin: total_active must NOT include secrets.
        # So delta (total - returned) must be 0 (no secrets counted in total).
        assert total == returned, (
            f"non-admin total_active ({total}) must equal returned ({returned}); "
            "delta would leak secret count"
        )

    @pytest.mark.asyncio
    async def test_context_load_admin_total_active_includes_secrets(
        self, pool, admin_token, mcp_app
    ):
        """
        For admin tokens, total_active includes secrets (true total),
        so admins can see the delta.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "AdminSecCheck", "context": "dev", "kind": "secret"},
                )
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "AdminVisibleCheck", "context": "dev", "kind": "fact"},
                )

                result = await _mcp_call(
                    client, admin_token, "context_load",
                    {"context": "dev"},
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        assert payload is not None
        # Admin sees true total (includes secrets), returned excludes them.
        assert payload["total_active"] >= payload["returned"], (
            "total_active for admin must be >= returned"
        )
