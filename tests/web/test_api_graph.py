import pytest

from ocellio.auth.sessions import COOKIE_NAME


@pytest.mark.asyncio
async def test_api_graph_requires_session(client_factory):
    async with client_factory() as c:
        r = await c.get("/api/graph")
    assert r.status_code == 302  # RedirectToLogin


@pytest.mark.asyncio
async def test_api_graph_excludes_secret_and_drops_touching_edges(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(kind="concept", title="A")
    b = await seed_node(kind="concept", title="B")
    s = await seed_node(kind="secret", title="S", body="x")
    await seed_edge(a, b)
    await seed_edge(a, s)  # touches secret → dropped
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/api/graph")
    data = r.json()
    ids = {n["id"] for n in data["nodes"]}
    assert a in ids and b in ids and s not in ids
    assert data["meta"]["dropped_edges"] >= 1
    assert all(e["source"] != s and e["target"] != s for e in data["edges"])


@pytest.mark.asyncio
async def test_api_graph_context_filter_orphans_and_shape(
        client_factory, seed_user, mint_session, seed_node, seed_edge):
    """v1 graph_payload.ts contract: ?context= narrows nodes server-side,
    cross-context edges are dropped + counted, edge_count is undirected,
    is_orphan == (edge_count == 0), node/edge dicts carry exactly the
    fields the D3 layer styles on."""
    uid = await seed_user()
    tok = await mint_session(uid)
    a = await seed_node(kind="concept", title="A", context="dev")
    b = await seed_node(kind="fact", title="B", context="dev")
    lone = await seed_node(kind="note", title="Lone", context="dev")
    other = await seed_node(kind="concept", title="C", context="musik")
    await seed_edge(a, b)
    await seed_edge(a, other)  # cross-context endpoint → dropped under ?context=dev
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/api/graph?context=dev")
    data = r.json()
    ids = {n["id"] for n in data["nodes"]}
    assert ids == {a, b, lone}
    m = data["meta"]
    assert m["context"] == "dev" and m["dropped_edges"] == 1
    assert m["total_entities"] == 3 and m["total_edges"] == 1
    assert m["orphan_count"] == 1
    by_id = {n["id"]: n for n in data["nodes"]}
    assert by_id[a]["edge_count"] == 1 and by_id[a]["is_orphan"] is False
    assert by_id[lone]["edge_count"] == 0 and by_id[lone]["is_orphan"] is True
    # v1 fields plus the additive Puls v3 node fields (B7, a40); the v1 values
    # are pinned by the contract snapshot in test_api_graph_puls.py.
    assert set(by_id[a]) == {"id", "title", "kind", "context", "edge_count", "is_orphan",
                             "project_id", "pj_idx", "created_at", "is_new", "quiet",
                             "created_label"}
    e = data["edges"][0]
    # v1 edge fields plus the additive B7 edge fields (a47)
    assert set(e) == {"id", "source", "target", "relation", "created_at", "is_new",
                      "cross", "valid_from", "valid_to"}
    assert e["source"] == a and e["target"] == b and e["relation"] == "relates_to"


@pytest.mark.asyncio
async def test_api_graph_limit_clamped(client_factory, seed_user, mint_session, seed_node):
    uid = await seed_user()
    tok = await mint_session(uid)
    for i in range(5):
        await seed_node(title=f"N{i}")
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/api/graph?limit=2")
    assert len(r.json()["nodes"]) == 2
