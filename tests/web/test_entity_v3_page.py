"""Puls v3 a44 — entity page, head, history and date values (spec §5.5,
plan B9/E): breadcrumbs "← {project}" or "← Knowledge", project tag and
"NEW since you" via the read (never advanced) visit marker, meta line
"updated {rel} by {actor}", history rows as a link to
``/graph?as_of=…&focus=…`` with localized action and event color, all dates
via web/timefmt (DD.MM., HH:MM, never ISO in the text), no tab active (§4.1)."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from uuid_extensions import uuid7

from ocellio.auth.sessions import COOKIE_NAME


async def _get(client_factory, mint_session, uid, path):
    async with client_factory({COOKIE_NAME: await mint_session(uid), "ocellio_lang": "de"}) as c:
        r = await c.get(path)
    assert r.status_code == 200
    return r.text


async def _event(pool, node_id, event_type, *, actor="system", payload=None,
                 at: datetime | None = None):
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO events (id, event_type, target, target_id, payload,
                                   context, actor, source, created_at)
               VALUES ($1::uuid, $2, 'node', $3::uuid, $4::jsonb, 'dev', $5, 'test',
                       coalesce($6, now()))""",
            str(uuid7()), event_type, node_id, json.dumps(payload or {}), actor, at)


async def _marker(pool, uid, delta: timedelta):
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET pulse_seen_prev = now() + $2::interval "
                           "WHERE id = $1::uuid", uid, delta)
        return await conn.fetchval("SELECT pulse_seen_prev FROM users WHERE id = $1::uuid",
                                   uid)


def _crumbs(html: str) -> str:
    return html[html.index('class="ph-crumb"'):html.index("doc-title")]


@pytest.mark.asyncio
async def test_crumb_leads_back_to_the_project(
        client_factory, mint_session, seed_node, seed_edge, seed_user):
    p = await seed_node(kind="project", title="Projekt Kranich")
    n = await seed_node(title="Mitglied")
    await seed_edge(n, p, label="part_of")
    html = await _get(client_factory, mint_session, await seed_user(), f"/entities/{n}")
    crumb = _crumbs(html)
    assert re.search(rf'<a class="crumb-back" href="/entities/{p}">← Projekt Kranich</a>',
                     crumb)
    # Project tag in the badge row: dot in project color + title, link to the project page
    assert re.search(rf'<a class="pj-tag pjb-[0-4]" href="/projects/{p}">'
                     r'<span class="pj-pt" aria-hidden="true"></span>Projekt Kranich</a>', html)


@pytest.mark.asyncio
async def test_crumb_without_project_leads_to_wissen(
        client_factory, mint_session, seed_node, seed_user):
    n = await seed_node(title="Freie Notiz")
    html = await _get(client_factory, mint_session, await seed_user(), f"/entities/{n}")
    assert '<a class="crumb-back" href="/entities">← Wissen</a>' in _crumbs(html)
    assert "pj-tag" not in html


@pytest.mark.asyncio
async def test_new_badge_reads_the_viewer_marker_without_moving_it(
        client_factory, pool, mint_session, seed_node, seed_user):
    n = await seed_node(title="Frisch angelegt")
    fresh, seen = await seed_user(), await seed_user()
    before = await _marker(pool, fresh, timedelta(days=-1))
    await _marker(pool, seen, timedelta(hours=1))            # looked after the creation
    html = await _get(client_factory, mint_session, fresh, f"/entities/{n}")
    assert '<span class="new-tag">NEU seit dir</span>' in html
    assert "NEU seit dir" not in await _get(client_factory, mint_session, seen,
                                             f"/entities/{n}")
    async with pool.acquire() as conn:            # only /pulse advances the marker
        after = await conn.fetchval("SELECT pulse_seen_prev FROM users WHERE id = $1::uuid",
                                    fresh)
    assert after == before


@pytest.mark.asyncio
async def test_meta_line_names_updater_and_uses_timefmt(
        client_factory, pool, mint_session, seed_node, seed_user):
    uid = await seed_user()
    n = await seed_node(title="Alt und bearbeitet")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE nodes SET updated_by = $2, version = 4, "
                           "updated_at = now() - interval '40 days' WHERE id = $1::uuid",
                           n, uid)
        now = await conn.fetchval("SELECT now()")
    html = await _get(client_factory, mint_session, uid, f"/entities/{n}")
    meta = re.search(r'<div class="doc-meta">(.*?)</div>', html, re.S).group(1)
    day = (now - timedelta(days=40)).astimezone(timezone.utc)
    assert re.search(r"aktualisiert <strong>\d\d\.\d\d\.(\d{4})?</strong> von "
                     r"<strong>Human</strong>", meta), meta
    assert "v4" in meta and "0 Verbindungen" in meta
    text = re.sub(r'(href|datetime|value)="[^"]*"', "", html)
    assert day.strftime("%Y-%m-%d") not in text   # no ISO in the text any more


