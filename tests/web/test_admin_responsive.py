"""S5-D Task 3 — admin tables responsive (spec §5.4/§5.5, audit finding
"no table without a scroll container").

Two levels:
  * Markup source of the four remaining admin templates (oauth_clients was merged into
    /einstellungen in T1 and uses .set-tbl there): every table
    sits in a .tbl-scroll container, no inline style= (strict CSP).
    users + webhooks additionally carry a card list (both presentations).
  * HTTP render: the card list is fed from the SAME row list as
    the table (the same row appears exactly twice — table AND card), and
    the log pages render their scroll container without style=.
"""
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

import ocellio.web
from ocellio.auth import webhook_sources as ws
from ocellio.auth.scope import Scope
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.auth.users import create_user
from ocellio.settings import settings

_TPL = Path(ocellio.web.__file__).parent / "templates"

# The standalone admin templates after T1 (+ GitHub App page, plan task 9).
_ADMIN_TEMPLATES = ["users.html", "audit.html", "auth_audit.html", "webhooks.html",
                    "github_settings.html"]
# The widest ones (7–8 columns) additionally carry a mobile card list.
_DUAL_TEMPLATES = ["users.html", "webhooks.html"]


@pytest.mark.parametrize("name", _ADMIN_TEMPLATES)
def test_admin_template_wraps_table_in_scroll_container(name):
    src = (_TPL / name).read_text()
    assert "<table" in src, f"{name}: kein <table>?"
    assert "tbl-scroll" in src, f"{name}: Tabelle ohne .tbl-scroll-Container"
    # Not only present independently of each other, but actually nested:
    # <table sits AFTER a tbl-scroll div start and BEFORE its closing </div>.
    open_idx = src.index("tbl-scroll")
    table_idx = src.index("<table", open_idx)
    close_idx = src.index("</div>", open_idx)
    assert open_idx < table_idx < close_idx, (
        f"{name}: <table> liegt nicht innerhalb des .tbl-scroll-Containers")


@pytest.mark.parametrize("name", _ADMIN_TEMPLATES)
def test_admin_template_has_no_inline_style(name):
    # strict CSP (style-src 'self'): no style= attribute in the markup.
    assert "style=" not in (_TPL / name).read_text(), f"{name}: Inline-style verletzt CSP"


@pytest.mark.parametrize("name", _DUAL_TEMPLATES)
def test_widest_admin_templates_carry_both_representations(name):
    src = (_TPL / name).read_text()
    assert "<table" in src, f"{name}: Tabelle (Desktop) fehlt"
    assert "acard-list" in src, f"{name}: Card-Liste (Mobil) fehlt"


@pytest.mark.asyncio
async def test_users_page_table_and_cards_share_the_same_rows(
        pool, client_factory, seed_user, mint_session):
    """Both presentations are fed from the same `users` list: the
    unique e-mail appears only in the data cell (not in the actions) and
    therefore exactly twice — table row + card."""
    admin = await seed_user(is_admin=True)
    tok = await mint_session(admin)
    async with pool.acquire() as conn:
        await create_user(conn, name="Zephyrine", is_admin=False, email="zephyrine@x.test")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/users")
    assert r.status_code == 200
    body = r.text
    assert "tbl-scroll" in body and "acard-list" in body
    assert "style=" not in body
    assert body.count("zephyrine@x.test") == 2, "Zeile muss in Tabelle UND Karte stehen"


@pytest.fixture
def _enc_key(monkeypatch):
    monkeypatch.setattr(settings, "webhook_enc_key", Fernet.generate_key().decode())


@pytest.mark.asyncio
async def test_webhooks_page_table_and_cards_share_the_same_rows(
        _enc_key, pool, client_factory, seed_user, mint_session):
    """As above for /webhooks: the `sources` row carries table AND card."""
    admin = await seed_user(is_admin=True)
    tok = await mint_session(admin)
    async with pool.acquire() as conn:
        await ws.create_source(
            conn, name="Zephyrine Hook", slug="zephyrine-hook", type="generic",
            scope=Scope(permission="write", contexts=["dev"], kinds=None),
            target_context="dev", created_by=admin)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/webhooks")
    assert r.status_code == 200
    body = r.text
    assert "tbl-scroll" in body and "acard-list" in body
    assert "style=" not in body
    assert body.count("Zephyrine Hook") == 2, "Name muss in Tabelle UND Karte stehen"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/audit", "/audit/auth"])
async def test_log_pages_have_scroll_container_no_inline_style(
        client_factory, seed_user, mint_session, path):
    tok = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(path)
    assert r.status_code == 200
    assert "tbl-scroll" in r.text
    assert "style=" not in r.text
