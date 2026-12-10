"""AUTH-03 (task 06ad32b9-0dc3): OAuth grants stay visible while their refresh
chain lives, revoking ends the whole chain, and a chain ends for good 90 days
after the consent (owner 2026-11-27: "90 days"), then a new consent is needed."""
from __future__ import annotations

import pytest

from ocellio.auth.oauth import create_access_token, create_refresh_token, register_client, \
    rotate_refresh
from ocellio.auth.oauth_grants import list_granted_clients_for_user, revoke_client_for_user
from ocellio.auth.scope import Scope
from ocellio.auth.users import create_user
from ocellio.settings import settings

RES = "https://mcp.example.com/mcp"


async def _grant(pool):
    async with pool.acquire() as conn:
        user = await create_user(conn, name="Chain", is_admin=False)
        client = await register_client(conn, client_name="claude.ai",
                                       redirect_uris=["https://example.com/cb"])
        scope = Scope(permission="write")
        await create_access_token(conn, client_id=str(client["id"]), user_id=str(user["id"]),
                                  scope=scope, resource=RES)
        refresh, row = await create_refresh_token(conn, client_id=str(client["id"]),
                                                  user_id=str(user["id"]), scope=scope,
                                                  resource=RES)
    return user, client, refresh, row


@pytest.mark.asyncio
async def test_grant_stays_listed_while_its_refresh_chain_lives(pool):
    user, client, _, _ = await _grant(pool)
    async with pool.acquire() as conn:
        # the 1 h access token is gone, the refresh chain is not
        await conn.execute("UPDATE oauth_access_tokens SET expires_at = now() - interval '1 minute'")
        rows = await list_granted_clients_for_user(conn, str(user["id"]))
    assert [r["client_name"] for r in rows] == ["claude.ai"]
    assert rows[0]["active_tokens"] == 0


@pytest.mark.asyncio
async def test_revoking_ends_the_whole_chain(pool):
    user, client, refresh, _ = await _grant(pool)
    async with pool.acquire() as conn:
        await conn.execute("UPDATE oauth_access_tokens SET expires_at = now() - interval '1 minute'")
        assert await revoke_client_for_user(conn, str(client["id"]), str(user["id"])) == 2
        assert await list_granted_clients_for_user(conn, str(user["id"])) == []
        assert await rotate_refresh(conn, refresh_token=refresh, client_id=str(client["id"]),
                                    resource=RES) is None


@pytest.mark.asyncio
async def test_rotation_keeps_the_chain_start_and_never_outlives_it(pool):
    user, client, refresh, row = await _grant(pool)
    async with pool.acquire() as conn:
        # the consent was 85 days ago: a rotation may only reach day 90
        await conn.execute(
            "UPDATE oauth_refresh_tokens SET chain_started_at = now() - interval '85 days'")
        result = await rotate_refresh(conn, refresh_token=refresh, client_id=str(client["id"]),
                                      resource=RES)
        assert result is not None
        new = result[3]
        days_left = await conn.fetchval(
            "SELECT extract(epoch FROM $1::timestamptz - now()) / 86400", new["expires_at"])
        start_age = await conn.fetchval(
            "SELECT extract(epoch FROM now() - $1::timestamptz) / 86400", new["chain_started_at"])
    assert 84.9 < float(start_age) < 85.1          # copied, not restarted
    assert 4.9 < float(days_left) < 5.1            # 90 - 85, not 30


@pytest.mark.asyncio
async def test_after_the_cap_the_app_needs_a_new_consent(pool):
    user, client, refresh, _ = await _grant(pool)
    cap = settings.oauth_refresh_chain_max_days
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE oauth_refresh_tokens SET chain_started_at = now() - make_interval(days => $1)",
            cap + 1)
        assert await rotate_refresh(conn, refresh_token=refresh, client_id=str(client["id"]),
                                    resource=RES) is None


@pytest.mark.asyncio
async def test_a_chain_from_before_the_migration_starts_at_its_token(pool):
    """chain_started_at NULL (rows before 0029): the token's created_at counts."""
    user, client, refresh, _ = await _grant(pool)
    async with pool.acquire() as conn:
        await conn.execute("UPDATE oauth_refresh_tokens SET chain_started_at = NULL, "
                           "created_at = now() - interval '20 days'")
        result = await rotate_refresh(conn, refresh_token=refresh, client_id=str(client["id"]),
                                      resource=RES)
        start_age = await conn.fetchval(
            "SELECT extract(epoch FROM now() - $1::timestamptz) / 86400",
            result[3]["chain_started_at"])
    assert 19.9 < float(start_age) < 20.1


def test_the_cap_is_ninety_days():
    assert settings.oauth_refresh_chain_max_days == 90
