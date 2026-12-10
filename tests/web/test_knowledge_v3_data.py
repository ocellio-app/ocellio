"""Knowledge v3 (a45, spec 2026-09-29 §5.2, plan B8) — data layer of the search.

``knowledge_data.search_knowledge`` counts the facets WITHIN the hits (≤ 200 from the
fusion or all matching nodes in browse), applies ``?projekt=`` as a
Python post-filter BEFORE pagination (search and browse), sorts with
``sort="datum"`` by ``updated_at`` and passes the RRF score through as a
relevance step (``rel_w``) instead of discarding it. ``since`` delivers
the view ``?seit=besuch``: only nodes created after the marker.
Secret guardrail: a secret never appears in hits and counts in no facet.
"""
from __future__ import annotations

from datetime import timedelta

from ocellio.embed.client import StubEmbedder
from ocellio.web.pulse_data import project_color_idx
from ocellio.web.knowledge_data import relevance_step, search_knowledge


async def _stamp(pool, nid, *, created=None, updated=None):
    """Set created_at/updated_at relative to now() (timedelta back)."""
    async with pool.acquire() as conn:
        if created is not None:
            await conn.execute("UPDATE nodes SET created_at = now() - $2::interval "
                               "WHERE id = $1::uuid", nid, created)
        if updated is not None:
            await conn.execute("UPDATE nodes SET updated_at = now() - $2::interval "
                               "WHERE id = $1::uuid", nid, updated)


async def _in(seed_node, seed_edge, project, **kw):
    nid = await seed_node(**kw)
    await seed_edge(nid, project, label="part_of")
    return nid


async def test_facets_count_only_the_hits(pool, seed_node, seed_edge):
    emb = StubEmbedder()
    p1 = await seed_node(kind="project", title="Nordwerk")
    p2 = await seed_node(kind="project", title="Suedwerk")
    p3 = await seed_node(kind="project", title="Ostwerk")
    await _in(seed_node, seed_edge, p1, kind="concept", title="Zephyr Studie")
    await _in(seed_node, seed_edge, p2, kind="task", title="Zephyr Aufgabe", context="ops")
    await _in(seed_node, seed_edge, p3, kind="concept", title="Ganz anderes Thema")
    # Secret in project p1 with a matching title: neither a hit nor counted.
    await _in(seed_node, seed_edge, p1, kind="secret", title="Zephyr Tresor")

    r = await search_knowledge(pool, emb, q="zephyr", kind=None, kontext=None, page=0)

    assert {h["title"] for h in r["hits"]} == {"Zephyr Studie", "Zephyr Aufgabe"}
    f = r["facets"]
    assert {k["name"]: k["n"] for k in f["kinds"]} == {"concept": 1, "task": 1}
    assert {p["title"]: p["n"] for p in f["projects"]} == {"Nordwerk": 1, "Suedwerk": 1}
    assert {c["name"]: c["n"] for c in f["contexts"]} == {"dev": 1, "ops": 1}
    nord = next(p for p in f["projects"] if p["title"] == "Nordwerk")
    assert nord["id"] == p1 and nord["pj_idx"] == project_color_idx(p1)
    assert f["orphans"] == 0


async def test_projekt_filter_reduces_total_in_search(pool, seed_node, seed_edge):
    emb = StubEmbedder()
    p1 = await seed_node(kind="project", title="Viel")
    p2 = await seed_node(kind="project", title="Wenig")
    for i in range(27):
        await _in(seed_node, seed_edge, p1, title=f"Kobaltfund {i}")
    for i in range(3):
        await _in(seed_node, seed_edge, p2, title=f"Kobaltfund Rand {i}")

    alle = await search_knowledge(pool, emb, q="kobaltfund", kind=None, kontext=None, page=0)
    assert alle["total"] == 30 and alle["pages"] == 2

    r = await search_knowledge(pool, emb, q="kobaltfund", kind=None, kontext=None, page=0,
                    projekt=p2)
    assert r["total"] == 3 and r["pages"] == 1
    assert {h["project_id"] for h in r["hits"]} == {p2}
    # The project facet counts before the project filter: you can switch.
    assert {p["title"]: p["n"] for p in r["facets"]["projects"]} == {"Viel": 27, "Wenig": 3}
    # Kind facet = current list (after the project filter).
    assert {k["name"]: k["n"] for k in r["facets"]["kinds"]} == {"concept": 3}


