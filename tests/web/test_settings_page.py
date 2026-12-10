"""S5-D task 1: /einstellungen — one page consolidates passkeys, sessions,
tokens and OAuth clients. The old individual GETs become 302 anchor jumps,
the POST actions (guards unchanged) land on the consolidated
page again. Render assertions follow the string checks from test_identity.py.
"""
import pytest

from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.sessions import COOKIE_NAME


# --------------------------------------------------------------------------- #
# Gate + rendering of the consolidated page
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_old_einstellungen_path_redirects_permanently(client_factory):
    """English routes (task 06b09311): /einstellungen answers 301 to /settings."""
    async with client_factory() as c:
        r = await c.get("/einstellungen")
    assert r.status_code == 301 and r.headers["location"] == "/settings"


@pytest.mark.asyncio
async def test_settings_sign_in_page_keeps_its_order(
        client_factory, seed_user, mint_session):
    """Sign-in page: passkeys, then signed-in devices, then tokens."""
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/settings/sign-in")
    assert r.status_code == 200
    order = [r.text.index(f'id="{a}"') for a in ("passkeys", "sessions", "tokens")]
    assert order == sorted(order)
    assert 'class="set-nav"' in r.text               # settings sidebar, no JS
    assert '<a class="set-nav-item" href="/settings/sign-in" aria-current="page">' in r.text


@pytest.mark.asyncio
async def test_settings_pages_carry_their_section_content(
        client_factory, seed_user, mint_session, enroll_passkey):
    """The areas keep their function 1:1: passkey guard ("last one") and the
    sign-in token form on the sign-in page (decision 06b17bf7), the empty state
    for apps and the script-key form on the agents page."""
    uid = await seed_user()
    tok = await mint_session(uid)
    await enroll_passkey(uid, "only-cred")
    async with client_factory({COOKIE_NAME: tok}) as c:
        sign_in = await c.get("/settings/sign-in")
        agents = await c.get("/settings/agents")
    assert "only-cred"[:16] in sign_in.text and "last one" in sign_in.text   # passkey guard
    assert 'id="sign-in-token-create"' in sign_in.text                      # sign-in token form
    assert '<input type="hidden" name="back" value="sign-in">' in sign_in.text
    assert '<input type="hidden" name="permission" value="write">' in sign_in.text
    assert "No authorised OAuth clients" in agents.text                     # apps empty state
    assert 'id="script-keys"' in agents.text and 'id="token-create"' in agents.text
    assert "/settings/advanced" not in sign_in.text + agents.text


# --------------------------------------------------------------------------- #
# Old GETs → 302 to the matching anchor
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.parametrize("path,target", [
    ("/passkeys", "/settings/sign-in"), ("/sessions", "/settings/sign-in"),
    ("/tokens", "/settings/sign-in"), ("/oauth/clients", "/settings/agents"),
])
async def test_old_gets_redirect_to_anchor(
        client_factory, seed_user, mint_session, path, target):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(path)
    assert r.status_code == 302
    assert r.headers["location"] == target


@pytest.mark.asyncio
async def test_old_gets_still_gate_unauthenticated(client_factory):
    """Without a session the old path stays a login gate (no open anchor jump)."""
    async with client_factory() as c:
        r = await c.get("/tokens")
    assert r.status_code == 302 and r.headers["location"].startswith("/login")


# --------------------------------------------------------------------------- #
# POST actions → 303 back to /einstellungen (no fragment → flash/token box
# land in the viewport; guards unchanged)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_token_create_redirects_to_einstellungen_with_flash(
        client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/tokens/create",
                         data={"csrf_token": "t", "label": "agent", "permission": "write"})
    assert r.status_code == 303
    assert r.headers["location"] == "/settings/sign-in"
    assert "ocellio_flash" in r.headers.get("set-cookie", "")


@pytest.mark.asyncio
async def test_token_create_flash_box_visible_on_followup_get(
        client_factory, seed_user, mint_session):
    """S5-D finding 1: the POST redirects fragment-less to /einstellungen so that the
    page loads at the top and the show-once token box is in the viewport (no anchor jump
    that scrolls it out of view). The follow-up GET — the flash cookie travels in the
    httpx jar — renders the box with the pt_ plaintext. Anchors the visibility
    mechanics against an accidental reload that would lose the one-time token."""
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/tokens/create",
                         data={"csrf_token": "t", "label": "agent", "permission": "write"})
        assert r.status_code == 303
        assert r.headers["location"] == "/settings/sign-in"     # exactly, no fragment
        page = await c.get("/settings/sign-in")                 # flash cookie from the jar
    assert page.status_code == 200
    assert 'class="token-box"' in page.text                  # show-once box rendered
    assert "pt_" in page.text                                # plaintext token in the body


@pytest.mark.asyncio
async def test_passkey_delete_redirects_to_einstellungen(
        client_factory, seed_user, mint_session, enroll_passkey):
    uid = await seed_user()
    tok = await mint_session(uid)
    await enroll_passkey(uid, "cred-a")
    await enroll_passkey(uid, "cred-b")
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post("/passkeys/cred-a/delete", data={"csrf_token": "t"})
    assert r.status_code == 303
    assert r.headers["location"] == "/settings/sign-in"


