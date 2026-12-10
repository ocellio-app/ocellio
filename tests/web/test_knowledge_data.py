"""knowledge_data.search_knowledge()/knowledge_facets() — real pagination (browse: SQL count+
offset, no 100-row cap any more; search: slice over the fused top-200 list),
combined kind/context filters, secret exclusion, facet counts and the
project color dot fields (project_id/pj_idx) of the unified hit row.

Direct calls of search_knowledge()/knowledge_facets() (no HTTP layer) — pattern like
tests/test_retrieval_search.py: pool + StubEmbedder, no running sidecar.
"""
from ocellio.embed.client import StubEmbedder
from ocellio.web.pulse_data import project_color_idx
from ocellio.web.knowledge_data import search_knowledge, knowledge_facets


async def test_browse_pagination_two_pages(pool, seed_node):
    emb = StubEmbedder()
    for i in range(27):
        await seed_node(kind="concept", title=f"Browse-Eintrag {i}", context="dev")

    page0 = await search_knowledge(pool, emb, q=None, kind=None, kontext=None, page=0)
    assert page0["total"] == 27
    assert page0["pages"] == 2
    assert page0["page"] == 0
    assert len(page0["hits"]) == 25
    assert page0["total_capped"] is False

    page1 = await search_knowledge(pool, emb, q=None, kind=None, kontext=None, page=1)
    assert page1["total"] == 27
    assert page1["pages"] == 2
    assert page1["page"] == 1
    assert len(page1["hits"]) == 2


async def test_browse_no_hits_zero_pages(pool, seed_node):
    emb = StubEmbedder()
    await seed_node(kind="concept", title="Anderes Thema", context="dev")
    result = await search_knowledge(pool, emb, q=None, kind="task", kontext=None, page=0)
    assert result["total"] == 0
    assert result["pages"] == 0
    assert result["hits"] == []


async def test_such_slice_across_pages(pool, seed_node):
    emb = StubEmbedder()
    for i in range(30):
        await seed_node(kind="concept", title=f"Quantensprung Eintrag {i}", context="dev")

    page0 = await search_knowledge(pool, emb, q="quantensprung", kind=None, kontext=None, page=0)
    assert page0["total"] == 30
    assert page0["total_capped"] is False
    assert len(page0["hits"]) == 25
    # Search mode delivers the ts_headline highlight as snippet_html.
    assert all(h["snippet_html"] and "<mark>" in h["snippet_html"] for h in page0["hits"])

    page1 = await search_knowledge(pool, emb, q="quantensprung", kind=None, kontext=None, page=1)
    assert len(page1["hits"]) == 5
    assert page1["total"] == 30

    # Pages are disjoint (no hit twice across the slice boundary).
    ids0 = {h["id"] for h in page0["hits"]}
    ids1 = {h["id"] for h in page1["hits"]}
    assert ids0.isdisjoint(ids1)


async def test_browse_empty_query_string_is_browse_mode(pool, seed_node):
    """q='' (empty string after strip) falls back to the browse path, not the
    search — consistent with the old `if q:` guard in pages.py."""
    emb = StubEmbedder()
    await seed_node(kind="concept", title="Nur ein Eintrag", context="dev")
    result = await search_knowledge(pool, emb, q="   ", kind=None, kontext=None, page=0)
    assert result["total"] == 1
    assert result["hits"][0]["snippet_html"] is None


async def test_kind_und_kontext_kombiniert_browse(pool, seed_node):
    emb = StubEmbedder()
    await seed_node(kind="concept", title="Match A", context="dev")
    await seed_node(kind="task", title="Match B", context="dev")
    await seed_node(kind="concept", title="Match C", context="ops")

    result = await search_knowledge(pool, emb, q=None, kind="concept", kontext="dev", page=0)
    titles = {h["title"] for h in result["hits"]}
    assert titles == {"Match A"}
    assert result["total"] == 1


async def test_kind_und_kontext_kombiniert_suche(pool, seed_node):
    emb = StubEmbedder()
    await seed_node(kind="concept", title="Krypton Studie", context="dev")
    await seed_node(kind="task", title="Krypton Aufgabe", context="dev")
    await seed_node(kind="concept", title="Krypton Notiz", context="ops")

    result = await search_knowledge(pool, emb, q="krypton", kind="concept", kontext="dev", page=0)
    titles = {h["title"] for h in result["hits"]}
    assert titles == {"Krypton Studie"}


