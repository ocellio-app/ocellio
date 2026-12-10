import uuid

import pytest

from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.sessions import COOKIE_NAME


# --------------------------------------------------------------------------- #
# Admin gating + nav
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/users", "/audit"])
async def test_admin_pages_require_session(client_factory, path):
    async with client_factory() as c:
        r = await c.get(path)
    assert r.status_code == 302 and r.headers["location"].startswith("/login")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/users", "/audit"])
async def test_admin_pages_forbidden_for_non_admin(client_factory, seed_user, mint_session, path):
    uid = await seed_user(is_admin=False)
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(path)
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_nav_admin_links_only_for_admin(client_factory, seed_user, mint_session):
    admin = await seed_user(is_admin=True)
    user = await seed_user(is_admin=False)
    async with client_factory({COOKIE_NAME: await mint_session(admin)}) as c:
        ra = await c.get("/settings")
    async with client_factory({COOKIE_NAME: await mint_session(user)}) as c:
        ru = await c.get("/settings")
    # Decision 06b17bf7 + Menu A: the Workspace links (logs via Workspace → Logs)
    # are in the settings sidebar, only for admins.
    assert 'href="/users"' in ra.text and 'href="/settings/logs"' in ra.text
    assert 'href="/users"' not in ru.text and 'href="/settings/logs"' not in ru.text
    # self-service + help links show for everyone (S5-D: self-service = /einstellungen)
    assert 'href="/settings/profile"' in ru.text and 'href="/help"' in ru.text


# --------------------------------------------------------------------------- #
# Users (admin)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_users_create_makes_user_and_token(pool, client_factory, seed_user, mint_session):
    admin = await seed_user(is_admin=True)
    tok = await mint_session(admin)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/users", data={"csrf_token": "t", "name": "alice",
                                         "email": "alice@x.test", "role": "user",
                                         "permission": "write"})
    assert r.status_code == 303
    assert "ocellio_flash" in r.headers.get("set-cookie", "")
    async with pool.acquire() as conn:
        u = await conn.fetchrow("SELECT id, is_admin FROM users WHERE email='alice@x.test'")
        assert u is not None and u["is_admin"] is False
        ntok = await conn.fetchval(
            "SELECT count(*) FROM personal_tokens WHERE user_id=$1::uuid", u["id"])
    assert ntok == 1


@pytest.mark.asyncio
async def test_users_create_refuses_admin_sign_in_label(pool, client_factory, seed_user,
                                                       mint_session):
    """a50: the label belongs to the env admin token's sign-in alone."""
    admin = await seed_user(is_admin=True)
    tok = await mint_session(admin)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/users", data={"csrf_token": "t", "name": "bob",
                                         "email": "bob@x.test", "role": "admin",
                                         "permission": "admin", "label": "bootstrap-admin"})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM users WHERE email='bob@x.test'") == 0


@pytest.mark.asyncio
async def test_users_cannot_deactivate_self(pool, client_factory, seed_user, mint_session):
    admin = await seed_user(is_admin=True)
    tok = await mint_session(admin)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post(f"/users/{admin}/deactivate", data={"csrf_token": "t"})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        active = await conn.fetchval("SELECT is_active FROM users WHERE id=$1::uuid", admin)
    assert active is True  # self NOT deactivated


@pytest.mark.asyncio
async def test_users_deactivate_other(pool, client_factory, seed_user, mint_session):
    admin = await seed_user(is_admin=True)
    victim = await seed_user(is_admin=False)
    tok = await mint_session(admin)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post(f"/users/{victim}/deactivate", data={"csrf_token": "t"})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        active = await conn.fetchval("SELECT is_active FROM users WHERE id=$1::uuid", victim)
    assert active is False


