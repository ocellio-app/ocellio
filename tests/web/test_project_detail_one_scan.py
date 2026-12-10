"""Project detail (a43 review): stat 2 "Connections to other projects" and
the neighboring projects come from the edge explorer, which already holds the project's
candidates (filter ``cross`` = B5 rule) — no second scan of all
active edges of the graph (``cross_project_edges`` without project predicate)
and no third ``users`` read per request.
"""
from __future__ import annotations

import re

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web import edge_data, project_page


async def _member(seed_node, seed_edge, proj, title):
    nid = await seed_node(kind="task", title=title)
    await seed_edge(nid, proj, label="part_of")
    return nid


@pytest.mark.asyncio
async def test_detail_page_counts_cross_edges_without_a_graph_scan(
        monkeypatch, client_factory, seed_user, mint_session, seed_node, seed_edge):
    p = await seed_node(kind="project", title="Alpha")
    q = await seed_node(kind="project", title="Beta")
    g = await seed_node(kind="project", title="Gamma")
    p1 = await _member(seed_node, seed_edge, p, "p1")
    p2 = await _member(seed_node, seed_edge, p, "p2")
    q1 = await _member(seed_node, seed_edge, q, "q1")
    g1 = await _member(seed_node, seed_edge, g, "g1")
    await seed_edge(g1, p1, label="mentions")             # incoming, older
    await seed_edge(p1, q1, label="mentions")
    await seed_edge(p2, q1, label="depends_on")
    await seed_edge(q1, g1, label="mentions")             # without Alpha

    async def whole_graph_scan(*_a, **_k):
        raise AssertionError("cross_project_edges auf der Projektseite")
    monkeypatch.setattr(edge_data, "cross_project_edges", whole_graph_scan)
    monkeypatch.setattr(project_page, "cross_project_edges", whole_graph_scan,
                        raising=False)
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get(f"/projects/{p}")
    assert r.status_code == 200
    stats = r.text.split('class="pd-stats"', 1)[1].split("</section>", 1)[0]
    assert re.findall(r'<span class="pd-stat-n">([^<]+)</span>', stats)[1] == "3"
    assert 'title="Beta · Gamma">Beta · Gamma</span>' in stats   # most frequent first
