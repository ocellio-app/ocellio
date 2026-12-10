"""S5-A layout shell: new nav (top + bottom), no manage dropdown any more."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import ocellio.web

_WEB = Path(ocellio.web.__file__).parent
_STATIC = _WEB / "static"
_TPL = _WEB / "templates"


def test_component_css_tokens_all_defined_in_tokens_css():
    """CRITICAL: layout.css/components.css reference var(--NAME) tokens. Every one
    must be *defined* (`--NAME:`) somewhere in the loaded stylesheets — otherwise
    the light fallback literal wins in dark theme (white nav/cards on navy). The
    shell aliases (--surface/--border/--accent-soft/--accent-border) live in
    tokens.css (split out of app.css in a39); the layout-local grid tokens
    (--sp-*, --topnav-h) in layout.css."""
    tokens = (_STATIC / "tokens.css").read_text()
    layout = (_STATIC / "layout.css").read_text()
    components = (_STATIC / "components.css").read_text()
    def_re = re.compile(r"--([a-z0-9-]+)\s*:")
    ref_re = re.compile(r"var\(\s*--([a-z0-9-]+)")
    defined = set()
    for css in (tokens, layout, components):
        defined |= set(def_re.findall(css))
    referenced = set(ref_re.findall(layout)) | set(ref_re.findall(components))
    missing = referenced - defined
    assert not missing, f"undefined CSS tokens referenced: {sorted(missing)}"
    # The four shell aliases specifically must be in tokens.css (theme-switched).
    for tok in ("--surface", "--border", "--accent-soft", "--accent-border"):
        assert f"{tok}:" in tokens, f"{tok} not defined in tokens.css"


def test_card_not_clobbered_by_components_css():
    """components.css .card must NOT re-declare background/border (app.css owns the
    theme-aware ones); it may only add radius/padding."""
    components = (_STATIC / "components.css").read_text()
    block = components.split(".card {", 1)[1].split("}", 1)[0]
    assert "background" not in block and "border:" not in block


def test_shell_contract_strings():
    """Shell wiring the JS/CSS depend on: external account toggle + pulse assets.
    Puls v3 (a41): pulse.js is the proposal undo of the triage and stays there;
    the pulse page loads feedx.js (lazy feed neighbours) instead."""
    assert 'data-menu-btn-for="acct"' in (_TPL / "base.html").read_text()
    assert "data-menu-btn-for" in (_STATIC / "nav.js").read_text()
    pulse_js = (_STATIC / "pulse.js")
    assert pulse_js.exists() and 'ocellio.t("Undo (%(n)s s)"' in pulse_js.read_text()
    assert "/pulse.js" in (_TPL / "proposals.html").read_text()
    pulse_html = (_TPL / "pulse.html").read_text()
    assert "/feedx.js" in pulse_html and "/pulse.js" not in pulse_html


@pytest.mark.asyncio
async def test_shell_has_bottom_nav_and_no_manage_menu(
        client_factory, seed_user, mint_session):
    uid = await seed_user(is_admin=True)
    sid = await mint_session(uid)
    async with client_factory(cookies={"ocellio_session": sid}) as c:
        r = await c.get("/entities")
    assert r.status_code == 200
    html = r.text
    assert 'class="bottomnav"' in html
    assert "manage-menu" not in html          # 540px dropdown is dead
    assert 'href="/pulse"' in html            # new start tab
    # English is the default UI language (task 06b09311).
    assert ">Pulse<" in html and ">Knowledge<" in html and ">Projects<" in html


@pytest.mark.asyncio
async def test_shell_admin_links_only_for_admins(client_factory, seed_user, mint_session):
    uid = await seed_user(is_admin=False)
    sid = await mint_session(uid)
    async with client_factory(cookies={"ocellio_session": sid}) as c:
        r = await c.get("/entities")
    assert 'href="/users"' not in r.text


def test_active_nav_mapping():
    from ocellio.web.templates import _active_nav
    assert _active_nav("/pulse") == "pulse"
    assert _active_nav("/entities/abc") == "wissen"
    assert _active_nav("/graph") == "graph"          # own tab (pulse v3 §4.1, a47)
    assert _active_nav("/projects") == "projekte"
    assert _active_nav("/dashboard") == "projekte"
    assert _active_nav("/tokens") == "konto"
    assert _active_nav("/einstellungen") == "konto"
    assert _active_nav("/help") == "konto"
