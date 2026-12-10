"""Acceptance a43, question 7 (owner decision 2026-10-08): the link under the Pulse tiles
reads "+n more" instead of "+n quiet" — it counts all active projects without a
tile, also those with movement beyond the eight tiles (otherwise "quiet"
would be wrong)."""
from __future__ import annotations

import re

import pytest


async def _project(seed_node, seed_edge, seed_event, title: str, n: int) -> str:
    proj = await seed_node(kind="project", title=title)
    for i in range(n):
        doc = await seed_node(kind="document", title=f"{title} Doc {i}")
        await seed_edge(doc, proj, label="part_of")
        await seed_event(doc, event_type="node_created", actor="a1")
    return proj


@pytest.mark.asyncio
async def test_link_under_the_tiles_says_weitere(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    for i in range(10):                     # two with movement get no tile
        await _project(seed_node, seed_edge, seed_event, f"Projekt {i:02d}", 1)
    await seed_node(kind="project", title="Ganz ruhig")
    uid = await seed_user()
    async with client_factory(cookies={"ocellio_session": await mint_session(uid), "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
    link = re.search(r'<a class="tile-quiet" href="/projects">(.*?)</a>', r.text, re.S)
    assert link is not None
    assert re.sub(r"<[^>]+>", "", link.group(1)).split() == ["+3", "weitere", "→", "Projekte"]
    assert "ruhige" not in link.group(1)
