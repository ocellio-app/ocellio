"""Lexical full-text search over nodes using the search_tsv generated column.

Column search_tsv is defined in migration 0004_search.sql and switched to the
'german' text-search config by migration 0023_search_german.sql as:
    setweight(to_tsvector('german', coalesce(title,'')), 'A') ||
    setweight(to_tsvector('german', coalesce(body,'')), 'B')
with a GIN index for fast @@ queries.  The query side below must use the same
'german' config so stemming matches the stored lexemes.

Character search (task 06b09311-f38e): Chinese, Japanese and Korean write
without spaces, so the text-search parser keeps a whole run of characters as
one token and a part of it never matches. A query with such characters also
matches title or body by substring (ILIKE, wildcards escaped). Words of other
languages need no extra path: the measurement in
tests/retrieval/test_content_languages.py finds English, Italian and Arabic
words through the same column.
"""
import re

import asyncpg
from ocellio.auth.scope import not_secret_sql
from ocellio.canon.canonical_key import canonical_key

# Han, Hiragana, Katakana, Hangul (incl. compatibility and extension blocks).
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af"
                  r"\uf900-\ufaff\U00020000-\U0002ffff]")


def needs_character_search(query: str) -> bool:
    return bool(_CJK.search(query))


def _like_pattern(query: str) -> str:
    escaped = query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


async def lexical_search(
    pool: asyncpg.Pool,
    query: str,
    *,
    contexts: list[str] | None = None,
    kinds: list[str] | None = None,
    limit: int = 10,
) -> list[dict]:
    """Full-text search over nodes.search_tsv (title weight-A, body weight-B).

    Returns a list of dicts, each:
        {"node": <node dict>, "score": <ts_rank float>}
    ordered by score descending.  Secret nodes (canonical_key(kind)=='secret')
    are excluded failure-closed.

    `contexts` (list of context strings) and `kinds` are optional pre-filters
    applied before ranking.  When contexts is provided, only nodes whose
    context is in the list are returned."""
    if not query.strip():
        return []

    # Build WHERE clauses incrementally. $1 = query, $2 = substring pattern
    # (NULL unless the query has CJK characters).
    match = "n.search_tsv @@ websearch_to_tsquery('german', $1)"
    like = ("($2::text IS NOT NULL AND (n.title ILIKE $2 OR coalesce(n.body, '') ILIKE $2))")
    clauses = [
        "n.status = 'active'",
        f"({match} OR {like})",
        # Exclude secrets: filter any row whose canonical_key(kind) == 'secret'.
        # SQL approximation of canonical_key: strip non-alnum, lowercase.
        # Python-side validation follows as authoritative belt-and-suspenders.
        not_secret_sql("n"),
    ]
    params: list = [query, _like_pattern(query) if needs_character_search(query) else None]
    i = 3  # next param index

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
               ts_rank(n.search_tsv, websearch_to_tsquery('german', $1))
               + CASE WHEN $2::text IS NOT NULL AND n.title ILIKE $2 THEN 0.1
                      WHEN $2::text IS NOT NULL AND coalesce(n.body, '') ILIKE $2 THEN 0.05
                      ELSE 0 END AS score
          FROM nodes n
         WHERE {where}
         ORDER BY score DESC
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
        results.append({"node": node, "score": score})
    return results
