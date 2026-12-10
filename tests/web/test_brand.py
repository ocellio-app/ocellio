"""Brand design-system guards: self-hosted fonts (CSP-clean), brand palette,
logo/favicon assets served, and the light-default theme. These lock the OCELLIO
brand kit so a future refactor can't silently regress to generic styling or a
CDN font (which strict CSP — font-src 'self' — would block in production)."""
import re
from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport

from ocellio.api import create_app
from ocellio.embed.client import StubEmbedder
from ocellio.web.templates import ASSET_V

WEB = Path("src/ocellio/web")

BRAND_ASSETS = [
    "app.css", "ocellio-mark.svg", "favicon.svg",
    "fonts/sora-600.woff2", "fonts/sora-700.woff2",
    "fonts/hanken-400.woff2", "fonts/hanken-500.woff2", "fonts/hanken-600.woff2",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("asset", BRAND_ASSETS)
async def test_brand_assets_served_on_both_mounts(pool, asset):
    """Every brand asset must be reachable on /static AND the versioned /assets
    path (the latter is what templates load and what CF caches fresh)."""
    app = create_app()
    app.state.pool = pool
    app.state.embedder = StubEmbedder()
    async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                 base_url="http://testserver") as c:
        r = await c.get("/static/" + asset)
        rv = await c.get(f"/assets/{ASSET_V}/" + asset)
    assert r.status_code == 200, f"/static/{asset}"
    assert rv.status_code == 200, f"/assets/{ASSET_V}/{asset}"


def test_app_css_self_hosts_fonts_no_cdn():
    css = (WEB / "static/app.css").read_text()
    norm = re.sub(r"\s+", "", css)
    assert "@font-face" in css
    assert "url(fonts/sora-600.woff2)" in norm        # relative → /assets/<v>/fonts/
    assert "url(fonts/hanken-400.woff2)" in norm
    # strict CSP forbids external fonts/CDN — the sheet must stay origin-local.
    assert "http://" not in css and "https://" not in css
    assert re.search(r'@import\s+(url|["\'])', css) is None  # no real @import rule


def test_css_uses_brand_palette_and_fonts():
    # a39: the palette is defined in tokens.css, the @font-face rules stay in app.css
    tokens = re.sub(r"\s+", "", (WEB / "static/tokens.css").read_text()).lower()
    for hexc in ("#a05cff", "#4fd1c5", "#102a43"):  # purple · teal · navy
        assert hexc in tokens, hexc
    norm = re.sub(r"\s+", "", (WEB / "static/app.css").read_text()).lower()
    assert '"sora"' in norm and '"hankengrotesk"' in norm


def test_base_html_has_brand_nav_and_favicon():
    html = (WEB / "templates/base.html").read_text()
    assert 'rel="icon"' in html and "favicon.svg" in html
    # S5-A shell: top-nav carries the brand; the brand links to the Puls start.
    assert 'class="topnav"' in html
    assert 'class="brand"' in html and "ocellio-mark.svg" in html and "brand-word" in html
    assert '<a class="brand" href="/pulse"' in html


def test_login_shows_brand_mark():
    html = (WEB / "templates/login.html").read_text()
    assert "auth-mark" in html and "ocellio-mark.svg" in html


def test_theme_defaults_to_light():
    js = (WEB / "static/theme.js").read_text()
    assert '|| "light"' in js
