import pytest

from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.sessions import COOKIE_NAME


# --------------------------------------------------------------------------- #
# Passkeys
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_passkeys_requires_session(client_factory):
    async with client_factory() as c:
        r = await c.get("/passkeys")
    assert r.status_code == 302 and r.headers["location"].startswith("/login")


@pytest.mark.asyncio
async def test_passkeys_lists_and_last_cannot_be_deleted(
        pool, client_factory, seed_user, mint_session, enroll_passkey):
    uid = await seed_user()
    tok = await mint_session(uid)
    await enroll_passkey(uid, "only-cred")
    # Render (separate client so the GET's CSRF rotation doesn't desync the POST).
    # S5-D: the passkeys list now lives as a section on the consolidated page.
    async with client_factory({COOKIE_NAME: tok}) as c:
        page = await c.get("/settings/sign-in")
    assert "only-cred"[:16] in page.text and "last one" in page.text
    # Last passkey: delete must be refused (guard), not 500/deleted.
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/passkeys/only-cred/delete", data={"csrf_token": "t"})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        n = await conn.fetchval("SELECT count(*) FROM passkeys WHERE user_id=$1::uuid", uid)
    assert n == 1  # last passkey NOT deleted


@pytest.mark.asyncio
async def test_passkeys_delete_when_multiple(
        pool, client_factory, seed_user, mint_session, enroll_passkey):
    uid = await seed_user()
    tok = await mint_session(uid)
    await enroll_passkey(uid, "cred-a")
    await enroll_passkey(uid, "cred-b")
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/passkeys/cred-a/delete", data={"csrf_token": "t"})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        n = await conn.fetchval("SELECT count(*) FROM passkeys WHERE user_id=$1::uuid", uid)
        ev = await conn.fetchval(
            "SELECT detail->>'credential_id' FROM auth_events "
            "WHERE event_type = 'passkey_deleted' AND user_id = $1::uuid", uid)
    assert n == 1
    assert ev == "cred-a"  # a51: a removal leaves a trace


@pytest.mark.asyncio
async def test_passkeys_delete_requires_csrf(client_factory, seed_user, mint_session,
                                             enroll_passkey):
    uid = await seed_user()
    tok = await mint_session(uid)
    await enroll_passkey(uid, "cred-a")
    await enroll_passkey(uid, "cred-b")
    async with client_factory({COOKIE_NAME: tok}) as c:  # no CSRF cookie
        r = await c.post("/passkeys/cred-a/delete", data={"csrf_token": "x"})
    assert r.status_code == 403


# --------------------------------------------------------------------------- #
# Sessions
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_sessions_lists_and_marks_current(pool, client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)            # this becomes the current session
    await mint_session(uid)                  # a second active session
    # S5-D: the sessions list now lives as a section on the consolidated page.
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/settings/sign-in")
    assert r.status_code == 200
    assert "this session" in r.text          # current row badge


@pytest.mark.asyncio
async def test_sessions_revoke_other(pool, client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    await mint_session(uid)
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, token_hash FROM user_sessions WHERE user_id=$1::uuid", uid)
    from ocellio.auth.tokens import hash_token
    cur_hash = hash_token(tok)
    other_id = next(str(r["id"]) for r in rows if r["token_hash"] != cur_hash)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post(f"/sessions/{other_id}/revoke", data={"csrf_token": "t"})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        revoked = await conn.fetchval(
            "SELECT revoked_at FROM user_sessions WHERE id=$1::uuid", other_id)
    assert revoked is not None


@pytest.mark.asyncio
async def test_sessions_cannot_revoke_current(pool, client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with pool.acquire() as conn:
        cur_id = str(await conn.fetchval(
            "SELECT id FROM user_sessions WHERE user_id=$1::uuid", uid))
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post(f"/sessions/{cur_id}/revoke", data={"csrf_token": "t"})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        revoked = await conn.fetchval(
            "SELECT revoked_at FROM user_sessions WHERE id=$1::uuid", cur_id)
    assert revoked is None  # current session NOT revoked via this route


# --------------------------------------------------------------------------- #
# Tokens
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_tokens_create_stores_hash_and_shows_once(
        pool, client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/tokens/create",
                         data={"csrf_token": "t", "label": "agent", "permission": "write"})
    assert r.status_code == 303
    # The plaintext rides the one-shot flash cookie; the DB stores only the hash.
    setck = r.headers.get("set-cookie", "")
    assert "ocellio_flash" in setck
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT label, scope_permission, token_hash FROM personal_tokens "
            "WHERE user_id=$1::uuid", uid)
    assert row["label"] == "agent" and row["scope_permission"] == "write"
    assert len(row["token_hash"]) == 64 and not row["token_hash"].startswith("pt_")


@pytest.mark.asyncio
async def test_tokens_non_admin_cannot_mint_admin(
        pool, client_factory, seed_user, mint_session):
    uid = await seed_user(is_admin=False)
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/tokens/create",
                         data={"csrf_token": "t", "permission": "admin"})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        n = await conn.fetchval(
            "SELECT count(*) FROM personal_tokens WHERE user_id=$1::uuid", uid)
    assert n == 0  # admin-scoped mint refused for a non-admin


