"""
Task 1 — pin the mcp SDK + minimal authed /mcp.

Tests verify:
  1. POST /mcp with a valid admin bearer token calls the `ping` tool and gets
     a structured result back ({"status": "ok", "actor_id": <uuid>}).
  2. POST /mcp without a bearer token → error result (invalid/missing token).
  3. POST /mcp with an invalid/garbage token → error result.

Transport notes (verified against mcp==1.27.x):
  - ``FastMCP(stateless_http=True)`` creates a fresh transport per POST.
  - ``streamable_http_app()`` returns a Starlette ASGI app.
  - The Starlette app has a lifespan that starts the StreamableHTTPSessionManager.
    The session manager MUST be running (via the lifespan) before any requests are
    served; otherwise handle_request raises RuntimeError "Task group is not
    initialized".
  - ``httpx.ASGITransport`` does NOT trigger the ASGI lifespan automatically.
    We use a minimal ``run_lifespan`` async context manager that sends the
    ASGI lifespan.startup / lifespan.shutdown events manually.
  - The MCP protocol requires an ``initialize`` round-trip before calling tools.
    In tests we drive the JSON-RPC protocol directly with httpx.
  - Error results are returned at the JSON-RPC layer (HTTP 200 with "error" key),
    or — for tool-raised exceptions — as text content blocks in the result.
"""
from __future__ import annotations

import json
import anyio
import pytest
import httpx
from contextlib import asynccontextmanager
from httpx import ASGITransport

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.tokens import generate_personal_token, hash_token
from ocellio.embed.client import StubEmbedder
from ocellio.mcp.server import create_mcp_server
from mcp.server.transport_security import TransportSecuritySettings


# ---------------------------------------------------------------------------
# ASGI lifespan helper
# ---------------------------------------------------------------------------


