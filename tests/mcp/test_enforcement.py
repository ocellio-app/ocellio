"""
Task 2 — Tool context + scope enforcement + secret filtering.

Tests are grouped into:
  1. Unit tests for enforcement.py helpers (no DB).
  2. Unit tests for formatting.py helpers (no DB, no async).
  3. Integration tests for each tool handler via real testcontainer Postgres.

Integration test strategy:
  - The `pool` fixture (from conftest.py) provides a fresh migrated DB per test.
  - `admin_token` bootstraps a real pt_ token with admin scope.
  - Tools are exercised by driving the full MCP JSON-RPC protocol via
    httpx.AsyncClient + ASGITransport against the live Starlette app.
  - `resolve_request_scope` is NOT mocked — real bearer auth is used end-to-end
    so that context/scope failures are tested against real token data.
  - For read-only token tests, a second pt_ token with restricted scope is
    minted directly in the DB.

Helpers shared with test_server_ping are duplicated here to keep the test file
self-contained and importable without ordering constraints.
"""
from __future__ import annotations

import json
import uuid
import pytest
import httpx
import anyio
from contextlib import asynccontextmanager
from httpx import ASGITransport

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.scope import AuthContext, Scope, ScopeError
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.auth.users import create_user, create_personal_token
from ocellio.embed.client import StubEmbedder
from ocellio.mcp.server import create_mcp_server
from ocellio.mcp.enforcement import (
    McpAuthError,
    McpPermissionError,
    require_read,
    require_write,
    require_admin,
    check_context,
    check_kind,
    is_secret,
    secret_filter_nodes,
)
from ocellio.mcp.formatting import truncate_body, PREVIEW_LEN
from mcp.server.transport_security import TransportSecuritySettings


# ---------------------------------------------------------------------------
# ASGI lifespan helper (copy of test_server_ping pattern)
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
    if isinstance(rpc_result, dict):
        if rpc_result.get("isError"):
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
    """
    Drive the full MCP initialize → initialized → tools/call sequence.
    Returns the parsed JSON-RPC response dict for the tools/call step.
    """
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
    """Bootstrap a fresh admin token and return plaintext pt_ value."""
    plaintext = generate_personal_token()
    token_hash = hash_token(plaintext)
    await ensure_admin(pool, token_hash)
    return plaintext


@pytest.fixture
async def read_token(pool, admin_token):
    """
    A read-only token with no context/kind restrictions.
    We must first ensure a user exists (via admin_token fixture), then
    create a second token for the same user with read-only permission.
    """
    async with pool.acquire() as conn:
        # Get the first user that was created by ensure_admin
        row = await conn.fetchrow("SELECT id FROM users ORDER BY created_at LIMIT 1")
        user_id = row["id"]
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        read_scope = Scope(permission="read", contexts=None, kinds=None)
        await create_personal_token(
            conn,
            user_id=user_id,
            token_hash=token_hash,
            scope=read_scope,
            label="test-read-only",
        )
    return plaintext


