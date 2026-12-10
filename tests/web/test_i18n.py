"""UI language (task 06b09311): English default, German via cookie, catalog parity.

Content is never translated; these tests only cover software strings.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from babel.messages.extract import extract_from_dir
from babel.messages.pofile import read_po

from ocellio.web import i18n

REPO = Path(__file__).resolve().parents[2]
WEB = REPO / "src" / "ocellio" / "web"
DE_PO = WEB / "locales" / "de" / "LC_MESSAGES" / "messages.po"
KEYWORDS = {"_": None, "gettext": None, "ngettext": (1, 2), "N_": None,
            "ocellio.t": None, "ocellio.tn": (1, 2)}   # scripts: static/i18n.js
METHOD_MAP = [("templates/**.html", "jinja2"), ("**.py", "python"),
              ("static/**.min.js", "ignore"), ("static/**.js", "javascript")]
OPTIONS = {"templates/**.html": {"extensions": "jinja2.ext.i18n"}}


# The OAuth consent page lives in auth/ as plain HTML (babel.cfg lists it too).
AUTH_METHOD_MAP = [("oauth_routes.py", "python"), ("oauth_act_as.py", "python"),
                   ("oauth_consent.py", "python"),
                   ("**.py", "ignore")]


def _extracted_msgids() -> set[str]:
    ids: set[str] = set()
    for root, method_map in ((WEB, METHOD_MAP), (WEB.parent / "auth", AUTH_METHOD_MAP)):
        for _fn, _ln, message, _comments, _ctx in extract_from_dir(
                str(root), method_map=method_map, options_map=OPTIONS, keywords=KEYWORDS):
            ids.add(message if isinstance(message, str) else message[0])
    return ids


def test_every_ui_string_has_a_german_translation():
    """Key parity EN = DE: each msgid in code/templates is translated, none fuzzy."""
    with DE_PO.open("rb") as fh:
        catalog = read_po(fh, locale="de")
    translated = {m.id if isinstance(m.id, str) else m.id[0]: m
                  for m in catalog if m.id}
    extracted = _extracted_msgids()
    assert extracted, "no translatable strings found — extraction is broken"
    missing = sorted(i for i in extracted
                     if i not in translated or not translated[i].string)
    fuzzy = sorted(i for i in extracted if i in translated and translated[i].fuzzy)
    assert missing == [], f"untranslated UI strings: {missing}"
    assert fuzzy == [], f"fuzzy translations: {fuzzy}"


def test_no_stale_entries_in_the_german_catalog():
    """Every catalog entry is still used, so the catalog does not rot."""
    with DE_PO.open("rb") as fh:
        catalog = read_po(fh, locale="de")
    used = _extracted_msgids()
    ids = [m.id if isinstance(m.id, str) else m.id[0] for m in catalog if m.id]  # plurals: singular id
    stale = sorted(i for i in ids if i not in used)
    assert stale == [], f"unused translations: {stale}"


@pytest.mark.parametrize("raw,expected", [
    (None, "en"), ("", "en"), ("de", "de"), ("DE", "de"), ("de-AT", "de"),
    ("de_CH", "de"), ("en", "en"), ("fr", "en"), ("<script>", "en")])
def test_normalize_falls_back_to_english(raw, expected):
    assert i18n.normalize(raw) == expected


def test_gettext_follows_the_current_locale():
    token = i18n.set_locale("de")
    try:
        assert i18n.gettext("Settings") == "Einstellungen"
    finally:
        i18n._current.reset(token)
    assert i18n.gettext("Settings") == "Settings"


@pytest.mark.asyncio
async def test_login_page_is_english_by_default_and_german_with_the_cookie(client_factory):
    async with client_factory() as client:
        en = await client.get("/login")
    assert en.status_code == 200
    assert '<html lang="en">' in en.text and "Sign in" in en.text
    async with client_factory(cookies={i18n.LANG_COOKIE: "de"}) as client:
        de = await client.get("/login")
    assert '<html lang="de">' in de.text and "Anmelden" in de.text


@pytest.mark.asyncio
async def test_language_switch_sets_the_cookie_and_stays_local(client_factory):
    async with client_factory() as client:
        resp = await client.get("/lang/de", params={"next": "/login"})
        evil = await client.get("/lang/xx", params={"next": "https://evil.example/"})
    assert resp.status_code == 303 and resp.headers["location"] == "/login"
    assert f"{i18n.LANG_COOKIE}=de" in resp.headers["set-cookie"]
    assert evil.headers["location"].startswith("/")
    assert not evil.headers["location"].startswith("//")
    assert f"{i18n.LANG_COOKIE}=en" in evil.headers["set-cookie"]


@pytest.mark.asyncio
async def test_signed_in_switch_saves_the_language_on_the_account(
        pool, client_factory, seed_user, mint_session):
    """With a session, /lang stores users.locale; the account then wins over
    the device cookie on every page (task 06b09311)."""
    from ocellio.auth.sessions import COOKIE_NAME
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as client:
        resp = await client.get("/lang/de", params={"next": "/settings/profile"})
    assert resp.status_code == 303
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT locale FROM users WHERE id = $1::uuid", uid) == "de"
    async with client_factory({COOKIE_NAME: tok, i18n.LANG_COOKIE: "en"}) as client:
        page = await client.get("/settings/profile")
    assert page.status_code == 200
    assert '<html lang="de">' in page.text and ">Sprache<" in page.text


@pytest.mark.asyncio
async def test_anonymous_switch_changes_no_account(pool, client_factory, seed_user):
    uid = await seed_user()
    async with client_factory() as client:
        await client.get("/lang/de", params={"next": "/login"})
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT locale FROM users WHERE id = $1::uuid", uid) is None


@pytest.mark.asyncio
async def test_users_locale_accepts_only_supported_languages(pool, seed_user):
    import asyncpg
    uid = await seed_user()
    async with pool.acquire() as conn:
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute("UPDATE users SET locale = 'fr' WHERE id = $1::uuid", uid)
