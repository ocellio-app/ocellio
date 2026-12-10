"""Content in any language on the pages (task 06b09311-f38e).

The UI language never touches content: titles and bodies in German, English,
Italian, Chinese and Arabic come back unchanged on the entity page, in the
search, on the share page and in its Markdown and JSON exports. Content
surfaces carry dir="auto", so an Arabic title reads right to left inside the
left-to-right interface.
"""
import html
import json
import uuid

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.auth.tokens import hash_token

CORPUS = {
    "de": ("Verknüpfungen im Wissensgraph", "Die Anforderungen an die Suche wachsen."),
    "en": ("Running the deployment checklist", "Rollbacks are tested every quarter."),
    "it": ("Configurazione del server di posta", "Le impostazioni della casella sono cambiate."),
    "zh": ("知识图谱的检索性能", "向量搜索和关键词搜索一起使用。"),
    "ar": ("خطة النسخ الاحتياطي للخوادم", "يتم اختبار الاستعادة كل شهر."),
}


async def _share(pool, node_id, user_id):
    token = "sh_" + uuid.uuid4().hex[:32]
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO share_tokens (token_hash, user_id, node_id, context, allowed_kinds,
                                         expires_at)
               VALUES ($1, $2::uuid, $3::uuid, 'dev', NULL, now() + interval '1 hour')""",
            hash_token(token), user_id, node_id)
    return token


@pytest.mark.asyncio
@pytest.mark.parametrize("ui", ["en", "de"])
@pytest.mark.parametrize("lang", list(CORPUS))
async def test_entity_page_shows_content_unchanged_with_auto_direction(
        client_factory, seed_user, mint_session, seed_node, ui, lang):
    title, body = CORPUS[lang]
    nid = await seed_node(title=title, body=body)
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok, "ocellio_lang": ui}) as c:
        r = await c.get(f"/entities/{nid}")
    assert r.status_code == 200
    page = html.unescape(r.text)
    assert f'<h1 class="doc-title" dir="auto">{title}</h1>' in page
    assert body in page
    assert '<div class="doc-body markdown-body" dir="auto">' in r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("lang,query", [("zh", "检索"), ("ar", "النسخ"), ("it", "posta")])
async def test_search_page_finds_content_by_its_own_words(
        client_factory, seed_user, mint_session, seed_node, lang, query):
    for title, body in CORPUS.values():
        await seed_node(title=title, body=body)
    tok = await mint_session(await seed_user())
    async with client_factory({COOKIE_NAME: tok}) as c:
        r = await c.get("/entities", params={"q": query})
    assert r.status_code == 200
    assert CORPUS[lang][0] in html.unescape(r.text)


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["", "raw", "raw=json"])
async def test_share_page_and_exports_keep_content(pool, client_factory, seed_user, seed_node,
                                                   fmt):
    uid = await seed_user()
    for lang in ("zh", "ar"):
        title, body = CORPUS[lang]
        nid = await seed_node(title=title, body=body)
        token = await _share(pool, nid, uid)
        async with client_factory() as c:
            r = await c.get(f"/share/{token}" + (f"?{fmt}" if fmt else ""))
        assert r.status_code == 200, r.text[:200]
        if fmt == "raw=json":
            data = json.loads(r.text)
            assert data["title"] == title and data["body"] == body
        else:
            text = html.unescape(r.text)
            assert title in text and body in text
            if not fmt:
                assert f'<h1 dir="auto">{title}</h1>' in text
