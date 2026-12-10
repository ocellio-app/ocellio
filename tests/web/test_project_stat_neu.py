"""Stat card "New since you" of the project page (a43 review): number and sub-line
come from ONE source — the project's visible feed rows since the
marker (ADR addendum 06abbdf3 no. 4, like the tile badge and "+n new" of the
list). Before, the sub-line came from the explorer filter "New since you", which
also counts incoming edges and the edges of the sub-projects: the page then showed
"0" next to "1 new edge". Review RC: the incoming edge does not count
towards it, but appears as "+1 connection from outside" in the sub-line — the
explorer filter "New since you" does show it; the sub-line names the
events behind the rows ("from …").
"""
from __future__ import annotations

import re
from uuid import UUID

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.core.edges import create_edge
from ocellio.domain.events import CreateEdge


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin German wording (task 06b09311); English is covered by the catalog."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)



async def _link(pool, src: str, dst: str, label: str = "mentions") -> None:
    await create_edge(pool, CreateEdge(src_id=UUID(src), dst_id=UUID(dst), label=label,
                                       context="dev"), "laptop", "agent")


async def _pages(client_factory, seed_user, mint_session, *project_ids):
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": "de"}) as c:
        details = {p: (await c.get(f"/projects/{p}")).text for p in project_ids}
        listing = (await c.get("/projects")).text
    return details, listing


def _stat_new(html: str) -> tuple[str, str]:
    """(number, sub-line) of the first stat card; a second sub-line
    (edges from outside) is appended with " | "."""
    stats = html.split('class="pd-stats"', 1)[1].split("</section>", 1)[0]
    # With a number the card is a link (sign-off a43, question 2), with 0 a div.
    card = re.split(r'<(?:a|div) class="pd-stat ', stats, maxsplit=2)[1]
    n = re.search(r'<span class="pd-stat-n">([^<]+)</span>', card).group(1)
    subs = re.findall(r'<span class="pd-stat-sub" title="([^"]*)"', card)
    return n, " | ".join(subs)


def _list_badge(listing: str, project_id: str) -> str:
    row = listing.split(f'href="/projects/{project_id}"', 1)[1].split("</a>", 1)[0]
    m = re.search(r'<span class="px-new"[^>]*>\+(\d+) neu</span>', row)
    return m.group(1) if m else "0"


def _consistent(n: str, sub: str) -> bool:
    if n == "0":
        return sub.split(" | ")[0] in ("nichts Neues", "keine eigene Bewegung")
    parts = [int(m) for m in re.findall(r"(\d+) (?:neuen Kanten?|Entitäten|Entität)", sub)]
    return sub.startswith("aus ") and len(parts) == 2


@pytest.mark.asyncio
async def test_incoming_cross_edge_counts_where_its_feed_row_is(
        pool, client_factory, seed_user, mint_session, seed_node, seed_edge):
    p = await seed_node(kind="project", title="Alpha")
    q = await seed_node(kind="project", title="Beta")
    p1 = await seed_node(kind="task", title="p1")
    q1 = await seed_node(kind="task", title="q1")
    await seed_edge(p1, p, label="part_of")
    await seed_edge(q1, q, label="part_of")
    await _link(pool, q1, p1)                       # incoming for Alpha
    details, listing = await _pages(client_factory, seed_user, mint_session, p, q)
    n_p, sub_p = _stat_new(details[p])
    assert _consistent(n_p, sub_p), (n_p, sub_p)
    assert (n_p, sub_p) == ("0", "keine eigene Bewegung | +1 Verbindung von außen")
    assert _stat_new(details[q]) == ("1", "aus 1 neuen Kante · 0 Entitäten")
    # Empty history for Alpha: the hint names the edge and leads into the explorer.
    assert ("Keine eigene Aktivität in den letzten 14 Tagen — 1 neue Verbindung von außen, "
            f'siehe <a href="/projects/{p}#kanten">Kanten-Explorer</a>.') in details[p]
    assert "Keine eigene Aktivität" not in details[q]
    for pid in (p, q):                               # list and card: one number
        assert _list_badge(listing, pid) == _stat_new(details[pid])[0], pid


@pytest.mark.asyncio
async def test_sub_project_activity_never_contradicts_the_parent_card(
        pool, client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    parent = await seed_node(kind="project", title="Eltern")
    sub = await seed_node(kind="project", title="Eltern · Teil")
    await seed_edge(sub, parent, label="part_of")
    s1 = await seed_node(kind="task", title="s1")
    await seed_edge(s1, sub, label="part_of")
    other = await seed_node(kind="note", title="lose")
    await seed_event(s1, event_type="node_created", actor="a1")
    await _link(pool, s1, other)
    details, listing = await _pages(client_factory, seed_user, mint_session, parent, sub)
    for pid in (parent, sub):
        n, text = _stat_new(details[pid])
        assert _consistent(n, text), (pid, n, text)
        assert _list_badge(listing, pid) == n, pid
    assert _stat_new(details[sub]) == ("2", "aus 1 neuen Kante · 1 Entität")