async def test_secret_nie_enthalten_browse(pool, seed_node):
    emb = StubEmbedder()
    await seed_node(kind="secret", title="Tresor Schluessel", context="dev")
    await seed_node(kind="Secret", title="Tresor Schluessel gross", context="dev")
    await seed_node(kind="concept", title="Tresor Notizen", context="dev")

    result = await search_knowledge(pool, emb, q=None, kind=None, kontext=None, page=0)
    titles = {h["title"] for h in result["hits"]}
    assert "Tresor Notizen" in titles
    assert "Tresor Schluessel" not in titles
    assert "Tresor Schluessel gross" not in titles
    assert result["total"] == 1


async def test_secret_nie_enthalten_suche(pool, seed_node):
    emb = StubEmbedder()
    await seed_node(kind="secret", title="Obsidian Tresorwort", context="dev")
    await seed_node(kind="concept", title="Obsidian Notizen", context="dev")

    result = await search_knowledge(pool, emb, q="obsidian", kind=None, kontext=None, page=0)
    titles = {h["title"] for h in result["hits"]}
    assert "Obsidian Notizen" in titles
    assert "Obsidian Tresorwort" not in titles


async def test_facets_zahlen(pool, seed_node):
    await seed_node(kind="concept", title="F1", context="dev")
    await seed_node(kind="concept", title="F2", context="dev")
    await seed_node(kind="task", title="F3", context="ops")
    await seed_node(kind="secret", title="F4", context="dev")  # never counted
    await seed_node(kind="concept", title="F5", context="dev", status="archived")  # never counted

    facets = await knowledge_facets(pool)
    kinds = {k["name"]: k["n"] for k in facets["kinds"]}
    contexts = {c["name"]: c["n"] for c in facets["contexts"]}

    assert kinds == {"concept": 2, "task": 1}
    assert contexts == {"dev": 2, "ops": 1}
    assert "secret" not in kinds


async def test_hit_shape_pj_idx_browse(pool, seed_node, seed_edge):
    emb = StubEmbedder()
    project = await seed_node(kind="project", title="Projekt Alpha", context="dev",
                              status="active")
    linked = await seed_node(kind="concept", title="Verlinkter Eintrag", context="dev")
    orphan = await seed_node(kind="concept", title="Verwaister Eintrag", context="dev")
    await seed_edge(linked, project, label="part_of")

    result = await search_knowledge(pool, emb, q=None, kind=None, kontext=None, page=0)
    by_id = {h["id"]: h for h in result["hits"]}

    expected_idx = project_color_idx(project)
    assert by_id[linked]["project_id"] == project
    assert by_id[linked]["pj_idx"] == expected_idx
    assert by_id[orphan]["project_id"] is None
    assert by_id[orphan]["pj_idx"] is None
    # Knowledge v3 (a45): the project node is its own project, as on the
    # entity page and in the graph payload (otherwise it would sit under "No project").
    assert by_id[project]["project_id"] == project
    assert by_id[project]["pj_idx"] == expected_idx


async def test_hit_shape_pj_idx_suche(pool, seed_node, seed_edge):
    emb = StubEmbedder()
    project = await seed_node(kind="project", title="Projekt Nebula", context="dev",
                              status="active")
    linked = await seed_node(kind="concept", title="Nebula Bericht", context="dev")
    await seed_edge(linked, project, label="part_of")

    result = await search_knowledge(pool, emb, q="nebula bericht", kind=None, kontext=None, page=0)
    hit = next(h for h in result["hits"] if h["id"] == linked)
    assert hit["project_id"] == project
    assert hit["pj_idx"] == project_color_idx(project)


# ---- T2 review requirement (a): clamp page/page_size limits, no crash ----
async def test_negative_page_clamps_to_zero_browse(pool, seed_node):
    emb = StubEmbedder()
    for i in range(5):
        await seed_node(kind="concept", title=f"Klemm-Browse {i}", context="dev")
    result = await search_knowledge(pool, emb, q=None, kind=None, kontext=None, page=-3)
    assert result["page"] == 0            # clamped, no negative OFFSET
    assert result["total"] == 5
    assert len(result["hits"]) == 5


