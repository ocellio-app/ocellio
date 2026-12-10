import ast
import re
from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport

from ocellio.api import create_app
from ocellio.embed.client import StubEmbedder


@pytest.mark.asyncio
async def test_web_routes_mounted_in_create_app(pool):
    app = create_app()
    app.state.pool = pool
    app.state.embedder = StubEmbedder()
    paths = {r.path for r in app.routes}
    assert "/login" in paths and "/dashboard" in paths and "/api/graph" in paths
    assert "/share/{token}" in paths and "/bootstrap" in paths and "/logout" in paths
    async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                 base_url="http://testserver",
                                 follow_redirects=False) as c:
        r = await c.get("/login")
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_static_mount_serves_css(pool):
    app = create_app()
    app.state.pool = pool
    app.state.embedder = StubEmbedder()
    async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                 base_url="http://testserver") as c:
        r = await c.get("/static/app.css")
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_cmdk_overlay_has_hidden_css_guard(pool):
    """Regression: `.cmdk-backdrop` sets `display:flex` unconditionally, which ties
    the UA `[hidden]{display:none}` rule on specificity → the author rule wins and the
    ⌘K overlay stays permanently visible, blocking the dashboard. A higher-specificity
    `.cmdk-backdrop[hidden]{display:none}` guard must restore the `hidden` toggle."""
    app = create_app()
    app.state.pool = pool
    app.state.embedder = StubEmbedder()
    async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                 base_url="http://testserver") as c:
        css = (await c.get("/static/app.css")).text
    norm = re.sub(r"\s+", "", css)
    assert ".cmdk-backdrop[hidden]{display:none" in norm, (
        "missing [hidden] guard → the overlay overrides its hidden attribute "
        "and blocks the page")


def test_cmdk_markup_is_hidden_by_default():
    """The overlay must ship with the `hidden` attribute so it is closed on load;
    cmdk.js toggles it. Pairs with the CSS guard above."""
    html = (Path("src/ocellio/web/templates/base.html")).read_text()
    assert 'id="cmdk"' in html and 'class="cmdk-backdrop" hidden' in html


def test_web_package_imports_no_write_command_or_mcp():
    """S4-2: the web package must not import ocellio.core write commands or ocellio.mcp."""
    web_dir = Path("src/ocellio/web")
    offenders = []
    for py in web_dir.rglob("*.py"):
        tree = ast.parse(py.read_text())
        for node in ast.walk(tree):
            mod = None
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
            elif isinstance(node, ast.Import):
                mod = ",".join(a.name for a in node.names)
            if mod and ("ocellio.mcp" in mod or "ocellio.core" in mod):
                offenders.append((py.name, mod))
    assert offenders == [], f"web must not import core/mcp: {offenders}"
