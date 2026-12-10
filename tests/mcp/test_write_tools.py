"""
Task 4 — Write tools integration tests.

Tools covered:
  save_entity, update_entity, archive_entity, link_entities, unlink_entity

Locked contract assertions (S2-D §5.3–5.9):
  - Read-only token rejected (require_write) for every write tool.
  - save_entity: returns version=1, hints list present, idempotency_key replay
    returns idempotent_hit=true with same id.
  - update_entity: body patch keeps title; version conflict returns structured
    error with current_version in data.
  - archive_entity: archived node disappears from context_load; get_entity still
    returns it with status='archived'.
  - link_entities + unlink_entity round-trip: link → get_related shows edge →
    unlink → get_related edge absent.
  - link_entities returns hints (forwarded from S1-B edge canonicalisation).
  - unlink_entity takes ONLY edge_id (no expected_version).
  - Secret node write requires admin; read-only token denied.

All tests use a real testcontainer Postgres + full MCP JSON-RPC protocol.
No mocking — real bearer auth end-to-end.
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
from ocellio.mcp.server import create_mcp_server
from mcp.server.transport_security import TransportSecuritySettings


# ---------------------------------------------------------------------------
# ASGI lifespan helper (identical to test_read_tools.py)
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


def _make_mcp_app(pool):
    embedder = StubEmbedder()
    no_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    server = create_mcp_server(pool, embedder, transport_security=no_security)
    return server.streamable_http_app()


@pytest.fixture
def mcp_app(pool):
    return _make_mcp_app(pool)


# ---------------------------------------------------------------------------
# save_entity
# ---------------------------------------------------------------------------


class TestSaveEntity:
    """Task 4: save_entity — version=1, hints, idempotency, read-only rejection."""

    @pytest.mark.asyncio
    async def test_save_entity_returns_version_one(self, pool, admin_token, mcp_app):
        """save_entity must return the created node with version=1."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "NewNode", "context": "dev", "kind": "fact"},
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        assert payload is not None
        node = payload["node"]
        assert node["version"] == 1
        assert node["title"] == "NewNode"
        assert node["kind"] == "fact"
        assert node["context"] == "dev"
        assert node["status"] == "active"
        # id must be a non-empty string
        assert isinstance(node["id"], str) and node["id"]
        # hints key must be present (may be empty list)
        assert "hints" in payload
        assert isinstance(payload["hints"], list)
        assert "idempotent_hit" in payload

    @pytest.mark.asyncio
    async def test_save_entity_read_only_token_rejected(self, pool, read_token, mcp_app):
        """A read-only token must receive a permission_denied error on save_entity."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, read_token, "save_entity",
                    {"title": "ShouldFail", "context": "dev"},
                )

        payload = _extract_tool_payload(result)
        assert payload is not None
        assert "error" in payload, (
            f"expected permission_denied error for read-only token, got: {payload}"
        )
        assert payload["error"].get("domain_code") == "permission_denied"

    @pytest.mark.asyncio
    async def test_save_entity_context_out_of_scope_rejected(
        self, pool, dev_write_token, mcp_app
    ):
        """A token scoped to 'dev' cannot save to 'other' context."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, dev_write_token, "save_entity",
                    {"title": "OutOfScope", "context": "other"},
                )

        payload = _extract_tool_payload(result)
        assert payload is not None
        assert "error" in payload
        assert payload["error"].get("domain_code") == "permission_denied"

    @pytest.mark.asyncio
    async def test_save_entity_secret_kind_requires_admin(
        self, pool, dev_write_token, mcp_app
    ):
        """A write (non-admin) token cannot create a node with kind='secret'."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, dev_write_token, "save_entity",
                    {"title": "SecretAttempt", "context": "dev", "kind": "secret"},
                )

        payload = _extract_tool_payload(result)
        assert payload is not None
        assert "error" in payload
        assert payload["error"].get("domain_code") == "permission_denied"

    @pytest.mark.asyncio
    async def test_save_entity_idempotency_key_replay_returns_same_id(
        self, pool, admin_token, mcp_app
    ):
        """Replaying the same idempotency_key returns idempotent_hit=true and the same node id."""
        ikey = "test-ikey-save-abc123"  # gitleaks:allow — synthetic idempotency key
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Idempotent1", "context": "dev", "idempotency_key": ikey},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "Idempotent2", "context": "dev", "idempotency_key": ikey},
                )

        assert not _result_is_error(r1)
        p1 = _extract_tool_payload(r1)
        p2 = _extract_tool_payload(r2)
        assert p1 is not None and p2 is not None
        # First call: new entity
        assert p1["idempotent_hit"] is False
        # Second call: same id, idempotent hit
        assert p2["idempotent_hit"] is True
        assert p1["node"]["id"] == p2["node"]["id"]

    @pytest.mark.asyncio
    async def test_save_entity_hints_present_in_response(self, pool, admin_token, mcp_app):
        """
        save_entity always returns a 'hints' list.
        Even for well-formed inputs it is an empty list (not missing/None).
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                result = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "HintCheck", "context": "dev", "kind": "concept"},
                )

        assert not _result_is_error(result)
        payload = _extract_tool_payload(result)
        assert payload is not None
        assert "hints" in payload
        # hints is always a list
        assert isinstance(payload["hints"], list)


