"""Knowledge v3 (a45, review) — the lists of the knowledge page match their sources.

Every number that points to a list finds the same entries there: the "+n
weitere →" of a project card leads to the project list without commits (the
card shows none, commits appear in the pulse as pushes), the quick filter and
the context selector count what their click lists. An explicit
``?kind=commit`` still lists commits, the search finds them as well.
``?projekt=`` lists every direct member of the project — like "Inhalt nach
Art" on the project page, even if its display project is another one.
Counter 1 in the pulse and ``?seit=besuch`` show the same set since the acceptance
(a45 question 5), active entities only: ``tests/web/test_neu_seit_active.py``.
"""
from __future__ import annotations

import html
import re
from datetime import timedelta

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.embed.client import StubEmbedder
from ocellio.web.project_data import project_detail
from ocellio.web.knowledge_data import search_knowledge


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin German wording (task 06b09311); English is covered by the catalog."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)



async def _ago(pool, nid, *, created=None, updated=None):
    async with pool.acquire() as conn:
        if created is not None:
            await conn.execute("UPDATE nodes SET created_at = now() - $2::interval "
                               "WHERE id = $1::uuid", nid, created)
        if updated is not None:
            await conn.execute("UPDATE nodes SET updated_at = now() - $2::interval "
                               "WHERE id = $1::uuid", nid, updated)


async def _marker(pool, uid, days_ago: float):
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET pulse_seen_prev = now() - $2::interval, "
            "pulse_seen_last = now() - $2::interval + interval '1 hour' WHERE id = $1::uuid",
            uid, timedelta(days=days_ago))


async def _member(seed_node, seed_edge, project, **kw):
    nid = await seed_node(**kw)
    await seed_edge(nid, project, label="part_of")
    return nid


@pytest.fixture
def session(seed_user, mint_session):
    async def _make():
        uid = await seed_user()
        return uid, {COOKIE_NAME: await mint_session(uid)}
    return _make


def _hit_ids(page: str) -> list[str]:
    return re.findall(r'data-nb-for="([^"]+)"', page)


async def test_more_link_lists_the_card_rows_first_and_no_commits(
        pool, client_factory, session, seed_node, seed_edge):
    uid, cookies = await session()
    await _marker(pool, uid, 2)
    p = await seed_node(kind="project", title="Commitprojekt")
    await _ago(pool, p, created=timedelta(days=30), updated=timedelta(days=30))
    changes = []
    for i in range(6):
        n = await _member(seed_node, seed_edge, p, title=f"Änderung {i}")
        await _ago(pool, n, updated=timedelta(hours=i + 1))
        changes.append(n)                       # newest change first
    for i in range(30):                         # younger commits of one push
        await _member(seed_node, seed_edge, p, kind="commit", title=f"fix: Commit {i}")

    async with client_factory({**cookies, "ocellio_lang": "de"}) as c:
        start = await c.get("/entities")
        more = re.search(r'class="wx-gmore" href="([^"]+)"[^>]*>\+(\d+) weitere', start.text)
        assert more and more.group(2) == "2"
        target = await c.get(html.unescape(more.group(1)))

    assert target.status_code == 200
    assert "fix: Commit" not in target.text
    card = start.text.split('class="wx-group', 1)[1].split("</section>", 1)[0]
    card_ids = re.findall(r'href="/entities/([^"]+)"', card)
    assert card_ids == changes[:4]
    assert _hit_ids(target.text)[:6] == changes
    assert "<b>7 Treffer</b>" in target.text     # six changes + the project itself


async def test_browse_lists_commits_only_when_asked(pool, seed_node, seed_edge):
    emb = StubEmbedder()
    p = await seed_node(kind="project", title="Pushprojekt")
    note = await _member(seed_node, seed_edge, p, title="Notiz im Projekt")
    commit = await _member(seed_node, seed_edge, p, kind="commit", title="feat: Pushzeile")

    browse = await search_knowledge(pool, emb, q=None, kind=None, kontext="dev", page=0)
    assert commit not in {h["id"] for h in browse["hits"]}
    assert note in {h["id"] for h in browse["hits"]}
    assert "commit" not in {k["name"] for k in browse["facets"]["kinds"]}

    only = await search_knowledge(pool, emb, q=None, kind="commit", kontext=None, page=0)
    assert [h["id"] for h in only["hits"]] == [commit]
    # The search still finds commits (kind facet within the hits).
    found = await search_knowledge(pool, emb, q="pushzeile", kind=None, kontext=None, page=0)
    assert commit in {h["id"] for h in found["hits"]}


async def test_quick_filter_and_context_counts_match_their_lists(
        pool, client_factory, session, seed_node):
    _uid, cookies = await session()
    for i in range(3):
        await seed_node(title=f"Laborheft {i}", context="labor")
    for i in range(5):
        await seed_node(kind="commit", title=f"chore: Messlauf {i}", context="labor")

    async with client_factory({**cookies, "ocellio_lang": "de"}) as c:
        start = await c.get("/entities")
        liste = await c.get("/entities?kontext=labor")

    chips = start.text.split('class="chips wx-chips"', 1)[1].split("</div>", 1)[0]
    assert "kind=commit" not in chips and "kind=concept" in chips
    item = re.search(r'href="/entities\?kontext=labor">.*?class="sel-cnt">(\d+)<',
                     start.text, re.S)
    assert item and item.group(1) == "3"
    everything = re.search(r'class="sel-name">Alle Kontexte</span>\s*'
                           r'<span class="sel-cnt">(\d+)<', start.text)
    assert everything and everything.group(1) == "3"
    assert "<b>3 Treffer</b>" in liste.text


