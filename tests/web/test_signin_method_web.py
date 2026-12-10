"""Sign-in method in the web UI (task 06b18320; owner 2026-12-08: "wenn ein
Passkey eingerichtet ist, ist die default auth methode passkey und die eingabe
für den token wird ausgeblendet […] und eine Rote option "Passkey" only - dafür
werden min 2 Keys empfohlen"; decision "passt. go": 1A account setting
remembered by the browser, 2B "Passkey only" with one key after a warning)."""
import json

import pytest

from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.auth.signin_method import COOKIE_NAME as SIGNIN_COOKIE


# ---- Login page ------------------------------------------------------------

@pytest.mark.asyncio
async def test_login_without_cookie_looks_as_before(client_factory):
    async with client_factory() as c:
        r = await c.get("/login")
    assert r.status_code == 200
    assert 'class="login-or muted"' in r.text and 'class="token-login"' in r.text
    assert "login-token-fold" not in r.text


@pytest.mark.asyncio
async def test_passkey_first_folds_the_token_form(client_factory):
    async with client_factory({SIGNIN_COOKIE: "passkey_first"}) as c:
        r = await c.get("/login")
    html = r.text
    assert '<details class="login-token-fold">' in html
    assert html.index('id="login-btn"') < html.index("login-token-fold")
    assert 'class="token-login"' in html          # still there, inside the fold
    assert 'class="login-or muted"' not in html


@pytest.mark.asyncio
async def test_passkey_only_drops_the_token_form(client_factory):
    async with client_factory({SIGNIN_COOKIE: "passkey_only"}) as c:
        r = await c.get("/login")
    assert 'class="token-login"' not in r.text
    assert 'class="muted login-only"' in r.text and 'href="/login?method=token"' in r.text


@pytest.mark.asyncio
async def test_method_token_shows_the_form_as_emergency_key(client_factory):
    async with client_factory({SIGNIN_COOKIE: "passkey_only"}) as c:
        r = await c.get("/login?method=token")
    assert 'class="token-login"' in r.text and "login-token-fold" not in r.text


@pytest.mark.asyncio
async def test_unknown_cookie_value_is_ignored(client_factory):
    async with client_factory({SIGNIN_COOKIE: "<script>"}) as c:
        r = await c.get("/login")
    assert 'class="login-or muted"' in r.text


# ---- Settings ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_section_defaults_to_passkey_first_with_a_passkey(
        client_factory, seed_user, mint_session, enroll_passkey):
    uid = await seed_user()
    await enroll_passkey(uid, "cred-a")
    async with client_factory({COOKIE_NAME: await mint_session(uid)}) as c:
        r = await c.get("/settings/sign-in")
    html = r.text
    assert 'id="signin-method"' in html
    assert 'value="passkey_first" checked' in html
    assert 'class="signin-warn"' in html            # one passkey: warning + confirmation
    assert html.index('id="signin-method"') < html.index('id="passkeys"')


@pytest.mark.asyncio
async def test_passkey_only_is_disabled_without_a_passkey(client_factory, seed_user, mint_session):
    uid = await seed_user()
    async with client_factory({COOKIE_NAME: await mint_session(uid)}) as c:
        r = await c.get("/settings/sign-in")
    assert 'value="passkey_or_token" checked' in r.text
    assert 'value="passkey_only" disabled' in r.text


async def _save(client_factory, uid, tok, **data):
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        return await c.post("/settings/sign-in-method", data={"csrf_token": "t", **data})


async def _stored(pool, uid):
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT signin_method FROM users WHERE id = $1::uuid", uid)


@pytest.mark.asyncio
async def test_save_stores_the_method_and_sets_the_cookie(
        pool, client_factory, seed_user, mint_session, enroll_passkey):
    uid = await seed_user()
    await enroll_passkey(uid, "cred-a")
    r = await _save(client_factory, uid, await mint_session(uid), method="passkey_or_token")
    assert r.status_code == 303 and r.headers["location"] == "/settings/sign-in#signin-method"
    assert await _stored(pool, uid) == "passkey_or_token"
    assert f"{SIGNIN_COOKIE}=passkey_or_token" in r.headers.get("set-cookie", "")
    async with pool.acquire() as conn:
        detail = await conn.fetchval(
            "SELECT detail FROM auth_events WHERE event_type = 'signin_method_changed' "
            "AND user_id = $1::uuid", uid)
    assert json.loads(detail) == {"old": "default", "new": "passkey_or_token", "passkeys": 1}


