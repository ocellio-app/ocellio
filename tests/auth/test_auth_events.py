import json

import asyncpg
import pytest

from ocellio.auth.auth_events import emit, record_auth_event
from ocellio.auth.users import create_user


def _detail(row):
    d = row["detail"]
    return json.loads(d) if isinstance(d, str) else d


@pytest.mark.asyncio
async def test_record_minimal_failure(pool):
    async with pool.acquire() as conn:
        await record_auth_event(conn, event_type="login_failure", outcome="failure",
                                actor="public", ip="1.2.3.4", detail={"reason": "bad_passkey"})
        row = await conn.fetchrow("SELECT * FROM auth_events ORDER BY seq DESC LIMIT 1")
    assert row["event_type"] == "login_failure" and row["outcome"] == "failure"
    assert row["user_id"] is None and row["actor"] == "public"
    assert _detail(row)["reason"] == "bad_passkey"


@pytest.mark.asyncio
async def test_record_with_user(pool):
    async with pool.acquire() as conn:
        u = await create_user(conn, name="Alice", is_admin=False)
        await record_auth_event(conn, event_type="login_success", user_id=u["id"],
                                source="web", detail={})
        row = await conn.fetchrow("SELECT * FROM auth_events WHERE event_type='login_success'")
    assert str(row["user_id"]) == str(u["id"]) and row["outcome"] == "success"


@pytest.mark.asyncio
async def test_check_rejects_bad_outcome(pool):
    async with pool.acquire() as conn:
        with pytest.raises(asyncpg.exceptions.CheckViolationError):
            await record_auth_event(conn, event_type="x", outcome="bogus")


@pytest.mark.asyncio
async def test_emit_is_best_effort(pool):
    # A CHECK violation inside emit() must be swallowed, never raised.
    await emit(pool, event_type="login_success", outcome="not_a_valid_outcome")
    async with pool.acquire() as conn:
        n = await conn.fetchval("SELECT count(*) FROM auth_events")
    assert n == 0  # the bad row was rejected, but emit() did not raise


@pytest.mark.asyncio
async def test_non_address_ip_is_stored_as_null(pool):
    """a48: real_client_ip() falls back to "anon"; ip is an inet column, so that
    value failed the INSERT and emit() silently dropped the whole event."""
    await emit(pool, event_type="mcp_request", actor="public", ip="anon",
               source="mcp", outcome="failure", detail={"reason": "missing_bearer"})
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT ip, detail FROM auth_events")
    assert row is not None
    assert row["ip"] is None
    assert _detail(row) == {"reason": "missing_bearer"}
