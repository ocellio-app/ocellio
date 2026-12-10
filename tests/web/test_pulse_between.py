"""Review a41 (visual): the block "Between projects" names both
projects of each cross edge as text. Two 8 px dots are not enough — with
colour collisions (colour wheel 5, ADR N2) a cross edge would look like an edge
within one project. Line 1 "{src} RELATION {dst}", line 2
"{project A} ⇄ {project B} · {rel}" (like the subline of counter 2)."""
from __future__ import annotations

import re

import pytest


@pytest.mark.asyncio
async def test_between_rows_name_both_projects(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    a = await seed_node(kind="project", title="Ost")
    b = await seed_node(kind="project", title="West")
    da = await seed_node(kind="document", title="Brücke Ost")
    db = await seed_node(kind="document", title="Brücke West")
    await seed_edge(da, a, label="part_of")
    await seed_edge(db, b, label="part_of")
    await seed_event(da, event_type="node_created", actor="a1")
    await seed_edge(da, db, label="mentions")
    async with client_factory(
            cookies={"ocellio_session": await mint_session(await seed_user()), "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
    between = r.text.split("Zwischen Projekten</p>", 1)[1].split("</section>", 1)[0]
    assert f'<a href="/entities/{da}">Brücke Ost</a>' in between
    assert f'<a href="/entities/{db}">Brücke West</a>' in between
    assert re.search(r'<span class="btw-meta"[^>]*>Ost ⇄ West · [^<]+</span>', between)
