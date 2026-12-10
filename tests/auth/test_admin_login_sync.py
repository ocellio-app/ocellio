"""a50 — the env admin token is the admin's web sign-in; a rotated env hash
re-keys that personal token (auth.bootstrap.sync_admin_login_token).

Incident 06ad05fd (2026-10-14): the env hash was rotated, the old
``bootstrap-admin`` row kept the leaked value, and revoking that row locked the
admin out of the web UI. These tests pin the repaired behaviour on the
function; tests/test_startup_admin_token_sync.py drives the real start.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from ocellio.auth.bootstrap import (
    ADMIN_LOGIN_LABEL,
    ensure_admin,
    sync_admin_login_token,
)
from ocellio.auth.scope import Scope
from ocellio.auth.tokens import hash_token
from ocellio.auth.users import (
    create_personal_token,
    create_user,
    find_active_personal_token_by_hash,
)

OLD = hash_token("pt_" + "o" * 32)
NEW = hash_token("pt_" + "n" * 32)


async def _admin_row(conn):
    return await conn.fetchrow(
        "SELECT id, token_hash, revoked_at, expires_at, scope_permission, "
        "scope_contexts, scope_kinds FROM personal_tokens WHERE label = $1",
        ADMIN_LOGIN_LABEL)


async def _rotated_events(conn) -> list[dict]:
    rows = await conn.fetch(
        "SELECT actor, source, detail FROM auth_events WHERE event_type = 'token_rotated'")
    return [{**dict(r), "detail": json.loads(r["detail"])
             if isinstance(r["detail"], str) else r["detail"]} for r in rows]


@pytest.mark.asyncio
async def test_rotation_heals_the_incident_old_dead_new_signs_in(pool):
    """The incident path: env rotated AND the row revoked. One start heals it."""
    await ensure_admin(pool, OLD)
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE personal_tokens SET revoked_at = now() WHERE label = $1",
            ADMIN_LOGIN_LABEL)

    assert await sync_admin_login_token(pool, NEW) == "rotated"

    async with pool.acquire() as conn:
        assert await find_active_personal_token_by_hash(conn, OLD) is None
        pt = await find_active_personal_token_by_hash(conn, NEW)
        events = await _rotated_events(conn)
    assert pt is not None and pt["label"] == ADMIN_LOGIN_LABEL
    scope = Scope(permission=pt["scope_permission"], contexts=pt["scope_contexts"],
                  kinds=pt["scope_kinds"])
    assert scope.is_admin() and scope.opens_web_session()
    assert len(events) == 1
    assert events[0]["source"] == "ops"
    assert events[0]["actor"] == "system:sync_admin_login_token"
    assert events[0]["detail"]["was_revoked"] is True


@pytest.mark.asyncio
async def test_rotation_restores_a_working_sign_in(pool):
    """Break-glass: whatever happened to the row, a new env token signs in again —
    no expiry, admin, no context/kind limit."""
    await ensure_admin(pool, OLD)
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE personal_tokens SET expires_at = now() - interval '1 day', "
            "scope_permission = 'read', scope_contexts = ARRAY['dev'], "
            "scope_kinds = ARRAY['note'] WHERE label = $1", ADMIN_LOGIN_LABEL)

    assert await sync_admin_login_token(pool, NEW) == "rotated"

    async with pool.acquire() as conn:
        row = await _admin_row(conn)
    assert row["token_hash"] == NEW and row["revoked_at"] is None
    assert row["expires_at"] is None and row["scope_permission"] == "admin"
    assert row["scope_contexts"] is None and row["scope_kinds"] is None


@pytest.mark.asyncio
async def test_same_hash_changes_nothing_and_a_revoke_stays(pool):
    await ensure_admin(pool, OLD)
    assert await sync_admin_login_token(pool, OLD) == "unchanged"
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE personal_tokens SET revoked_at = now() WHERE label = $1",
            ADMIN_LOGIN_LABEL)

    assert await sync_admin_login_token(pool, OLD) == "unchanged"

    async with pool.acquire() as conn:
        assert (await _admin_row(conn))["revoked_at"] is not None
        assert await _rotated_events(conn) == []


@pytest.mark.asyncio
async def test_missing_row_is_reported_never_created(pool):
    assert await sync_admin_login_token(pool, NEW) == "missing"  # no users at all
    async with pool.acquire() as conn:
        # A non-admin's token with that label is not the admin sign-in.
        user = await create_user(conn, name="Human", is_admin=False, email="h@x.test")
        await create_personal_token(conn, user_id=user["id"], token_hash=OLD,
                                    scope=Scope(permission="write"),
                                    label=ADMIN_LOGIN_LABEL)

    assert await sync_admin_login_token(pool, NEW) == "missing"

    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM personal_tokens") == 1
        assert await conn.fetchval("SELECT token_hash FROM personal_tokens") == OLD


@pytest.mark.asyncio
@pytest.mark.parametrize("holder", ["other_user", "restricted"])
async def test_conflict_that_could_lock_out_changes_nothing(pool, holder):
    """The new hash already belongs to a token the admin cannot sign in with
    (another user's, or a restricted one): the start must not crash on the
    UNIQUE index, and nothing changes — revoking the old row could lock out."""
    await ensure_admin(pool, OLD)
    async with pool.acquire() as conn:
        if holder == "other_user":
            other = await create_user(conn, name="Bot", is_admin=False, email="b@x.test")
            owner, scope = other["id"], Scope(permission="write")
        else:
            owner = str(await conn.fetchval("SELECT id FROM users WHERE is_admin"))
            scope = Scope(permission="write", contexts=["dev"])
        await create_personal_token(conn, user_id=owner, token_hash=NEW, scope=scope,
                                    label="taken")

    assert await sync_admin_login_token(pool, NEW) == "conflict"

    async with pool.acquire() as conn:
        row = await _admin_row(conn)
    assert row["token_hash"] == OLD and row["revoked_at"] is None


@pytest.mark.asyncio
async def test_env_token_minted_in_ocellio_takes_over_the_binding(pool):
    """The new admin token was minted inside ocellio: it signs in through its own
    row. The binding moves there, so the old — maybe leaked — value dies now and
    the NEXT rotation kills this one too (review a50, verify:1)."""
    await ensure_admin(pool, OLD)
    async with pool.acquire() as conn:
        admin_id = str(await conn.fetchval("SELECT id FROM users WHERE is_admin"))
        minted = await create_personal_token(conn, user_id=admin_id, token_hash=NEW,
                                             scope=Scope(permission="write"),
                                             label="login", expires_at=None)

    assert await sync_admin_login_token(pool, NEW) == "rebound"
    assert await sync_admin_login_token(pool, NEW) == "unchanged"  # no repeat event

    async with pool.acquire() as conn:
        assert await find_active_personal_token_by_hash(conn, OLD) is None
        row = await _admin_row(conn)
        assert str(row["id"]) == minted["id"]
        assert row["scope_permission"] == "admin" and row["expires_at"] is None
        events = await conn.fetch(
            "SELECT detail->>'env_token_id' AS env FROM auth_events "
            "WHERE event_type = 'token_revoked' AND actor = 'system:sync_admin_login_token'")
    assert [e["env"] for e in events] == [minted["id"]]

    newer = hash_token("pt_" + "z" * 32)  # the next rotation, done offline
    assert await sync_admin_login_token(pool, newer) == "rotated"
    async with pool.acquire() as conn:
        assert await find_active_personal_token_by_hash(conn, NEW) is None
        assert await find_active_personal_token_by_hash(conn, newer) is not None
        assert await find_active_personal_token_by_hash(conn, OLD) is None


@pytest.mark.asyncio
async def test_rotation_moves_the_old_last_use_into_the_event(pool):
    """Forensics (incident 06ace4e0): the leaked key's last use must survive the
    rotation in the audit trail; the row starts fresh for the new key."""
    await ensure_admin(pool, OLD)
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE personal_tokens SET last_used_at = '2026-06-01T12:00:00+00:00' "
            "WHERE label = $1", ADMIN_LOGIN_LABEL)

    assert await sync_admin_login_token(pool, NEW) == "rotated"

    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT last_used_at FROM personal_tokens WHERE label = $1",
            ADMIN_LOGIN_LABEL) is None
        events = await _rotated_events(conn)
    assert events[0]["detail"]["old_last_used_at"].startswith("2026-06-01T12:00:00")


@pytest.mark.asyncio
async def test_another_admins_later_label_is_never_touched(pool):
    """Only the earliest bootstrap-admin row (ensure_admin's) is the env sign-in.
    A later row with that label belongs to someone else's credential."""
    await ensure_admin(pool, OLD)
    other_hash = hash_token("pt_" + "x" * 32)
    async with pool.acquire() as conn:
        second = await create_user(conn, name="Second", is_admin=True, email="s@x.test")
        await create_personal_token(conn, user_id=second["id"], token_hash=other_hash,
                                    scope=Scope(permission="admin"),
                                    label=ADMIN_LOGIN_LABEL)

    assert await sync_admin_login_token(pool, NEW) == "rotated"
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET is_active = false WHERE email = $1",
                           "admin@internal.ocellio")

    assert await sync_admin_login_token(pool, OLD) == "missing"

    async with pool.acquire() as conn:
        hashes = {r["user_id"]: r["token_hash"] for r in await conn.fetch(
            "SELECT user_id::text, token_hash FROM personal_tokens WHERE label = $1",
            ADMIN_LOGIN_LABEL)}
    assert hashes[second["id"]] == other_hash  # untouched both times
    assert NEW in hashes.values()


@pytest.mark.asyncio
async def test_parallel_starts_rekey_exactly_once(pool):
    await ensure_admin(pool, OLD)

    results = await asyncio.gather(
        *(sync_admin_login_token(pool, NEW) for _ in range(4)))

    assert sorted(results) == ["rotated", "unchanged", "unchanged", "unchanged"]
    async with pool.acquire() as conn:
        assert len(await _rotated_events(conn)) == 1
        assert (await _admin_row(conn))["token_hash"] == NEW


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_env", [
    NEW.upper(),                    # uppercase hex
    NEW + "  -",                    # whole `shasum` output line pasted
    " " + NEW,                      # stray whitespace
    "not-a-hash",
], ids=["uppercase", "shasum-line", "whitespace", "garbage"])
async def test_malformed_env_hash_never_kills_the_working_sign_in(pool, bad_env):
    """A malformed env value matches no token: re-keying to it would lock the
    admin out for nothing. The working sign-in stays, the start logs an error."""
    await ensure_admin(pool, OLD)

    assert await sync_admin_login_token(pool, bad_env) == "invalid"

    async with pool.acquire() as conn:
        assert await find_active_personal_token_by_hash(conn, OLD) is not None
        assert (await _admin_row(conn))["token_hash"] == OLD
        assert await _rotated_events(conn) == []
