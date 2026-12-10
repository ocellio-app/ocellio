"""a39: CSS split without a visible change (plan pulse v3 A5/A7/C, audit F038/F039).

The former catch-all file app.css is split by responsibility: tokens.css
(theme tokens), app.css (base, chrome, shared building blocks), auth.css
(login/bootstrap, OAuth consent), graph.css (/graph), entity.css
(entity views). The load order is part of the contract — it keeps the
cascade identical to the unsplit file. Every page that used to load app.css
therefore loads all five files in exactly this order.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import ocellio.web
from ocellio.auth.oauth import register_client
from ocellio.auth.sessions import COOKIE_NAME

_WEB = Path(ocellio.web.__file__).parent
_STATIC = _WEB / "static"

# a41: pulse.css (pulse v3), a43: explorer.css (projects v3), a45: knowledge.css
# (knowledge v3) are appended at the end — own classes only, the cascade of the five
# a39 files stays untouched.
APP_SHEETS = ["tokens.css", "app.css", "auth.css", "graph.css", "entity.css",
              "pulse.css", "explorer.css", "knowledge.css"]
SHELL_SHEETS = APP_SHEETS + ["layout.css", "components.css", "settings.css", "code.css"]

_LINK = re.compile(r'<link rel="stylesheet" href="/assets/[^/"]+/([^"]+)">')
_DEF = re.compile(r"(--[\w-]+)\s*:")


def _css(name: str) -> str:
    return re.sub(r"/\*.*?\*/", "", (_STATIC / name).read_text(encoding="utf-8"),
                  flags=re.S)


# The templates insert the five sheets via app_sheet_links() (one source,
# test_app_sheets.py) — so the rendered HTML is checked: base.html here
# via /login, shared_entity.html in test_app_sheets.py via /share.
@pytest.mark.asyncio
async def test_rendered_page_links_split_sheets(client_factory):
    async with client_factory() as c:
        r = await c.get("/login")
    assert r.status_code == 200
    assert _LINK.findall(r.text) == SHELL_SHEETS


@pytest.mark.asyncio
async def test_oauth_consent_links_split_sheets(pool, client_factory, seed_user,
                                                mint_session):
    """The consent screen builds its HTML in oauth_routes.py, not via base.html."""
    tok = await mint_session(await seed_user())
    async with pool.acquire() as conn:
        client = await register_client(conn, client_name="CSS-Split Client",
                                       redirect_uris=["https://example.com/cb"])
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/oauth/authorize", params={
            "response_type": "code", "client_id": client["client_id"],
            "redirect_uri": "https://example.com/cb",
            "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
            "code_challenge_method": "S256"})
    assert r.status_code == 200 and 'value="allow"' in r.text
    assert _LINK.findall(r.text) == APP_SHEETS


@pytest.mark.asyncio
@pytest.mark.parametrize("sheet", APP_SHEETS)
async def test_split_sheets_served_on_versioned_path(client_factory, sheet):
    from ocellio.web.templates import ASSET_V

    async with client_factory() as c:
        r = await c.get(f"/assets/{ASSET_V}/{sheet}")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/css")


def test_tokens_css_is_two_theme_blocks_of_custom_properties():
    blocks = re.findall(r"([^{}]+)\{([^{}]*)\}", _css("tokens.css"))
    assert [sel.strip() for sel, _ in blocks] == [":root", ':root[data-theme="dark"]']
    for _, body in blocks:
        for decl in filter(None, (d.strip() for d in body.split(";"))):
            assert decl.startswith("--"), f"kein Token: {decl!r}"
    light, dark = (set(_DEF.findall(body)) for _, body in blocks)
    assert dark <= light, f"Dark-Override ohne Light-Default: {sorted(dark - light)}"


def test_theme_tokens_are_defined_only_in_tokens_css():
    tokens = set(_DEF.findall(_css("tokens.css")))
    for sheet in sorted(p.name for p in _STATIC.glob("*.css")):
        if sheet == "tokens.css":
            continue
        clash = tokens & set(_DEF.findall(_css(sheet)))
        assert not clash, f"{sheet} definiert Theme-Tokens erneut: {sorted(clash)}"


def test_every_var_reference_is_defined():
    sheets = {p.name: _css(p.name) for p in _STATIC.glob("*.css")}
    defined = set().union(*(_DEF.findall(t) for t in sheets.values()))
    for name, text in sorted(sheets.items()):
        missing = set(re.findall(r"var\(\s*(--[\w-]+)", text)) - defined
        assert not missing, f"{name}: undefinierte Tokens {sorted(missing)}"


def test_static_css_files_stay_under_700_lines():
    for f in sorted(_STATIC.glob("*.css")):
        n = len(f.read_text(encoding="utf-8").splitlines())
        assert n < 700, f"{f.name}: {n} Zeilen (Plan A7: nach Verantwortung teilen)"


def test_static_css_stays_origin_local():
    """CSP style-src/font-src 'self': no CDN, no @import in any file."""
    for f in sorted(_STATIC.glob("*.css")):
        css = _css(f.name)
        assert "http://" not in css and "https://" not in css, f.name
        assert "@import" not in css, f.name


# F038: selectors of removed pages (cluster dashboard, entities browser,
# manage menu, app-full layout). No template, no JS and no Python HTML
# produces these classes/IDs any more (evidence in the a39 commit). #login-btn lives
# again since a104: the passkey button on /login (task 06ad32b8-f988).
_F038_DEAD = re.compile(
    r"\.(?:manage-[\w-]+|cl-[\w-]+|clrow|acc-\d|ent-[\w-]+|entrow|menu-btn|menu-chev)\b"
    r"|body\.app-full")


def test_f038_dead_selectors_removed():
    for f in sorted(_STATIC.glob("*.css")):
        selectors = " ".join(re.findall(r"([^{};]+)\{", _css(f.name)))
        hits = sorted(set(_F038_DEAD.findall(selectors)))
        assert not hits, f"{f.name}: tote Selektoren {hits}"
