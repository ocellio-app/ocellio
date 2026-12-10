"""Page-level tests for /shares (S5-D Task 2 — Shares-Politur).

Scope: the German empty-state copy (with its /entities link), the translated
section headings/labels rendering alongside unchanged list contents, and that
the revoke flow still works end-to-end when reflected back on the page.
Functional behaviour (create/consume/rate-limit/etc.) is covered by
test_shares.py — this file only exercises the /shares GET rendering + the
revoke round-trip through the page.
"""
import uuid

import pytest

from ocellio.auth.csrf import CSRF_COOKIE
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.auth.tokens import hash_token


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin German wording (task 06b09311); English is covered by the catalog."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)


EMPTY_SENTENCE = 'Noch keine geteilten Links. Teilen startest du von einer Entität aus: Knopf „Teilen“ auf der Detailseite (Passkey-Bestätigung nötig).'
ACTIVE_EMPTY_SHORT = "Keine aktiven geteilten Links."
SECRET_HINT = "Secret-Entitäten lassen sich nicht teilen."


async def _insert_share(pool, *, node_id, user_id, context="dev",
                        ttl_seconds=3600, revoked=False, consumed=False):
    """Directly insert a share_tokens row; returns the sh_ plaintext."""
    plaintext = "sh_" + uuid.uuid4().hex[:32]
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO share_tokens (token_hash, user_id, node_id, context,
                                         allowed_kinds, expires_at, revoked_at, consumed_at)
               VALUES ($1,$2::uuid,$3::uuid,$4,NULL,
                       now() + ($5 || ' seconds')::interval,
                       CASE WHEN $6 THEN now() END,
                       CASE WHEN $7 THEN now() END)""",
            hash_token(plaintext), user_id, node_id, context,
            str(ttl_seconds), revoked, consumed)
    return plaintext


@pytest.mark.asyncio
async def test_shares_empty_state_explains_creation_path(client_factory, seed_user,
                                                          mint_session):
    """No shares at all → the Active section explains how to create one
    (exact copy from the S5-D Task 2 brief) and links to /entities."""
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/shares")
    assert r.status_code == 200
    assert EMPTY_SENTENCE in r.text
    assert '<a href="/entities">Zu den Entitäten →</a>' in r.text
    # The other two sections get their own short German empty copy.
    assert "Noch keine eingelösten Links." in r.text
    assert "Keine abgelaufenen oder widerrufenen Links." in r.text
    # Nothing to share at all → no point warning about secrets yet.
    assert SECRET_HINT not in r.text


@pytest.mark.asyncio
async def test_shares_active_empty_but_history_exists_shows_short_notice(
        pool, client_factory, seed_user, mint_session, seed_node):
    """Active list empty, but Consumed/Inactive carry entries → the Active
    section shows only the short 'no active links' notice, not the full
    creation-path explanation (that belongs to the fully-empty graph)."""
    uid = await seed_user()
    tok = await mint_session(uid)
    nid = await seed_node(title="RevokedOnly")
    await _insert_share(pool, node_id=nid, user_id=uid, revoked=True)  # → inactive only

    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/shares")
    assert r.status_code == 200
    assert ACTIVE_EMPTY_SHORT in r.text
    assert EMPTY_SENTENCE not in r.text
    assert '<a href="/entities">Zu den Entitäten →</a>' not in r.text
    # History exists → the secret hint is now relevant.
    assert SECRET_HINT in r.text


@pytest.mark.asyncio
async def test_shares_page_lists_with_translated_headings(pool, client_factory, seed_user,
                                                           mint_session, seed_node):
    """v1-parity data (Active/Consumed/Inactive) still renders in full, now
    under German section headings and column labels."""
    uid = await seed_user()
    tok = await mint_session(uid)
    na = await seed_node(title="ActiveNode")
    nc = await seed_node(title="ConsumedNode")
    nr = await seed_node(title="RevokedNode")
    await _insert_share(pool, node_id=na, user_id=uid)                     # active
    pc = await _insert_share(pool, node_id=nc, user_id=uid)                # → consumed below
    await _insert_share(pool, node_id=nr, user_id=uid, revoked=True)       # inactive
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE share_tokens SET consumed_at=now(), consumed_ip='203.0.113.7', "
            "consumed_ua='curl/8.1' WHERE token_hash=$1", hash_token(pc))
        aid = await conn.fetchval("SELECT id FROM share_tokens WHERE node_id=$1::uuid", na)

    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        r = await c.get("/shares")
    body = r.text
    assert r.status_code == 200

    # Non-empty page → the secret hint is shown.
    assert SECRET_HINT in body

    # Section headings translated.
    assert '<h2 class="sec-label">Aktiv</h2>' in body
    assert '<h2 class="sec-label">Eingelöst</h2>' in body
    assert '<h2 class="sec-label">Abgelaufen / widerrufen</h2>' in body
    # Column labels translated.
    assert "Entität" in body and "Angelegt" in body and "Läuft ab" in body
    assert "Ersteller" in body

    # Data unchanged (v1 parity).
    assert "ActiveNode" in body and "ConsumedNode" in body and "RevokedNode" in body
    assert "203.0.113.7" in body and "curl/8.1" in body   # Consumed shows IP + UA
    assert "revoked" in body                               # inactive reason (backend text)
    assert f"/shares/{aid}/revoke" in body                 # active offers revoke
    assert ">Widerrufen<" in body                          # revoke button label translated


@pytest.mark.asyncio
async def test_shares_revoke_flow_reflected_on_page(pool, client_factory, seed_user,
                                                     mint_session, seed_node):
    """Revoking an active share (1:1 unchanged form/csrf mechanics) removes it
    from the Active table and surfaces it under Abgelaufen / widerrufen."""
    uid = await seed_user()
    tok = await mint_session(uid)
    nid = await seed_node(title="ToBeRevoked")
    await _insert_share(pool, node_id=nid, user_id=uid)
    async with pool.acquire() as conn:
        share_id = await conn.fetchval(
            "SELECT id FROM share_tokens WHERE node_id=$1::uuid", nid)

    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        before = await c.get("/shares")
        assert f"/shares/{share_id}/revoke" in before.text
        # /shares (like every session-gated GET) rotates the CSRF cookie on
        # each render — echo back whatever the jar now holds, matching what
        # a real browser would do with the cookie + the page's hidden field.
        csrf_val = c.cookies.get(CSRF_COOKIE)
        assert csrf_val

        r = await c.post(f"/shares/{share_id}/revoke",
                         data={"csrf_token": csrf_val}, headers={"X-CSRF-Token": csrf_val})
        assert r.status_code == 302

        after = await c.get("/shares")
    body = after.text
    assert f"/shares/{share_id}/revoke" not in body        # no longer offered in Active
    inactive_idx = body.index('<h2 class="sec-label">Abgelaufen / widerrufen</h2>')
    node_idx = body.index("ToBeRevoked")
    assert node_idx > inactive_idx                          # now listed as inactive
