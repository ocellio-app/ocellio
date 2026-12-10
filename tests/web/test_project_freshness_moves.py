"""Freshness dot (a43 review, visual): it follows the last movement, not
only ``updated_at`` of the members — an edge change does not set updated_at,
"Was zuletzt" then said "vor 2 Std" next to the dot "< 14 d".
Last movement = the younger of last_change and the last feed event, on
the list as on the project page.
"""
from __future__ import annotations

import re
from datetime import timedelta

import pytest

from ocellio.auth.sessions import COOKIE_NAME


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_edge_change_two_hours_ago_makes_the_project_fresh(
        pool, client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    p = await seed_node(kind="project", title="Hybrid-Suche")
    doc = await seed_node(kind="document", title="Ranking")
    other = await seed_node(kind="note", title="Notiz")
    await seed_edge(doc, p, label="part_of")
    edge = await seed_edge(doc, other, label="mentions")
    async with pool.acquire() as conn:
        now = await conn.fetchval("SELECT now()")
        await conn.execute("UPDATE nodes SET updated_at = $1 WHERE id = ANY($2::uuid[])",
                           now - timedelta(days=5), [p, doc, other])
    await seed_event(edge, target="edge", event_type="edge_created", actor="a1",
                     created_at=now - timedelta(hours=2))
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as c:
        listing = (await c.get("/projects")).text
        detail = (await c.get(f"/projects/{p}")).text
    row = listing.split(f'href="/projects/{p}"', 1)[1].split("</a>", 1)[0]
    assert "· vor 2 Std" in row
    assert re.search(r'class="px-fresh dot-(\w+)"', row).group(1) == "fresh"
    head = detail.split('<header class="px-head pd-head">', 1)[1].split("</header>", 1)[0]
    assert re.search(r'class="px-fresh dot-(\w+)"', head).group(1) == "fresh"