async def test_projekt_filter_reduces_total_in_browse(pool, seed_node, seed_edge):
    emb = StubEmbedder()
    p1 = await seed_node(kind="project", title="Browse-Projekt")
    for i in range(4):
        await _in(seed_node, seed_edge, p1, kind="task", title=f"Mitglied {i}")
    for i in range(30):
        await seed_node(kind="task", title=f"Fremd {i}")

    r = await search_knowledge(pool, emb, q=None, kind="task", kontext=None, page=0, projekt=p1)
    assert r["total"] == 4 and r["pages"] == 1
    assert {h["title"] for h in r["hits"]} == {f"Mitglied {i}" for i in range(4)}
    # A page beyond the range clamps to the last real page (after filter).
    r2 = await search_knowledge(pool, emb, q=None, kind="task", kontext=None, page=5, projekt=p1)
    assert r2["page"] == 0 and len(r2["hits"]) == 4


async def test_projekt_ohne_lists_orphans(pool, seed_node, seed_edge):
    emb = StubEmbedder()
    p1 = await seed_node(kind="project", title="Heimat")
    await _in(seed_node, seed_edge, p1, title="Kupfer mit Heimat")
    await seed_node(title="Kupfer ohne Heimat")

    r = await search_knowledge(pool, emb, q="kupfer", kind=None, kontext=None, page=0)
    assert r["facets"]["orphans"] == 1
    r = await search_knowledge(pool, emb, q="kupfer", kind=None, kontext=None, page=0, projekt="ohne")
    assert [h["title"] for h in r["hits"]] == ["Kupfer ohne Heimat"]


async def test_project_node_belongs_to_itself(pool, seed_node, seed_edge):
    """Display project like entity page and graph payload: a project node
    is its own project (otherwise it would appear under "Ohne Projekt")."""
    emb = StubEmbedder()
    p1 = await seed_node(kind="project", title="Selbstbezug Projekt")
    r = await search_knowledge(pool, emb, q="selbstbezug", kind=None, kontext=None, page=0)
    hit = next(h for h in r["hits"] if h["id"] == p1)
    assert hit["project_id"] == p1 and hit["project_title"] == "Selbstbezug Projekt"


async def test_sort_datum_orders_by_updated_at(pool, seed_node):
    emb = StubEmbedder()
    alt = await seed_node(title="Lotus Lotus Lotus Lotus", body="lotus lotus")
    neu = await seed_node(title="Lotus Randnotiz", body="x")
    mitte = await seed_node(title="Lotus Lotus Mitte", body="x")
    await _stamp(pool, alt, updated=timedelta(days=5))
    await _stamp(pool, mitte, updated=timedelta(days=2))

    rel = await search_knowledge(pool, emb, q="lotus", kind=None, kontext=None, page=0)
    assert [h["id"] for h in rel["hits"]][0] == alt         # best relevance first
    dat = await search_knowledge(pool, emb, q="lotus", kind=None, kontext=None, page=0,
                      sort="datum")
    assert [h["id"] for h in dat["hits"]] == [neu, mitte, alt]
    # The bar stays the relevance, even when sorted by date.
    by_id = {h["id"]: h["rel_w"] for h in dat["hits"]}
    assert by_id[alt] == 100


async def test_relevance_bar_is_monotone_in_score(pool, seed_node):
    emb = StubEmbedder()
    for i in range(12):
        await seed_node(title="Quarz " * (1 + i % 4) + f"Nr {i}", body="quarz " * i)
    r = await search_knowledge(pool, emb, q="quarz", kind=None, kontext=None, page=0)
    scores = [h["score"] for h in r["hits"]]
    widths = [h["rel_w"] for h in r["hits"]]
    assert scores == sorted(scores, reverse=True)
    assert widths == sorted(widths, reverse=True)       # monoton im Score
    assert widths[0] == 100
    assert all(w % 5 == 0 and 5 <= w <= 100 for w in widths)


