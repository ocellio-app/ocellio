"""Content in any language (task 06b09311-f38e): ocellio is the container.

A small corpus in German, English, Italian, Chinese and Arabic. Each entry
must come back from the lexical search for a word of its own language, and a
Chinese title must be found by a part of it (Chinese has no spaces between
words). German inflection keeps working (test_lexical_german.py).
"""
import pytest

from ocellio.core.nodes import create_node
from ocellio.domain.events import CreateNode
from ocellio.retrieval.lexical import lexical_search

CORPUS = {
    "de": ("Verknüpfungen im Wissensgraph", "Die Anforderungen an die Suche wachsen."),
    "en": ("Running the deployment checklist", "Rollbacks are tested every quarter."),
    "it": ("Configurazione del server di posta", "Le impostazioni della casella sono cambiate."),
    "zh": ("知识图谱的检索性能", "向量搜索和关键词搜索一起使用。"),
    "ar": ("خطة النسخ الاحتياطي للخوادم", "يتم اختبار الاستعادة كل شهر."),
}


async def _seed(pool):
    ids = {}
    for lang, (title, body) in CORPUS.items():
        node = await create_node(pool, CreateNode(title=title, body=body, context="dev"),
                                 actor="t")
        ids[lang] = str(node["id"]) if isinstance(node, dict) else str(node.id)
    return ids


def _titles(hits):
    return [h["node"]["title"] for h in hits]


@pytest.mark.parametrize("lang,query", [
    ("de", "Verknüpfung"),            # German stem: singular finds the plural
    ("en", "deployment"),
    ("en", "checklist"),
    ("it", "configurazione"),
    ("it", "posta"),
    ("zh", "知识图谱的检索性能"),        # the whole title
    ("ar", "النسخ"),
    ("ar", "الاستعادة"),             # a word of the body
])
async def test_every_language_is_found_by_its_own_words(pool, lang, query):
    await _seed(pool)
    hits = await lexical_search(pool, query, limit=10)
    assert CORPUS[lang][0] in _titles(hits), (lang, query, _titles(hits))


@pytest.mark.parametrize("query", ["检索", "知识图谱", "关键词搜索"])
async def test_chinese_is_found_by_a_part_of_the_text(pool, query):
    await _seed(pool)
    hits = await lexical_search(pool, query, limit=10)
    assert CORPUS["zh"][0] in _titles(hits), (query, _titles(hits))


async def test_content_comes_back_unchanged(pool):
    await _seed(pool)
    async with pool.acquire() as conn:
        rows = {r["title"]: r["body"] for r in await conn.fetch(
            "SELECT title, body FROM nodes WHERE context = 'dev'")}
    for title, body in CORPUS.values():
        assert rows[title] == body


async def test_character_search_escapes_wildcards_and_skips_secrets(pool):
    await create_node(pool, CreateNode(title="检索笔记", body="x", context="dev"), actor="t")
    await create_node(pool, CreateNode(title="检索密钥", body="x", kind="secret", context="dev"),
                      actor="t")
    assert _titles(await lexical_search(pool, "检索", limit=10)) == ["检索笔记"]
    # "%" and "_" are literal characters, not wildcards.
    assert await lexical_search(pool, "检%", limit=10) == []
    assert await lexical_search(pool, "检_笔记", limit=10) == []


async def test_a_title_hit_ranks_before_a_body_hit(pool):
    await create_node(pool, CreateNode(title="周报", body="提到检索", context="dev"), actor="t")
    await create_node(pool, CreateNode(title="检索方案", body="无关", context="dev"), actor="t")
    assert _titles(await lexical_search(pool, "检索", limit=10)) == ["检索方案", "周报"]
