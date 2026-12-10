"""Sign-off a43, question 4 (owner 2026-10-08): the owner's agents write via MCP
with his token — their edges were therefore called "manuell gesetzt" in the explorer.
The reason now distinguishes by the source of the producing event
(``events.source``), not by the actor:

- ``agent`` (default of ``link_entities``/``save_entity`` via MCP) and
  ``mcp`` → "vom Agenten gesetzt", whether the token of a user or an agent;
- ``manual``/``human`` (the caller explicitly declares the edge as set by
  hand) → "manuell gesetzt";
- ``llm-inferred`` → "vom Agenten erschlossen", ``computed`` → "berechnet",
  ``imported`` → "importiert"; GitHub, webhook and curator as before.

Sources in code: core/edges.py + core/nodes.py (default ``agent``),
mcp/tools/edges.py (``manual | llm-inferred | computed | imported``),
hooks/github_push.py (``github``), hooks/router.py (``import``),
curator/apply.py (``curator``); ``human`` appears only in the domain literal.
"""
from __future__ import annotations

from uuid import UUID

import pytest

from ocellio.core.edges import create_edge
from ocellio.domain.events import CreateEdge
from ocellio.web.edge_data import edge_explorer
from ocellio.web.edge_rows import creation_reason


@pytest.mark.parametrize(("source", "expected"), [
    ("agent", "vom Agenten gesetzt"),
    ("mcp", "vom Agenten gesetzt"),
    ("manual", "manuell gesetzt"),
    ("human", "manuell gesetzt"),
    ("llm-inferred", "vom Agenten erschlossen"),
    ("computed", "berechnet"),
    ("imported", "importiert"),
    ("github", "Commit-Trailer aufgelöst"),
    ("import", "Webhook-Payload"),
    ("webhook", "Webhook-Payload"),
    (None, "unbekannt"),
])
@pytest.mark.german_ui
def test_reason_follows_the_event_source(source, expected):
    assert creation_reason(source, prop=None, is_admin=False) == expected


async def _scene(pool, seed_node, seed_edge, seed_user):
    proj = await seed_node(kind="project", title="Alpha")
    a = await seed_node(kind="task", title="A")
    b = await seed_node(kind="task", title="B")
    for n in (a, b):
        await seed_edge(n, proj, label="part_of")
    return proj, a, b, str(await seed_user())


async def _row(pool, proj, eid):
    async with pool.acquire() as conn:
        res = await edge_explorer(conn, proj)
    return next(r for r in res["rows"] if r["id"] == eid)


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_agent_edge_under_a_users_token(pool, seed_node, seed_edge, seed_user):
    proj, a, b, uid = await _scene(pool, seed_node, seed_edge, seed_user)
    edge = await create_edge(pool, CreateEdge(src_id=UUID(a), dst_id=UUID(b),
                                              label="mentions", context="dev"), uid, "agent")
    row = await _row(pool, proj, str(edge["id"]))
    assert row["reason"] == "vom Agenten gesetzt"
    assert row["actor_label"] == "Human"                # the actor stays the user


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_reason_reads_the_creating_events_source(pool, seed_node, seed_edge, seed_user):
    """The row reads ``events.source`` of the producing event, not the
    copy in ``edges.source`` (question 4: "nach der Quelle des Ereignisses")."""
    proj, a, b, uid = await _scene(pool, seed_node, seed_edge, seed_user)
    edge = await create_edge(pool, CreateEdge(src_id=UUID(a), dst_id=UUID(b),
                                              label="mentions", context="dev"), uid, "manual")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE edges SET source = 'agent' WHERE id = $1", edge["id"])
    row = await _row(pool, proj, str(edge["id"]))
    assert row["reason"] == "manuell gesetzt"