@pytest.mark.asyncio
async def test_passkey_only_without_passkey_is_refused(pool, client_factory, seed_user,
                                                       mint_session):
    uid = await seed_user()
    await _save(client_factory, uid, await mint_session(uid), method="passkey_only",
                confirm="yes")
    assert await _stored(pool, uid) is None


@pytest.mark.asyncio
async def test_passkey_only_with_one_passkey_needs_the_confirmation(
        pool, client_factory, seed_user, mint_session, enroll_passkey):
    uid = await seed_user()
    await enroll_passkey(uid, "cred-a")
    tok = await mint_session(uid)
    await _save(client_factory, uid, tok, method="passkey_only")
    assert await _stored(pool, uid) is None
    r = await _save(client_factory, uid, tok, method="passkey_only", confirm="yes")
    assert await _stored(pool, uid) == "passkey_only"
    assert f"{SIGNIN_COOKIE}=passkey_only" in r.headers.get("set-cookie", "")


@pytest.mark.asyncio
async def test_passkey_only_with_two_passkeys_needs_no_confirmation(
        pool, client_factory, seed_user, mint_session, enroll_passkey):
    uid = await seed_user()
    await enroll_passkey(uid, "cred-a")
    await enroll_passkey(uid, "cred-b")
    await _save(client_factory, uid, await mint_session(uid), method="passkey_only")
    assert await _stored(pool, uid) == "passkey_only"


@pytest.mark.asyncio
async def test_unknown_method_is_refused(pool, client_factory, seed_user, mint_session):
    uid = await seed_user()
    await _save(client_factory, uid, await mint_session(uid), method="password")
    assert await _stored(pool, uid) is None


# ---- Admin way out -------------------------------------------------------------

@pytest.mark.asyncio
async def test_admin_switches_passkey_only_off(pool, client_factory, seed_user, mint_session,
                                               enroll_passkey):
    person = await seed_user()
    await enroll_passkey(person, "cred-a")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET signin_method = 'passkey_only' "
                           "WHERE id = $1::uuid", person)
    admin = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: admin}) as c:
        page = await c.get(f"/users/{person}")
    assert f'action="/users/{person}/signin-method-reset"' in page.text
    async with client_factory({COOKIE_NAME: admin, CSRF_COOKIE: "t"}) as c:
        r = await c.post(f"/users/{person}/signin-method-reset", data={"csrf_token": "t"})
    assert r.status_code == 303
    assert await _stored(pool, person) is None


@pytest.mark.asyncio
async def test_member_cannot_switch_it_off(pool, client_factory, seed_user, mint_session):
    person = await seed_user()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET signin_method = 'passkey_only' "
                           "WHERE id = $1::uuid", person)
    member = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: member, CSRF_COOKIE: "t"}) as c:
        await c.post(f"/users/{person}/signin-method-reset", data={"csrf_token": "t"})
    assert await _stored(pool, person) == "passkey_only"


@pytest.mark.asyncio
async def test_passkey_only_hides_the_emergency_token_form(
        pool, client_factory, seed_user, mint_session, enroll_passkey):
    """With "Passkey only" a sign-in token cannot start a sign-in, so the page
    offers no emergency token and says why."""
    uid = await seed_user()
    await enroll_passkey(uid, "cred-a")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET signin_method = 'passkey_only' WHERE id = $1::uuid", uid)
    async with client_factory({COOKIE_NAME: await mint_session(uid)}) as c:
        r = await c.get("/settings/sign-in")
    assert 'id="sign-in-token-create"' not in r.text
    assert "emergency sign-in tokens do not start a sign-in" in r.text
