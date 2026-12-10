"""/webhooks after the GitHub app (spec 2026-09-09 §4/§8): only generic
sources — creatable as well as visible. github rows of the old kind are, since phase 2,
neither listed nor counted. Texts in the English default (task 06b09311)."""
import re
from pathlib import Path

import pytest
from uuid_extensions import uuid7

from ocellio.auth.scope import Scope
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.auth import webhook_sources as ws
from ocellio.settings import settings


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m, "csrf token not found in page"
    return m.group(1)


async def _seed_context(pool, context: str = "dev") -> str:
    """One active node so that the target-context select has an option."""
    nid = str(uuid7())
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO nodes (id, kind, title, body, properties, context, status, last_event_seq)"
            " VALUES ($1::uuid,'concept','Ctx seed','','{}'::jsonb,$2,'active',0)", nid, context)
    return nid


@pytest.mark.asyncio
async def test_webhooks_page_requires_admin(client_factory, seed_user, mint_session):
    uid = await seed_user(is_admin=False)
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/webhooks")
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_page_offers_only_generic_create(pool, client_factory, seed_user, mint_session):
    """No type select, no project/repo dropdown, no field switch, no
    register deep link — GitHub goes via /integrations/github."""
    tok = await mint_session(await seed_user(is_admin=True))
    await _seed_context(pool, "dev")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/webhooks")
    assert r.status_code == 200
    body = r.text
    assert "Create a generic source" in body and "Create source" in body
    assert '<select name="target_context"' in body
    assert 'name="type"' not in body
    assert 'name="project"' not in body
    assert 'name="github_repo"' not in body
    assert "data-when=" not in body
    assert "settings/hooks/new" not in body
    assert 'href="/integrations/github"' in body
    assert 'style="' not in body
    assert "No sources yet." in body


@pytest.mark.asyncio
async def test_admin_creates_generic_source_token_shown_once(
        pool, client_factory, seed_user, mint_session):
    uid = await seed_user(is_admin=True)
    tok = await mint_session(uid)
    await _seed_context(pool, "dev")
    async with client_factory({COOKIE_NAME: tok}) as c:
        page = await c.get("/webhooks")
        r = await c.post("/webhooks/create", data={
            "csrf_token": _extract_csrf(page.text), "name": "CI Runner",
            "slug": "ci-runner", "permission": "write", "target_context": "dev"},
            follow_redirects=True)
    assert r.status_code == 200
    body = r.text
    assert "Generic source created" in body
    assert "Save the token now" in body
    assert re.search(r"whk_[A-Za-z0-9]+", body)
    assert "/hooks/generic" in body
    async with pool.acquire() as conn:
        sources = await ws.list_sources(conn)
    assert [s.slug for s in sources] == ["ci-runner"]
    # created_by is deliberately not carried in _COLS — WebhookSource does not have
    # the field, so there is nothing to check here.
    assert sources[0].type == "generic" and sources[0].target_context == "dev"


@pytest.mark.asyncio
async def test_create_rejects_github_type(pool, client_factory, seed_user, mint_session):
    """Old forms/bookmarks with type=github: German flash, no write."""
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok}) as c:
        page = await c.get("/webhooks")
        r = await c.post("/webhooks/create", data={
            "csrf_token": _extract_csrf(page.text), "name": "Repo",
            "type": "github", "target_context": "dev"}, follow_redirects=True)
    assert r.status_code == 200
    assert "GitHub sources are created through the GitHub app" in r.text
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM webhook_sources") == 0


@pytest.mark.asyncio
async def test_create_requires_target_context(pool, client_factory, seed_user, mint_session):
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok}) as c:
        page = await c.get("/webhooks")
        r = await c.post("/webhooks/create", data={
            "csrf_token": _extract_csrf(page.text), "name": "Ohne Kontext"},
            follow_redirects=True)
    assert r.status_code == 200
    assert "Target context is required." in r.text
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM webhook_sources") == 0


@pytest.mark.asyncio
async def test_legacy_github_sources_are_invisible(
        pool, client_factory, seed_user, mint_session, seed_legacy_github_source):
    """Guard for the type == "generic" filter: github rows of the old kind — active
    as well as revoked — do not appear on /webhooks and do not count. Without
    the filter the page renders them after migration 0025 as a bare
    <span class="kind">github</span> in table and card."""
    tok = await mint_session(await seed_user(is_admin=True))
    sid_active, _ = await seed_legacy_github_source(slug="hook-aktiv", name="Hook aktiv")
    sid_revoked, _ = await seed_legacy_github_source(slug="hook-tot", name="Hook tot")
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE webhook_sources SET revoked_at=now(), enabled=false WHERE id=$1::uuid",
            sid_revoked)
        src, _ = await ws.create_source(
            conn, name="CI Runner", slug="ci-runner", type="generic",
            scope=Scope(permission="write", contexts=["dev"], kinds=None),
            target_context="dev", created_by=None)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/webhooks")
    assert r.status_code == 200
    body = r.text
    for slug in ("hook-aktiv", "hook-tot"):
        assert slug not in body
    assert ">github<" not in body and "alter Art" not in body
    for sid in (sid_active, sid_revoked):
        assert f"/webhooks/{sid}/" not in body
    # Only the generic source appears in table, card and counter.
    assert body.count("ci-runner") == 2
    assert f"Sources (1 / {settings.max_webhook_sources})" in body
    assert body.count(f"/webhooks/{src.id}/toggle") == 2


@pytest.mark.asyncio
async def test_webhooks_page_target_context_is_select(pool, client_factory, seed_user, mint_session):
    tok = await mint_session(await seed_user(is_admin=True))
    await _seed_context(pool, "dev")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/webhooks")
    assert r.status_code == 200
    assert '<select name="target_context"' in r.text
    assert 'name="target_context" type="text"' not in r.text


@pytest.mark.asyncio
async def test_admin_toggle_and_revoke_generic_source(client_factory, seed_user, mint_session, pool):
    uid = await seed_user(is_admin=True)
    tok = await mint_session(uid)
    async with pool.acquire() as conn:
        src, _ = await ws.create_source(
            conn, name="g", slug="g", type="generic",
            scope=Scope(permission="write", contexts=["dev"], kinds=None),
            target_context="dev", created_by=uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        page = await c.get("/webhooks")
        r1 = await c.post(f"/webhooks/{src.id}/toggle",
                          data={"csrf_token": _extract_csrf(page.text), "enabled": "false"},
                          follow_redirects=True)
        assert "Updated." in r1.text
        r2 = await c.post(f"/webhooks/{src.id}/revoke",
                          data={"csrf_token": _extract_csrf(r1.text)}, follow_redirects=True)
    assert r2.status_code == 200 and "Source revoked." in r2.text
    async with pool.acquire() as conn:
        gone = await conn.fetchval(
            "SELECT revoked_at IS NOT NULL FROM webhook_sources WHERE id=$1::uuid", src.id)
    assert gone is True


# ---- CSS (ASSET_V-gekoppelt, siehe test_asset_version.py) --------------------

def test_components_css_gives_card_action_links_a_touch_target():
    """Card actions that are plain links: min-height takes effect on an inline <a>
    only with display: inline-flex (pattern .gh-check .btn). users.html keeps using
    .acard-actions, so the rule remains load-bearing."""
    css = (Path(__file__).resolve().parents[2]
           / "src" / "ocellio" / "web" / "static" / "components.css").read_text()
    assert ".acard-actions a {" in css
    rule = css.split(".acard-actions a {", 1)[1].split("}", 1)[0]
    assert "44px" in rule and "inline-flex" in rule