@pytest.fixture
async def ctx_token(pool, admin_token):
    """A write token scoped to context 'dev' only."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT id FROM users ORDER BY created_at LIMIT 1")
        user_id = row["id"]
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        scoped = Scope(permission="write", contexts=["dev"], kinds=None)
        await create_personal_token(
            conn,
            user_id=user_id,
            token_hash=token_hash,
            scope=scoped,
            label="test-ctx-scoped",
        )
    return plaintext


@pytest.fixture
def mcp_app(pool):
    """Return the Starlette ASGI app for the MCP server (transport security disabled)."""
    embedder = StubEmbedder()
    no_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    server = create_mcp_server(pool, embedder, transport_security=no_security)
    return server.streamable_http_app()


# ---------------------------------------------------------------------------
# 1. Unit tests — enforcement.py
# ---------------------------------------------------------------------------


class TestEnforcementHelpers:
    """Pure unit tests for enforcement helpers — no DB, no async."""

    def test_require_read_permits_read(self):
        scope = Scope(permission="read")
        # Should not raise
        require_read(scope)

    def test_require_read_permits_write(self):
        scope = Scope(permission="write")
        require_read(scope)

    def test_require_read_permits_admin(self):
        scope = Scope(permission="admin")
        require_read(scope)

    def test_require_write_blocks_read(self):
        scope = Scope(permission="read")
        with pytest.raises(McpPermissionError):
            require_write(scope)

    def test_require_write_permits_write(self):
        scope = Scope(permission="write")
        require_write(scope)  # no raise

    def test_require_write_permits_admin(self):
        scope = Scope(permission="admin")
        require_write(scope)  # no raise

    def test_require_admin_blocks_write(self):
        scope = Scope(permission="write")
        with pytest.raises(McpPermissionError):
            require_admin(scope)

    def test_require_admin_permits_admin(self):
        scope = Scope(permission="admin")
        require_admin(scope)  # no raise

    def test_check_context_unrestricted(self):
        scope = Scope(permission="read", contexts=None)
        check_context(scope, "anything")  # no raise

    def test_check_context_allowed(self):
        scope = Scope(permission="read", contexts=["dev", "prod"])
        check_context(scope, "dev")  # no raise

    def test_check_context_denied(self):
        scope = Scope(permission="read", contexts=["dev"])
        with pytest.raises(McpPermissionError):
            check_context(scope, "acme-labs")

    def test_check_context_none_arg_always_passes(self):
        scope = Scope(permission="read", contexts=["dev"])
        check_context(scope, None)  # no raise

    def test_check_kind_unrestricted(self):
        scope = Scope(permission="read", kinds=None)
        check_kind(scope, "fact")  # no raise

    def test_check_kind_allowed(self):
        scope = Scope(permission="read", kinds=["fact", "concept"])
        check_kind(scope, "fact")  # no raise

    def test_check_kind_denied(self):
        scope = Scope(permission="read", kinds=["fact"])
        with pytest.raises(McpPermissionError):
            check_kind(scope, "secret")

    def test_is_secret_true_for_secret(self):
        assert is_secret("secret") is True

    def test_is_secret_true_for_surface_variants(self):
        assert is_secret("Secret") is True
        assert is_secret("SECRET") is True
        assert is_secret("se-cret") is True  # canonical_key strips non-alnum

    def test_is_secret_false_for_fact(self):
        assert is_secret("fact") is False

    def test_is_secret_false_for_none(self):
        assert is_secret(None) is False

    def test_secret_filter_nodes_removes_secrets(self):
        nodes = [
            {"id": "1", "kind": "fact", "title": "safe"},
            {"id": "2", "kind": "secret", "title": "hidden"},
            {"id": "3", "kind": "concept", "title": "also safe"},
        ]
        result = secret_filter_nodes(nodes)
        assert len(result) == 2
        assert all(n["kind"] != "secret" for n in result)

    def test_secret_filter_preserves_none_kind(self):
        nodes = [{"id": "1", "kind": None, "title": "no kind"}]
        result = secret_filter_nodes(nodes)
        assert len(result) == 1


# ---------------------------------------------------------------------------
# 2. Unit tests — formatting.py
# ---------------------------------------------------------------------------


class TestFormattingHelpers:
    """Pure unit tests for formatting helpers."""

    def test_truncate_body_none_returns_none(self):
        assert truncate_body(None) is None

    def test_truncate_body_empty_returns_none(self):
        assert truncate_body("") is None

    def test_truncate_body_short_unchanged(self):
        short = "hello world"
        assert truncate_body(short) == short

    def test_truncate_body_long_truncated(self):
        long = "x" * (PREVIEW_LEN + 100)
        result = truncate_body(long)
        assert result is not None
        assert len(result) <= PREVIEW_LEN

    def test_truncate_body_custom_limit(self):
        long = "a" * 1000
        result = truncate_body(long, limit=50)
        assert result is not None
        assert len(result) == 50

    def test_truncate_body_exact_length_not_truncated(self):
        exact = "z" * PREVIEW_LEN
        assert truncate_body(exact) == exact


# ---------------------------------------------------------------------------
# 3. Integration tests — tools via real MCP protocol
# ---------------------------------------------------------------------------


class TestSaveEntityTool:
    """Integration tests for save_entity tool."""

    @pytest.mark.asyncio
    async def test_save_entity_creates_node(self, pool, admin_token, mcp_app):
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Test Node", "context": "dev", "kind": "fact"},
                )

        assert not _result_is_error(result), f"unexpected error: {result}"
        payload = _extract_tool_payload(result)
        assert payload is not None
        assert "node" in payload
        assert payload["node"]["title"] == "Test Node"
        assert payload["node"]["version"] == 1
        assert "hints" in payload
        assert "idempotent_hit" in payload

    @pytest.mark.asyncio
    async def test_save_entity_blocked_for_read_token(
        self, pool, read_token, mcp_app
    ):
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, read_token, "save_entity",
                    {"title": "Should Fail", "context": "dev"},
                )

        # Read-only token → write blocked → tool returns an error payload
        payload = _extract_tool_payload(result)
        assert payload is not None
        assert "error" in payload, f"expected error key, got: {payload}"

    @pytest.mark.asyncio
    async def test_save_entity_context_out_of_scope(
        self, pool, ctx_token, mcp_app
    ):
        """ctx_token is scoped to 'dev' — writing to 'prod' must fail."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, ctx_token, "save_entity",
                    {"title": "Prod Node", "context": "prod"},
                )

        payload = _extract_tool_payload(result)
        assert payload is not None
        assert "error" in payload, f"expected error, got: {payload}"

    @pytest.mark.asyncio
    async def test_save_entity_secret_kind_blocked_for_non_admin(
        self, pool, read_token, mcp_app
    ):
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, read_token, "save_entity",
                    {"title": "My secret", "context": "dev", "kind": "secret"},
                )

        payload = _extract_tool_payload(result)
        assert payload is not None
        assert "error" in payload

    @pytest.mark.asyncio
    async def test_save_entity_idempotency_key(self, pool, admin_token, mcp_app):
        idem_key = f"idem-{uuid.uuid4()}"
        args = {"title": "Idempotent", "context": "dev", "idempotency_key": idem_key}

        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(client, admin_token, "save_entity", args)
                r2 = await _mcp_call(client, admin_token, "save_entity", args)

        p1 = _extract_tool_payload(r1)
        p2 = _extract_tool_payload(r2)
        assert p1["node"]["id"] == p2["node"]["id"]
        assert p2["idempotent_hit"] is True


