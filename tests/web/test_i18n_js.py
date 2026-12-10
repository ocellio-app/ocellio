"""Script texts (task 06b09311): catalog per language for static/*.js."""
import pytest

from ocellio.web import i18n_js


def test_scripts_ask_for_their_texts_and_german_has_them_all():
    msgs = i18n_js.js_messages()
    assert "Copied" in msgs
    assert ("%(num)s node", "%(num)s nodes") in msgs
    de = i18n_js.catalog_script("de").decode()
    assert de.startswith("window.ocellioI18n=") and '"Copied": "Kopiert"' in de
    assert '"%(num)s node": ["%(num)s Knoten", "%(num)s Knoten"]' in de


def test_english_needs_no_catalog():
    assert i18n_js.catalog_script("en") == b"window.ocellioI18n={};\n"


@pytest.mark.asyncio
async def test_catalog_route_is_public_and_cached_by_version(client_factory):
    v = i18n_js.catalog_version()
    async with client_factory() as c:
        cur = await c.get(f"/i18n/{v}/de.js")
        old = await c.get("/i18n/000000000000/de.js")
        odd = await c.get(f"/i18n/{v}/xx.js")
    assert cur.status_code == 200 and cur.headers["content-type"].startswith("text/javascript")
    assert "immutable" in cur.headers["cache-control"]
    assert old.status_code == 200 and old.headers["cache-control"] == "no-cache"
    assert odd.text == "window.ocellioI18n={};\n"   # unknown language: English


@pytest.mark.asyncio
@pytest.mark.parametrize("lang,has_catalog", [("en", False), ("de", True)])
async def test_pages_load_the_catalog_before_the_scripts(client_factory, lang, has_catalog):
    async with client_factory({"ocellio_lang": lang}) as c:
        html = (await c.get("/login")).text
    i18n = html.index("/i18n.js")
    assert i18n < html.index("/theme.js")
    tag = f'/i18n/{i18n_js.catalog_version()}/de.js'
    assert (tag in html) is has_catalog
    if has_catalog:
        assert html.index(tag) < i18n