@pytest.mark.asyncio
async def test_history_rows_link_to_the_graph_at_that_time(
        client_factory, pool, mint_session, seed_node, seed_user):
    uid = await seed_user()
    n = await seed_node(title="Mit Verlauf")
    at = datetime(2026, 9, 20, 16, 41, tzinfo=timezone.utc)
    await _event(pool, n, "node_created", actor=uid, at=at)
    await _event(pool, n, "node_updated", actor="laptop-agent",
                 payload={"patch": {"body": "x"}}, at=at + timedelta(hours=1))
    html = await _get(client_factory, mint_session, uid, f"/entities/{n}")
    hist = html[html.index('id="history"'):]
    links = re.findall(r'<a class="hist-row hist-ev-(\w+)" href="([^"]+)"', hist)
    assert [cls for cls, _h in links] == ["updated", "created"]
    for _cls, href in links:
        parts = urlsplit(href.replace("&amp;", "&"))
        assert parts.path == "/graph"
        q = parse_qs(parts.query)
        assert q["focus"] == [n]
        assert datetime.fromisoformat(unquote(q["as_of"][0])).tzinfo is not None
    created_href = links[1][1].replace("&amp;", "&")
    assert datetime.fromisoformat(parse_qs(urlsplit(created_href).query)["as_of"][0]) == at
    assert "Im Graphen zu diesem Zeitpunkt öffnen" in hist
    # localized action, date per timefmt (Berlin: 18:41), actor resolved
    assert ">Angelegt<" in hist and ">Aktualisiert<" in hist
    assert "20.09. 18:41" in hist or "20.09.2026 18:41" in hist
    assert "2026-09-20" not in re.sub(r'(href|datetime)="[^"]*"', "", hist)


@pytest.mark.asyncio
@pytest.mark.parametrize(("event_type", "label", "cls"), [
    ("node_archived", "Archiviert", "other"),
    ("node_merged", "Merge", "other"),
    ("revert", "Rückgängig", "other"),
])
@pytest.mark.german_ui
async def test_history_labels_other_actions(
        client_factory, pool, mint_session, seed_node, seed_user, event_type, label, cls):
    n = await seed_node(title="Sonderfall")
    await _event(pool, n, event_type)
    html = await _get(client_factory, mint_session, await seed_user(), f"/entities/{n}")
    hist = html[html.index('id="history"'):]
    assert re.search(rf'<a class="hist-row hist-ev-{cls}"', hist)
    assert f">{label}<" in hist


@pytest.mark.asyncio
async def test_as_of_banner_uses_timefmt(client_factory, mint_session, seed_node, seed_user):
    n = await seed_node(title="Zeitreise")
    html = await _get(client_factory, mint_session, await seed_user(),
                      f"/entities/{n}?as_of=2026-09-20T16:41:00%2B00:00")
    banner = re.search(r'<div class="asof-banner">(.*?)</div>', html, re.S).group(1)
    assert "20.09.2026 18:41" in banner or "20.09. 18:41" in banner
    # the date field keeps the day (attribute, ISO allowed)
    assert 'value="2026-09-20"' in html


@pytest.mark.asyncio
async def test_no_primary_tab_is_active_on_the_entity_page(
        client_factory, mint_session, seed_node, seed_user):
    n = await seed_node(title="Ohne Tab")
    html = await _get(client_factory, mint_session, await seed_user(), f"/entities/{n}")
    nav = html[html.index('<nav class="topnav">'):html.index("</nav>")]
    assert "is-active" not in nav


@pytest.mark.asyncio
async def test_rendered_page_has_no_inline_style(
        client_factory, mint_session, seed_node, seed_edge, seed_user):
    p = await seed_node(kind="project", title="Stilprojekt")
    n = await seed_node(title="Ohne Inline-Stil")
    b = await seed_node(title="Anderswo")
    q = await seed_node(kind="project", title="Anderes Projekt")
    await seed_edge(n, p, label="part_of")
    await seed_edge(b, q, label="part_of")
    await seed_edge(n, b, label="mentions")
    for query in ("", "?verb=cross", "?verb=in"):
        html = await _get(client_factory, mint_session, await seed_user(),
                          f"/entities/{n}{query}")
        assert not re.search(r"\sstyle\s*=", html)
        assert "<script>" not in html
