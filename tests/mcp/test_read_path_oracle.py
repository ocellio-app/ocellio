"""No existence oracle on read paths (task 06abbcea, M1).

An edge to a node the token cannot read — foreign context, or a secret
without admin — must not show up indirectly: not as a has_relation match,
not as a shortened get_related page, not as a "weak" instead of an
"orphan" node in lint_graph. The token sees the graph as if the hidden
node and its edges did not exist.
"""
from __future__ import annotations

import pytest

from _az_helpers import bot_and_admin, save
from _mcp_helpers import call_ok

GHOST = "00000000-0000-7000-8000-000000000000"


async def _link(pool, token, src, dst, context="dev"):
    await call_ok(pool, token, "link_entities",
                  {"src_id": src["id"], "dst_id": dst["id"], "label": "mentions",
                   "context": context})


async def _setup(pool):
    """bot sees only 'dev'. 'Wombat seen' (dev) links to a node in 'privat'."""
    _, bot, _, admin = await bot_and_admin(pool)
    seen = await save(pool, admin, kind="note", title="Wombat seen")
    hidden = await save(pool, admin, kind="note", title="Wombat hidden", context="privat")
    await _link(pool, admin, seen, hidden)
    return bot, admin, seen, hidden


@pytest.mark.asyncio
async def test_list_has_relation_ignores_edges_to_hidden_nodes(pool):
    bot, _, _, hidden = await _setup(pool)
    by_target = await call_ok(pool, bot, "list_entities", {
        "has_relation": {"relation": "mentions", "target_id": hidden["id"]}})
    by_ghost = await call_ok(pool, bot, "list_entities", {
        "has_relation": {"relation": "mentions", "target_id": GHOST}})
    any_target = await call_ok(pool, bot, "list_entities", {
        "has_relation": {"relation": "mentions"}})
    assert by_target["entities"] == by_ghost["entities"] == []
    assert any_target["entities"] == []


@pytest.mark.asyncio
async def test_search_has_relation_ignores_edges_to_hidden_nodes(pool):
    bot, _, _, hidden = await _setup(pool)
    args = {"query": "wombat", "rerank": False}
    plain = await call_ok(pool, bot, "search_entities", args)
    assert [h["node"]["title"] for h in plain["hits"]] == ["Wombat seen"]
    by_target = await call_ok(pool, bot, "search_entities", {
        **args, "has_relation": {"relation": "mentions", "target_id": hidden["id"]}})
    any_target = await call_ok(pool, bot, "search_entities", {
        **args, "has_relation": {"relation": "mentions"}})
    assert by_target["hits"] == any_target["hits"] == []


@pytest.mark.asyncio
async def test_get_related_fills_its_page_with_visible_edges(pool):
    _, bot, _, admin = await bot_and_admin(pool)
    source = await save(pool, admin, kind="note", title="source")
    for i in range(3):
        await _link(pool, admin, source,
                    await save(pool, admin, kind="note", title=f"h{i}", context="privat"))
    await _link(pool, admin, source, await save(pool, admin, kind="note", title="v"))
    out = await call_ok(pool, bot, "get_related", {"id": source["id"], "limit": 1})
    assert out["returned"] == 1
    assert [e["peer"]["title"] for e in out["edges"]] == ["v"]


@pytest.mark.asyncio
async def test_lint_counts_only_edges_to_visible_nodes(pool):
    bot, admin, seen, _ = await _setup(pool)
    # 'two' has one visible and one hidden edge: weak, not healthy.
    two = await save(pool, admin, kind="note", title="two")
    other = await save(pool, admin, kind="note", title="other")
    await _link(pool, admin, two, other)
    await _link(pool, admin, two,
                await save(pool, admin, kind="note", title="far", context="privat"))
    out = await call_ok(pool, bot, "lint_graph", {})
    orphans = {o["title"] for o in out["orphans"]}
    weak = {w["title"] for w in out["weak"]}
    assert "Wombat seen" in orphans and "Wombat seen" not in weak
    assert "two" in weak
    assert not {"Wombat hidden", "far"} & (orphans | weak)


@pytest.mark.asyncio
async def test_has_relation_accepts_old_relation_names(pool):
    """FR-5: a filter on an old name finds the edges written canonically."""
    _, _, _, admin = await bot_and_admin(pool)
    doc = await save(pool, admin, kind="document", title="Runbook")
    svc = await save(pool, admin, kind="note", title="Service")
    await call_ok(pool, admin, "link_entities", {
        "src_id": svc["id"], "dst_id": doc["id"], "label": "documented_by",
        "context": "dev"})                       # stored as doc documents svc
    by_old = await call_ok(pool, admin, "list_entities", {
        "has_relation": {"relation": "documented_by", "direction": "out"}})
    assert [e["title"] for e in by_old["entities"]] == ["Service"]
    by_new = await call_ok(pool, admin, "list_entities", {
        "has_relation": {"relation": "documents", "direction": "out"}})
    assert [e["title"] for e in by_new["entities"]] == ["Runbook"]
