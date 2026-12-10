"""Pulse a38: graph_stats.edge_count counts only edges between active,
visible nodes — an edge to a secret node would betray its existence
via the number in the footer (guardrail A2). Secret detection runs as
everywhere in the Pulse via is_secret_kind in Python (canonicalization: also 'SECRET')."""
from __future__ import annotations

import pytest

from ocellio.web.pulse_data import graph_stats


@pytest.mark.asyncio
async def test_edge_count_skips_edges_touching_secret_or_inactive_nodes(
        pool, seed_node, seed_edge):
    a = await seed_node(kind="concept", title="A")
    b = await seed_node(kind="task", title="B")
    secret = await seed_node(kind="secret", title="Geheim")
    variant = await seed_node(kind="SECRET", title="Geheim, anders geschrieben")
    archived = await seed_node(kind="concept", title="Archiviert", status="archived")
    await seed_edge(a, b)                                # counts
    await seed_edge(a, secret)                           # Ziel secret
    await seed_edge(secret, b)                           # Quelle secret
    await seed_edge(b, variant)                          # Kind-Variante → secret
    await seed_edge(a, archived)                         # end not active
    gone = await seed_edge(b, a)                         # invalidiert
    async with pool.acquire() as conn:
        await conn.execute("UPDATE edges SET valid_to = now() WHERE id = $1::uuid", gone)
        s = await graph_stats(conn)
    assert s["edge_count"] == 1
    assert s["entity_count"] == 2                        # unchanged: a, b


@pytest.mark.asyncio
async def test_edge_count_zero_without_edges(pool, seed_node):
    await seed_node(kind="concept", title="Allein")
    async with pool.acquire() as conn:
        s = await graph_stats(conn)
    assert s["edge_count"] == 0