@asynccontextmanager
async def run_lifespan(app):
    """
    Minimal async context manager that triggers the ASGI lifespan protocol.

    Sends ``lifespan.startup`` to the app, waits for
    ``lifespan.startup.complete``, yields control, then sends
    ``lifespan.shutdown`` and waits for ``lifespan.shutdown.complete``.

    Required because ``httpx.ASGITransport`` does not trigger the ASGI
    lifespan by itself, but ``mcp.server.fastmcp``'s ``streamable_http_app()``
    starts the ``StreamableHTTPSessionManager`` in its Starlette lifespan.
    Without this the session manager's task group is None and every request
    raises RuntimeError.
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
        # Block until caller signals shutdown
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
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def admin_token(pool):
    """Bootstrap a fresh admin token and return the plaintext pt_ value."""
    plaintext = generate_personal_token()
    token_hash = hash_token(plaintext)
    await ensure_admin(pool, token_hash)
    return plaintext


@pytest.fixture
def mcp_server(pool):
    """Return the ``FastMCP`` instance (not yet started).

    Transport security is disabled so ``httpx.ASGITransport(base_url='http://testserver')``
    requests are accepted — the DNS rebinding check would otherwise reject the
    ``testserver`` Host header with 421 Misdirected Request.
    """
    embedder = StubEmbedder()
    no_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    return create_mcp_server(pool, embedder, transport_security=no_security)


# ---------------------------------------------------------------------------
# JSON-RPC helpers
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


def _parse_response(resp: httpx.Response) -> dict:
    """
    Parse an MCP JSON-RPC response.

    The SDK uses SSE format by default (``Content-Type: text/event-stream``),
    where each message looks like::

        data: {"jsonrpc":"2.0","id":1,"result":{...}}\n\n

    When ``json_response=True`` is set on the FastMCP instance, the response
    is plain JSON.  This helper handles both.
    """
    text = resp.text.strip()
    if not text:
        pytest.fail(f"empty response body (status={resp.status_code})")

    content_type = resp.headers.get("content-type", "")
    if "text/event-stream" in content_type or text.startswith("data:"):
        # SSE: extract the first data: line
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
        pytest.fail(f"no data: line in SSE response: {text!r}")
    else:
        return json.loads(text)


async def _do_ping(client: httpx.AsyncClient, token: str | None) -> dict:
    """
    Run the full MCP protocol sequence (initialize → initialized → tools/call)
    against /mcp and return the parsed JSON body of the tools/call response.

    The FastMCP ``streamable_http_path`` is set to ``"/"`` in the server
    factory, so the MCP endpoint is at the Starlette app root (``/``).
    When mounted at ``/mcp`` in FastAPI, this becomes ``/mcp``.  In tests we
    drive the Starlette app directly so we POST to ``/``.
    """
    headers = dict(_JSONRPC_HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"

    # Step 1: initialize
    init_resp = await client.post("/", headers=headers, json=_init_payload())
    assert init_resp.status_code in (200, 202), f"init failed {init_resp.status_code}: {init_resp.text}"

    # Carry session ID if returned
    session_id = init_resp.headers.get("mcp-session-id")
    if session_id:
        headers["mcp-session-id"] = session_id

    # Step 2: initialized notification
    notif_resp = await client.post("/", headers=headers, json=_initialized_notification())
    assert notif_resp.status_code in (200, 202), f"notif failed: {notif_resp.text}"

    # Step 3: tools/call ping
    call_resp = await client.post("/", headers=headers, json=_call_tool_payload("ping", {}))
    assert call_resp.status_code == 200, f"call failed {call_resp.status_code}: {call_resp.text}"
    return _parse_response(call_resp)


def _extract_tool_payload(result: dict) -> dict | None:
    """
    Extract the structured payload from a JSON-RPC tool result.

    FastMCP wraps tool return values in content blocks::

        {
          "result": {
            "content": [{"type": "text", "text": "{...json...}"}],
            "isError": false
          }
        }

    Returns the parsed dict from the first text block, or None if not found.
    """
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
    """
    Return True if the JSON-RPC result indicates an error condition.

    Covers:
    - JSON-RPC protocol-level error: ``{"error": {...}}``
    - Tool-raised exception returned as ``isError: true`` in the result.
    """
    if "error" in result:
        return True
    rpc_result = result.get("result", {})
    if isinstance(rpc_result, dict):
        if rpc_result.get("isError"):
            return True
        # Tool raised an exception → content has error text
        content = rpc_result.get("content", [])
        if content and any(
            "missing" in b.get("text", "").lower()
            or "invalid" in b.get("text", "").lower()
            or "expired" in b.get("text", "").lower()
            or "error" in b.get("text", "").lower()
            for b in content
            if b.get("type") == "text"
        ):
            return True
    return False


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestPingTool:
    @pytest.mark.asyncio
    async def test_ping_with_valid_admin_token_returns_ok(self, pool, admin_token, mcp_server):
        """Valid admin token → ping returns {"status": "ok", "actor_id": ...}."""
        starlette_app = mcp_server.streamable_http_app()
        async with run_lifespan(starlette_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=starlette_app),
                base_url="http://testserver",
            ) as client:
                result = await _do_ping(client, token=admin_token)

        assert "error" not in result, f"unexpected error: {result.get('error')}"
        payload = _extract_tool_payload(result)
        assert payload is not None, f"no tool payload in: {result}"
        assert payload.get("status") == "ok", f"expected status=ok, got: {payload}"
        assert "actor_id" in payload, f"actor_id missing from: {payload}"
        assert payload["actor_id"], "actor_id is empty"

    @pytest.mark.asyncio
    async def test_ping_without_token_returns_error(self, pool, mcp_server):
        """No Authorization header → ping raises McpAuthError → error result."""
        starlette_app = mcp_server.streamable_http_app()
        async with run_lifespan(starlette_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=starlette_app),
                base_url="http://testserver",
            ) as client:
                result = await _do_ping(client, token=None)

        assert _result_is_error(result), f"expected error in result, got: {result}"

    @pytest.mark.asyncio
    async def test_ping_with_invalid_token_returns_error(self, pool, mcp_server):
        """Garbage bearer token → resolve_scope_from_token → None → McpAuthError."""
        starlette_app = mcp_server.streamable_http_app()
        async with run_lifespan(starlette_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=starlette_app),
                base_url="http://testserver",
            ) as client:
                result = await _do_ping(client, token="pt_thisisnotreal1234567890")

        assert _result_is_error(result), f"expected error in result, got: {result}"