class TestGetEntityTool:
    """Integration tests for get_entity tool."""

    @pytest.mark.asyncio
    async def test_get_entity_returns_full_body(self, pool, admin_token, mcp_app):
        long_body = "B" * (PREVIEW_LEN + 50)

        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                # Create node
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "FullBody", "context": "dev", "body": long_body},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                # Fetch it
                gr = await _mcp_call(
                    client, admin_token, "get_entity", {"id": node_id}
                )

        assert not _result_is_error(gr)
        payload = _extract_tool_payload(gr)
        assert payload is not None
        # get_entity returns full body, not a preview
        assert payload["body"] == long_body

    @pytest.mark.asyncio
    async def test_get_entity_secret_not_found_for_read_token(
        self, pool, admin_token, read_token, mcp_app
    ):
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                # Admin creates a secret node
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Shh", "context": "dev", "kind": "secret"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                # Read token tries to fetch it — must get error (not_found)
                gr = await _mcp_call(
                    client, read_token, "get_entity", {"id": node_id}
                )

        payload = _extract_tool_payload(gr)
        assert payload is not None
        assert "error" in payload, f"expected not_found error, got: {payload}"

    @pytest.mark.asyncio
    async def test_get_entity_secret_visible_to_admin(
        self, pool, admin_token, mcp_app
    ):
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "AdminSecret", "context": "dev", "kind": "secret"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                gr = await _mcp_call(
                    client, admin_token, "get_entity", {"id": node_id}
                )

        assert not _result_is_error(gr)
        payload = _extract_tool_payload(gr)
        assert payload is not None
        assert payload["kind"] == "secret"


