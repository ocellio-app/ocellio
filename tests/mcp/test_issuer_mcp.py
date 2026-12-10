"""koseki S1-07 over MCP: an agent from the identity issuer writes with its
credential, and every refusal reaches the agent as a readable tool error —
auth_invalid pointing to the issuer (401), issuer_unavailable (503),
name_conflict — instead of an HTTP 401 that would start ocellio's own OAuth."""
from __future__ import annotations

import importlib.util
import json
import uuid
from pathlib import Path

import pytest

from _mcp_helpers import call_tool
from ocellio.auth import issuer
from ocellio.auth.users import create_user

_spec = importlib.util.spec_from_file_location(
    "issuer_fake", Path(__file__).resolve().parents[1] / "auth" / "_issuer_fake.py")
fake_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fake_mod)

TOKEN = "kst_test-misty-a"


@pytest.fixture
async def koseki(pool):
    async with pool.acquire() as conn:
        owner = await create_user(conn, name="Robin", is_admin=False,
                                  email=f"o{uuid.uuid4().hex}@x.test")
    fake = fake_mod.FakeIssuer()
    fake.active(TOKEN)
    rt = fake_mod.runtime(fake, owner_id=owner["id"], contexts=["dev"], kinds=None)
    issuer.set_runtime(rt)
    yield fake
    issuer.set_runtime(None)
    await rt.aclose()


@pytest.mark.asyncio
async def test_an_issuer_agent_writes_as_itself(pool, koseki):
    out = await call_tool(pool, TOKEN, "save_entity",
                          {"title": "from koseki", "context": "dev", "kind": "note"})
    async with pool.acquire() as conn:
        agent = await conn.fetchrow("SELECT id::text AS id, name FROM users WHERE subject=$1",
                                    fake_mod.SUB)
        created_by = await conn.fetchval("SELECT created_by FROM nodes WHERE id=$1::uuid",
                                         out["node"]["id"])
        req = await conn.fetchrow("SELECT detail FROM auth_events WHERE event_type="
                                  "'mcp_request' AND outcome='success' ORDER BY seq DESC LIMIT 1")
    assert "error" not in out and agent["name"] == "misty"
    assert created_by == agent["id"]
    detail = json.loads(req["detail"])
    assert detail["token_kind"] == "issuer" and detail["setup_id"] == fake_mod.SETUP


@pytest.mark.asyncio
async def test_inactive_credential_reads_as_auth_invalid_pointing_to_the_issuer(pool, koseki):
    koseki.inactive(TOKEN)
    out = await call_tool(pool, TOKEN, "list_kinds", {})
    err = out["error"]
    assert err["domain_code"] == "auth_invalid" and err["code"] == -32001
    assert fake_mod.ISSUER in err["message"] and "not active" in err["message"]


@pytest.mark.asyncio
async def test_issuer_outage_reads_as_issuer_unavailable(pool, koseki):
    koseki.mode = "down"
    out = await call_tool(pool, TOKEN, "search_entities", {"query": "x"})
    assert out["error"]["domain_code"] == "issuer_unavailable"
    assert "unavailable" in out["error"]["message"]


@pytest.mark.asyncio
async def test_name_conflict_names_the_conflict(pool, koseki):
    async with pool.acquire() as conn:
        await create_user(conn, name="Misty", is_admin=False, email=f"m{uuid.uuid4().hex}@x.test")
    out = await call_tool(pool, TOKEN, "list_kinds", {})
    assert out["error"]["domain_code"] == "name_conflict"
    assert "'misty'" in out["error"]["message"]


@pytest.mark.asyncio
async def test_the_issuer_agent_cannot_reach_admin_tools(pool, koseki):
    out = await call_tool(pool, TOKEN, "auth_events", {})
    assert out["error"]["domain_code"] == "permission_denied"


@pytest.mark.asyncio
async def test_with_mcp_request_rows_a_cached_acceptance_adds_no_issuer_row(pool, koseki):
    await call_tool(pool, TOKEN, "list_kinds", {})
    await call_tool(pool, TOKEN, "list_kinds", {})
    async with pool.acquire() as conn:
        issuer_rows = await conn.fetchval("SELECT count(*) FROM auth_events WHERE "
                                          "event_type='issuer_credential' AND outcome='success'")
        setups = [json.loads(r["detail"]).get("setup_id") for r in await conn.fetch(
            "SELECT detail::text AS detail FROM auth_events WHERE event_type='mcp_request' "
            "AND outcome='success'")]
    assert issuer_rows == 1 and setups == [fake_mod.SETUP, fake_mod.SETUP]
