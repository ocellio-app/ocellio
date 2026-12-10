"""Graph tab desktop only (spec §4.1, ADR G5, a47): fourth tab "⤳ Graph" in
the top nav, active on /graph (own _active_nav value instead of "wissen");
the bottom nav (mobile) stays at three tabs + account, without graph."""
from __future__ import annotations

import re

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web.templates import _active_nav


def test_graph_has_its_own_nav_value():
    assert _active_nav("/graph") == "graph"
    assert _active_nav("/entities") == "wissen"


def _block(html: str, cls: str) -> str:
    m = re.search(rf'<(div|nav) class="{cls}">(.*?)</(div|nav)>', html, re.S)
    assert m, cls
    return m.group(2)


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "active"), [("/graph", "/graph"), ("/pulse", "/pulse")])
async def test_graph_tab_only_in_the_top_nav(client_factory, seed_user, mint_session,
                                             path, active):
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user())}) as c:
        html = (await c.get(path)).text
    top, bottom = _block(html, "topnav-tabs"), _block(html, "bottomnav")
    assert re.findall(r'href="(/[a-z]+)"', top) == ["/pulse", "/entities", "/projects", "/graph"]
    assert '<span class="tab-ico tab-ico-lg">⤳</span><span>Graph</span>' in top
    assert re.findall(r'class="nav-tab is-active" href="(/[a-z]+)"', top) == [active]
    # mobile: three tabs + account, no graph (the ego graph stays on the pages)
    assert re.findall(r'href="(/[a-z]+)"', bottom) == ["/pulse", "/entities", "/projects"]
    assert "/graph" not in bottom and "bn-konto" in bottom
