"""S5-C: lexical search must stem German inflection.

Migration 0023 switches search_tsv (and lexical_search's query config) from
'english' to 'german'.  The English stemmer left German suffixes intact, so a
query for the singular missed the plural in the title (and vice-versa).  These
tests pin the core promise: German morphological matching, not exact string
matching.  They fail on the pre-0023 'english' config and pass after it.
"""
from ocellio.core.nodes import create_node
from ocellio.domain.events import CreateNode
from ocellio.retrieval.lexical import lexical_search


async def _node(pool, title, body=None, kind=None):
    return await create_node(
        pool, CreateNode(title=title, body=body, kind=kind, context="dev"),
        actor="t")


async def test_singular_query_matches_plural_title(pool):
    # "Verknüpfung" (singular) must find "Verknüpfungen" (plural) — German inflection.
    await _node(pool, "Verknüpfungen im Wissensgraph")
    await _node(pool, "Klassische Mechanik")
    hits = await lexical_search(pool, "Verknüpfung", limit=10)
    assert len(hits) == 1
    assert hits[0]["node"]["title"] == "Verknüpfungen im Wissensgraph"
    assert hits[0]["score"] > 0


async def test_plural_query_matches_singular_title(pool):
    # Reverse direction: "Entscheidungen" (plural) must find "Entscheidung".
    await _node(pool, "Entscheidung getroffen")
    await _node(pool, "Unbeteiligter Titel")
    hits = await lexical_search(pool, "Entscheidungen", limit=10)
    assert len(hits) == 1
    assert hits[0]["node"]["title"] == "Entscheidung getroffen"


async def test_german_stemming_matches_in_body(pool):
    # Body (weight B) is German-stemmed too: search "Anforderung" finds "Anforderungen".
    await _node(pool, "Spezifikation", body="Die Anforderungen sind erfüllt")
    hits = await lexical_search(pool, "Anforderung", limit=10)
    assert len(hits) == 1
    assert hits[0]["node"]["title"] == "Spezifikation"