async def test_negative_page_clamps_to_zero_suche(pool, seed_node):
    emb = StubEmbedder()
    for i in range(3):
        await seed_node(kind="concept", title=f"Klemm-Suche {i}", context="dev")
    result = await search_knowledge(pool, emb, q="klemm", kind=None, kontext=None, page=-1)
    assert result["page"] == 0            # clamped, no empty back slice
    assert len(result["hits"]) == 3


async def test_page_size_floor_prevents_zero_division(pool, seed_node):
    emb = StubEmbedder()
    await seed_node(kind="concept", title="Solo", context="dev")
    # page_size=0 would blow up math.ceil(total/0) — floor 1 protects the contract.
    result = await search_knowledge(pool, emb, q=None, kind=None, kontext=None, page=0,
                         page_size=0)
    assert result["total"] == 1
    assert result["pages"] == 1
    assert len(result["hits"]) == 1


# ---- Final review: OFFSET clamp (int8) + page-beyond-the-range ----
async def test_browse_absurd_page_clamps_to_last_page(pool, seed_node):
    """A page far beyond the range clamps to the last real page
    (instead of an empty return + `total` in the UI) and binds no absurd OFFSET
    (int8 overflow guard on the data layer)."""
    emb = StubEmbedder()
    for i in range(27):
        await seed_node(kind="concept", title=f"Klemm-Ende {i}", context="dev")

    result = await search_knowledge(pool, emb, q=None, kind=None, kontext=None, page=10**18)
    assert result["total"] == 27
    assert result["pages"] == 2
    assert result["page"] == 1            # last real page (0-indexed)
    assert len(result["hits"]) == 2       # the remaining rows, not empty


async def test_browse_empty_result_page_clamps_to_zero(pool, seed_node):
    """Without hits (pages=0) a high page clamps to 0 instead of becoming
    negative — no negative OFFSET."""
    emb = StubEmbedder()
    await seed_node(kind="concept", title="Anderes", context="dev")
    result = await search_knowledge(pool, emb, q=None, kind="task", kontext=None, page=99)
    assert result["total"] == 0
    assert result["pages"] == 0
    assert result["page"] == 0
    assert result["hits"] == []


# ---- Final review: browse `total` two-layered against SQL-evading secrets --
async def test_browse_total_excludes_sql_evading_secret(pool, seed_node):
    """count(*) would only see the SQL layer; an accented "sécret" escapes the
    regexp approximation (é dropped → "scret" ≠ 'secret') but is caught by
    is_secret_kind. The browse `total` does NOT count it (GROUP BY kind +
    Python sum like knowledge_facets, commit 98c887f) — otherwise the last
    page would show a ghost number + "No hits" through the count/fetch difference."""
    emb = StubEmbedder()
    await seed_node(kind="concept", title="Sichtbar A", context="dev")
    await seed_node(kind="sécret", title="Getarnt", context="dev")

    result = await search_knowledge(pool, emb, q=None, kind=None, kontext=None, page=0)
    titles = {h["title"] for h in result["hits"]}
    assert "Sichtbar A" in titles
    assert "Getarnt" not in titles
    assert result["total"] == 1           # the disguised secret does not count
    assert result["pages"] == 1           # no empty ghost page


# ---- T2 review requirement (b): context facet two-layered against secret leak ----
async def test_facets_context_excludes_sql_evading_secret(pool, seed_node):
    """A secret kind with an accent ("sécret") escapes the SQL regexp approximation
    (é is removed → "scret" ≠ 'secret') but is caught by the is_secret_kind pass
    (canonical_key folds é→e → 'secret'). The context counter must
    NOT be distorted by it — two layers like the kind facet."""
    await seed_node(kind="concept", title="Sichtbar", context="dev")
    await seed_node(kind="sécret", title="Getarnt", context="dev")

    facets = await knowledge_facets(pool)
    contexts = {c["name"]: c["n"] for c in facets["contexts"]}
    kinds = {k["name"]: k["n"] for k in facets["kinds"]}
    assert contexts == {"dev": 1}         # only the concept, not the disguised secret
    assert "sécret" not in kinds
