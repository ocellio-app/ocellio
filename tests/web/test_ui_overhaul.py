"""UI-overhaul: global chrome (nav tabs, Manage dropdown, search pill, account
chip, page sub-header) + design tokens. Render assertions follow the existing
tests/web/test_pages.py conventions (string checks on r.text)."""
from pathlib import Path

import pytest

import ocellio.web
from ocellio.auth.sessions import COOKIE_NAME

_APP_CSS = Path(ocellio.web.__file__).parent / "static" / "app.css"
_TOKENS_CSS = Path(ocellio.web.__file__).parent / "static" / "tokens.css"


def test_new_tokens_in_both_themes():
    css = _TOKENS_CSS.read_text()
    light = css.split(':root[data-theme="dark"]')[0]
    dark = css.split(':root[data-theme="dark"]')[1]
    for tok in ("--line2", "--faint2", "--pagebg"):
        assert tok in light, f"{tok} missing from light :root"
        assert tok in dark, f"{tok} missing from dark theme"


def test_no_transition_all_on_nav_tab():
    css = _APP_CSS.read_text()
    # locate the .nav-tab rule and assert it does not use `transition: all`
    block = css.split(".nav-tab {", 1)[1].split("}", 1)[0]
    assert "all" not in block.replace("align-items", ""), "nav-tab must not transition: all"


