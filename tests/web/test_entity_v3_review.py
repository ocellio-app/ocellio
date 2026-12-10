"""Pulse v3 a44 — review findings of the entity page (spec §5.5, §6): the
version link of the meta line only points to an existing history, the
neighbourhood and the filter pills disappear without connections (hide right-hand
blocks without content), the origin line names the supersession, a
plain date in the as-of field appears without a time, and the as-of banner says
that the project assignment also shows today's state."""
from __future__ import annotations

import json
import re

import pytest
from uuid_extensions import uuid7

from ocellio.auth.sessions import COOKIE_NAME


async def _get(client_factory, mint_session, uid, path):
    async with client_factory({COOKIE_NAME: await mint_session(uid), "ocellio_lang": "de"}) as c:
        r = await c.get(path)
    assert r.status_code == 200
    return r.text


async def _created_event(pool, node_id):
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO events (id, event_type, target, target_id, payload,
                                   context, actor, source)
               VALUES ($1::uuid, 'node_created', 'node', $2::uuid, $3::jsonb, 'dev',
                       'system', 'test')""",
            str(uuid7()), node_id, json.dumps({}))


def _meta(html: str) -> str:
    return re.search(r'<div class="doc-meta">(.*?)</div>', html, re.S).group(1)


@pytest.mark.asyncio
async def test_version_links_to_the_history_only_when_there_is_one(
        client_factory, pool, mint_session, seed_node, seed_user):
    uid = await seed_user()
    bare = await seed_node(title="Ohne Verlauf")
    html = await _get(client_factory, mint_session, uid, f"/entities/{bare}")
    assert 'id="history"' not in html
    meta = _meta(html)
    assert "<strong>v1</strong>" in meta
    assert 'href="#history"' not in meta            # no link into the void

    logged = await seed_node(title="Mit Verlauf")
    await _created_event(pool, logged)
    html = await _get(client_factory, mint_session, uid, f"/entities/{logged}")
    assert 'id="history"' in html
    assert re.search(r'<a class="doc-v" href="#history"><strong>v1</strong></a>',
                     _meta(html))


@pytest.mark.asyncio
async def test_empty_entity_hides_the_neighbourhood_and_the_pills(
        client_factory, mint_session, seed_node, seed_user):
    lonely = await seed_node(title="Ganz allein")
    html = await _get(client_factory, mint_session, await seed_user(), f"/entities/{lonely}")
    assert "Noch keine Verbindungen." in html          # the sentence stays on the left
    assert "data-ego-focus" not in html                # no empty card on the right
    assert 'class="seg"' not in html                   # no filters without rows


@pytest.mark.asyncio
async def test_secret_only_peer_counts_as_empty(
        client_factory, mint_session, seed_node, seed_edge, seed_user):
    n = await seed_node(title="Nur Geheimes daneben")
    s = await seed_node(kind="secret", title="Tresor")
    await seed_edge(n, s, label="depends_on")
    html = await _get(client_factory, mint_session, await seed_user(), f"/entities/{n}")
    assert "data-ego-focus" not in html and 'class="seg"' not in html


@pytest.mark.asyncio
async def test_provenance_alone_counts_as_a_connection(
        client_factory, mint_session, seed_node, seed_edge, seed_user):
    n = await seed_node(title="Abgeleitet")
    src = await seed_node(title="Quelle")
    await seed_edge(n, src, label="derived_from")
    html = await _get(client_factory, mint_session, await seed_user(), f"/entities/{n}")
    assert f'data-ego-focus="{n}"' in html
    assert 'class="seg"' in html                       # q3: provenance counts too


@pytest.mark.asyncio
async def test_connected_entity_keeps_neighbourhood_and_pills(
        client_factory, mint_session, seed_node, seed_edge, seed_user):
    n = await seed_node(title="Vernetzt")
    b = await seed_node(title="Nachbar")
    await seed_edge(b, n, label="depends_on")
    html = await _get(client_factory, mint_session, await seed_user(), f"/entities/{n}")
    assert f'data-ego-focus="{n}"' in html
    assert 'class="seg"' in html


def _origin(html: str) -> str:
    return html[html.index('class="origin-row'):html.index("doc-body")]


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["supersedes", "superseded_by"])
async def test_origin_line_names_the_successor_first(
        client_factory, mint_session, seed_node, seed_edge, seed_user, stored):
    """On mobile the supersession only appeared after about 2,200 px (provenance below):
    the origin line below the meta line now names it first —
    no matter in which direction the edge is stored."""
    old = await seed_node(title="Alte Regel")
    new = await seed_node(title="Neue Regel")
    src = await seed_node(title="Grundlage")
    if stored == "supersedes":
        await seed_edge(new, old, label="supersedes")
    else:
        await seed_edge(old, new, label="superseded_by")
    await seed_edge(old, src, label="derived_from")
    uid = await seed_user()
    origin = _origin(await _get(client_factory, mint_session, uid, f"/entities/{old}"))
    assert re.search(rf'ersetzt durch <a href="/entities/{new}">Neue Regel</a>', origin)
    assert origin.index("ersetzt durch") < origin.index("abgeleitet von")
    back = _origin(await _get(client_factory, mint_session, uid, f"/entities/{new}"))
    assert re.search(rf'ersetzt <a href="/entities/{old}">Alte Regel</a>', back)
    assert "ersetzt durch" not in back


@pytest.mark.asyncio
async def test_origin_line_takes_the_primary_successor_like_the_trail(
        client_factory, mint_session, seed_node, seed_edge, seed_user):
    old = await seed_node(title="Stamm")
    await seed_edge(await seed_node(title="Zweig B"), old, label="supersedes")
    await seed_edge(await seed_node(title="Zweig A"), old, label="supersedes")
    origin = _origin(await _get(client_factory, mint_session, await seed_user(),
                                f"/entities/{old}"))
    assert "Zweig A" in origin and "Zweig B" not in origin    # like trail step="next"


def _banner(html: str) -> str:
    return re.search(r'<div class="asof-banner">(.*?)</div>', html, re.S).group(1)


@pytest.mark.asyncio
async def test_date_only_as_of_shows_the_day_without_a_time(
        client_factory, mint_session, seed_node, seed_user):
    """The date field sends "2026-09-20" (parse_as_of: 00:00 UTC); the
    display in Berlin read "20.09. 02:00". A plain day stays a day."""
    n = await seed_node(title="Tagesstand")
    html = await _get(client_factory, mint_session, await seed_user(),
                      f"/entities/{n}?as_of=2026-09-20")
    banner = _banner(html)
    assert re.search(r"Stand <strong>20\.09\.(2026)?</strong>", banner), banner
    assert "02:00" not in banner
    assert 'value="2026-09-20"' in html


@pytest.mark.asyncio
async def test_as_of_banner_says_the_project_assignment_is_todays(
        client_factory, mint_session, seed_node, seed_user):
    """Cross badges and project tag read today's part_of edges, the
    connections the historical state — the banner says so."""
    n = await seed_node(title="Zeitreise mit Projekt")
    banner = _banner(await _get(client_factory, mint_session, await seed_user(),
                                f"/entities/{n}?as_of=2026-09-20T16:41:00%2B00:00"))
    assert "Knotenfelder und Projektzuordnung zeigen den heutigen Stand" in banner


@pytest.mark.asyncio
async def test_history_lists_node_events_only(
        client_factory, pool, mint_session, seed_node, seed_edge, seed_user):
    """Edge events (target = 'edge') do not belong in the history of the
    entity; an action "Verknüpft" therefore does not exist."""
    a = await seed_node(title="Mit Kante")
    edge = await seed_edge(a, await seed_node(title="Gegenüber"), label="depends_on")
    await _created_event(pool, a)
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO events (id, event_type, target, target_id, payload,
                                   context, actor, source)
               VALUES ($1::uuid, 'edge_created', 'edge', $2::uuid, $3::jsonb, 'dev',
                       'system', 'test')""",
            str(uuid7()), edge, json.dumps({"src_id": a}))
    html = await _get(client_factory, mint_session, await seed_user(), f"/entities/{a}")
    hist = html[html.index('id="history"'):]
    assert re.findall(r'class="hist-action">([^<]+)<', hist) == ["Angelegt"]
    assert "hist-ev-linked" not in hist


@pytest.mark.asyncio
async def test_entity_page_uses_the_shared_page_frame(
        client_factory, mint_session, seed_node, seed_user):
    """Pulse, knowledge and projects sit in .shell (1200 px, 16/24 px margin);
    without it the content edge jumped when switching pulse → entity."""
    n = await seed_node(title="Im Rahmen")
    html = await _get(client_factory, mint_session, await seed_user(), f"/entities/{n}")
    assert '<div class="ed-page shell">' in html
