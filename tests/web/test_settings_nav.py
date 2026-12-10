"""Settings sidebar "You" / "Workspace" (owner 2026-12-08, decision 06b17bf7,
task 06ad32b9): the groups, their active state, the frame on the existing
admin pages and the two Workspace overviews (integrations, logs)."""
import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web.settings_nav import settings_nav


def _hrefs(groups):
    return [[i.href for i in g.items] for g in groups]


def _active(groups):
    return [i.href for g in groups for i in g.items if i.active]


def test_members_see_only_their_own_group():
    groups = settings_nav("/settings/profile", is_admin=False)
    assert [g.label for g in groups] == ["You", None]
    assert _hrefs(groups) == [["/settings", "/settings/profile", "/settings/sign-in",
                               "/settings/agents", "/settings/prompts", "/shares"],
                              ["/settings/about"]]


def test_admins_also_see_the_workspace_group():
    groups = settings_nav("/settings", is_admin=True)
    assert [g.label for g in groups] == ["You", "Workspace", None]
    assert _hrefs(groups)[1] == ["/users", "/settings/integrations", "/settings/logs"]
    assert _hrefs(groups)[2] == ["/settings/about"]


@pytest.mark.parametrize("path,active", [
    ("/settings", ["/settings"]),                 # the overview only on itself
    ("/settings/agents", ["/settings/agents"]),
    ("/settings/connect", ["/settings/agents"]),
    ("/users/abc", ["/users"]),
    ("/webhooks", ["/settings/integrations"]),    # behind the integrations overview
    ("/integrations/github", ["/settings/integrations"]),
    ("/audit/auth", ["/settings/logs"]),
    ("/settings/about", ["/settings/about"]),
    ("/projects", []),
])
def test_exactly_one_entry_marks_the_current_page(path, active):
    assert _active(settings_nav(path, is_admin=True)) == active


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/settings/integrations", "/settings/logs"])
async def test_workspace_overviews_are_admin_only(
        client_factory, seed_user, mint_session, path):
    member = await mint_session(await seed_user(is_admin=False))
    async with client_factory({COOKIE_NAME: member}) as c:
        r = await c.get(path)
    assert r.status_code == 403 and "Admins only." in r.text
    async with client_factory() as c:
        anon = await c.get(path)
    assert anon.status_code in (302, 303) and "/login" in anon.headers["location"]


@pytest.mark.asyncio
async def test_integrations_overview_shows_state_and_links(
        client_factory, seed_user, mint_session):
    admin = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: admin}) as c:
        r = await c.get("/settings/integrations")
    assert r.status_code == 200
    assert 'href="/integrations/github"' in r.text and 'href="/webhooks"' in r.text
    assert "Not set up" in r.text and "0 active" in r.text
    assert "Identity issuer" in r.text and ">Off<" in r.text   # no issuer settings in tests
    assert ('<a class="set-nav-item" href="/settings/integrations" aria-current="page">'
            in r.text)


@pytest.mark.asyncio
async def test_logs_overview_links_both_logs(client_factory, seed_user, mint_session):
    admin = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: admin}) as c:
        r = await c.get("/settings/logs")
    assert r.status_code == 200
    assert 'href="/audit"' in r.text and 'href="/audit/auth"' in r.text


@pytest.mark.asyncio
async def test_admin_pages_carry_the_sidebar(client_factory, seed_user, mint_session):
    """The existing admin routes keep their paths and gain the frame."""
    admin = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: admin}) as c:
        pages = {p: await c.get(p) for p in ("/users", "/audit", "/webhooks", "/shares")}
    for path, r in pages.items():
        assert r.status_code == 200, path
        assert 'class="shell set-layout"' in r.text and 'class="set-nav"' in r.text, path


@pytest.mark.asyncio
@pytest.mark.parametrize("path,names", [
    ("/audit", ('aria-label="Event"', 'aria-label="Since"', 'aria-label="Until"')),
    ("/audit/auth", ('aria-label="Event"', 'aria-label="Outcome"')),
])
async def test_log_filters_have_accessible_names(
        client_factory, seed_user, mint_session, path, names):
    """axe "label"/"select-name": the filter fields carry a name."""
    admin = await mint_session(await seed_user(is_admin=True))
    async with client_factory({COOKIE_NAME: admin}) as c:
        r = await c.get(path)
    assert r.status_code == 200
    assert all(n in r.text for n in names), path


# ---- CSS (tied to ASSET_V, see test_asset_version.py) ---------------------

def _css(name: str) -> str:
    from pathlib import Path
    return (Path(__file__).resolve().parents[2] / "src" / "ocellio" / "web" / "static"
            / name).read_text()


def test_orange_is_gone():
    """Owner 2026-12-08: "Der Orange Akzent past leider noch nicht wie erwartet.
    gern wieder rausnehmen." Primary action and focus use the brand purple."""
    sheets = "".join(_css(n) for n in ("tokens.css", "app.css", "auth.css",
                                       "components.css", "pulse.css", "layout.css"))
    assert "--action" not in sheets
    assert "--focus: var(--accent);" in _css("tokens.css")


def test_sidebar_groups_have_a_visible_divider():
    """Owner 2026-12-08: the "Workspace" divider was not recognisable."""
    assert ".set-nav-group + .set-nav-group { padding-top: var(--sp-4); border-top: 1px solid var(--line); }" in _css("components.css")


def test_one_table_component():
    """Cells stay on one line; only the title column and .wrap cells break."""
    css = _css("settings.css")
    assert "table.entities td, table.shares td { white-space: nowrap; vertical-align: middle; }" in css
    assert "td code, td button, td .btn, td .badge-current, td .kind, td .tag { white-space: nowrap; }" in css


def test_no_project_coloured_left_frames():
    """Owner 2026-12-08 chose C: no project-coloured frame on list cards; the
    project colour stays in the graph and the Pulse tiles only."""
    import re
    for name in ("explorer.css", "components.css", "knowledge.css", "pulse.css"):
        assert not re.search(r"border-left[^;]*--pj-cur", _css(name)), name
