"""Review a41 (visual): empty state with an active filter. If the chosen
project has activity, but none matching the type/actor filter, the history reported
"Keine Aktivität in den letzten 14 Tagen." — while the tile above showed +1.
Now it names the filter and offers "Filter zurücksetzen"."""
from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_empty_feed_names_the_filter_and_offers_a_reset(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    proj = await seed_node(kind="project", title="Filterleer")
    doc = await seed_node(kind="document", title="Nur angelegt")
    await seed_edge(doc, proj, label="part_of")
    await seed_event(doc, event_type="node_created", actor="a1")
    async with client_factory(
            cookies={"ocellio_session": await mint_session(await seed_user()), "ocellio_lang": "de"}) as c:
        typed = await c.get(f"/pulse?projekt={proj}&typ=linked")
        actor = await c.get(f"/pulse?projekt={proj}&akteur=niemand&alle=1")
    feed = typed.text.split('id="verlauf"', 1)[1]
    assert "Keine Aktivität in den letzten 14 Tagen" not in feed
    assert "Keine Ereignisse für Typ „Verknüpft“ in diesem Verlauf" in feed
    assert f'<a href="/pulse?projekt={proj}#verlauf">Filter zurücksetzen</a>' in feed
    feed = actor.text.split('id="verlauf"', 1)[1]
    assert "Keine Ereignisse für Akteur „niemand“ in diesem Verlauf" in feed
    assert f'<a href="/pulse?projekt={proj}&amp;alle=1#verlauf">Filter zurücksetzen</a>' in feed
