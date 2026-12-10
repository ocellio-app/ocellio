"""Knowledge v3 (a45, spec 2026-09-29 §5.2) — GET /entities over HTTP.

Start view: "Neu & geändert seit {marker} · nach Projekt", "Gut vernetzt"
(ADR G4), quick filter. ``?seit=besuch`` (target of counter 1 in the pulse) shows
only the entities created after the marker and only reads the marker — only
/pulse writes it (plan B1). Search: active row with sorting, hits as
expander with relevance bar from the RRF score, facets within the
hits. A secret appears nowhere — not as a hit, not in a
facet, not as "Gut vernetzt".
"""
from __future__ import annotations

import re
from datetime import timedelta

import pytest

from ocellio.auth.sessions import COOKIE_NAME
from ocellio.web.pulse_data import project_color_idx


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


async def _marker(pool, uid, days_ago: float | None):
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
    async def _make(**kw):
        uid = await seed_user(**kw)
        return uid, {COOKIE_NAME: await mint_session(uid)}
    return _make


async def test_start_groups_changes_since_marker_by_project(pool, client_factory, session,
                                                           seed_node, seed_edge):
    uid, cookies = await session()
    await _marker(pool, uid, 2)
    p = await seed_node(kind="project", title="Werkhalle")
    await _ago(pool, p, created=timedelta(days=30), updated=timedelta(days=30))
    await _member(seed_node, seed_edge, p, kind="decision", title="Frische Entscheidung")
    alt = await _member(seed_node, seed_edge, p, title="Alte Notiz überarbeitet")
    await _ago(pool, alt, created=timedelta(days=9))
    async with client_factory({**cookies, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities")
    assert r.status_code == 200
    assert "Neu & geändert seit" in r.text and "nach Projekt" in r.text
    group = r.text.split('class="wx-group', 1)[1].split("</section>", 1)[0]
    assert "Werkhalle" in group and "1 neu · 1 geändert" in group
    assert f"pjb-{project_color_idx(p)}" in group
    assert f'href="/projects/{p}"' in group
    assert "Frische Entscheidung" in group and "Alte Notiz überarbeitet" in group
    assert group.count('class="wx-new"') == 1          # NEU only for the created one
    assert "Zuletzt geändert" not in r.text


async def test_start_without_marker_shows_latest(client_factory, session, seed_node):
    _uid, cookies = await session()
    await seed_node(title="Einzige Notiz")
    async with client_factory({**cookies, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities")
    assert "Zuletzt geändert" in r.text and "Einzige Notiz" in r.text
    assert "Neu &amp; geändert" not in r.text


async def test_start_shows_hubs_without_secrets_or_projects(client_factory, session,
                                                           seed_node, seed_edge):
    _uid, cookies = await session()
    hub = await seed_node(title="Knotenpunkt")
    proj = await seed_node(kind="project", title="Riesenprojekt")
    secret = await seed_node(kind="secret", title="Geheimer Knoten")
    for i in range(3):
        peer = await seed_node(title=f"Anlieger {i}")
        await seed_edge(hub, peer)
        await seed_edge(peer, proj, label="part_of")
        await seed_edge(secret, peer)
    for i in range(5):
        await seed_edge(await seed_node(kind="secret", title=f"Tresor {i}"), hub)
    async with client_factory({**cookies, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities")
    side = r.text.split('aria-label="Gut vernetzt"', 1)[1].split("</section>", 1)[0]
    assert "Knotenpunkt" in side and "3\xa0Kanten" in side   # number and word never wrap apart
    assert "Riesenprojekt" not in side
    assert "Geheim" not in r.text and "Tresor" not in r.text


async def test_seit_besuch_lists_only_new_and_never_moves_the_marker(
        pool, client_factory, session, seed_node, seed_edge):
    uid, cookies = await session()
    await _marker(pool, uid, 2)
    p = await seed_node(kind="project", title="Baustelle")
    await _ago(pool, p, created=timedelta(days=30))
    await _member(seed_node, seed_edge, p, title="Neu seit Besuch")
    alt = await _member(seed_node, seed_edge, p, title="Vor dem Besuch")
    await _ago(pool, alt, created=timedelta(days=5))
    await _member(seed_node, seed_edge, p, kind="secret", title="Geheim und neu")
    async with pool.acquire() as conn:
        before = await conn.fetchrow(
            "SELECT pulse_seen_prev, pulse_seen_last FROM users WHERE id = $1::uuid", uid)
    async with client_factory({**cookies, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities?seit=besuch")
    async with pool.acquire() as conn:
        after = await conn.fetchrow(
            "SELECT pulse_seen_prev, pulse_seen_last FROM users WHERE id = $1::uuid", uid)
    assert after == before                          # only read (plan B1)
    assert r.status_code == 200
    assert "Neu seit Besuch" in r.text
    assert "Vor dem Besuch" not in r.text and "Geheim" not in r.text
    assert "1 neue Entität" in r.text
    assert 'class="fa-token"' in r.text and "Neu seit" in r.text
    assert 'href="/entities"' in r.text             # token × leads back


async def test_seit_besuch_without_marker_uses_14_days(client_factory, session, seed_node,
                                                      pool):
    _uid, cookies = await session()
    await seed_node(title="Vor zwei Tagen")
    alt = await seed_node(title="Vor drei Wochen")
    await _ago(pool, alt, created=timedelta(days=21))
    async with client_factory({**cookies, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities?seit=besuch")
    assert "Vor zwei Tagen" in r.text and "Vor drei Wochen" not in r.text
    assert "letzten 14 Tage" in r.text


async def test_search_rows_facets_relevance_and_sort(client_factory, session, seed_node,
                                                    seed_edge):
    _uid, cookies = await session()
    p1 = await seed_node(kind="project", title="Leuchtturm")
    await _member(seed_node, seed_edge, p1, title="Saphir Saphir Saphir Saphir")
    await _member(seed_node, seed_edge, p1, kind="task", title="Saphir Aufgabe")
    await seed_node(title="Saphir ohne Projekt", context="ops")
    await _member(seed_node, seed_edge, p1, kind="secret", title="Saphir Tresor")
    async with client_factory({**cookies, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities?q=saphir")
        r_date = await c.get("/entities?q=saphir&sort=datum")
    assert r.status_code == 200
    assert r.text.count('<details class="wx-hit') == 3
    widths = [int(w) for w in re.findall(r'class="wx-rfill w-(\d+)"', r.text)]
    assert widths and widths[0] == 100 and widths == sorted(widths, reverse=True)
    assert "lexikalisch + Vektor (RRF)" in r.text
    # Sorting: relevance active, date as a link (and vice versa)
    assert 'href="/entities?q=saphir&amp;sort=datum"' in r.text
    assert 'href="/entities?q=saphir"' in r_date.text
    # Facets within the hits; link sets projekt and keeps q
    facets = r.text.split('id="wx-facets"', 1)[1]
    assert f'href="/entities?q=saphir&amp;projekt={p1}"' in facets
    assert "Leuchtturm" in facets and "Ohne Projekt" in facets
    assert 'href="/entities?q=saphir&amp;kind=task"' in facets
    assert 'href="/entities?q=saphir&amp;kontext=ops"' in facets
    assert "secret" not in facets.lower() and "Tresor" not in r.text
    # Expander: excerpt, open, edge explorer, peek, lazy neighbours
    assert 'data-nb-for="' in r.text and 'class="fx-peek"' in r.text
    assert f'href="/projects/{p1}">Kanten-Explorer' in r.text


async def test_projekt_filter_token_and_total(client_factory, session, seed_node, seed_edge):
    _uid, cookies = await session()
    p1 = await seed_node(kind="project", title="Hafen")
    for i in range(3):
        await _member(seed_node, seed_edge, p1, kind="task", title=f"Hafenaufgabe {i}")
    for i in range(4):
        await seed_node(kind="task", title=f"Andere Aufgabe {i}")
    async with client_factory({**cookies, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/entities?projekt={p1}&kind=task")
        r_bad = await c.get("/entities?projekt=kein-projekt&kind=task")
    assert "3 Treffer" in r.text
    assert "Andere Aufgabe" not in r.text
    tokens = r.text.split('filter-active', 1)[1].split("</div>", 1)[0]
    assert "Hafen" in tokens and 'href="/entities?kind=task"' in tokens
    assert "7 Treffer" in r_bad.text                 # unknown project: ignored


async def test_empty_result_names_filters_and_offers_reset(client_factory, session,
                                                          seed_node):
    _uid, cookies = await session()
    await seed_node(kind="concept", title="Basalt Notiz", context="dev")
    async with client_factory({**cookies, "ocellio_lang": "de"}) as c:
        r = await c.get("/entities?q=basalt&kind=task")
    empty = r.text.split('wx-empty">', 1)[1].split("</p>", 1)[0]
    assert "Keine Treffer" in empty and "Art task" in empty
    assert 'href="/entities?q=basalt"' in empty      # reset filter, search stays


@pytest.mark.parametrize("path", ["/entities", "/entities?q=alpha", "/entities?seit=besuch",
                                  "/entities?kind=concept&sort=datum"])
async def test_no_inline_style_in_any_mode(client_factory, session, seed_node, seed_edge,
                                           path):
    _uid, cookies = await session()
    p = await seed_node(kind="project", title="Alpha-Projekt")
    await _member(seed_node, seed_edge, p, title="Alpha")
    async with client_factory({**cookies, "ocellio_lang": "de"}) as c:
        r = await c.get(path)
    assert r.status_code == 200
    assert "style=" not in r.text


async def test_global_facets_load_only_for_the_start_view(client_factory, session, seed_node,
                                                         monkeypatch):
    """Quick filter and context selection exist only in the start view —
    search and filtered list save the two GROUP-BY scans."""
    from ocellio.web import knowledge_view

    calls = []
    real = knowledge_view.knowledge_facets

    async def counting(pool):
        calls.append(1)
        return await real(pool)

    monkeypatch.setattr(knowledge_view, "knowledge_facets", counting)
    _uid, cookies = await session()
    await seed_node(title="Alpha")
    async with client_factory({**cookies, "ocellio_lang": "de"}) as c:
        for path in ("/entities?q=alpha", "/entities?kind=concept", "/entities?seit=besuch"):
            assert (await c.get(path)).status_code == 200
        assert calls == []
        start = await c.get("/entities")
    assert start.status_code == 200 and calls == [1]
    assert 'class="chips wx-chips"' in start.text


async def test_meta_lines_carry_a_title_and_never_break_before_a_dot(
        pool, client_factory, session, seed_node, seed_edge):
    """The meta line is truncated on desktop — the full text is in the title
    (a41 lesson); on mobile it never breaks before a separator (protected
    space before "·")."""
    uid, cookies = await session()
    await _marker(pool, uid, 2)
    p = await seed_node(kind="project", title="Kalibrier- und Mandantenportal mit Überlänge")
    await _ago(pool, p, created=timedelta(days=30), updated=timedelta(days=30))
    await _member(seed_node, seed_edge, p, title="Basalt Meta", context="labor")
    async with client_factory({**cookies, "ocellio_lang": "de"}) as c:
        pages = [(await c.get(path)).text for path in ("/entities", "/entities?q=basalt")]
    for page in pages:
        opens = re.findall(r'<span class="wx-meta"([^>]*)>', page)
        assert opens and all(' title="' in attrs for attrs in opens)
        for seg in re.findall(r'<span class="wx-meta"[^>]*>(.*?)class="wx-', page, re.S):
            assert "·" in seg and " ·" not in seg
    assert ('title="concept · ● Kalibrier- und Mandantenportal mit Überlänge · labor · '
            '1\u00a0Kante"') in pages[1]