# ---------------------------------------------------------------------------
# update_entity
# ---------------------------------------------------------------------------


class TestUpdateEntity:
    """Task 4: update_entity — body patch, title preserved, version conflict."""

    @pytest.mark.asyncio
    async def test_update_entity_body_patch_keeps_title(
        self, pool, admin_token, mcp_app
    ):
        """
        Patching only body must leave the title unchanged.
        The returned node must have the new body and the original title.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "OrigTitle", "context": "dev", "body": "original body"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                ur = await _mcp_call(
                    client, admin_token, "update_entity",
                    {
                        "id": node_id,
                        "expected_version": 1,
                        "body": "updated body text",
                    },
                )

        assert not _result_is_error(ur)
        payload = _extract_tool_payload(ur)
        assert payload is not None
        node = payload["node"]
        assert node["title"] == "OrigTitle", "title must be unchanged when not in patch"
        assert node["body"] == "updated body text"
        assert node["version"] == 2
        assert "hints" in payload
        assert isinstance(payload["hints"], list)

    @pytest.mark.asyncio
    async def test_update_entity_version_conflict_returns_structured_error(
        self, pool, admin_token, mcp_app
    ):
        """
        Sending wrong expected_version must return a version_conflict error
        with current_version in data.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "ConflictNode", "context": "dev"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                # Send stale expected_version=0 (actual is 1).
                ur = await _mcp_call(
                    client, admin_token, "update_entity",
                    {
                        "id": node_id,
                        "expected_version": 0,
                        "title": "Should not land",
                    },
                )

        payload = _extract_tool_payload(ur)
        assert payload is not None
        assert "error" in payload, (
            f"expected version_conflict error, got: {payload}"
        )
        err = payload["error"]
        assert err.get("domain_code") == "version_conflict"
        # data block must carry current_version so the agent can retry
        data = err.get("data", {})
        assert "current_version" in data, f"current_version missing from error data: {data}"
        assert data["current_version"] == 1

    @pytest.mark.asyncio
    async def test_update_entity_read_only_token_rejected(
        self, pool, admin_token, read_token, mcp_app
    ):
        """A read-only token must receive permission_denied on update_entity."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "ReadOnlyUpdate", "context": "dev"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                ur = await _mcp_call(
                    client, read_token, "update_entity",
                    {"id": node_id, "expected_version": 1, "title": "Attempt"},
                )

        payload = _extract_tool_payload(ur)
        assert payload is not None
        assert "error" in payload
        assert payload["error"].get("domain_code") == "permission_denied"

    @pytest.mark.asyncio
    async def test_update_entity_title_patch_updates_title(
        self, pool, admin_token, mcp_app
    ):
        """Patching the title must update it; body stays unchanged."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "OldTitle", "context": "dev", "body": "keep me"},
                )
                node = _extract_tool_payload(cr)["node"]
                node_id = node["id"]

                ur = await _mcp_call(
                    client, admin_token, "update_entity",
                    {"id": node_id, "expected_version": 1, "title": "NewTitle"},
                )

        assert not _result_is_error(ur)
        payload = _extract_tool_payload(ur)
        assert payload is not None
        updated = payload["node"]
        assert updated["title"] == "NewTitle"
        assert updated["body"] == "keep me", "body must not change when not in patch"
        assert updated["version"] == 2


