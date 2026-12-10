"""Acceptance a43, question 9 (owner 2026-10-08): a feed row said
„aktualisierte 5 Entitäten +4", but expanded it held only three entries —
one entity had been changed several times. If the same entity occurs several times
in a group, the row now names the distinct entities and the
changes: „aktualisierte 3 Entitäten · 5 Änderungen — Titel +2". Without
repeated mentions the text stays as before. Shared group texts: Puls
feed, project history, „Was zuletzt" of the tile and of the project list. The
badge semantics (number of feed rows) stay unchanged.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest

from ocellio.web.pulse_data import condense, group_rest, group_verb

T0 = datetime(2026, 9, 29, 10, 0, tzinfo=timezone.utc)


def _ev(target: str, n: int, *, event_type: str = "node_updated") -> dict:
    return {"event_type": event_type, "target_id": target, "title": f"Titel {target}",
            "kind": "concept", "actor": "a1", "actor_label": "Alex",
            "created_at": T0 - timedelta(minutes=n), "project_id": "p", "source": "agent"}


def _group(events: list[dict]) -> dict:
    groups = condense(events)
    assert len(groups) == 1
    return groups[0]


@pytest.mark.german_ui
def test_repeated_entity_names_entities_and_changes():
    g = _group([_ev(t, i) for i, t in enumerate("aabcc")])
    assert (g["count"], g["distinct"]) == (5, 3)
    assert group_verb(g) == "aktualisierte 3 Entitäten · 5 Änderungen"
    assert group_rest(g) == 2


@pytest.mark.german_ui
def test_one_entity_changed_twice():
    g = _group([_ev("a", 0), _ev("a", 1)])
    assert group_verb(g) == "aktualisierte 1 Entität · 2 Änderungen"
    assert group_rest(g) == 0


@pytest.mark.german_ui
def test_without_repeats_the_text_stays():
    g = _group([_ev(t, i) for i, t in enumerate("abc")])
    assert group_verb(g) == "aktualisierte 3 Entitäten"
    assert group_rest(g) == 2
    assert group_verb(_group([_ev("a", 0)])) == "aktualisierte 1 Entität"


@pytest.mark.german_ui
def test_distinct_counts_beyond_the_item_cap():
    """condense keeps at most eight entries — the number still counts all of them."""
    g = _group([_ev(f"e{i % 10}", i) for i in range(20)])
    assert len(g["items"]) == 8
    assert group_verb(g) == "aktualisierte 10 Entitäten · 20 Änderungen"


@pytest.mark.german_ui
def test_pushes_and_links_keep_counting_events():
    push = [_ev("row-1", i, event_type="push_received") for i in range(3)]
    assert group_verb(_group(push)) == "pushte 3 Commits"
    links = [_ev("edge-1", 0, event_type="edge_created"),
             _ev("edge-1", 1, event_type="edge_invalidated")]
    assert group_verb(_group(links)) == "änderte 2 Verknüpfungen"


async def _scene(seed_node, seed_edge, seed_event) -> str:
    proj = await seed_node(kind="project", title="Alpha")
    docs = [await seed_node(kind="document", title=f"Doku {c}") for c in "ABC"]
    for d in docs:
        await seed_edge(d, proj, label="part_of")
    for i, d in enumerate([docs[0], docs[0], docs[1], docs[2], docs[2]]):
        await seed_event(d, event_type="node_updated", actor="a1",
                         created_at=datetime.now(timezone.utc) - timedelta(minutes=i))
    return proj


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_pulse_feed_project_history_tile_and_list_share_the_text(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    proj = await _scene(seed_node, seed_edge, seed_event)
    uid = await seed_user()
    async with client_factory(cookies={"ocellio_session": await mint_session(uid)}) as c:
        pulse = (await c.get("/pulse")).text
        detail = (await c.get(f"/projects/{proj}")).text
        listing = (await c.get("/projects")).text
    verb = "aktualisierte 3 Entitäten · 5 Änderungen"
    feed = pulse.split('id="verlauf"', 1)[1]
    assert re.search(rf"<b>a1</b> {verb}<span class=\"fx-dash\">.*?"
                     r'<span class="fx-more"> \+2</span>', feed, re.S)
    assert re.search(rf'<span class="tile-last-t">a1 {verb}</span>', pulse)
    assert re.search(rf"<b>a1</b> {verb} — <span class=\"fc-first\">[^<]+</span>"
                     r'<span class="fc-more"> \+2</span>', detail)
    row = listing.split(f'href="/projects/{proj}"', 1)[1].split("</a>", 1)[0]
    assert re.search(rf'"pl-last-t">a1 {verb} — Doku [ABC] \+2</span>', row)
    # Badge semantics unchanged: one feed row, „+1 neu".
    assert "+1 neu</span>" in row