@pytest.mark.asyncio
async def test_nav_tabs_and_active_state(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/projects")
    assert r.status_code == 200
    # S5-A shell: three primary tabs; English by default, German via the
    # ocellio_lang cookie (task 06b09311).
    for label in (">Pulse<", ">Knowledge<", ">Projects<"):
        assert label in r.text
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        de = await c.get("/projects")
    for label in (">Puls<", ">Wissen<", ">Projekte<"):
        assert label in de.text
    # active pill is server-set on the current route (/dashboard -> Projekte)
    assert 'class="nav-tab is-active" href="/projects"' in r.text


@pytest.mark.asyncio
async def test_nav_active_follows_route(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/graph")
    # /graph has its own desktop tab since Puls v3 (a47, §4.1); the rendered
    # class attr proves the highlight is server-set.
    assert 'class="nav-tab is-active" href="/graph"' in r.text


@pytest.mark.asyncio
async def test_search_pill_opens_palette(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/projects")
    assert 'id="cmdk-trigger"' in r.text
    assert "⌘K" in r.text


def _acct_menu(html: str) -> str:
    """The account menu (desktop dropdown and mobile sheet share it)."""
    return html[html.index('class="acct-menu"'):html.index('<nav class="bottomnav"')]


@pytest.mark.asyncio
async def test_account_menu_is_short(client_factory, seed_user, mint_session):
    """Menu A (owner 2026-12-08: "Menü A."): who is signed in, one way into the
    settings, language, help, sign-out. The settings structure (You /
    Workspace) is only in the settings sidebar, not repeated here."""
    for is_admin in (False, True):
        tok = await mint_session(await seed_user(is_admin=is_admin))
        async with client_factory({COOKIE_NAME: tok}) as c:
            r = await c.get("/projects")
        menu = _acct_menu(r.text)
        assert 'href="/settings"' in menu and 'href="/help"' in menu
        assert 'action="/logout"' in menu
        for gone in ("/settings/profile", "/settings/sign-in", "/settings/agents", "/shares",
                     "/users", "/settings/integrations", "/settings/logs", "/proposals",
                     "/integrations/github", "/audit"):
            assert f'href="{gone}"' not in menu, (is_admin, gone)
        assert "menu-group" not in menu and "menu-label" not in menu


@pytest.mark.asyncio
async def test_workspace_links_live_in_the_sidebar_for_admins(
        client_factory, seed_user, mint_session):
    admin = await mint_session(await seed_user(is_admin=True))
    member = await mint_session(await seed_user(is_admin=False))
    async with client_factory({COOKIE_NAME: admin}) as c:
        r = await c.get("/settings")
    async with client_factory({COOKIE_NAME: member}) as c:
        rm = await c.get("/settings")
    workspace = ('href="/users"', 'href="/settings/integrations"', 'href="/settings/logs"')
    nav = r.text[r.text.index('class="set-nav"'):]
    nav_m = rm.text[rm.text.index('class="set-nav"'):]
    assert all(h in nav for h in workspace)
    assert not any(h in nav_m for h in workspace)


@pytest.mark.asyncio
async def test_account_menu_names_who_is_signed_in(client_factory, seed_user, mint_session):
    admin = await mint_session(await seed_user(is_admin=True))
    member = await mint_session(await seed_user(is_admin=False))
    async with client_factory({COOKIE_NAME: admin}) as c:
        ra = await c.get("/projects")
    async with client_factory({COOKIE_NAME: member}) as c:
        rm = await c.get("/projects")
    # Spec 2026-07-21 §5.4: the menu shows the name, not only the role.
    assert "<b>Human</b>" in _acct_menu(ra.text) and "<b>Human</b>" in _acct_menu(rm.text)
    assert "<span>Admin · Workspace</span>" in ra.text
    assert "<span>Member · Workspace</span>" in rm.text


# ---- projekte: project card list (S5-B replaced the interim dashboard) ----

@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_projekte_list_cards(client_factory, seed_user, mint_session,
                                   seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    p = await seed_node(kind="project", title="Visible Project", context="dev")
    m = await seed_node(kind="concept", title="Idea", context="dev")
    await seed_edge(m, p, label="part_of")
    await seed_node(kind="note", title="Loose Note", context="ops")   # unparented
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/projects")
    assert r.status_code == 200
    assert 'class="pl-row' in r.text                 # row list markup (Spec §5.3)
    # one card per project, plus the 'Ohne Projekt' catch-all for the loose note
    assert "Visible Project" in r.text and "Ohne Projekt" in r.text
    assert f'href="/projects/{p}"' in r.text         # card links to the project detail
    assert "1 Entität</span>" in r.text              # per-row number line


@pytest.mark.asyncio
async def test_projekte_list_read_only_and_detail_link(client_factory, seed_user,
                                                       mint_session, seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    p = await seed_node(kind="project", title="Visible Project", context="dev")
    m = await seed_node(kind="task", title="Do the thing", context="dev")
    await seed_edge(m, p, label="part_of")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/projects")
    # the card is the navigation into the project detail page (drawer removed)
    assert f'href="/projects/{p}"' in r.text
    # read-only: no node-creation affordances on the list
    assert "Entität erstellen" not in r.text
    assert "save_entity" not in r.text or "MCP" in r.text   # only allowed in empty-state prose


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_dashboard_row_shows_project_context(client_factory, seed_user,
                                                   mint_session, seed_node):
    """The row summary leads with the project's namespace, so the workspace is
    visible without a dedicated column (and non-lowercase contexts survive)."""
    uid = await seed_user()
    tok = await mint_session(uid)
    await seed_node(kind="project", title="Infra", context="dev_ops")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/projects")
    assert '<span class="px-tag" title="Kontext dev_ops">dev_ops</span>' in r.text  # raw context tag


@pytest.mark.asyncio
async def test_dashboard_empty_state(client_factory, seed_user, mint_session):
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/projects")
    assert r.status_code == 200
    assert "No projects yet" in r.text
    assert "bento-grid" not in r.text and "table class=\"ledger\"" not in r.text


@pytest.mark.asyncio
async def test_dashboard_excludes_secrets(client_factory, seed_user, mint_session,
                                          seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    p = await seed_node(kind="project", title="Public Project", context="dev")
    pub = await seed_node(kind="concept", title="Public idea", context="dev")
    sec = await seed_node(kind="secret", title="TOPSECRETVALUE", context="dev")
    await seed_edge(pub, p, label="part_of")
    await seed_edge(sec, p, label="part_of")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/projects")
    assert "TOPSECRETVALUE" not in r.text       # secret never reaches the browser
    assert "Public Project" in r.text           # project row counts only the visible member


@pytest.mark.asyncio
async def test_projekte_list_no_dead_js(client_factory, seed_user, mint_session):
    """The card list is static server-rendered markup — no page-specific JS. The
    removed interim assets (dashboard.js, ledger.js) must not be referenced."""
    uid = await seed_user()
    tok = await mint_session(uid)
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/projects")
    assert "/dashboard.js" not in r.text
    assert "ledger.js" not in r.text


# ---- management pages: one page head on the grid + admin gating ----------

@pytest.mark.asyncio
async def test_management_pages_have_the_grid_head(client_factory, seed_user, mint_session):
    """Spec 2026-07-21 §4 (owner 2026-12-08: "bitte durchgehend das grid und
    design durchsetzen"): every settings, admin and help page carries the same
    head as Projects, inside the content column; the full-width bar is gone."""
    admin = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: admin}) as c:
        for path, title in [("/settings", "Settings"), ("/settings/profile", "Profile"),
                            ("/settings/sign-in", "Sign-in &amp; security"),
                            ("/settings/agents", "Agents &amp; apps"),
                            ("/shares", "Shared links"), ("/users", "Members"),
                            ("/settings/integrations", "Integrations"),
                            ("/integrations/github", "GitHub"), ("/webhooks", "Webhooks"),
                            ("/settings/logs", "Logs"), ("/audit", "Activity log"),
                            ("/audit/auth", "Sign-in log"), ("/proposals", "Review"),
                            ("/help", "Help")]:
            r = await c.get(path)
            assert r.status_code == 200, path
            assert '<header class="px-head' in r.text, path
            assert f"<h1>{title}</h1>" in r.text, path
            assert 'class="page-head"' not in r.text, path


@pytest.mark.asyncio
async def test_admin_pages_gated_for_non_admin(client_factory, seed_user, mint_session):
    member = await mint_session(await seed_user(is_admin=False))
    async with client_factory({COOKIE_NAME: member}) as c:
        for path in ["/users", "/audit", "/audit/auth", "/proposals"]:
            r = await c.get(path)
            assert r.status_code in (302, 403, 404), f"{path} -> {r.status_code}"


@pytest.mark.asyncio
async def test_help_keeps_keyboard_docs(client_factory, seed_user, mint_session):
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/help")
    assert "j / k" in r.text and "supersedes chain" in r.text   # real prose, not placeholder


# ---- graph: history column, Stand, node panel ----------------------------

@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_graph_history_chrome(client_factory, seed_user, mint_session):
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/graph")
    assert r.status_code == 200
    assert 'id="graph-feed"' in r.text and 'id="graph-feed-list"' in r.text   # event column
    assert 'id="graph-stand"' in r.text and "Stand" in r.text                 # as-of indicator
    assert "Öffnen →" in r.text                                               # node panel CTA (v3)
    assert 'id="graph-panel-open"' in r.text                                  # the prominent button
    assert "graph-keyhint" in r.text                                          # keyboard hints
    # collapsible filter legend (toggle + body)
    assert "data-legend-toggle" in r.text and 'id="graph-legend-body"' in r.text
    # D3 view + filters preserved (no autoplay/CRUD)
    assert 'id="graph-svg"' in r.text and 'id="graph-context-filter"' in r.text
    assert "Entität erstellen" not in r.text


@pytest.mark.asyncio
async def test_graph_js_consumes_the_moved_endpoint(client_factory, seed_user, mint_session):
    """The sidebar "Was sich bewegt hat" is wired to /api/graph/moved (Graph v3,
    a47; before: the history column on /api/graph/events)."""
    from ocellio.web.templates import ASSET_V
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as c:
        js = await c.get(f"/assets/{ASSET_V}/graph-feed.js")   # a46 module split
    assert js.status_code == 200
    assert "/api/graph/moved" in js.text


def test_codecss_copy_btn_rules_are_scoped_to_code_blocks():
    """code.css loads after app.css on every page; an unscoped .copy-btn there
    (position:absolute + opacity:0, hover-reveal on pre blocks) silently hides
    the inline copy buttons in the /webhooks register box. All .copy-btn
    selectors in code.css must be scoped to .markdown-body pre."""
    import re
    from pathlib import Path
    css = Path("src/ocellio/web/static/code.css").read_text()
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)   # strip comments first
    for sel in re.findall(r"([^{}]+)\{", css):
        for part in sel.split(","):
            part = part.strip()
            if ".copy-btn" in part:
                assert part.startswith(".markdown-body pre"), f"unscoped: {part!r}"


def test_webhooks_copy_has_selection_fallback():
    """The register box is the one screen where losing the shown-once secret
    hurts — the copy button must not fail silently without the Clipboard API
    (mirror codecopy.js: select the text as fallback)."""
    from pathlib import Path
    js = Path("src/ocellio/web/static/webhooks.js").read_text()
    assert "selectNodeContents" in js
