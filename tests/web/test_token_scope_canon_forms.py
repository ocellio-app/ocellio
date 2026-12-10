"""F040 — self-service (/tokens/create) and admin user creation (/users) mint
tokens with canonical scopes. Both go through create_personal_token; these
tests pin that the web paths really hit it and fail closed on blank values."""
from __future__ import annotations

from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.canon.registry import register_value


async def _register(pool, scope: str, value: str) -> None:
    async with pool.acquire() as conn:
        await register_value(conn, scope, value)


async def test_tokens_create_canonicalizes_posted_scope(
        pool, client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    await _register(pool, "context", "acme-labs")
    await _register(pool, "kind", "decision")
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/tokens/create", data={
            "csrf_token": "t", "permission": "write",
            "scope_contexts": ["ACME Labs", "acme-labs"], "scope_kinds": ["Decision"]})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT scope_contexts, scope_kinds FROM personal_tokens "
            "WHERE user_id=$1::uuid", uid)
    assert list(row["scope_contexts"]) == ["acme-labs"]
    assert list(row["scope_kinds"]) == ["decision"]


async def test_tokens_create_blank_scope_value_mints_nothing(
        pool, client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/tokens/create", data={
            "csrf_token": "t", "permission": "write", "scope_contexts": [" "]})
    assert r.status_code == 303
    assert "ocellio_flash" in r.headers.get("set-cookie", "")
    async with pool.acquire() as conn:
        n = await conn.fetchval(
            "SELECT count(*) FROM personal_tokens WHERE user_id=$1::uuid", uid)
    assert n == 0


async def test_users_create_canonicalizes_scope(
        pool, client_factory, seed_user, mint_session):
    admin = await seed_user(is_admin=True)
    tok = await mint_session(admin)
    await _register(pool, "context", "acme-labs")
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/users", data={
            "csrf_token": "t", "name": "carol", "email": "carol@x.test",
            "role": "user", "permission": "write", "scope_contexts": ["ACME Labs"]})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        contexts = await conn.fetchval(
            "SELECT pt.scope_contexts FROM personal_tokens pt "
            "JOIN users u ON u.id = pt.user_id WHERE u.email = 'carol@x.test'")
    assert list(contexts) == ["acme-labs"]


async def test_users_create_blank_scope_value_creates_nothing(
        pool, client_factory, seed_user, mint_session):
    """User and token are created in one transaction: a rejected scope value
    must leave neither behind (no token-less user)."""
    admin = await seed_user(is_admin=True)
    tok = await mint_session(admin)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/users", data={
            "csrf_token": "t", "name": "dave", "email": "dave@x.test",
            "role": "user", "permission": "write", "scope_kinds": [""]})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        n = await conn.fetchval("SELECT count(*) FROM users WHERE email='dave@x.test'")
    assert n == 0
