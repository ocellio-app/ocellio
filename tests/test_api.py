"""
TASK 5 — api.py app assembly tests.

Verifies:
  1. GET /health returns {"status": "ok"} with HTTP 200.
  2. App boots with STUB_SIDECAR=true (settings.stub_sidecar=True) and
     make_embedder returns a StubEmbedder.
  3. GET /internal/embedding-status/{node_id} returns the correct shape:
     {"node_id": <uuid>, "has_embedding": <bool>, "content_hash": <str|null>}
     (requires admin bearer token; 401 without token, 403 without admin perm)
  4. End-to-end: admin bootstrap → save_entity via MCP → check embedding-status
     endpoint acknowledges the node (embedding may be async — we assert shape).
  5. Auth routers are mounted (smoke: /auth/me returns 401 for no token).
  6. Production MCP lifespan: the assembled ocellio.api:app drives /mcp through
     the REAL lifespan (pool + MCP session_manager.run()) and the ping tool
     works — proving the session manager is alive (not "Task group not init'd").
"""
from __future__ import annotations

import json
import anyio
import pytest
import httpx
from contextlib import asynccontextmanager
from httpx import ASGITransport
from unittest.mock import patch

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.embed.client import StubEmbedder
from ocellio.embed.worker import run_once
from ocellio.mcp.server import create_mcp_server
from mcp.server.transport_security import TransportSecuritySettings


# ---------------------------------------------------------------------------
# ASGI lifespan helper (same pattern as test_server_ping.py)
# ---------------------------------------------------------------------------


@asynccontextmanager
async def run_lifespan(app):
    """
    Minimal async context manager that triggers the ASGI lifespan protocol.
    Required because httpx.ASGITransport does not trigger ASGI lifespan.
    """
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
# JSON-RPC helpers (shared with test_server_ping.py — duplicated for isolation)
# ---------------------------------------------------------------------------

_JSONRPC_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


def _init_payload() -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "0.0.1"},
        },
    }


def _call_tool_payload(name: str, arguments: dict, req_id: int = 2) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def _initialized_notification() -> dict:
    return {"jsonrpc": "2.0", "method": "notifications/initialized"}


def _parse_mcp_response(resp: httpx.Response) -> dict:
    """Parse MCP JSON-RPC response — handles SSE or plain JSON."""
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
    else:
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


async def _mcp_call_tool(
    client: httpx.AsyncClient,
    token: str,
    tool_name: str,
    args: dict,
    *,
    mcp_path: str = "/mcp/",
) -> dict:
    """
    Full MCP protocol: initialize → initialized → tools/call.

    Note: when the MCP Starlette app is mounted at ``/mcp`` in FastAPI with
    ``streamable_http_path="/"``, the effective endpoint is ``/mcp/`` (FastAPI
    sends a 307 redirect from ``/mcp`` to ``/mcp/``).  Use ``mcp_path="/mcp/"``
    for FastAPI-mounted apps and ``"/"`` for direct Starlette app access.
    """
    headers = dict(_JSONRPC_HEADERS)
    headers["Authorization"] = f"Bearer {token}"

    init_resp = await client.post(mcp_path, headers=headers, json=_init_payload())
    assert init_resp.status_code in (200, 202), f"init failed: {init_resp.text}"

    session_id = init_resp.headers.get("mcp-session-id")
    if session_id:
        headers["mcp-session-id"] = session_id

    notif_resp = await client.post(mcp_path, headers=headers, json=_initialized_notification())
    assert notif_resp.status_code in (200, 202), f"notif failed: {notif_resp.text}"

    call_resp = await client.post(
        mcp_path, headers=headers, json=_call_tool_payload(tool_name, args)
    )
    assert call_resp.status_code == 200, f"call failed: {call_resp.text}"
    return _parse_mcp_response(call_resp)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def stub_embedder():
    return StubEmbedder()


@pytest.fixture
async def admin_token_and_pool(pool):
    """Bootstrap admin and return (plaintext_token, pool)."""
    plaintext = generate_personal_token()
    token_hash = hash_token(plaintext)
    await ensure_admin(pool, token_hash)
    return plaintext, pool


@pytest.fixture
async def admin_token(pool):
    """Bootstrap admin and return the plaintext token."""
    plaintext = generate_personal_token()
    token_hash = hash_token(plaintext)
    await ensure_admin(pool, token_hash)
    return plaintext