@pytest.mark.asyncio
async def test_users_reset_token_rotates(pool, client_factory, seed_user, mint_session):
    admin = await seed_user(is_admin=True)
    target = await seed_user(is_admin=False)
    # give target an existing token
    from ocellio.auth.tokens import generate_personal_token, hash_token
    from ocellio.auth.users import create_personal_token
    from ocellio.auth.scope import Scope
    async with pool.acquire() as conn:
        await create_personal_token(conn, user_id=target, token_hash=hash_token(generate_personal_token()),
                                    scope=Scope(permission="write", contexts=None, kinds=None), label="old")
    tok = await mint_session(admin)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post(f"/users/{target}/reset-token", data={"csrf_token": "t"})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        active = await conn.fetchval(
            "SELECT count(*) FROM personal_tokens WHERE user_id=$1::uuid AND revoked_at IS NULL", target)
        revoked = await conn.fetchval(
            "SELECT count(*) FROM personal_tokens WHERE user_id=$1::uuid AND revoked_at IS NOT NULL", target)
    assert active == 1 and revoked == 1  # old revoked, one fresh


@pytest.mark.asyncio
async def test_users_create_requires_csrf(client_factory, seed_user, mint_session):
    admin = await seed_user(is_admin=True)
    tok = await mint_session(admin)
    async with client_factory({COOKIE_NAME: tok}) as c:  # no CSRF cookie
        r = await c.post("/users", data={"csrf_token": "x", "name": "z", "permission": "write"})
    assert r.status_code == 403


# --------------------------------------------------------------------------- #
# Audit (admin, read-only over events)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_audit_renders_and_resolves_actor(pool, client_factory, seed_user, mint_session):
    admin = await seed_user(is_admin=True, email="boss@x.test")
    # Seed an event whose actor is the admin's uuid → audit should resolve the name.
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO events (id, event_type, target, target_id, payload, context, actor, source) "
            "VALUES ($1, 'node_created', 'node', $2, '{}'::jsonb, 'dev', $3, 'mcp')",
            uuid.uuid4(), uuid.uuid4(), admin)
    tok = await mint_session(admin)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/audit")
    assert r.status_code == 200
    assert "node_created" in r.text
    assert "Human" in r.text  # seed_user names users "Human" → actor uuid resolved to name


@pytest.mark.asyncio
async def test_audit_filter_by_event_type(pool, client_factory, seed_user, mint_session):
    admin = await seed_user(is_admin=True)
    async with pool.acquire() as conn:
        for et in ("node_created", "share.created"):
            await conn.execute(
                "INSERT INTO events (id, event_type, target, target_id, payload, context, actor, source) "
                "VALUES ($1,$2,'x',$3,'{}'::jsonb,'dev','public','web')",
                uuid.uuid4(), et, uuid.uuid4())
    tok = await mint_session(admin)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/audit?event_type=share.created")
    # Check the TABLE cells (<code>…</code>), not the filter dropdown which lists all types.
    assert "<code>share.created</code>" in r.text
    assert "<code>node_created</code>" not in r.text