# ---------------------------------------------------------------------------
# archive_entity
# ---------------------------------------------------------------------------


class TestArchiveEntity:
    """Task 4: archive_entity — node disappears from context_load; get_entity still works."""

    @pytest.mark.asyncio
    async def test_archive_entity_removed_from_context_load(
        self, pool, admin_token, mcp_app
    ):
        """Archived node must be absent from context_load results."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "ToArchive", "context": "dev", "kind": "fact"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                ar = await _mcp_call(
                    client, admin_token, "archive_entity",
                    {"id": node_id, "expected_version": 1},
                )
                assert not _result_is_error(ar), f"archive failed: {ar}"

                cl = await _mcp_call(
                    client, admin_token, "context_load",
                    {"context": "dev"},
                )

        assert not _result_is_error(cl)
        payload = _extract_tool_payload(cl)
        assert payload is not None
        ids = [n["id"] for n in payload["nodes"]]
        assert node_id not in ids, "archived node must not appear in context_load"

    @pytest.mark.asyncio
    async def test_archive_entity_get_entity_returns_archived_status(
        self, pool, admin_token, mcp_app
    ):
        """get_entity on an archived node must return the node with status='archived'."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "ArchiveGet", "context": "dev"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                await _mcp_call(
                    client, admin_token, "archive_entity",
                    {"id": node_id, "expected_version": 1},
                )

                gr = await _mcp_call(
                    client, admin_token, "get_entity",
                    {"id": node_id},
                )

        assert not _result_is_error(gr)
        payload = _extract_tool_payload(gr)
        assert payload is not None
        assert payload["status"] == "archived"
        assert payload["id"] == node_id

    @pytest.mark.asyncio
    async def test_archive_entity_returns_structured_result(
        self, pool, admin_token, mcp_app
    ):
        """archive_entity must return {id, status='archived', version}."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "ArchiveResult", "context": "dev"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                ar = await _mcp_call(
                    client, admin_token, "archive_entity",
                    {"id": node_id, "expected_version": 1},
                )

        assert not _result_is_error(ar)
        payload = _extract_tool_payload(ar)
        assert payload is not None
        assert payload["id"] == node_id
        assert payload["status"] == "archived"
        assert payload["version"] == 2

    @pytest.mark.asyncio
    async def test_archive_entity_read_only_token_rejected(
        self, pool, admin_token, read_token, mcp_app
    ):
        """A read-only token must receive permission_denied on archive_entity."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "ArchiveReadOnly", "context": "dev"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                ar = await _mcp_call(
                    client, read_token, "archive_entity",
                    {"id": node_id, "expected_version": 1},
                )

        payload = _extract_tool_payload(ar)
        assert payload is not None
        assert "error" in payload
        assert payload["error"].get("domain_code") == "permission_denied"

    @pytest.mark.asyncio
    async def test_archive_entity_version_conflict(self, pool, admin_token, mcp_app):
        """Stale expected_version on archive returns version_conflict."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "ArchiveConflict", "context": "dev"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                ar = await _mcp_call(
                    client, admin_token, "archive_entity",
                    {"id": node_id, "expected_version": 99},
                )

        payload = _extract_tool_payload(ar)
        assert payload is not None
        assert "error" in payload
        assert payload["error"].get("domain_code") == "version_conflict"


# ---------------------------------------------------------------------------
# link_entities + unlink_entity round-trip
# ---------------------------------------------------------------------------


class TestLinkUnlinkRoundTrip:
    """Task 4: link_entities + unlink_entity — full round-trip + hint forwarding."""

    @pytest.mark.asyncio
    async def test_link_get_related_unlink_round_trip(
        self, pool, admin_token, mcp_app
    ):
        """
        Create two nodes → link them → get_related shows edge →
        unlink → get_related no longer shows edge.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "SrcNode", "context": "dev"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "DstNode", "context": "dev"},
                )
                src_id = _extract_tool_payload(r1)["node"]["id"]
                dst_id = _extract_tool_payload(r2)["node"]["id"]

                # --- link ---
                lr = await _mcp_call(
                    client, admin_token, "link_entities",
                    {
                        "src_id": src_id,
                        "dst_id": dst_id,
                        "label": "depends_on",
                        "context": "dev",
                    },
                )
                assert not _result_is_error(lr), f"link_entities failed: {lr}"
                lp = _extract_tool_payload(lr)
                edge_id = lp["edge"]["id"]

                # --- get_related: edge must be present ---
                gr1 = await _mcp_call(
                    client, admin_token, "get_related",
                    {"id": src_id, "direction": "out"},
                )
                gr1p = _extract_tool_payload(gr1)
                peer_ids_before = [e["peer"]["id"] for e in gr1p.get("edges", [])]
                assert dst_id in peer_ids_before, (
                    "dst must appear as a peer after link_entities"
                )

                # --- unlink ---
                ul = await _mcp_call(
                    client, admin_token, "unlink_entity",
                    {"edge_id": edge_id},
                )
                assert not _result_is_error(ul), f"unlink_entity failed: {ul}"
                ulp = _extract_tool_payload(ul)
                assert ulp["edge_id"] == edge_id
                assert ulp["valid_to"] is not None, "valid_to must be set after unlink"

                # --- get_related: edge must be absent ---
                gr2 = await _mcp_call(
                    client, admin_token, "get_related",
                    {"id": src_id, "direction": "out"},
                )

        gr2p = _extract_tool_payload(gr2)
        peer_ids_after = [e["peer"]["id"] for e in gr2p.get("edges", [])]
        assert dst_id not in peer_ids_after, (
            "dst must NOT appear as a peer after unlink_entity"
        )

    @pytest.mark.asyncio
    async def test_link_entities_returns_edge_with_hints(
        self, pool, admin_token, mcp_app
    ):
        """link_entities must return the edge dict and a hints list."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "EdgeSrc", "context": "dev"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "EdgeDst", "context": "dev"},
                )
                src_id = _extract_tool_payload(r1)["node"]["id"]
                dst_id = _extract_tool_payload(r2)["node"]["id"]

                lr = await _mcp_call(
                    client, admin_token, "link_entities",
                    {
                        "src_id": src_id,
                        "dst_id": dst_id,
                        "label": "part_of",
                        "context": "dev",
                    },
                )

        assert not _result_is_error(lr)
        payload = _extract_tool_payload(lr)
        assert payload is not None
        edge = payload["edge"]
        assert edge["src_id"] == src_id
        assert edge["dst_id"] == dst_id
        assert edge["label"] == "part_of"
        assert isinstance(edge["id"], str) and edge["id"]
        # hints and idempotent_hit must be present
        assert "hints" in payload
        assert isinstance(payload["hints"], list)
        assert "idempotent_hit" in payload

    @pytest.mark.asyncio
    async def test_link_entities_read_only_token_rejected(
        self, pool, admin_token, read_token, mcp_app
    ):
        """A read-only token must receive permission_denied on link_entities."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "LSrc", "context": "dev"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "LDst", "context": "dev"},
                )
                src_id = _extract_tool_payload(r1)["node"]["id"]
                dst_id = _extract_tool_payload(r2)["node"]["id"]

                lr = await _mcp_call(
                    client, read_token, "link_entities",
                    {
                        "src_id": src_id,
                        "dst_id": dst_id,
                        "label": "relates_to",
                        "context": "dev",
                    },
                )

        payload = _extract_tool_payload(lr)
        assert payload is not None
        assert "error" in payload
        assert payload["error"].get("domain_code") == "permission_denied"

    @pytest.mark.asyncio
    async def test_unlink_entity_read_only_token_rejected(
        self, pool, admin_token, read_token, mcp_app
    ):
        """A read-only token must receive permission_denied on unlink_entity."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "ULSrc", "context": "dev"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "ULDst", "context": "dev"},
                )
                src_id = _extract_tool_payload(r1)["node"]["id"]
                dst_id = _extract_tool_payload(r2)["node"]["id"]
                lr = await _mcp_call(
                    client, admin_token, "link_entities",
                    {
                        "src_id": src_id,
                        "dst_id": dst_id,
                        "label": "relates_to",
                        "context": "dev",
                    },
                )
                edge_id = _extract_tool_payload(lr)["edge"]["id"]

                ul = await _mcp_call(
                    client, read_token, "unlink_entity",
                    {"edge_id": edge_id},
                )

        payload = _extract_tool_payload(ul)
        assert payload is not None
        assert "error" in payload
        assert payload["error"].get("domain_code") == "permission_denied"

    @pytest.mark.asyncio
    async def test_link_entities_idempotency_key_replay(
        self, pool, admin_token, mcp_app
    ):
        """
        Replaying link_entities with the same idempotency_key must not raise
        an error — edge creation is idempotent by key.
        """
        ikey = "test-edge-ikey-xyz789"  # gitleaks:allow — synthetic idempotency key
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "IdemSrc", "context": "dev"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "IdemDst", "context": "dev"},
                )
                src_id = _extract_tool_payload(r1)["node"]["id"]
                dst_id = _extract_tool_payload(r2)["node"]["id"]

                e1 = await _mcp_call(
                    client, admin_token, "link_entities",
                    {
                        "src_id": src_id,
                        "dst_id": dst_id,
                        "label": "relates_to",
                        "context": "dev",
                        "idempotency_key": ikey,
                    },
                )
                e2 = await _mcp_call(
                    client, admin_token, "link_entities",
                    {
                        "src_id": src_id,
                        "dst_id": dst_id,
                        "label": "relates_to",
                        "context": "dev",
                        "idempotency_key": ikey,
                    },
                )

        assert not _result_is_error(e1)
        assert not _result_is_error(e2)
        p1 = _extract_tool_payload(e1)
        p2 = _extract_tool_payload(e2)
        # Both calls must return the same edge id
        assert p1["edge"]["id"] == p2["edge"]["id"]

    @pytest.mark.asyncio
    async def test_link_entities_missing_src_returns_not_found(
        self, pool, admin_token, mcp_app
    ):
        """link_entities with a non-existent src_id must return not_found."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "DstOnly", "context": "dev"},
                )
                dst_id = _extract_tool_payload(r2)["node"]["id"]
                fake_src = "00000000-0000-0000-0000-000000000001"

                lr = await _mcp_call(
                    client, admin_token, "link_entities",
                    {
                        "src_id": fake_src,
                        "dst_id": dst_id,
                        "label": "relates_to",
                        "context": "dev",
                    },
                )

        payload = _extract_tool_payload(lr)
        assert payload is not None
        assert "error" in payload
        assert payload["error"].get("domain_code") == "not_found"

    @pytest.mark.asyncio
    async def test_link_context_out_of_scope_rejected(
        self, pool, admin_token, dev_write_token, mcp_app
    ):
        """link_entities to an out-of-scope context must return permission_denied."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "LSrcDev", "context": "dev"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "LDstOther", "context": "other"},
                )
                src_id = _extract_tool_payload(r1)["node"]["id"]
                dst_id = _extract_tool_payload(r2)["node"]["id"]

                lr = await _mcp_call(
                    client, dev_write_token, "link_entities",
                    {
                        "src_id": src_id,
                        "dst_id": dst_id,
                        "label": "relates_to",
                        "context": "other",   # out of scope for dev_write_token
                    },
                )

        payload = _extract_tool_payload(lr)
        assert payload is not None
        assert "error" in payload
        assert payload["error"].get("domain_code") == "permission_denied"


# ---------------------------------------------------------------------------
# FIX G — link_entities idempotent_hit correct probe
# ---------------------------------------------------------------------------


class TestLinkEntitiesIdempotentHit:
    """FIX G: second call with same idempotency_key must return idempotent_hit=True."""

    @pytest.mark.asyncio
    async def test_link_entities_idempotency_second_call_returns_idempotent_hit_true(
        self, pool, admin_token, mcp_app
    ):
        """
        Calling link_entities twice with the same idempotency_key:
        - first call: idempotent_hit must be False (new edge)
        - second call: idempotent_hit must be True (replay)
        """
        ikey = "test-edge-idem-fixg-abc123"  # gitleaks:allow — synthetic idempotency key
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "IdemGSrc", "context": "dev"},
                )
                r2 = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "IdemGDst", "context": "dev"},
                )
                src_id = _extract_tool_payload(r1)["node"]["id"]
                dst_id = _extract_tool_payload(r2)["node"]["id"]

                e1 = await _mcp_call(
                    client, admin_token, "link_entities",
                    {
                        "src_id": src_id,
                        "dst_id": dst_id,
                        "label": "relates_to",
                        "context": "dev",
                        "idempotency_key": ikey,
                    },
                )
                e2 = await _mcp_call(
                    client, admin_token, "link_entities",
                    {
                        "src_id": src_id,
                        "dst_id": dst_id,
                        "label": "relates_to",
                        "context": "dev",
                        "idempotency_key": ikey,
                    },
                )

        assert not _result_is_error(e1)
        assert not _result_is_error(e2)
        p1 = _extract_tool_payload(e1)
        p2 = _extract_tool_payload(e2)
        assert p1 is not None and p2 is not None
        assert p1["idempotent_hit"] is False, (
            f"first call must return idempotent_hit=False, got: {p1['idempotent_hit']}"
        )
        assert p2["idempotent_hit"] is True, (
            f"second call must return idempotent_hit=True, got: {p2['idempotent_hit']}"
        )
        assert p1["edge"]["id"] == p2["edge"]["id"], "both calls must return same edge id"


# ---------------------------------------------------------------------------
# FIX H — untested write gates: cross-context + secret-node mutations
# ---------------------------------------------------------------------------


class TestWriteGates:
    """
    FIX H: update_entity / archive_entity gates are proven by tests.
    Cross-context: out-of-scope node must not be mutated (error returned).
    Secret node: non-admin must not be able to update/archive.
    """

    @pytest.mark.asyncio
    async def test_update_entity_cross_context_denied(
        self, pool, admin_token, dev_write_token, mcp_app
    ):
        """
        A dev-scoped write token cannot update a node in 'other' context.
        Must return an error (not_found or permission_denied — not a successful mutation).
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "OtherContextUpdate", "context": "other", "kind": "fact"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                ur = await _mcp_call(
                    client, dev_write_token, "update_entity",
                    {
                        "id": node_id,
                        "expected_version": 1,
                        "title": "ShouldNotUpdate",
                    },
                )

        payload = _extract_tool_payload(ur)
        assert payload is not None
        assert "error" in payload, (
            f"cross-context update must fail with an error, got: {payload}"
        )
        # Must NOT be a successful mutation (no 'node' key at the top level).
        assert "node" not in payload, "cross-context update must not succeed"

    @pytest.mark.asyncio
    async def test_archive_entity_cross_context_denied(
        self, pool, admin_token, dev_write_token, mcp_app
    ):
        """
        A dev-scoped write token cannot archive a node in 'other' context.
        Must return an error (not_found or permission_denied).
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "OtherContextArchive", "context": "other", "kind": "fact"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                ar = await _mcp_call(
                    client, dev_write_token, "archive_entity",
                    {"id": node_id, "expected_version": 1},
                )

        payload = _extract_tool_payload(ar)
        assert payload is not None
        assert "error" in payload, (
            f"cross-context archive must fail with an error, got: {payload}"
        )

    @pytest.mark.asyncio
    async def test_update_entity_secret_node_non_admin_denied(
        self, pool, admin_token, dev_write_token, mcp_app
    ):
        """
        A non-admin write token cannot update a secret node.
        Must return permission_denied or not_found — not a successful mutation.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "SecretNodeUpdate", "context": "dev", "kind": "secret"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                ur = await _mcp_call(
                    client, dev_write_token, "update_entity",
                    {
                        "id": node_id,
                        "expected_version": 1,
                        "title": "ShouldNotUpdateSecret",
                    },
                )

        payload = _extract_tool_payload(ur)
        assert payload is not None
        assert "error" in payload, (
            f"non-admin update of secret node must fail with an error, got: {payload}"
        )
        # Must not succeed
        assert "node" not in payload, "secret node update must not succeed for non-admin"

    @pytest.mark.asyncio
    async def test_archive_entity_secret_node_non_admin_denied(
        self, pool, admin_token, dev_write_token, mcp_app
    ):
        """
        A non-admin write token cannot archive a secret node.
        Must return permission_denied or not_found.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "SecretNodeArchive", "context": "dev", "kind": "secret"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                ar = await _mcp_call(
                    client, dev_write_token, "archive_entity",
                    {"id": node_id, "expected_version": 1},
                )

        payload = _extract_tool_payload(ar)
        assert payload is not None
        assert "error" in payload, (
            f"non-admin archive of secret node must fail with an error, got: {payload}"
        )

    @pytest.mark.asyncio
    async def test_update_entity_cross_context_verified_not_mutated(
        self, pool, admin_token, dev_write_token, mcp_app
    ):
        """
        After a rejected cross-context update, the node title must remain unchanged.
        Confirms the gate actually prevented the mutation.
        """
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                cr = await _mcp_call(
                    client, admin_token, "save_entity",
                    {"title": "OriginalTitle", "context": "other", "kind": "fact"},
                )
                node_id = _extract_tool_payload(cr)["node"]["id"]

                # Attempt update with dev-scoped token (should fail).
                await _mcp_call(
                    client, dev_write_token, "update_entity",
                    {
                        "id": node_id,
                        "expected_version": 1,
                        "title": "MutatedTitle",
                    },
                )

                # Verify node is unchanged via admin read.
                gr = await _mcp_call(
                    client, admin_token, "get_entity",
                    {"id": node_id},
                )

        assert not _result_is_error(gr)
        payload = _extract_tool_payload(gr)
        assert payload is not None
        assert payload["title"] == "OriginalTitle", (
            "node title must remain unchanged after rejected cross-context update"
        )


# ---------------------------------------------------------------------------
# Task 4 — Contract gate integration: commit without sha warns but creates
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_save_entity_commit_without_sha_warns_but_creates(
    pool, admin_token, mcp_app
):
    """
    Contract gate (warn mode): a commit saved without 'sha' MUST still be created
    (version=1) AND the response hints list must contain a contract_violation entry
    for field='sha'.

    This is an integration test for the shared validation gate wired into
    save_entity. The gate is a no-op for kinds without a contract (e.g. concept,
    fact) so existing tests are unaffected.
    """
    async with run_lifespan(mcp_app):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=mcp_app),
            base_url="http://testserver",
        ) as client:
            # Seed a node to satisfy the commit contract's 'implements' required edge.
            seed_result = await _mcp_call(
                client, admin_token, "save_entity",
                {"title": "SeedProject", "context": "dev", "kind": "project"},
            )
            assert not _result_is_error(seed_result), (
                f"seed node creation must succeed: {seed_result}"
            )
            seed_id = _extract_tool_payload(seed_result)["node"]["id"]

            # Save a commit WITHOUT sha (required by contract) but WITH implements edge.
            # The write MUST proceed (warn mode — not block mode).
            result = await _mcp_call(
                client, admin_token, "save_entity",
                {
                    "title": "c1",
                    "kind": "commit",
                    "context": "dev",
                    "related": [{"to_id": seed_id, "relation": "implements"}],
                },
            )

    assert not _result_is_error(result), (
        f"save_entity must succeed in warn mode even with contract violations: {result}"
    )
    payload = _extract_tool_payload(result)
    assert payload is not None

    # Write must have proceeded — version=1 means the node was created.
    assert payload["node"]["version"] == 1, (
        f"node must be created (version=1) even with contract violations: {payload}"
    )

    # Contract violation hint must be present for missing 'sha'.
    hints = payload.get("hints", [])
    sha_violations = [
        h for h in hints
        if h.get("kind") == "contract_violation" and h.get("field") == "sha"
    ]
    assert sha_violations, (
        f"expected a contract_violation hint for field='sha', got hints={hints}"
    )


# ---------------------------------------------------------------------------
# prod-audit P0 regression tests (B2 endpoint-scope, M3 canonical secret gate)
# ---------------------------------------------------------------------------


class TestProdAuditP0:
    """Regression coverage for the P0 prod-audit fixes."""

    @pytest.mark.asyncio
    async def test_link_endpoints_out_of_scope_returns_not_found(
        self, pool, admin_token, dev_write_token, mcp_app
    ):
        """prod-audit B2: a token scoped to 'dev' must not be able to link two
        nodes that live in 'other' by passing an IN-scope context arg. The
        endpoints' own context is now enforced, and a scope miss collapses to
        not_found (no cross-context existence oracle). Contrast the existing
        test_link_context_out_of_scope_rejected, which passes an OUT-of-scope
        context arg and is rejected at the arg gate with permission_denied."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(client, admin_token, "save_entity",
                                     {"title": "OtherSrc", "context": "other"})
                r2 = await _mcp_call(client, admin_token, "save_entity",
                                     {"title": "OtherDst", "context": "other"})
                src_id = _extract_tool_payload(r1)["node"]["id"]
                dst_id = _extract_tool_payload(r2)["node"]["id"]

                lr = await _mcp_call(
                    client, dev_write_token, "link_entities",
                    {
                        "src_id": src_id,
                        "dst_id": dst_id,
                        "label": "relates_to",
                        "context": "dev",   # IN scope — but endpoints are in 'other'
                    },
                )

        payload = _extract_tool_payload(lr)
        assert payload is not None
        assert "error" in payload, (
            f"expected not_found for out-of-scope endpoints, got: {payload}"
        )
        assert payload["error"].get("domain_code") == "not_found"

    @pytest.mark.asyncio
    async def test_link_to_archived_endpoint_returns_not_found(
        self, pool, admin_token, mcp_app
    ):
        """prod-audit B2 (active-node contract): linking to an archived
        (tombstone) endpoint must be refused, not anchored on the dead row."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r1 = await _mcp_call(client, admin_token, "save_entity",
                                     {"title": "LiveNode", "context": "dev"})
                r2 = await _mcp_call(client, admin_token, "save_entity",
                                     {"title": "DeadNode", "context": "dev"})
                live_id = _extract_tool_payload(r1)["node"]["id"]
                dead_id = _extract_tool_payload(r2)["node"]["id"]
                await _mcp_call(client, admin_token, "archive_entity",
                                {"id": dead_id, "expected_version": 1})

                lr = await _mcp_call(
                    client, admin_token, "link_entities",
                    {"src_id": live_id, "dst_id": dead_id,
                     "label": "relates_to", "context": "dev"},
                )

        payload = _extract_tool_payload(lr)
        assert payload is not None
        assert "error" in payload, f"expected not_found for archived dst, got: {payload}"
        assert payload["error"].get("domain_code") == "not_found"

    @pytest.mark.asyncio
    async def test_save_entity_alias_to_secret_kind_requires_admin(
        self, pool, dev_write_token, mcp_app
    ):
        """prod-audit M3: an alias whose surface canonicalises away from 'secret'
        but RESOLVES to canonical 'secret' must not let a non-admin write token
        persist a secret node — the secret gate re-runs on the canonical kind."""
        # Seed a learned alias: surface 'credentials' -> canonical 'secret'.
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO label_aliases (scope, surface_form, canonical) "
                "VALUES ('kind', 'credentials', 'secret')")

        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r = await _mcp_call(
                    client, dev_write_token, "save_entity",
                    {"title": "Creds", "context": "dev", "kind": "credentials"},
                )

        payload = _extract_tool_payload(r)
        assert payload is not None
        assert "error" in payload, (
            f"expected permission_denied for alias-to-secret, got: {payload}"
        )
        assert payload["error"].get("domain_code") == "permission_denied"

    @pytest.mark.asyncio
    async def test_save_entity_canonical_context_still_allowed(
        self, pool, dev_write_token, mcp_app
    ):
        """Regression guard for the ADR change: a token scoped to the canonical
        context writing that context resolves to itself and is still allowed."""
        async with run_lifespan(mcp_app):
            async with httpx.AsyncClient(
                transport=ASGITransport(app=mcp_app),
                base_url="http://testserver",
            ) as client:
                r = await _mcp_call(
                    client, dev_write_token, "save_entity",
                    {"title": "OK", "context": "dev"})

        payload = _extract_tool_payload(r)
        assert payload is not None
        assert "error" not in payload, f"canonical write must pass, got: {payload}"
        assert payload["node"]["version"] == 1
        assert payload["node"]["context"] == "dev"
