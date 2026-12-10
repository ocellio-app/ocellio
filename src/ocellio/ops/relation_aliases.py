"""Existing edges under old relation names (FR-5, task 06b088cb-dd81).

owner 2026-11-28: the existing edges are rewritten only after a dry-run report
and his explicit go. The curator worker therefore prints report() at every
start; apply() runs only with OCELLIO_RELATION_ALIAS_CLEANUP=apply.

apply() is event-sourced: per edge one transaction that writes the canonical
edge (core.edges maps the name and swaps src/dst for an inverse name) unless
the same edge already exists, and invalidates the old one — the history keeps
both, revert stays possible.
"""
from __future__ import annotations

import json

import asyncpg

from ocellio.canon.relations import RELATION_ALIASES, RELATION_INVERSES, canonical_relation
from ocellio.core.edges import create_edge_in_conn, invalidate_edge_in_conn
from ocellio.domain.events import CreateEdge

ACTOR = "system:relation-aliases"
_OLD = sorted({*RELATION_ALIASES, *RELATION_INVERSES})


async def report(pool: asyncpg.Pool) -> dict[str, dict]:
    """{old name: {"canonical": …, "reversed": bool, "edges": n}} of active edges."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT lower(label) AS label, count(*) AS n FROM edges "
            "WHERE valid_to IS NULL AND lower(label) = ANY($1::text[]) "
            "GROUP BY lower(label) ORDER BY lower(label)", _OLD)
    out = {}
    for r in rows:
        name, reversed_ = canonical_relation(r["label"])
        out[r["label"]] = {"canonical": name, "reversed": reversed_, "edges": r["n"]}
    return out


async def apply(pool: asyncpg.Pool) -> int:
    """Rewrite every active edge under an old name; returns how many."""
    async with pool.acquire() as conn:
        edges = await conn.fetch(
            "SELECT id, src_id, dst_id, label, properties, context, confidence FROM edges "
            "WHERE valid_to IS NULL AND lower(label) = ANY($1::text[]) ORDER BY created_at",
            _OLD)
    done = 0
    for e in edges:
        name, reversed_ = canonical_relation(e["label"])
        src, dst = (e["dst_id"], e["src_id"]) if reversed_ else (e["src_id"], e["dst_id"])
        async with pool.acquire() as conn:
            async with conn.transaction():
                exists = await conn.fetchval(
                    "SELECT 1 FROM edges WHERE valid_to IS NULL AND src_id = $1 "
                    "AND dst_id = $2 AND label = $3", src, dst, name)
                if not exists:
                    props = e["properties"]
                    await create_edge_in_conn(conn, CreateEdge(
                        src_id=e["src_id"], dst_id=e["dst_id"], label=e["label"],
                        properties=props if isinstance(props, dict) else
                        json.loads(props or "{}"),
                        context=e["context"], confidence=e["confidence"]),
                        actor=ACTOR, source="curator")
                await invalidate_edge_in_conn(conn, e["id"], ACTOR, source="curator")
        done += 1
    return done
