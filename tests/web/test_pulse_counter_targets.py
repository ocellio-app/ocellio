"""Counter targets of the Puls (spec §5.1 no. 2). Counter 2 „Verbindungen zwischen
Projekten" has targeted, since a43, the edge explorer of the project with the most
new cross edges, filter „Zwischen Projekten"
(``/projects/{top}?kanten=cross``); the transition rule from a41 (anchor
``#zwischen`` on the own block) is resolved. Counter 1 stays on
``/entities?seit=besuch``: the „Zuletzt geändert" browse already shows the new
entities at the top, a45 evaluates ``seit``."""
from __future__ import annotations

import pytest


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_cross_counter_opens_the_explorer_of_the_top_project(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    a = await seed_node(kind="project", title="Nord")
    b = await seed_node(kind="project", title="Sued")
    da = await seed_node(kind="document", title="Steg Nord")
    da2 = await seed_node(kind="document", title="Brücke Nord")
    db = await seed_node(kind="document", title="Steg Sued")
    for doc, proj in ((da, a), (da2, a), (db, b)):
        await seed_edge(doc, proj, label="part_of")
    await seed_event(da, event_type="node_created", actor="a1")
    await seed_edge(da, db, label="mentions")
    await seed_edge(da2, db, label="mentions")
    async with client_factory(
            cookies={"ocellio_session": await mint_session(await seed_user())}) as c:
        r = await c.get("/pulse")
        counters = r.text.split('class="pv-counters"', 1)[1].split("</section>", 1)[0]
        # Both edges hang on Sued (tie with Nord: seen first, the
        # list is newest first) — the target is exactly one project explorer.
        target = counters.split('<a class="ctr ctr-linked" href="', 1)[1].split('"', 1)[0]
        assert target in (f"/projects/{a}?kanten=cross#kanten",
                          f"/projects/{b}?kanten=cross#kanten")
        assert "#zwischen" not in r.text and 'id="zwischen"' not in r.text
        assert 'href="/entities?seit=besuch"' in counters
        explorer = await c.get(target.split("#", 1)[0])
    assert explorer.status_code == 200
    rows = explorer.text.split('id="kanten"', 1)[1]
    assert rows.count('<details class="kx-row') == 2
    assert 'aria-current="true">Zwischen Projekten</a>' in rows
