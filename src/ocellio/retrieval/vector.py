"""Cosine-similarity (vector) search over the embeddings HNSW index.

Embeds `query` with `embedder`, queries embeddings via `<=>` (pgvector cosine
distance), joins active non-secret nodes.  Returns hits ordered by similarity
descending (distance ascending).

Only nodes that have an embeddings row are candidates — unembedded nodes are
invisible to vector search by design; they are still lexically findable
immediately after creation.
"""
import asyncpg
from ocellio.embed.client import Embedder
from ocellio.auth.scope import not_secret_sql
from ocellio.canon.canonical_key import canonical_key


async def vector_search(
    pool: asyncpg.Pool,
    embedder: Embedder,
    query: str,
    *,
    contexts: list[str] | None = None,
    kinds: list[str] | None = None,
    limit: int = 10,
) -> list[dict]:
    """Cosine-similarity search over the embeddings HNSW index.

    Embeds `query` with `embedder`, queries embeddings via `<=>` (cosine
    distance), joins active non-secret nodes.  Returns:
        [{"node": <node dict>, "score": <similarity 0..1>}]
    ordered by score descending (distance ascending).

    `contexts` (list of context strings) and `kinds` are optional pre-filters
    applied before ranking.  When contexts is provided, only nodes whose
    context is in the list are returned.

    Secret nodes (canonical_key(kind)=='secret') are excluded failure-closed
    at both the SQL level (regexp approximation) and Python level (authoritative
    canonical_key check) — belt-and-suspenders defence in depth."""
    if not query.strip():
        return []

    vecs = await embedder.embed([query])
    qvec = vecs[0]

    # Build WHERE clauses incrementally.
    clauses = [
        "n.status = 'active'",
        # Exclude secrets: SQL approximation of canonical_key — strip non-alnum,
        # lowercase.  Python-side validation follows as the authoritative check.
        not_secret_sql("n"),
    ]
    params: list = [str(qvec)]
    i = 2  # next param index

    if contexts is not None:
        clauses.append(f"n.context = ANY(${i}::text[])")
        params.append(contexts)
        i += 1

    if kinds:
        clauses.append(f"n.kind = ANY(${i}::text[])")
        params.append(kinds)
        i += 1

    where = " AND ".join(clauses)
    sql = f"""
        SELECT n.id, n.kind, n.title, n.body, n.properties, n.context,
               n.status, n.version, n.created_at, n.updated_at, n.created_by,
               n.updated_by, n.confidence,
               1.0 - (e.vector <=> $1::vector) AS score
          FROM nodes n
          JOIN embeddings e ON e.node_id = n.id
         WHERE {where}
         ORDER BY e.vector <=> $1::vector
         LIMIT ${i}
    """
    params.append(limit)

    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, *params)

    results = []
    for r in rows:
        node = dict(r)
        score = float(node.pop("score"))
        # Python-side secret guard: canonical_key is more complete than the
        # SQL regexp (handles German umlauts, etc.).  Belt-and-suspenders.
        if node.get("kind") and canonical_key(node["kind"]) == "secret":
            continue
        # Clamp to [0, 1]: pgvector <=> is cosine distance; with non-unit vectors
        # (e.g. StubEmbedder) 1.0 - distance can be slightly negative.
        score = max(0.0, min(1.0, score))
        results.append({"node": node, "score": score})
    return results