async def test_projekt_list_holds_every_member_like_the_project_page(
        pool, seed_node, seed_edge):
    emb = StubEmbedder()
    a = await seed_node(kind="project", title="Projekt A")
    b = await seed_node(kind="project", title="Projekt B")
    await _ago(pool, a, updated=timedelta(days=5))    # B is newer: display project B
    shared = await _member(seed_node, seed_edge, a, title="Gemeinsame Notiz")
    await seed_edge(shared, b, label="part_of")
    await _member(seed_node, seed_edge, a, title="Nur A")

    in_a = await search_knowledge(pool, emb, q=None, kind="concept", kontext=None, page=0, projekt=a)
    in_b = await search_knowledge(pool, emb, q=None, kind="concept", kontext=None, page=0, projekt=b)
    async with pool.acquire() as conn:
        page_a = await project_detail(conn, a)

    assert {h["title"] for h in in_a["hits"]} == {"Gemeinsame Notiz", "Nur A"}
    assert {h["title"] for h in in_b["hits"]} == {"Gemeinsame Notiz"}
    concept_a = next(g for g in page_a["kind_groups"] if g["kind"] == "concept")
    assert in_a["total"] == len(concept_a["entries"])
    # The row still names the display project; the facet counts every
    # membership (a node in two projects counts for both).
    assert next(h for h in in_a["hits"] if h["id"] == shared)["project_id"] == b
    assert {p["title"]: p["n"] for p in in_a["facets"]["projects"]} == {
        "Projekt A": 2, "Projekt B": 1}
    assert in_a["facets"]["orphans"] == 0


async def test_search_projekt_facet_counts_each_membership(pool, seed_node, seed_edge):
    emb = StubEmbedder()
    a = await seed_node(kind="project", title="Werk A")
    b = await seed_node(kind="project", title="Werk B")
    beide = await _member(seed_node, seed_edge, a, title="Basalt in beiden")
    await seed_edge(beide, b, label="part_of")
    await _member(seed_node, seed_edge, b, title="Basalt nur in B")
    await seed_node(title="Basalt ohne Projekt")

    r = await search_knowledge(pool, emb, q="basalt", kind=None, kontext=None, page=0)
    assert {p["title"]: p["n"] for p in r["facets"]["projects"]} == {"Werk B": 2, "Werk A": 1}
    assert r["facets"]["orphans"] == 1
    only_a = await search_knowledge(pool, emb, q="basalt", kind=None, kontext=None, page=0, projekt=a)
    assert [h["title"] for h in only_a["hits"]] == ["Basalt in beiden"]
    ohne = await search_knowledge(pool, emb, q="basalt", kind=None, kontext=None, page=0, projekt="ohne")
    assert [h["title"] for h in ohne["hits"]] == ["Basalt ohne Projekt"]


async def test_post_filter_on_a_full_window_says_so(pool, client_factory, session, seed_edge):
    """If ``?projekt=`` meets a full fusion window (200), the number counts
    only its hits — the row says so ("· unter den besten 200")."""
    _uid, cookies = await session()
    async with pool.acquire() as conn:
        p = await conn.fetchval(
            "INSERT INTO nodes (id, kind, title, body, properties, context, status, "
            "last_event_seq) VALUES (gen_random_uuid(), 'project', 'Fensterprojekt', '', "
            "'{}'::jsonb, 'dev', 'active', 0) RETURNING id::text")
        await conn.executemany(
            "INSERT INTO nodes (id, kind, title, body, properties, context, status, "
            "last_event_seq) VALUES (gen_random_uuid(), 'concept', $1, 'wolfram', "
            "'{}'::jsonb, 'dev', 'active', 0)",
            [(f"Wolfram Stück {i}",) for i in range(230)]
            + [(f"Wolfram Wolfram Wolfram Kern {i}",) for i in range(5)])
        kern = await conn.fetch("SELECT id::text AS id FROM nodes WHERE title LIKE '%Kern%'")
    for r in kern:
        await seed_edge(r["id"], p, label="part_of")

    async with client_factory({**cookies, "ocellio_lang": "de"}) as c:
        alle = await c.get("/entities?q=wolfram")
        im_projekt = await c.get(f"/entities?q=wolfram&projekt={p}")

    def line(page):
        return re.sub(r"<[^>]+>", "", re.search(
            r'class="wx-resultline">(.*?)</p>', page.text, re.S).group(1))

    assert line(alle).startswith("200+ Treffer") and "unter den besten" not in line(alle)
    assert line(im_projekt).startswith("5 Treffer")
    assert "· unter den besten 200" in line(im_projekt)
