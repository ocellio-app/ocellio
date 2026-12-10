"""Settings → Agent prompts (owner 2026-12-08: "im Menü / Settings bitte einen
bereich mit einem einfachen überblick der prompts so wie du sie hier auch
dargestellt hast" and "Den Agent-Prompt bzw die seite gern auch prominent
verbinden, so das es wie in der einrichtung schnell gesehen wird")."""
import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web.agent_prompts import agent_prompts
from ocellio.web.settings_nav import settings_nav


def test_four_prompts_with_the_core_tools():
    prompts = agent_prompts()
    assert [p.slug for p in prompts] == ["core", "project", "coding", "brain"]
    core = prompts[0].text
    for tool in ("context_load", "search_entities", "save_entity", "update_entity",
                 "get_related", "archive_entity", "load_skill", "list_skills"):
        assert tool in core, tool
    assert all(p.lines > 5 for p in prompts)


def test_sidebar_lists_agent_prompts_for_everyone():
    for is_admin in (False, True):
        you = settings_nav("/settings/prompts", is_admin=is_admin)[0]
        hrefs = [i.href for i in you.items]
        assert hrefs.index("/settings/prompts") == hrefs.index("/settings/agents") + 1
        assert [i.href for i in you.items if i.active] == ["/settings/prompts"]


@pytest.mark.asyncio
async def test_page_shows_overview_and_each_prompt(client_factory, seed_user, mint_session):
    tok = await mint_session(await seed_user(is_admin=False))
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/settings/prompts")
    assert r.status_code == 200
    assert "<h1>Agent prompts</h1>" in r.text
    for p in agent_prompts():
        assert f'href="#{p.slug}"' in r.text and f'id="{p.slug}"' in r.text
    assert "# ocellio: your second brain, knowledge graph and project tracker" in r.text
    assert "codecopy.js" in r.text and 'class="markdown-body"' in r.text


@pytest.mark.asyncio
async def test_prompts_page_needs_a_session(client_factory):
    async with client_factory() as c:
        r = await c.get("/settings/prompts")
    assert r.status_code in (302, 303) and "/login" in r.headers["location"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/settings", "/settings/agents"])
async def test_callout_points_to_the_prompts(client_factory, seed_user, mint_session, path):
    tok = await mint_session(await seed_user(is_admin=False))
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(path)
    assert r.status_code == 200
    assert 'class="set-callout"' in r.text and 'href="/settings/prompts"' in r.text