def test_relevance_step_is_monotone_and_never_zero():
    top = 0.0328
    steps = [relevance_step(top * i / 200, top) for i in range(1, 201)]
    assert steps == sorted(steps)
    assert steps[0] == 5 and steps[-1] == 100
    assert relevance_step(0.0, top) == 0
    assert relevance_step(0.01, 0.0) == 0


async def test_browse_has_no_relevance(pool, seed_node):
    emb = StubEmbedder()
    await seed_node(title="Ohne Suche")
    r = await search_knowledge(pool, emb, q=None, kind="concept", kontext=None, page=0)
    assert r["hits"][0]["rel_w"] is None and r["hits"][0]["score"] is None


async def test_since_lists_only_entities_created_after(pool, seed_node, seed_edge):
    emb = StubEmbedder()
    p1 = await seed_node(kind="project", title="Neuland")
    await _stamp(pool, p1, created=timedelta(days=30))
    frisch = await _in(seed_node, seed_edge, p1, title="Frisch angelegt")
    alt = await _in(seed_node, seed_edge, p1, title="Alt, heute geändert")
    await _stamp(pool, alt, created=timedelta(days=10))
    commit = await _in(seed_node, seed_edge, p1, kind="commit", title="fix: neu")
    geheim = await _in(seed_node, seed_edge, p1, kind="secret", title="Neues Geheimnis")
    weg = await seed_node(title="Frisch archiviert", status="archived")
    async with pool.acquire() as conn:
        since = await conn.fetchval("SELECT now() - interval '3 days'")

    r = await search_knowledge(pool, emb, q=None, kind=None, kontext=None, page=0, since=since)
    ids = [h["id"] for h in r["hits"]]
    assert ids == [frisch]
    assert r["total"] == 1
    assert not {alt, commit, geheim, weg, p1} & set(ids)
    assert {p["title"]: p["n"] for p in r["facets"]["projects"]} == {"Neuland": 1}
    assert "secret" not in {k["name"] for k in r["facets"]["kinds"]}


async def test_secret_never_counted_in_browse_facets(pool, seed_node, seed_edge):
    emb = StubEmbedder()
    p1 = await seed_node(kind="project", title="Tresorprojekt")
    await _in(seed_node, seed_edge, p1, kind="concept", title="Offen")
    await _in(seed_node, seed_edge, p1, kind="secret", title="Zu")
    await _in(seed_node, seed_edge, p1, kind="sécret", title="Getarnt")

    r = await search_knowledge(pool, emb, q=None, kind=None, kontext=None, page=0, projekt=p1)
    assert {h["title"] for h in r["hits"]} == {"Offen", "Tresorprojekt"}
    assert {p["title"]: p["n"] for p in r["facets"]["projects"]} == {"Tresorprojekt": 2}
    kinds = {k["name"] for k in r["facets"]["kinds"]}
    assert kinds == {"concept", "project"}


async def test_page_rows_carry_edges_excerpt_and_version(pool, seed_node, seed_edge):
    emb = StubEmbedder()
    a = await seed_node(title="Granit Hauptknoten", body="# Kopf\n\nGranit ist **hart**.")
    b = await seed_node(title="Nachbar")
    s = await seed_node(kind="secret", title="Geheimer Nachbar")
    await seed_edge(a, b, label="mentions")
    await seed_edge(s, a, label="mentions")          # secret peer: does not count
    await seed_edge(a, a, label="relates_to")        # self-edge: once

    r = await search_knowledge(pool, emb, q="granit", kind=None, kontext=None, page=0)
    hit = next(h for h in r["hits"] if h["id"] == a)
    assert hit["edge_n"] == 2
    assert "Granit ist hart." in hit["excerpt"] and "**" not in hit["excerpt"]
    assert hit["version"] >= 1