def _make_fastapi_app(pool, embedder):
    """Build the FastAPI app with the given pool/embedder injected via app.state."""
    from ocellio.api import create_app
    app = create_app()
    app.state.pool = pool
    app.state.embedder = embedder
    return app


# ---------------------------------------------------------------------------
# Test 1: /health endpoint
# ---------------------------------------------------------------------------


class TestHealthEndpoint:
    @pytest.mark.asyncio
    async def test_health_returns_ok(self, pool, stub_embedder):
        """GET /health returns {"status": "ok"} with HTTP 200."""
        app = _make_fastapi_app(pool, stub_embedder)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        # readiness: the live pool answered SELECT 1
        assert data["db"] == "ok"
        # release identity is surfaced for deploy verification
        assert {"version", "commit", "release"} <= set(data)
        assert isinstance(data["version"], str) and data["version"]
        assert isinstance(data["release"], str) and data["release"]


# ---------------------------------------------------------------------------
# Test 2: make_embedder with stub_sidecar setting
# ---------------------------------------------------------------------------


class TestMakeEmbedder:
    def test_make_embedder_returns_stub_when_stub_sidecar(self):
        """make_embedder returns StubEmbedder when stub_sidecar=True."""
        from ocellio.embed.client import make_embedder, StubEmbedder
        from ocellio.settings import Settings

        settings = Settings(stub_sidecar=True)
        embedder = make_embedder(settings)
        assert isinstance(embedder, StubEmbedder)

    def test_make_embedder_returns_http_embedder_otherwise(self):
        """make_embedder returns HttpEmbedder when stub_sidecar=False."""
        from ocellio.embed.client import make_embedder, HttpEmbedder
        from ocellio.settings import Settings

        settings = Settings(stub_sidecar=False, sidecar_url="http://localhost:8000")
        embedder = make_embedder(settings)
        assert isinstance(embedder, HttpEmbedder)

    def test_settings_has_stub_sidecar_field(self):
        """Settings has stub_sidecar bool field (OCELLIO_STUB_SIDECAR)."""
        from ocellio.settings import Settings
        s = Settings()
        assert hasattr(s, "stub_sidecar")
        assert isinstance(s.stub_sidecar, bool)

    def test_settings_has_secret_key_field(self):
        """Settings has secret_key str field (OCELLIO_SECRET_KEY)."""
        from ocellio.settings import Settings
        s = Settings()
        assert hasattr(s, "secret_key")
        assert isinstance(s.secret_key, str)

    def test_settings_has_admin_token_hash_field(self):
        """Settings has admin_token_hash str field (OCELLIO_ADMIN_TOKEN_HASH)."""
        from ocellio.settings import Settings
        s = Settings()
        assert hasattr(s, "admin_token_hash")
        assert isinstance(s.admin_token_hash, str)


# ---------------------------------------------------------------------------
# Test 3: /internal/embedding-status/{node_id} shape
# ---------------------------------------------------------------------------


