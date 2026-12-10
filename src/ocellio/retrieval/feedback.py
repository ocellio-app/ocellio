"""Co-retrieval signal recorder (S3-D, write side).

Dependency-light (asyncpg only) so `retrieval.search` can record signal WITHOUT
importing the curator. Records, per context, how often pairs of nodes are returned
together by search; the curator's retrieval-feedback mechanic reads `co_retrieval`
to propose links for frequently co-retrieved but unlinked pairs.
"""
from __future__ import annotations

import asyncpg


async def record_co_retrieval(pool: asyncpg.Pool, hits: list[tuple], *, top_k: int = 5) -> None:
    """`hits`: ordered (node_id, context) of a result set. Increment the count for
    each unordered pair among the top_k hits that SHARE a context (edges are
    context-scoped). Canonical a<b. Best-effort — caller must not let this break search."""
    by_ctx: dict[str, list[str]] = {}
    for nid, ctx in hits[:top_k]:
        by_ctx.setdefault(ctx, []).append(str(nid))

    pairs: list[tuple[str, str, str]] = []
    for ctx, ids in by_ctx.items():
        uniq = list(dict.fromkeys(ids))  # de-dup ids within the context, keep order
        for i in range(len(uniq)):
            for j in range(i + 1, len(uniq)):
                a, b = sorted((uniq[i], uniq[j]))
                if a != b:
                    pairs.append((a, b, ctx))
    if not pairs:
        return
    async with pool.acquire() as conn:
        await conn.executemany(
            "INSERT INTO co_retrieval (a_id, b_id, context, count, last_seen) "
            "VALUES ($1::uuid, $2::uuid, $3, 1, now()) "
            "ON CONFLICT (a_id, b_id, context) DO UPDATE "
            "SET count = co_retrieval.count + 1, last_seen = now()",
            pairs)
