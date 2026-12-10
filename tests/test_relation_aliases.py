"""Canonical relation names (FR-5, task 06b088cb-dd81, owner 2026-11-28).

New edges are written under the canonical name (inverse names reversed);
has_relation accepts the old names; existing edges are only reported until
the owner's go, then rewritten event-sourced without duplicates.
"""
from __future__ import annotations

import pytest

from ocellio.canon.relations import canonical_filter, canonical_relation
from ocellio.core import edges as core_edges
from ocellio.core.edges import create_edge
from ocellio.core.nodes import create_node
from ocellio.curator.worker import relation_alias_pass
from ocellio.domain.events import CreateEdge, CreateNode
from ocellio.ops import relation_aliases


@pytest.mark.parametrize("label,expected", [
    ("related_to", ("relates_to", False)), ("Related", ("relates_to", False)),
    ("references", ("mentions", False)), ("based_on", ("derived_from", False)),
    ("informed_by", ("derived_from", False)), ("produced_by", ("produces", True)),
    ("documented_by", ("documents", True)), ("part_of", ("part_of", False)),
])
def test_canonical_relation(label, expected):
    assert canonical_relation(label) == expected


def test_canonical_filter_flips_the_direction_of_an_inverse_name():
    assert canonical_filter("documented_by", "out") == ("documents", "in")
    assert canonical_filter("documented_by", "any") == ("documents", "any")
    assert canonical_filter("related_to", "out") == ("relates_to", "out")


async def _node(pool, title):
    n = await create_node(pool, CreateNode(title=title, context="dev"), actor="t")
    return n["id"]


@pytest.mark.asyncio
async def test_new_edges_are_written_under_the_canonical_name(pool):
    a, b = await _node(pool, "a"), await _node(pool, "b")
    syn = await create_edge(pool, CreateEdge(src_id=a, dst_id=b, label="related_to",
                                             context="dev"), actor="t")
    inv = await create_edge(pool, CreateEdge(src_id=a, dst_id=b, label="documented_by",
                                             context="dev"), actor="t")
    assert syn["label"] == "relates_to" and (syn["src_id"], syn["dst_id"]) == (a, b)
    assert {"auto_mapped"} <= {h["kind"] for h in syn["hints"]}
    # "a documented_by b" is "b documents a".
    assert inv["label"] == "documents" and (inv["src_id"], inv["dst_id"]) == (b, a)
    assert "direction_reversed" in {h["kind"] for h in inv["hints"]}
    async with pool.acquire() as conn:
        payload = await conn.fetchval(
            "SELECT payload FROM events WHERE target_id = $1", inv["id"])
    assert '"documents"' in payload and str(b) in payload.split('"src_id"')[1][:60]


async def _legacy(pool, monkeypatch, triples):
    """Edges under old names, as written before FR-5."""
    monkeypatch.setattr(core_edges, "canonical_relation", lambda label: (label, False))
    out = []
    for src, dst, label in triples:
        e = await create_edge(pool, CreateEdge(src_id=src, dst_id=dst, label=label,
                                               context="dev"), actor="t")
        out.append(e["id"])
    monkeypatch.undo()
    return out


async def _active(pool):
    async with pool.acquire() as conn:
        return sorted((r["label"], str(r["src_id"]), str(r["dst_id"])) for r in await conn.fetch(
            "SELECT label, src_id, dst_id FROM edges WHERE valid_to IS NULL"))


@pytest.mark.asyncio
async def test_report_only_counts_and_changes_nothing(pool, monkeypatch, capsys):
    a, b = await _node(pool, "a"), await _node(pool, "b")
    await _legacy(pool, monkeypatch, [(a, b, "related_to"), (a, b, "related"),
                                      (b, a, "produced_by")])
    before = await _active(pool)
    assert await relation_aliases.report(pool) == {
        "produced_by": {"canonical": "produces", "reversed": True, "edges": 1},
        "related": {"canonical": "relates_to", "reversed": False, "edges": 1},
        "related_to": {"canonical": "relates_to", "reversed": False, "edges": 1},
    }
    await relation_alias_pass(pool, "report")
    assert await _active(pool) == before
    assert "related_to -> relates_to: 1 edge(s)" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_apply_rewrites_without_duplicates(pool, monkeypatch):
    a, b = await _node(pool, "a"), await _node(pool, "b")
    old = await _legacy(pool, monkeypatch, [(a, b, "related_to"), (a, b, "related"),
                                            (a, b, "documented_by")])
    await relation_alias_pass(pool, "apply")
    assert await _active(pool) == sorted([("relates_to", str(a), str(b)),
                                          ("documents", str(b), str(a))])
    assert await relation_aliases.report(pool) == {}
    async with pool.acquire() as conn:
        invalidated = await conn.fetchval(
            "SELECT count(*) FROM events WHERE event_type = 'edge_invalidated' "
            "AND target_id = ANY($1::uuid[]) AND actor = 'system:relation-aliases'", old)
    assert invalidated == 3
