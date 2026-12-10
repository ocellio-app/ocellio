"""a51 — mcp_request names WHAT was called (incident 06ace4e0 forensics).

Until a51 a successful tool call left only token_kind and user_id: the
forensics could not tell the leaked admin token from the grok bot. Now the row
carries tool, target id, token id, client IP and user agent — never any other
argument value.
"""
from __future__ import annotations

import json
import uuid

import pytest

from ocellio.auth.bootstrap import ensure_admin
from ocellio.auth.tokens import generate_personal_token, hash_token
from test_auth_failure_audit import CLIENT_IP, _client, _guarded_app
from test_write_tools import _mcp_call, run_lifespan


async def _success_rows(pool) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT ip, user_agent, detail FROM auth_events "
            "WHERE event_type = 'mcp_request' AND outcome = 'success' ORDER BY seq")
    return [{"ip": str(r["ip"]) if r["ip"] else None, "user_agent": r["user_agent"],
             "detail": json.loads(r["detail"])} for r in rows]


@pytest.mark.asyncio
async def test_tool_call_logs_tool_target_token_and_ip(pool):
    pt = generate_personal_token()
    await ensure_admin(pool, hash_token(pt))
    async with pool.acquire() as conn:
        token_id = str(await conn.fetchval(
            "SELECT id FROM personal_tokens WHERE label = 'bootstrap-admin'"))
    target = str(uuid.uuid4())
    app = _guarded_app(pool)
    async with run_lifespan(app):
        async with _client(app) as c:
            await _mcp_call(c, pt, "ping", {})
            await _mcp_call(c, pt, "get_entity", {"id": target.upper()})
            await _mcp_call(c, pt, "search_entities", {"query": "streng-geheimer-suchtext"})

    rows = await _success_rows(pool)
    assert [r["detail"]["tool"] for r in rows] == ["ping", "get_entity", "search_entities"]
    assert rows[0]["detail"]["target_id"] is None
    assert rows[1]["detail"]["target_id"] == target          # normalised to lower case
    for r in rows:
        assert r["detail"]["token_kind"] == "pt"
        assert r["detail"]["token_id"] == token_id
        assert r["ip"] == CLIENT_IP
        assert r["user_agent"]
    # argument values other than ids never reach the log
    assert "streng-geheimer-suchtext" not in json.dumps([r["detail"] for r in rows])


def test_target_id_takes_only_uuid_shaped_id_arguments():
    from ocellio.mcp.server import _target_id
    u = str(uuid.uuid4())
    assert _target_id({"id": u}) == u
    assert _target_id({"src_id": u, "dst_id": str(uuid.uuid4())}) == u
    assert _target_id({"id": "not-a-uuid", "query": u}) is None   # query is not an id key
    assert _target_id(None) is None


@pytest.mark.asyncio
async def test_oauth_call_logs_stable_client_id(pool):
    """ot_ access tokens rotate hourly; client_id stays the same per connector."""
    from ocellio.auth.oauth import create_access_token, register_client
    from ocellio.auth.scope import Scope
    from ocellio.auth.users import create_user
    async with pool.acquire() as conn:
        user = await create_user(conn, name="Human", is_admin=False, email="h@x.test")
        client = await register_client(conn, client_name="Claude",
                                       redirect_uris=["https://claude.ai/api/mcp/auth_callback"])
        plaintext, row = await create_access_token(
            conn, client_id=client["id"], user_id=user["id"],
            scope=Scope(permission="write"), resource="https://testserver/mcp")
    app = _guarded_app(pool)
    async with run_lifespan(app):
        async with _client(app) as c:
            await _mcp_call(c, plaintext, "ping", {})
    rows = await _success_rows(pool)
    assert len(rows) == 1
    detail = rows[0]["detail"]
    assert detail["token_kind"] == "ot" and detail["tool"] == "ping"
    assert detail["token_id"] == str(row["id"])
    assert detail["client_id"] == str(client["id"])
