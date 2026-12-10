"""a44 after acceptance (ADR 06ac77fd, known defect "doubled kind badge"):
the round kind badge has one source — ``.kb`` from explorer.css (a43, 75 %
kind colour + black, white initial). entity.css carried a second variant
with ``.kbadge.kb-round`` (82 % in oklab), so the entity page looked slightly
different from the project page and edge explorer. explorer.css is in
APP_SHEETS and thus loads on every page (``app_sheet_links``)."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import ocellio.web
from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web import kind_palette
from ocellio.web.templates import APP_SHEETS

_WEB = Path(ocellio.web.__file__).parent


def test_explorer_sheet_with_kb_loads_on_every_page():
    assert "explorer.css" in APP_SHEETS
    assert re.search(r"^\.kb \{", (_WEB / "static" / "explorer.css").read_text(), re.M)


def test_no_second_round_badge_anywhere():
    for path in [*(_WEB / "static").glob("*.css"), *(_WEB / "static").glob("*.js"),
                 *(_WEB / "templates").glob("*.html")]:
        text = path.read_text(encoding="utf-8")
        assert "kb-round" not in text, path.name
        assert "kind-pill-ini" not in text, path.name
        # a43 re-rounded the tinted .kbadge of the ego info row via CSS; since
        # ego.js sets .kb there, that would be a second, dead variant.
        assert ".ego-info .kbadge" not in text, path.name


@pytest.mark.asyncio
async def test_entity_page_uses_kb_for_rows_and_the_kind_pill(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    a = await seed_node(kind="decision", title="Badge A")
    b = await seed_node(kind="task", title="Badge B")
    await seed_edge(a, b, label="depends_on")
    async with client_factory({COOKIE_NAME: await mint_session(await seed_user())}) as c:
        html = (await c.get(f"/entities/{a}")).text
    assert "/explorer.css" in html
    assert re.search(r'<a class="conn-link" href="/entities/[^"]+">\s*'
                     r'<span class="kb k-task" aria-hidden="true">K</span>', html)
    # The kind pill carries the same badge as an initial circle, the name beside it.
    assert re.search(r'<span class="kbadge kind-pill k-decision">\s*'
                     r'<span class="kb k-decision" aria-hidden="true">D</span>\s*'
                     r'<span class="kind-pill-t">decision</span>', html)


def test_ego_info_uses_kb_and_knows_commits():
    """The info row below the ego graph used the tinted square .kbadge
    (project dark 2.6:1); it now carries the same round .kb as decoration.
    Commits there and in the graph fell back to grey "C" — the palette now knows them
    with the initial "H" like kind_palette.py and the connection rows."""
    js = (_WEB / "static" / "ego.js").read_text(encoding="utf-8")
    assert 'badge.className = "kb " + kindClass(n.kind)' in js
    assert 'badge.setAttribute("aria-hidden", "true")' in js
    # Since a46 (F064) ego.js reads kinds and initials from data-ego-kinds
    # (kind_palette.ego_initials) instead of its own palette.
    assert 'data-ego-kinds' in js
    assert kind_palette.ego_initials()["commit"] == "H"