@pytest.mark.asyncio
async def test_tokens_admin_may_mint_admin(pool, client_factory, seed_user, mint_session):
    uid = await seed_user(is_admin=True)
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/tokens/create",
                         data={"csrf_token": "t", "permission": "admin"})
    assert r.status_code == 303
    async with pool.acquire() as conn:
        perm = await conn.fetchval(
            "SELECT scope_permission FROM personal_tokens WHERE user_id=$1::uuid", uid)
    assert perm == "admin"


@pytest.mark.asyncio
async def test_tokens_create_requires_csrf(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:  # no CSRF cookie
        r = await c.post("/tokens/create", data={"csrf_token": "x", "permission": "write"})
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_nav_has_einstellungen_link(client_factory, seed_user, mint_session):
    """S5-D: the four self-service areas moved onto /einstellungen; the account
    menu carries the single consolidated entry, not the old direct links."""
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/projects")
    assert 'href="/settings"' in r.text
    for gone in ('href="/passkeys"', 'href="/sessions"', 'href="/tokens"',
                 'href="/oauth/clients"'):
        assert gone not in r.text


# --------------------------------------------------------------------------- #
# Token revoke guard (a50, incident 2026-10-14): every web sign-in starts with
# a token, then the passkey — the owner must never revoke their way out.
# --------------------------------------------------------------------------- #


async def _seed_token(pool, uid, *, label, permission="write", contexts=None,
                      token_hash=None) -> str:
    from ocellio.auth.scope import Scope
    from ocellio.auth.tokens import generate_personal_token, hash_token
    from ocellio.auth.users import create_personal_token
    async with pool.acquire() as conn:
        row = await create_personal_token(
            conn, user_id=uid, label=label,
            token_hash=token_hash or hash_token(generate_personal_token()),
            scope=Scope(permission=permission, contexts=contexts))
    return row["id"]


async def _revoked(pool, token_id) -> bool:
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT revoked_at IS NOT NULL FROM personal_tokens WHERE id=$1::uuid",
            token_id)


async def _revoke(client_factory, session, token_id):
    async with client_factory({COOKIE_NAME: session, CSRF_COOKIE: "t"}) as c:
        r = await c.post(f"/tokens/{token_id}/revoke", data={"csrf_token": "t"})
        page = await c.get("/settings/sign-in")  # flash cookie rides the jar
    assert r.status_code == 303
    return page


@pytest.mark.asyncio
async def test_tokens_revoke_refuses_last_sign_in_token(
        pool, client_factory, seed_user, mint_session):
    """A context-limited MCP token cannot start a sign-in, so it does not count:
    the only sign-in token stays, the MCP token may go (the incident shape)."""
    uid = await seed_user()
    tok = await mint_session(uid)
    login = await _seed_token(pool, uid, label="login")
    agent = await _seed_token(pool, uid, label="agent", contexts=["dev"])

    page = await _revoke(client_factory, tok, login)
    assert not await _revoked(pool, login)
    assert "This is your last sign-in token" in page.text

    await _revoke(client_factory, tok, agent)
    assert await _revoked(pool, agent)