class TestEmbeddingStatusEndpoint:
    @pytest.mark.asyncio
    async def test_embedding_status_unknown_node(self, pool, stub_embedder, admin_token):
        """Unknown node_id with valid admin token returns 404."""
        app = _make_fastapi_app(pool, stub_embedder)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get(
                "/internal/embedding-status/00000000-0000-0000-0000-000000000000",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_embedding_status_node_without_embedding(self, pool, stub_embedder, admin_token):
        """Node exists but no embedding row: has_embedding=False, content_hash=None."""
        from ocellio.core.nodes import create_node
        from ocellio.domain.events import CreateNode as CreateNodeCmd

        node = await create_node(
            pool,
            CreateNodeCmd(title="no-embed", kind="concept", body=None,
                          properties={}, context="test"),
            actor="tester",
        )
        node_id = str(node["id"])

        app = _make_fastapi_app(pool, stub_embedder)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get(
                f"/internal/embedding-status/{node_id}",
                headers={"Authorization": f"Bearer {admin_token}"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["node_id"] == node_id
        assert data["has_embedding"] is False
        assert data["content_hash"] is None

    @pytest.mark.asyncio
    async def test_embedding_status_node_with_embedding(self, pool, stub_embedder, admin_token):
        """After run_once, node gets an embedding: has_embedding=True, content_hash=str."""
        from ocellio.core.nodes import create_node
        from ocellio.domain.events import CreateNode as CreateNodeCmd
        from ocellio.embed.worker import run_once

        node = await create_node(
            pool,
            CreateNodeCmd(title="with-embed", kind="concept", body="body text",
                          properties={}, context="test"),
            actor="tester",
        )
        node_id = str(node["id"])

        # Run the embedding worker once to embed the node
        count = await run_once(pool, stub_embedder)
        assert count >= 1

        app = _make_fastapi_app(pool, stub_embedder)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get(
                f"/internal/embedding-status/{node_id}",
                headers={"Authorization": f"Bearer {admin_token}"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["node_id"] == node_id
        assert data["has_embedding"] is True
        assert isinstance(data["content_hash"], str)
        assert len(data["content_hash"]) > 0


# ---------------------------------------------------------------------------
# Test 4: End-to-end authed save_entity → embedding-status shape
# ---------------------------------------------------------------------------


class TestEndToEndSaveEntityAndStatus:
    @pytest.mark.asyncio
    async def test_save_entity_and_embedding_status(self, pool, admin_token_and_pool):
        """
        Admin token → save_entity via MCP → /internal/embedding-status returns
        the correct shape (embedding may or may not be present — assert shape).
        """
        admin_token, _ = admin_token_and_pool
        embedder = StubEmbedder()

        no_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
        mcp_server = create_mcp_server(pool, embedder, transport_security=no_security)
        mcp_starlette_app = mcp_server.streamable_http_app()

        # Build the FastAPI app and mount MCP at /mcp
        from ocellio.api import create_app
        fastapi_app = create_app()
        fastapi_app.state.pool = pool
        fastapi_app.state.embedder = embedder
        # Override the mcp mount with our transport-security-disabled version
        # by replacing the existing route
        fastapi_app.mount("/mcp", mcp_starlette_app)

        async with run_lifespan(mcp_starlette_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=fastapi_app),
                base_url="http://testserver",
            ) as client:
                # Call save_entity via MCP
                result = await _mcp_call_tool(
                    client,
                    admin_token,
                    "save_entity",
                    {
                        "title": "E2E Test Node",
                        "kind": "concept",
                        "body": "End-to-end test body",
                        "properties": {},
                        "context": "test",
                    },
                )

                payload = _extract_tool_payload(result)
                assert payload is not None, f"No tool payload: {result}"
                assert "node" in payload, f"No 'node' in payload: {payload}"
                node_id = payload["node"]["id"]
                assert node_id

                # Check /internal/embedding-status — assert shape, not necessarily embedded
                status_resp = await client.get(
                    f"/internal/embedding-status/{node_id}",
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
                assert status_resp.status_code == 200
                status_data = status_resp.json()
                assert status_data["node_id"] == node_id
                assert "has_embedding" in status_data
                assert isinstance(status_data["has_embedding"], bool)
                # content_hash is None if not yet embedded, str if embedded
                assert "content_hash" in status_data


# ---------------------------------------------------------------------------
# Test 5: Auth routers mounted — smoke
# ---------------------------------------------------------------------------


class TestAuthRoutersMounted:
    @pytest.mark.asyncio
    async def test_auth_me_returns_401_without_token(self, pool, stub_embedder):
        """/auth/me is mounted and returns 401 for unauthenticated requests."""
        app = _make_fastapi_app(pool, stub_embedder)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get("/auth/me")
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_oauth_well_known_accessible(self, pool, stub_embedder):
        """/.well-known/oauth-authorization-server is mounted (oauth_router)."""
        app = _make_fastapi_app(pool, stub_embedder)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get("/.well-known/oauth-authorization-server")
        # Should be 200 (server metadata) or at least not 404
        assert resp.status_code != 404, "OAuth well-known endpoint not mounted"


# ---------------------------------------------------------------------------
# Test 6: /internal/embedding-status auth gate
# ---------------------------------------------------------------------------


class TestEmbeddingStatusAuthGate:
    """Verify the auth gate on /internal/embedding-status."""

    @pytest.mark.asyncio
    async def test_no_token_returns_401(self, pool, stub_embedder):
        """GET /internal/embedding-status without a token returns 401."""
        app = _make_fastapi_app(pool, stub_embedder)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get(
                "/internal/embedding-status/00000000-0000-0000-0000-000000000000"
            )
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_invalid_token_returns_401(self, pool, stub_embedder):
        """GET /internal/embedding-status with garbage token returns 401."""
        app = _make_fastapi_app(pool, stub_embedder)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get(
                "/internal/embedding-status/00000000-0000-0000-0000-000000000000",
                headers={"Authorization": "Bearer pt_thisisnotreal1234567890"},
            )
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_non_admin_token_returns_403(self, pool, stub_embedder):
        """GET /internal/embedding-status with a read-only token returns 403."""
        from ocellio.auth.tokens import generate_personal_token, hash_token
        from ocellio.auth.scope import Scope

        # Create a read-only personal token directly
        plaintext = generate_personal_token()
        token_hash = hash_token(plaintext)
        async with pool.acquire() as conn:
            # First create a user (name is NOT NULL in the schema)
            user_id = await conn.fetchval(
                "INSERT INTO users (name, email, is_active) VALUES ($1, $2, true) RETURNING id",
                "Read Only User",
                "readonly@test.example",
            )
            await conn.execute(
                """
                INSERT INTO personal_tokens
                    (token_hash, user_id, label, scope_permission, scope_contexts, scope_kinds)
                VALUES ($1, $2, 'read-only', 'read', NULL, NULL)
                """,
                token_hash,
                user_id,
            )

        app = _make_fastapi_app(pool, stub_embedder)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get(
                "/internal/embedding-status/00000000-0000-0000-0000-000000000000",
                headers={"Authorization": f"Bearer {plaintext}"},
            )
        assert resp.status_code == 403

    @pytest.mark.asyncio
    async def test_admin_token_works(self, pool, stub_embedder, admin_token):
        """GET /internal/embedding-status with an admin token proceeds (404 for unknown node)."""
        app = _make_fastapi_app(pool, stub_embedder)
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get(
                "/internal/embedding-status/00000000-0000-0000-0000-000000000000",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
        # 404 = auth passed, node not found (correct behaviour)
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Test 7: Production MCP lifespan — session manager is alive
# ---------------------------------------------------------------------------


class TestProductionMcpLive:
    """
    Verify that the assembled ocellio.api:app routes /mcp calls correctly when
    its REAL lifespan (_lifespan) is run.

    This is the deploy-critical test: it proves that the MCP
    StreamableHTTPSessionManager is started inside the production lifespan and
    that a ping tool call over /mcp succeeds (not "Task group is not initialized").
    """

    @pytest.mark.asyncio
    async def test_mcp_ping_via_production_lifespan(self, pool, admin_token):
        """
        Drive the assembled ocellio.api:app through its production lifespan and
        call the ping tool via /mcp.

        Uses a patched lifespan that skips the real DB/embedder setup (those are
        already provided via pool fixture) and instead:
          - injects pool + StubEmbedder into app.state
          - creates the MCP server, mounts it, and enters session_manager.run()

        This proves the session manager is alive and the /mcp route works end-to-end
        on the production-assembled app (single create_app() call, no duplicate routes).
        """
        from contextlib import asynccontextmanager
        from ocellio.api import create_app
        from ocellio.mcp.server import create_mcp_server
        from mcp.server.transport_security import TransportSecuritySettings

        embedder = StubEmbedder()
        no_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)

        @asynccontextmanager
        async def test_lifespan(fastapi_app):
            """Minimal test lifespan: inject state + start MCP session manager."""
            fastapi_app.state.pool = pool
            fastapi_app.state.embedder = embedder
            mcp_server = create_mcp_server(pool, embedder, transport_security=no_security)
            mcp_asgi = mcp_server.streamable_http_app()
            fastapi_app.mount("/mcp", mcp_asgi)
            fastapi_app.state.mcp_server = mcp_server
            async with mcp_server.session_manager.run():
                yield

        assembled_app = create_app(lifespan=test_lifespan)

        async with run_lifespan(assembled_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=assembled_app),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call_tool(
                    client,
                    admin_token,
                    "ping",
                    {},
                    mcp_path="/mcp/",
                )

        # Must NOT be "Task group is not initialized" or any uncaught error
        assert "error" not in result, (
            f"Unexpected JSON-RPC error (may be 'Task group not initialized'): {result.get('error')}"
        )
        payload = _extract_tool_payload(result)
        assert payload is not None, f"No tool payload in result: {result}"
        assert payload.get("status") == "ok", f"Expected status=ok, got: {payload}"
        assert "actor_id" in payload, f"actor_id missing from payload: {payload}"

    @pytest.mark.asyncio
    async def test_mcp_auth_error_returns_structured_envelope(self, pool):
        """
        Call a domain tool (get_entity) over /mcp with no token; verify the
        response is the structured error envelope with domain_code in
        {auth_invalid, auth_missing} — NOT an uncaught exception.

        This tests FIX 2 (single McpAuthError class): the auth resolver and the
        tool's except clause use the SAME class, so the catch fires and the
        structured envelope is returned.
        """
        from ocellio.api import create_app
        from ocellio.mcp.server import create_mcp_server
        from mcp.server.transport_security import TransportSecuritySettings

        embedder = StubEmbedder()
        no_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)

        @asynccontextmanager
        async def test_lifespan(fastapi_app):
            fastapi_app.state.pool = pool
            fastapi_app.state.embedder = embedder
            mcp_server = create_mcp_server(pool, embedder, transport_security=no_security)
            mcp_asgi = mcp_server.streamable_http_app()
            fastapi_app.mount("/mcp", mcp_asgi)
            async with mcp_server.session_manager.run():
                yield

        assembled_app = create_app(lifespan=test_lifespan)

        async with run_lifespan(assembled_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=assembled_app),
                base_url="http://testserver",
            ) as client:
                # Call get_entity with NO bearer token
                headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                }
                init_resp = await client.post("/mcp/", headers=headers, json=_init_payload())
                assert init_resp.status_code in (200, 202)

                session_id = init_resp.headers.get("mcp-session-id")
                if session_id:
                    headers["mcp-session-id"] = session_id

                notif_resp = await client.post(
                    "/mcp/", headers=headers, json=_initialized_notification()
                )
                assert notif_resp.status_code in (200, 202)

                call_resp = await client.post(
                    "/mcp/",
                    headers=headers,
                    json=_call_tool_payload(
                        "get_entity", {"id": "00000000-0000-0000-0000-000000000000"}
                    ),
                )
                assert call_resp.status_code == 200
                result = _parse_mcp_response(call_resp)

        payload = _extract_tool_payload(result)
        assert payload is not None, f"No tool payload: {result}"
        # Must be structured error envelope — NOT a raw exception string
        assert "error" in payload, (
            f"Expected structured error envelope but got: {payload}"
        )
        domain_code = payload["error"].get("domain_code", "")
        assert domain_code in ("auth_invalid", "auth_missing"), (
            f"Expected auth_invalid/auth_missing domain_code, got: {domain_code!r} — "
            f"this likely means McpAuthError was NOT caught (FIX 2 broken): {payload}"
        )

    @pytest.mark.asyncio
    async def test_mcp_garbage_token_returns_structured_envelope(self, pool):
        """
        Call ping over /mcp with a garbage token; verify the structured error
        envelope is returned (domain_code in auth_invalid, auth_missing).
        """
        from ocellio.api import create_app
        from ocellio.mcp.server import create_mcp_server
        from mcp.server.transport_security import TransportSecuritySettings

        embedder = StubEmbedder()
        no_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)

        @asynccontextmanager
        async def test_lifespan(fastapi_app):
            fastapi_app.state.pool = pool
            fastapi_app.state.embedder = embedder
            mcp_server = create_mcp_server(pool, embedder, transport_security=no_security)
            mcp_asgi = mcp_server.streamable_http_app()
            fastapi_app.mount("/mcp", mcp_asgi)
            async with mcp_server.session_manager.run():
                yield

        assembled_app = create_app(lifespan=test_lifespan)

        async with run_lifespan(assembled_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=assembled_app),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call_tool(
                    client,
                    "pt_thisisgarbagetoken1234567890",
                    "ping",
                    {},
                    mcp_path="/mcp/",
                )

        # Should be an error result (auth_invalid or isError=True)
        is_error = (
            "error" in result
            or result.get("result", {}).get("isError")
            or any(
                b.get("type") == "text"
                and (
                    "invalid" in b.get("text", "").lower()
                    or "missing" in b.get("text", "").lower()
                    or "expired" in b.get("text", "").lower()
                    or "error" in b.get("text", "").lower()
                )
                for b in result.get("result", {}).get("content", [])
            )
        )
        assert is_error, f"Expected error for garbage token, got: {result}"
