"""Acceptance a43 (owner 2026-10-08), known bug: counter 2 „Verbindungen
zwischen Projekten" named the global number (e.g. 9), its target showed the
cross edges of the top project (e.g. 12). Now the sub-line names the
target and its number („davon 4 bei Alpha"), and the target's explorer says
the same number above the rows („4 neu seit dir") — counted by the same
rule (project sets, ADR N5) as its filter „Zwischen Projekten"."""
from __future__ import annotations

import html
import re
from datetime import datetime, timedelta, timezone

import pytest

from ocellio.web.project_sets import ProjectMembership
from ocellio.web.pulse_side import counters, cross_top

UTC = timezone.utc
NOW = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
START = NOW - timedelta(days=2)


def _news(**kw) -> dict:
    base = {"since": START, "entities": 0, "entity_projects": 0, "cross_edges": 0,
            "cross_pairs": [], "commits": 0, "commit_top": None, "per_project": {}}
    base.update(kw)
    return base


def _edge(i: int, src: str, dst: str, *, days_ago: float = 0.1) -> dict:
    return {"id": f"e{i}", "created_at": NOW - timedelta(days=days_ago),
            "src": {"id": src, "project_id": None}, "dst": {"id": dst, "project_id": None}}


def _membership() -> ProjectMembership:
    # Sub-project S counts one level up to A (s1 lies in {S, A}).
    sets = {"a1": frozenset({"A"}), "a2": frozenset({"A"}), "s1": frozenset({"S", "A"}),
            "b1": frozenset({"B"}), "c1": frozenset({"C"}), "d1": frozenset({"D"})}
    return ProjectMembership(primary={}, sets=sets,
                             titles={"A": "Alpha", "S": "Sub", "B": "Beta",
                                     "C": "Gamma", "D": "Delta"})


def test_cross_top_counts_by_project_sets_like_the_explorer():
    rows = [_edge(0, "a1", "b1"), _edge(1, "s1", "c1"), _edge(2, "a2", "c1"),
            _edge(3, "b1", "d1"), _edge(4, "a1", "d1", days_ago=5)]   # before the window
    top = cross_top(rows, start=START, proj_of=_membership())
    # A hangs (via sub-project S) on three new edges, C on two.
    assert top == {"id": "A", "title": "Alpha", "n": 3}
    assert cross_top([], start=START, proj_of=_membership()) is None


def test_cross_top_ties_are_deterministic():
    rows = [_edge(0, "b1", "c1"), _edge(1, "c1", "b1")]
    first = cross_top(rows, start=START, proj_of=_membership())
    assert first == {"id": "B", "title": "Beta", "n": 2}


@pytest.mark.german_ui
def test_sub_line_names_the_target_and_its_number():
    c = {x["key"]: x for x in counters(_news(cross_edges=4), proposals=None,
                                       cross_top={"id": "A", "title": "Alpha", "n": 3})}
    assert c["cross"]["n"] == 4
    assert c["cross"]["sub"] == "davon 3 bei Alpha"
    assert c["cross"]["href"] == "/projects/A?kanten=cross#kanten"


@pytest.mark.german_ui
def test_sub_line_when_every_new_edge_touches_the_target():
    c = {x["key"]: x for x in counters(_news(cross_edges=2), proposals=None,
                                       cross_top={"id": "A", "title": "Alpha", "n": 2})}
    assert c["cross"]["sub"] == "alle bei Alpha"


def _text(fragment: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", fragment))).strip()


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_counter_number_reappears_on_the_target_page(
        client_factory, seed_user, mint_session, seed_node, seed_edge, pool):
    alpha = await seed_node(kind="project", title="Alpha")
    beta = await seed_node(kind="project", title="Beta")
    gamma = await seed_node(kind="project", title="Gamma")
    delta = await seed_node(kind="project", title="Delta")
    a1 = await seed_node(kind="document", title="Alpha eins")
    a2 = await seed_node(kind="document", title="Alpha zwei")
    b1 = await seed_node(kind="document", title="Beta eins")
    c1 = await seed_node(kind="document", title="Gamma eins")
    d1 = await seed_node(kind="document", title="Delta eins")
    for doc, proj in ((a1, alpha), (a2, alpha), (b1, beta), (c1, gamma), (d1, delta)):
        await seed_edge(doc, proj, label="part_of")
    # New: four edges on Alpha, one between Delta and Gamma — counter 2 = 5.
    for src, dst in ((a1, b1), (a1, c1), (a2, c1), (a2, b1), (d1, c1)):
        await seed_edge(src, dst, label="mentions")
    # Two old cross edges on Alpha: the explorer counts them in the filter,
    # they are not new.
    old = [await seed_edge(a, d1, label="mentions") for a in (a1, a2)]
    async with pool.acquire() as conn:
        await conn.execute("UPDATE edges SET created_at = now() - interval '20 days' "
                           "WHERE id = ANY($1::uuid[])", old)
    async with client_factory(
            cookies={"ocellio_session": await mint_session(await seed_user())}) as c:
        r = await c.get("/pulse")
        card = re.search(r'<a class="ctr ctr-linked[^"]*" href="([^"]+)">(.*?)</a>',
                         r.text, re.S)
        assert card, "counter 2 is a link"
        target, body = card.group(1), card.group(2)
        assert target == f"/projects/{alpha}?kanten=cross#kanten"
        assert _text(re.search(r'class="ctr-n">([^<]+)<', body).group(1)) == "5"
        assert _text(re.search(r'class="ctr-sub"[^>]*>(.*?)</span>', body, re.S)
                     .group(1)) == "davon 4 bei Alpha"
        page = await c.get(target.split("#", 1)[0])
    assert page.status_code == 200
    caption = re.search(r'<p class="kx-caption"[^>]*>(.*?)</p>', page.text, re.S)
    assert caption, "the explorer names its numbers above the rows"
    assert _text(caption.group(1)) == "6 Kanten zwischen Projekten · 4 neu seit dir"
    rows = page.text.split('id="kanten"', 1)[1]
    assert rows.count('<details class="kx-row') == 6
    assert rows.count('class="new-dot" title=') == 4
