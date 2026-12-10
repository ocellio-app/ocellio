import pytest
from ocellio.core.nodes import create_node
from ocellio.domain.events import CreateNode
from ocellio.retrieval.lexical import lexical_search


async def _node(pool, title, body=None, kind=None):
    return await create_node(
        pool, CreateNode(title=title, body=body, kind=kind, context="dev"),
        actor="t")


async def test_lexical_finds_matching_title(pool):
    await _node(pool, "Quantum entanglement overview")
    await _node(pool, "Classical mechanics primer")
    hits = await lexical_search(pool, "quantum", limit=10)
    assert len(hits) == 1
    assert hits[0]["node"]["title"] == "Quantum entanglement overview"
    assert hits[0]["score"] > 0


async def test_lexical_rank_orders_by_relevance(pool):
    # "alpha" appears in title of first node (weight A) but only body of second
    await _node(pool, "Alpha concept", body="some unrelated text")
    await _node(pool, "Unrelated title", body="alpha described here")
    hits = await lexical_search(pool, "alpha", limit=10)
    assert len(hits) == 2
    # title-weight hit should rank higher
    assert hits[0]["node"]["title"] == "Alpha concept"


async def test_lexical_excludes_secret_kind(pool):
    await _node(pool, "Top secret credentials", kind="secret")
    await _node(pool, "Top secret credentials", kind="Secret")   # alias variant
    hits = await lexical_search(pool, "secret credentials", limit=10)
    assert hits == []


async def test_lexical_excludes_archived(pool):
    from ocellio.core.nodes import archive_node
    n = await _node(pool, "Archived knowledge")
    await archive_node(pool, n["id"], expected_version=1, actor="t")
    hits = await lexical_search(pool, "archived knowledge", limit=10)
    assert hits == []


async def test_lexical_returns_empty_for_no_match(pool):
    await _node(pool, "Bananas and mangoes")
    hits = await lexical_search(pool, "quantum physics", limit=10)
    assert hits == []
