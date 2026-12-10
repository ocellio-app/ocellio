"""a39 review: one source for the load order of the shared sheets (plan Puls v3 A7, F039).

base.html, shared_entity.html and the OAuth consent (HTML in oauth_routes.py)
load tokens → app → auth → graph → entity → pulse → explorer. The list exists
exactly once in web/templates.py (APP_SHEETS); the three places only insert
app_sheet_links(). This way the order has one source, and oauth_routes.py
(pre-existing, over 700 lines, split with oauth_consent.py in WP-7) does not grow
through further sheets.
"""
from __future__ import annotations

import re
import uuid
from pathlib import Path

import pytest

import ocellio.auth
import ocellio.web
from ocellio.auth.tokens import hash_token

_WEB = Path(ocellio.web.__file__).parent
_OAUTH_ROUTES = Path(ocellio.auth.__file__).parent / "oauth_routes.py"

EXPECTED = ["tokens.css", "app.css", "auth.css", "graph.css", "entity.css",
            "pulse.css", "explorer.css", "knowledge.css"]
_LINK = re.compile(r'<link rel="stylesheet" href="/assets/[^/"]+/([^"]+)">')

_SOURCES = {
    "base.html": _WEB / "templates" / "base.html",
    "shared_entity.html": _WEB / "templates" / "shared_entity.html",
    "oauth_routes.py": _OAUTH_ROUTES,
}


def test_app_sheets_order_is_defined_once():
    from ocellio.web.templates import APP_SHEETS

    assert list(APP_SHEETS) == EXPECTED


def test_app_sheet_links_emits_link_tags_in_order():
    from ocellio.web.templates import ASSET_V, app_sheet_links

    html = str(app_sheet_links("r-test"))
    assert _LINK.findall(html) == EXPECTED
    assert html.count("/assets/r-test/") == len(EXPECTED)
    assert _LINK.findall(str(app_sheet_links())) == EXPECTED
    assert f"/assets/{ASSET_V}/tokens.css" in str(app_sheet_links())


@pytest.mark.parametrize("name", sorted(_SOURCES))
def test_no_hand_written_app_sheet_links(name):
    """None of the three places writes out the shared sheets by hand."""
    text = _SOURCES[name].read_text(encoding="utf-8")
    assert "app_sheet_links(" in text, f"{name} nutzt app_sheet_links() nicht"
    by_hand = [s for s in _LINK.findall(text) if s in EXPECTED]
    assert not by_hand, f"{name} listet {by_hand} von Hand"


@pytest.mark.asyncio
async def test_rendered_share_page_links_app_sheets(pool, client_factory, seed_user,
                                                    seed_node):
    """shared_entity.html rendered via the real /share route."""
    uid = await seed_user()
    nid = await seed_node(title="Sheet-Order", body="prose")
    plaintext = "sh_" + uuid.uuid4().hex[:32]
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO share_tokens (token_hash, user_id, node_id, context,
                                         allowed_kinds, expires_at)
               VALUES ($1, $2::uuid, $3::uuid, 'dev', NULL, now() + interval '1 hour')""",
            hash_token(plaintext), uid, nid)
    async with client_factory() as c:
        r = await c.get(f"/share/{plaintext}")
    assert r.status_code == 200 and "Sheet-Order" in r.text
    assert _LINK.findall(r.text) == EXPECTED