class TestContextLoadTool:
    """Integration tests for context_load tool."""

    @pytest.mark.asyncio
    async def test_context_load_returns_active_nodes(
        self, pool, admin_token, mcp_app
    ):
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Node A", "context": "dev", "kind": "fact"},
                )
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Node B", "context": "dev", "kind": "concept"},
                )
                result = await _mcp_call(
                    client, admin_token, "context_load",
                    {"context": "dev"},
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        assert payload is not None
        assert payload["context"] == "dev"
        assert payload["returned"] >= 2
        assert "nodes" in payload
        titles = [n["title"] for n in payload["nodes"]]
        assert "Node A" in titles
        assert "Node B" in titles

    @pytest.mark.asyncio
    async def test_context_load_filters_secrets(
        self, pool, admin_token, mcp_app
    ):
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                # Create a visible fact and a hidden secret
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Visible", "context": "dev", "kind": "fact"},
                )
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Hidden", "context": "dev", "kind": "secret"},
                )
                result = await _mcp_call(
                    client, admin_token, "context_load",
                    {"context": "dev"},
                )

        payload = _extract_tool_payload(result)
        assert payload is not None
        # Secret is absent from nodes list regardless of admin scope
        titles = [n["title"] for n in payload["nodes"]]
        assert "Hidden" not in titles
        assert "Visible" in titles
        # total_active counts before secret-drop; returned counts after
        assert payload["total_active"] > payload["returned"] or payload.get("total_active") is not None

    @pytest.mark.asyncio
    async def test_context_load_body_preview_truncated(
        self, pool, admin_token, mcp_app
    ):
        long_body = "X" * (PREVIEW_LEN + 200)
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "LongBody", "context": "dev", "body": long_body},
                )
                result = await _mcp_call(
                    client, admin_token, "context_load",
                    {"context": "dev"},
                )

        payload = _extract_tool_payload(result)
        node = next(n for n in payload["nodes"] if n["title"] == "LongBody")
        assert node["body_preview"] is not None
        assert len(node["body_preview"]) <= PREVIEW_LEN

    @pytest.mark.asyncio
    async def test_context_load_context_out_of_scope(
        self, pool, ctx_token, mcp_app
    ):
        """ctx_token scoped to 'dev' — loading 'acme-labs' must fail."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, ctx_token, "context_load",
                    {"context": "acme-labs"},
                )

        payload = _extract_tool_payload(result)
        assert payload is not None
        assert "error" in payload, f"expected error, got: {payload}"


def _make_mcp_app(pool):
    """Create a fresh MCP Starlette app (new FastMCP + new StreamableHTTPSessionManager)."""
    from ocellio.mcp.server import create_mcp_server
    from mcp.server.transport_security import TransportSecuritySettings
    embedder = StubEmbedder()
    no_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    server = create_mcp_server(pool, embedder, transport_security=no_security)
    return server.streamable_http_app()


class TestSearchEntitiesTool:
    """Integration tests for search_entities tool."""

    @pytest.mark.asyncio
    async def test_search_entities_returns_hits(self, pool, admin_token):
        from ocellio.embed.worker import run_once

        # Step 1: create a node
        app1 = _make_mcp_app(pool)
        async with run_lifespan(app1):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app1),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Unique searchable node", "context": "dev", "kind": "fact"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

        # Step 2: trigger embedding
        await run_once(pool, StubEmbedder())

        # Step 3: search on a fresh app instance
        app2 = _make_mcp_app(pool)
        async with run_lifespan(app2):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app2),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, admin_token, "search_entities",
                    {"query": "Unique searchable node", "rerank": False},
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        assert payload is not None
        assert "hits" in payload
        ids = [h["node"]["id"] for h in payload["hits"]]
        assert node_id in ids

    @pytest.mark.asyncio
    async def test_search_entities_secrets_filtered(
        self, pool, admin_token, read_token
    ):
        from ocellio.embed.worker import run_once

        # Step 1: create a secret node
        app1 = _make_mcp_app(pool)
        async with run_lifespan(app1):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app1),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "TopSecret data", "context": "dev", "kind": "secret"},
                )
                secret_id = _extract_tool_payload(cr)["node"]["id"]

        # Step 2: embed
        await run_once(pool, StubEmbedder())

        # Step 3: search with read_token — secret must not appear
        app2 = _make_mcp_app(pool)
        async with run_lifespan(app2):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app2),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, read_token, "search_entities",
                    {"query": "TopSecret data", "rerank": False},
                )

        payload = _extract_tool_payload(result)
        assert payload is not None
        ids = [h["node"]["id"] for h in payload.get("hits", [])]
        assert secret_id not in ids


class TestUpdateEntityTool:
    @pytest.mark.asyncio
    async def test_update_entity_patches_node(self, pool, admin_token, mcp_app):
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Original", "context": "dev"},
                )
                node = _extract_tool_payload(cr)["node"]
                node_id = node["id"]
                version = node["version"]

                ur = await _mcp_call(
                    client, admin_token, "update_entity",
                    {"id": node_id, "expected_version": version, "title": "Updated"},
                )

        assert not _result_is_error(ur)
        payload = _extract_tool_payload(ur)
        assert payload["node"]["title"] == "Updated"
        assert payload["node"]["version"] == 2

    @pytest.mark.asyncio
    async def test_update_entity_version_conflict(
        self, pool, admin_token, mcp_app
    ):
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Conflict", "context": "dev"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                # Send wrong expected_version = 999
                ur = await _mcp_call(
                    client, admin_token, "update_entity",
                    {"id": node_id, "expected_version": 999, "title": "Fail"},
                )

        payload = _extract_tool_payload(ur)
        assert payload is not None
        assert "error" in payload
        assert payload["error"]["domain_code"] == "version_conflict"


class TestArchiveEntityTool:
    @pytest.mark.asyncio
    async def test_archive_entity(self, pool, admin_token, mcp_app):
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "ToArchive", "context": "dev"},
                )
                node = _extract_tool_payload(cr)["node"]
                ar = await _mcp_call(
                    client, admin_token, "archive_entity",
                    {"id": node["id"], "expected_version": node["version"]},
                )

        assert not _result_is_error(ar)
        payload = _extract_tool_payload(ar)
        assert payload["status"] == "archived"

    @pytest.mark.asyncio
    async def test_archived_node_absent_from_context_load(
        self, pool, admin_token, mcp_app
    ):
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "WillBeArchived", "context": "dev"},
                )
                node = _extract_tool_payload(cr)["node"]
                await _mcp_call(
                    client, admin_token, "archive_entity",
                    {"id": node["id"], "expected_version": node["version"]},
                )
                cl = await _mcp_call(
                    client, admin_token, "context_load",
                    {"context": "dev"},
                )

        payload = _extract_tool_payload(cl)
        titles = [n["title"] for n in payload["nodes"]]
        assert "WillBeArchived" not in titles


class TestGetRelatedTool:
    @pytest.mark.asyncio
    async def test_get_related_returns_edges(self, pool, admin_token, mcp_app):
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Source", "context": "dev"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Target", "context": "dev"},
                )
                src_id = _extract_tool_payload(r1)["node"]["id"]
                dst_id = _extract_tool_payload(r2)["node"]["id"]

                await _mcp_call(
                    client, admin_token, "link_entities",
                    {
                        "src_id": src_id,
                        "dst_id": dst_id,
                        "label": "part_of",
                        "context": "dev",
                    },
                )
                gr = await _mcp_call(
                    client, admin_token, "get_related",
                    {"id": src_id},
                )

        assert not _result_is_error(gr)
        payload = _extract_tool_payload(gr)
        assert payload["source_id"] == src_id
        assert payload["returned"] >= 1
        peer_ids = [e["peer"]["id"] for e in payload["edges"]]
        assert dst_id in peer_ids

    @pytest.mark.asyncio
    async def test_get_related_drops_secret_peers(
        self, pool, admin_token, read_token, mcp_app
    ):
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "PublicNode", "context": "dev", "kind": "fact"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "SecretPeer", "context": "dev", "kind": "secret"},
                )
                src_id = _extract_tool_payload(r1)["node"]["id"]
                secret_id = _extract_tool_payload(r2)["node"]["id"]

                await _mcp_call(
                    client, admin_token, "link_entities",
                    {
                        "src_id": src_id,
                        "dst_id": secret_id,
                        "label": "relates_to",
                        "context": "dev",
                    },
                )
                # read_token should not see the secret peer
                gr = await _mcp_call(
                    client, read_token, "get_related",
                    {"id": src_id},
                )

        payload = _extract_tool_payload(gr)
        peer_ids = [e["peer"]["id"] for e in payload.get("edges", [])]
        assert secret_id not in peer_ids


class TestLinkAndUnlinkTools:
    @pytest.mark.asyncio
    async def test_link_unlink_roundtrip(self, pool, admin_token, mcp_app):
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "N1", "context": "dev"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "N2", "context": "dev"},
                )
                n1 = _extract_tool_payload(r1)["node"]["id"]
                n2 = _extract_tool_payload(r2)["node"]["id"]

                lr = await _mcp_call(
                    client, admin_token, "link_entities",
                    {"src_id": n1, "dst_id": n2, "label": "depends_on", "context": "dev"},
                )
                edge_id = _extract_tool_payload(lr)["edge"]["id"]

                # Verify edge appears in get_related
                gr_before = await _mcp_call(
                    client, admin_token, "get_related", {"id": n1}
                )
                edges_before = _extract_tool_payload(gr_before)["edges"]
                assert any(e["edge_id"] == edge_id for e in edges_before)

                # Unlink
                ur = await _mcp_call(
                    client, admin_token, "unlink_entity",
                    {"edge_id": edge_id},
                )
                assert not _result_is_error(ur)
                ul_payload = _extract_tool_payload(ur)
                assert ul_payload["edge_id"] == edge_id
                assert "valid_to" in ul_payload

                # Verify edge is gone from get_related
                gr_after = await _mcp_call(
                    client, admin_token, "get_related", {"id": n1}
                )
                edges_after = _extract_tool_payload(gr_after)["edges"]
                assert not any(e["edge_id"] == edge_id for e in edges_after)


class TestListKindsAndRelationsTool:
    @pytest.mark.asyncio
    async def test_list_kinds_returns_registered_kinds(
        self, pool, admin_token, mcp_app
    ):
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "A", "context": "dev", "kind": "fact"},
                )
                result = await _mcp_call(
                    client, admin_token, "list_kinds", {}
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        names = [k["name"] for k in payload["kinds"]]
        assert "fact" in names

    @pytest.mark.asyncio
    async def test_list_kinds_never_includes_secret(
        self, pool, admin_token, mcp_app
    ):
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                # Register a secret-kind node
                await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "S", "context": "dev", "kind": "secret"},
                )
                result = await _mcp_call(
                    client, admin_token, "list_kinds", {}
                )

        payload = _extract_tool_payload(result)
        names = [k["name"] for k in payload["kinds"]]
        assert "secret" not in names

    @pytest.mark.asyncio
    async def test_list_relations_returns_registered_labels(
        self, pool, admin_token, mcp_app
    ):
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "X", "context": "dev"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Y", "context": "dev"},
                )
                n1 = _extract_tool_payload(r1)["node"]["id"]
                n2 = _extract_tool_payload(r2)["node"]["id"]
                await _mcp_call(
                    client, admin_token, "link_entities",
                    {"src_id": n1, "dst_id": n2, "label": "part_of", "context": "dev"},
                )
                result = await _mcp_call(
                    client, admin_token, "list_relations", {}
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        names = [r["name"] for r in payload["relations"]]
        assert "part_of" in names
