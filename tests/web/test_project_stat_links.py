"""Acceptance a43, question 2 (owner 2026-10-08): the four metric cards of the
project page are links like the counters in the pulse — "Neu seit dir" to "Verlauf
dieses Projekts" of the same page (addendum 06ac8ffb, 2026-10-09: there
exactly the counted rows carry the new dot; the explorer filter "Neu seit dir"
lists edges only), "Verbindungen zu anderen Projekten" to "Zwischen
Projekten", "Blockiert" to the board, "Entscheidungen" to triage, filtered
to the project. The whole card is the link; a card with 0 stays without a
link (rule of the pulse counters, spec §5.1 no. 2).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.core.nodes import create_node
from ocellio.curator import proposals as P
from ocellio.domain.events import CreateNode
from ocellio.web.project_page import stat_cards


def _cards(**kw):
    base = {"new_rows": 0, "new_edges": 0, "new_entities": 0, "cross_n": 0,
            "neighbours": [], "blocked": 0, "proposals": None, "project_id": "p-1"}
    return {c["key"]: c for c in stat_cards(**{**base, **kw})}


def test_cards_with_numbers_link_their_targets():
    cards = _cards(new_rows=3, new_edges=2, new_entities=1, cross_n=4,
                   neighbours=["Beta"], blocked=2, proposals=5)
    assert cards["neu"]["href"] == "#verlauf"
    assert cards["cross"]["href"] == "/projects/p-1?kanten=cross#kanten"
    assert cards["blocked"]["href"] == "/projects/p-1/board"
    assert cards["decisions"]["href"] == "/proposals?projekt=p-1"


def test_zero_cards_stay_without_link():
    cards = _cards(proposals=0)
    assert [c["href"] for c in cards.values()] == [None, None, None, None]


async def _page(pool, client_factory, seed_user, mint_session, seed_node, seed_edge,
                seed_event, *, is_admin):
    proj = await seed_node(kind="project", title="Alpha")
    beta = await seed_node(kind="project", title="Beta")
    a1 = await seed_node(kind="document", title="A-Doku")
    b1 = await seed_node(kind="document", title="B-Doku")
    await seed_edge(a1, proj, label="part_of")
    await seed_edge(b1, beta, label="part_of")
    await seed_edge(a1, b1, label="mentions")
    await seed_event(a1, event_type="node_created", actor="a1")
    task = await seed_node(kind="task", title="Wartet")
    await seed_edge(task, proj, label="part_of")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET properties = '{\"status\": \"blocked\"}'::jsonb "
                           "WHERE id = $1::uuid", task)
    x = await create_node(pool, CreateNode(title="A-Doku Kopie", context="dev"), actor="t")
    await P.create_proposal(pool, action_type="merge",
                            payload={"into_id": a1, "from_id": str(x["id"])},
                            confidence=0.9, proposed_by="consolidation",
                            target_refs=[a1, str(x["id"])], context="dev", rationale="dup")
    tok = await mint_session(await seed_user(is_admin=is_admin))
    async with client_factory({COOKIE_NAME: tok}) as c:
        return proj, await c.get(f"/projects/{proj}")


def _card_tags(html: str) -> dict[str, str]:
    """Label → opening tag of the card."""
    out = {}
    for m in re.finditer(r'(<(?:a|div) class="pd-stat [^"]*"[^>]*>)\s*<span class="pd-stat-n">'
                         r'[^<]*</span>\s*<span class="pd-stat-label">([^<]+)</span>', html):
        out[m.group(2)] = m.group(1)
    return out


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_page_renders_whole_cards_as_links(
        pool, client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    proj, r = await _page(pool, client_factory, seed_user, mint_session, seed_node,
                          seed_edge, seed_event, is_admin=True)
    tags = _card_tags(r.text)
    assert tags["Neu seit dir"].startswith('<a class="pd-stat pd-accent" href="#verlauf"')
    assert '<section class="pd-feed-sec" id="verlauf"' in r.text
    assert f'href="/projects/{proj}?kanten=cross#kanten"' in tags[
        "Verbindungen zu anderen Projekten"]
    assert f'href="/projects/{proj}/board"' in tags["Blockiert"]
    assert f'href="/proposals?projekt={proj}"' in tags["Entscheidungen"]
    assert " style=" not in r.text


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_page_without_admin_has_three_linked_cards(
        pool, client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    _proj, r = await _page(pool, client_factory, seed_user, mint_session, seed_node,
                           seed_edge, seed_event, is_admin=False)
    tags = _card_tags(r.text)
    assert set(tags) == {"Neu seit dir", "Verbindungen zu anderen Projekten", "Blockiert"}
    assert all(t.startswith("<a ") for t in tags.values())


@pytest.mark.asyncio
async def test_new_card_counts_exactly_the_dotted_rows_of_its_verlauf(
        client_factory, pool, mint_session, seed_user, seed_node, seed_edge, seed_event):
    """Addendum 06ac8ffb as page contract (review a43): "Neu seit dir" jumps
    to #verlauf. The number (fresh_own → condense) and the new dots there
    (compact_feed → decorate) are computed on separate paths — the same marker
    holds them together. Three events of one actor after the marker (one row),
    one of a second, one of a third before it (own row without dot)."""
    now = datetime.now(timezone.utc)
    proj = await seed_node(kind="project", title="Kartenprojekt")
    docs = []
    for i in range(5):
        d = await seed_node(kind="document", title=f"Doc {i}")
        await seed_edge(d, proj, label="part_of")
        docs.append(d)
    for i, minutes in enumerate((5, 6, 7)):
        await seed_event(docs[i], event_type="node_updated", actor="a1",
                         created_at=now - timedelta(minutes=minutes))
    await seed_event(docs[3], event_type="node_created", actor="a2",
                     created_at=now - timedelta(minutes=8))
    await seed_event(docs[4], event_type="node_updated", actor="a3",
                     created_at=now - timedelta(hours=3))
    uid = await seed_user()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET pulse_seen_prev = now() - interval '1 hour', "
                           "pulse_seen_last = now() - interval '1 hour' WHERE id = $1::uuid", uid)
    async with client_factory({COOKIE_NAME: await mint_session(uid)}) as c:
        r = await c.get(f"/projects/{proj}")
    assert r.status_code == 200
    card = re.search(r'<a class="pd-stat pd-accent" href="#verlauf"[^>]*>\s*'
                     r'<span class="pd-stat-n">([^<]+)</span>', r.text)
    assert card, "die Karte verlinkt den Verlauf derselben Seite"
    verlauf = r.text.split('id="verlauf"', 1)[1].split("</section>", 1)[0]
    assert verlauf.count('class="fc-row') == 3
    assert int(card.group(1)) == verlauf.count('class="new-dot"') == 2