@pytest.mark.asyncio
async def test_session_revoke_redirects_to_einstellungen(
        pool, client_factory, seed_user, mint_session):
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
    assert r.headers["location"] == "/settings/sign-in"


@pytest.mark.asyncio
async def test_client_revoke_redirects_to_einstellungen(
        client_factory, seed_user, mint_session):
    import uuid
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, CSRF_COOKIE: "t"}) as c:
        r = await c.post(f"/oauth/clients/{uuid.uuid4()}/revoke", data={"csrf_token": "t"})
    assert r.status_code == 303
    assert r.headers["location"] == "/settings/agents"


# --------------------------------------------------------------------------- #
# Account menu: consolidated entry instead of direct links
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_menu_uses_einstellungen_not_direct_entries(
        client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/projects")
    assert 'href="/settings"' in r.text
    # The former direct entries now live in /einstellungen, no longer in the menu.
    for gone in ('href="/tokens"', 'href="/sessions"', 'href="/oauth/clients"',
                 'href="/passkeys"'):
        assert gone not in r.text, gone


# ---- M1 settings rework (task 06ad32b9): overview + one page per area ----

@pytest.mark.asyncio
async def test_settings_overview_has_checklist_and_area_cards(
        client_factory, seed_user, mint_session):
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/settings")
    assert r.status_code == 200
    for href in ('href="/settings/profile"', 'href="/settings/sign-in"',
                 'href="/settings/agents"'):
        assert href in r.text
    assert 'aria-current="page"' in r.text            # "Overview" is the active pill
    # A fresh user has no agent yet, so the checklist is shown with a next step.
    assert "Set up ocellio" in r.text and "Next step" in r.text
    assert 'href="/settings/agents"' in r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("section,shown,hidden", [
    ("profile", ['id="language"'], ['id="agents"', 'id="passkeys"', 'id="tokens"']),
    ("sign-in", ['id="passkeys"', 'id="sessions"', 'id="tokens"'],
     ['id="agents"', 'id="clients"', 'id="language"']),
    ("agents", ['id="agents"', 'id="clients"'], ['id="passkeys"', 'id="tokens"']),
])
async def test_settings_sub_page_shows_only_its_area(
        client_factory, seed_user, mint_session, section, shown, hidden):
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(f"/settings/{section}")
    assert r.status_code == 200
    for marker in shown:
        assert marker in r.text, marker
    for marker in hidden:
        assert marker not in r.text, marker
    assert f'href="/settings/{section}" aria-current="page"' in r.text


@pytest.mark.asyncio
async def test_unknown_settings_page_is_404(client_factory, seed_user, mint_session):
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/settings/expert")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_settings_overview_in_german(client_factory, seed_user, mint_session):
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/settings")
    assert '<html lang="de">' in r.text
    assert "ocellio einrichten" in r.text and "Übersicht" in r.text
    assert "Anmeldung &amp; Sicherheit" in r.text and "Agenten &amp; Apps" in r.text


@pytest.mark.asyncio
async def test_settings_requires_a_session(client_factory):
    async with client_factory() as c:
        r = await c.get("/settings/agents")
    assert r.status_code in (302, 303) and "/login" in r.headers["location"]


@pytest.mark.asyncio
async def test_script_keys_live_under_agents_and_actions_return_there(
        pool, client_factory, seed_user, mint_session):
    """Decision 06b17bf7: tokens that cannot sign in are script keys under
    Agents & apps (formerly Settings → Advanced, which now answers 301);
    create/revoke come back to the page they were sent from, Sign-in by
    default, and the old "advanced" value still lands on Agents & apps."""
    uid = await seed_user()
    tok = await mint_session(uid)
    cookies = {COOKIE_NAME: tok, CSRF_COOKIE: "t"}
    async with client_factory(cookies) as c:   # posts first: a page view renews the CSRF cookie
        made = await c.post("/tokens/create", data={
            "csrf_token": "t", "label": "tok-script-only", "permission": "read", "back": "agents"})
        legacy = await c.post("/tokens/create", data={
            "csrf_token": "t", "label": "tok-legacy", "permission": "read", "back": "advanced"})
        plain = await c.post("/tokens/create", data={
            "csrf_token": "t", "label": "tok-login-two", "permission": "write"})
        odd = await c.post("/tokens/create", data={
            "csrf_token": "t", "label": "x", "permission": "read", "back": "https://evil.test"})
        moved = await c.get("/settings/advanced")
        agents = await c.get("/settings/agents")
        sign_in = await c.get("/settings/sign-in")
        overview = await c.get("/settings")
    assert moved.status_code == 301
    assert moved.headers["location"] == "/settings/agents#script-keys"
    assert 'href="/settings/agents"' in overview.text
    assert made.headers["location"] == "/settings/agents"
    assert legacy.headers["location"] == "/settings/agents"
    assert plain.headers["location"] == "/settings/sign-in"
    assert odd.headers["location"] == "/settings/sign-in"
    assert "tok-script-only" in agents.text
    assert '<details id="script-keys" class="card set-section set-fold" open>' in agents.text
    assert 'id="tokens"' not in agents.text            # sign-in tokens stay on Sign-in
    assert "tok-login-two" in sign_in.text and "tok-script-only" not in sign_in.text