@pytest.mark.asyncio
async def test_tokens_revoke_sign_in_token_when_another_remains(
        pool, client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await _seed_token(pool, uid, label="a")
    await _seed_token(pool, uid, label="b")

    await _revoke(client_factory, tok, a)

    assert await _revoked(pool, a)
    async with pool.acquire() as conn:
        detail = await conn.fetchval(
            "SELECT detail->>'token_id' FROM auth_events "
            "WHERE event_type='token_revoked' AND user_id=$1::uuid", uid)
    assert detail == a  # self-service revokes are audited now


@pytest.mark.asyncio
async def test_tokens_revoke_refuses_env_admin_token(
        pool, client_factory, seed_user, mint_session, monkeypatch):
    """The admin sign-in of OCELLIO_ADMIN_TOKEN is rotated on the server, never
    revoked here — even when another sign-in token exists. The wording names no
    hosting platform (owner 2026-12-10: OSS must be neutral)."""
    from ocellio.auth.tokens import hash_token
    from ocellio.settings import settings
    plain = "pt_" + "e" * 32
    monkeypatch.setattr(settings, "admin_token_hash", hash_token(plain))
    uid = await seed_user(is_admin=True)
    tok = await mint_session(uid)
    env = await _seed_token(pool, uid, label="bootstrap-admin", permission="admin",
                            token_hash=hash_token(plain))
    spare = await _seed_token(pool, uid, label="spare")

    page = await _revoke(client_factory, tok, env)

    assert not await _revoked(pool, env)
    assert "Rotate it where ocellio runs" in page.text
    assert "rotate on the server" in page.text and "OCELLIO_ADMIN_TOKEN" in page.text
    assert "Coolify" not in page.text
    assert f'action="/tokens/{env}/revoke"' not in page.text
    assert f'action="/tokens/{spare}/revoke"' in page.text


@pytest.mark.asyncio
async def test_tokens_page_explains_sign_in_and_marks_tokens(
        pool, client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    login = await _seed_token(pool, uid, label="login")
    agent = await _seed_token(pool, uid, label="agent", contexts=["dev"])
    async with client_factory({COOKIE_NAME: tok}) as c:
        page = await c.get("/settings/sign-in")
    assert 'id="token-sign-in-note"' in page.text
    assert "You sign in with your passkey" in page.text
    assert "last sign-in" in page.text
    assert f'action="/tokens/{login}/revoke"' not in page.text  # no button
    # a94: a token with limits cannot sign in; it is a script key under
    # Agents & apps (decision 06b17bf7, formerly Advanced).
    assert f'action="/tokens/{agent}/revoke"' not in page.text
    async with client_factory({COOKIE_NAME: tok}) as c:
        agents = await c.get("/settings/agents")
    assert f'action="/tokens/{agent}/revoke"' in agents.text
    assert f'action="/tokens/{login}/revoke"' not in agents.text
    assert "OCELLIO_ADMIN_TOKEN" not in page.text  # rotation note: admins only


@pytest.mark.asyncio
async def test_tokens_parallel_revokes_keep_one_sign_in(
        pool, client_factory, seed_user, mint_session, monkeypatch):
    """Two tabs revoking the last two sign-in tokens at once: one must lose. The
    slowed listing makes both requests read before either writes — without the
    per-user lock both would pass the guard."""
    import asyncio

    from ocellio.web import identity
    real_list = identity.list_personal_tokens_for_user

    async def slow_list(conn, user_id):
        rows = await real_list(conn, user_id)
        await asyncio.sleep(0.2)
        return rows

    monkeypatch.setattr(identity, "list_personal_tokens_for_user", slow_list)
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await _seed_token(pool, uid, label="a")
    b = await _seed_token(pool, uid, label="b")

    async def _post(tid):
        async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
            return await c.post(f"/tokens/{tid}/revoke", data={"csrf_token": "t"})

    await asyncio.gather(_post(a), _post(b))

    assert [await _revoked(pool, a), await _revoked(pool, b)].count(False) == 1


@pytest.mark.asyncio
async def test_tokens_create_refuses_reserved_label_and_audits(
        pool, client_factory, seed_user, mint_session):
    uid = await seed_user(is_admin=True)
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        await c.post("/tokens/create", data={"csrf_token": "t", "permission": "admin",
                                             "label": " Bootstrap-Admin "})
        await c.post("/tokens/create", data={"csrf_token": "t", "permission": "write",
                                             "label": "agent"})
    async with pool.acquire() as conn:
        labels = [r["label"] for r in await conn.fetch(
            "SELECT label FROM personal_tokens WHERE user_id=$1::uuid", uid)]
        issued = await conn.fetchval(
            "SELECT detail->>'label' FROM auth_events "
            "WHERE event_type='token_issued' AND user_id=$1::uuid", uid)
    assert labels == ["agent"]  # reserved label refused
    assert issued == "agent"


def test_revoke_block_keeps_the_sign_in_that_outlives_all_others():
    """The sign-in token that outlives every other one may not go: the owner
    would be locked out as soon as the others expire. No expiry = forever."""
    from datetime import datetime, timedelta, timezone

    from ocellio.web.identity import _revoke_block

    now = datetime.now(timezone.utc)

    def tok(tid, days=None, contexts=None):
        return {"id": tid, "scope_permission": "write", "scope_contexts": contexts,
                "scope_kinds": None, "revoked_at": None,
                "expires_at": None if days is None else now + timedelta(days=days)}

    lasting, day = tok("a"), tok("b", 1)
    assert _revoke_block(lasting, [lasting, day], None) == "longest_sign_in"
    assert _revoke_block(day, [lasting, day], None) is None
    other_lasting = tok("c")
    assert _revoke_block(lasting, [lasting, other_lasting, day], None) is None
    year = tok("d", 365)  # only expiring tokens: the longest-lived one stays
    assert _revoke_block(year, [year, day], None) == "longest_sign_in"
    assert _revoke_block(day, [year, day], None) is None
    twin_a, twin_b = tok("e", 30), tok("f", 30)
    assert _revoke_block(twin_a, [twin_a, twin_b], None) is None
    mcp = tok("g", contexts=["dev"])  # a restricted token never counts
    assert _revoke_block(lasting, [lasting, mcp], None) == "last_sign_in"


@pytest.mark.asyncio
async def test_tokens_revoke_refuses_the_longest_sign_in(
        pool, client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    lasting = await _seed_token(pool, uid, label="lasting")
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        await c.post("/tokens/create", data={"csrf_token": "t", "label": "laptop",
                                             "permission": "write",
                                             "expires_in_days": "1"})

    page = await _revoke(client_factory, tok, lasting)

    assert not await _revoked(pool, lasting)
    assert "This sign-in token outlives all your others" in page.text
    assert "longest sign-in" in page.text