# --------------------------------------------------------------------------- #
# OAuth clients (self-service) + Help
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_clients_page_empty(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    # S5-D: the OAuth-clients list lives as a section on the consolidated page.
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/settings/agents")
    assert r.status_code == 200 and "No authorised OAuth clients" in r.text


@pytest.mark.asyncio
async def test_clients_revoke_unknown_flashes(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post(f"/oauth/clients/{uuid.uuid4()}/revoke", data={"csrf_token": "t"})
    assert r.status_code == 303


@pytest.mark.asyncio
async def test_help_renders(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/help")
    assert r.status_code == 200 and "usernameless" in r.text
    # Help must explain the reduced/emergent model + the minimum to create one.
    assert "title" in r.text and "context" in r.text
    assert "read-only" in r.text.lower()
    # S5-D: the "connect an agent" link now points at the consolidated page.
    assert 'href="/settings/sign-in"' in r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("lang,texts", [
    ("en", ("GitHub &amp; commits", "last 8 hex", "pushed 3 commits",
            "waiting for the first push")),
    ("de", ("GitHub &amp; Commits", "letzten 8 Hex", "pushte 3 Commits",
            "wartet auf ersten Push")),
])
async def test_help_has_github_section(client_factory, seed_user, mint_session, lang, texts):
    """Spec 2026-09-09 §4 docs: one-time setup, badges, trailer convention
    (short id = last 8 hex), entity URL, push in the Pulse — in both languages
    (task 06b09311), for everyone."""
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": lang}) as c:
        r = await c.get("/help")
    assert r.status_code == 200
    body = r.text
    for text in texts:
        assert text in body
    assert "connect_repo(" in body
    assert "Refs: " in body
    assert "/entities/&lt;uuid&gt;" in body
    assert "/integrations/github" in body


@pytest.mark.asyncio
async def test_generic_webhooks_are_told_apart_from_github(
        client_factory, seed_user, mint_session):
    """W3: generic webhooks and the GitHub App are separate entries. Since
    decision 06b17bf7 both are cards of Workspace → Integrations."""
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/settings/integrations")
    assert 'href="/webhooks"' in r.text and 'href="/integrations/github"' in r.text
    assert "Other tools send events to ocellio through their own address." in r.text
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        de = await c.get("/settings/integrations")
    assert "Andere Tools schicken Ereignisse über eine eigene Adresse an ocellio." in de.text


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/users", "/audit"])
async def test_admin_pages_have_no_inline_style(client_factory, seed_user, mint_session, path):
    """CSP is style-src 'self' (no unsafe-inline) → no inline style= attributes."""
    admin = await seed_user(is_admin=True)
    tok = await mint_session(admin)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(path)
    assert 'style="' not in r.text


@pytest.mark.asyncio
async def test_reset_token_preserves_admin_scope(pool, client_factory, seed_user, mint_session):
    admin = await seed_user(is_admin=True)
    target_admin = await seed_user(is_admin=True)
    tok = await mint_session(admin)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post(f"/users/{target_admin}/reset-token", data={"csrf_token": "t"})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        perm = await conn.fetchval(
            "SELECT scope_permission FROM personal_tokens "
            "WHERE user_id=$1::uuid AND revoked_at IS NULL", target_admin)
    assert perm == "admin"  # admin target keeps admin scope, not downgraded to write


@pytest.mark.asyncio
async def test_create_admin_token_requires_admin_role(pool, client_factory, seed_user, mint_session):
    admin = await seed_user(is_admin=True)
    tok = await mint_session(admin)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/users", data={"csrf_token": "t", "name": "mismatch",
                                         "role": "user", "permission": "admin"})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        n = await conn.fetchval("SELECT count(*) FROM users WHERE name='mismatch'")
    assert n == 0  # refused: admin-scoped token for a non-admin role


# --------------------------------------------------------------------------- #
# AO1: role change (ADR-AO E5)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_users_role_promote_and_demote(pool, client_factory, seed_user, mint_session):
    admin = await seed_user(is_admin=True)
    alice = await seed_user(is_admin=False)
    tok = await mint_session(admin)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post(f"/users/{alice}/role", data={"csrf_token": "t", "role": "admin"})
        assert r.status_code == 303
        async with pool.acquire() as conn:
            assert await conn.fetchval("SELECT is_admin FROM users WHERE id=$1::uuid", alice)
        await c.post(f"/users/{alice}/role", data={"csrf_token": "t", "role": "user"})
    async with pool.acquire() as conn:
        assert not await conn.fetchval("SELECT is_admin FROM users WHERE id=$1::uuid", alice)


@pytest.mark.asyncio
async def test_users_role_forbidden_for_non_admin(pool, client_factory, seed_user, mint_session):
    user = await seed_user(is_admin=False)
    tok = await mint_session(user)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post(f"/users/{user}/role", data={"csrf_token": "t", "role": "admin"})
    assert r.status_code == 403
    async with pool.acquire() as conn:
        assert not await conn.fetchval("SELECT is_admin FROM users WHERE id=$1::uuid", user)


@pytest.mark.asyncio
async def test_users_role_requires_csrf(pool, client_factory, seed_user, mint_session):
    admin = await seed_user(is_admin=True)
    alice = await seed_user(is_admin=False)
    tok = await mint_session(admin)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post(f"/users/{alice}/role", data={"csrf_token": "x", "role": "admin"})
    assert r.status_code in (400, 403)
    async with pool.acquire() as conn:
        assert not await conn.fetchval("SELECT is_admin FROM users WHERE id=$1::uuid", alice)


@pytest.mark.asyncio
async def test_users_role_self_demote_refused_when_last_admin(pool, client_factory, seed_user,
                                                              mint_session):
    admin = await seed_user(is_admin=True)
    tok = await mint_session(admin)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post(f"/users/{admin}/role", data={"csrf_token": "t", "role": "user"})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT is_admin FROM users WHERE id=$1::uuid", admin)
