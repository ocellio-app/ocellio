"""Pulse v3 a41: the /pulse page per spec §5.1 (plan E) — default project,
?projekt=ohne, max. 8 tiles + "+n weitere", tile links with akteur/typ, one
event resolution per request, decisions for admins only, no inline styles,
marker header line, secret guardrail, expander markup, older days."""
from __future__ import annotations

import re
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest
from uuid_extensions import uuid7

from ocellio.web import edge_data, pulse as pulse_page, pulse_data, timefmt


@pytest.fixture(autouse=True)
def _german_ui():
    """These cases pin the German date/time formats (task 06b09311)."""
    from ocellio.web import i18n
    token = i18n.set_locale("de")
    yield
    i18n._current.reset(token)


_PROPOSAL_SQL = (
    "INSERT INTO proposals (id, action_type, payload, confidence, rationale, "
    "proposed_by, target_refs, context) VALUES (gen_random_uuid(),'merge', "
    "'{}'::jsonb,0.9,'dup','curator',ARRAY[$1::uuid],'dev')")


async def _project(seed_node, seed_edge, seed_event, title: str, n: int,
                   *, actor: str = "a1", created_at=None) -> str:
    proj = await seed_node(kind="project", title=title)
    for i in range(n):
        doc = await seed_node(kind="document", title=f"{title} Doc {i}")
        await seed_edge(doc, proj, label="part_of")
        await seed_event(doc, event_type="node_created", actor=actor, created_at=created_at)
    return proj


async def _get(client_factory, mint_session, uid, path="/pulse"):
    async with client_factory(cookies={"ocellio_session": await mint_session(uid), "ocellio_lang": "de"}) as c:
        return await c.get(path)


def _selected_tile(html: str) -> str | None:
    m = re.search(r'class="tile is-sel[^"]*" href="/pulse\?projekt=([^"&#]+)', html)
    return m.group(1) if m else None


@pytest.mark.asyncio
async def test_default_selects_the_most_active_project(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    busy = await _project(seed_node, seed_edge, seed_event, "Viel", 3)
    await _project(seed_node, seed_edge, seed_event, "Wenig", 1)
    r = await _get(client_factory, mint_session, await seed_user())
    assert r.status_code == 200
    assert _selected_tile(r.text) == busy
    feed = r.text.split('id="verlauf"', 1)[1]
    assert "Viel Doc 0" in feed and "Wenig Doc 0" not in feed


@pytest.mark.asyncio
async def test_projekt_ohne_stays_valid_and_unknown_falls_back(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    busy = await _project(seed_node, seed_edge, seed_event, "Aktiv", 2)
    free = await seed_node(kind="concept", title="Frei schwebend")
    await seed_event(free, event_type="node_created", actor="a1")
    uid = await seed_user()
    r = await _get(client_factory, mint_session, uid, "/pulse?projekt=ohne")
    feed = r.text.split('id="verlauf"', 1)[1]
    assert "Frei schwebend" in feed and "Aktiv Doc 0" not in feed
    assert re.search(r'class="tile tile-orphan is-sel"', r.text)
    r = await _get(client_factory, mint_session, uid, f"/pulse?projekt={uuid7()}")
    assert _selected_tile(r.text) == busy


@pytest.mark.asyncio
async def test_at_most_eight_tiles_then_quiet_link(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    for i in range(10):
        await _project(seed_node, seed_edge, seed_event, f"Projekt {i:02d}", 1)
    await seed_node(kind="project", title="Ganz ruhig")
    r = await _get(client_factory, mint_session, await seed_user())
    assert len(re.findall(r'<a class="tile[ "]', r.text)) == 8
    assert re.search(r'<a class="tile-quiet" href="/projects">\s*\+3 weitere', r.text)


@pytest.mark.asyncio
async def test_tile_links_keep_actor_and_type(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    proj = await _project(seed_node, seed_edge, seed_event, "Filterprojekt", 1)
    r = await _get(client_factory, mint_session, await seed_user(),
                   "/pulse?akteur=a1&typ=created")
    assert f'href="/pulse?projekt={proj}&amp;akteur=a1&amp;typ=created#verlauf"' in r.text


@pytest.mark.asyncio
async def test_one_resolution_and_one_project_walk_per_request(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event,
        monkeypatch):
    a = await _project(seed_node, seed_edge, seed_event, "Links", 1)
    b = await _project(seed_node, seed_edge, seed_event, "Rechts", 1)
    await seed_edge(a, b, label="mentions")
    calls = {"resolve": 0, "index": 0}
    real_resolve, real_index = pulse_data.resolve_events, pulse_data._project_index

    async def spy_resolve(*a, **kw):
        calls["resolve"] += 1
        return await real_resolve(*a, **kw)

    async def spy_index(*a, **kw):
        calls["index"] += 1
        return await real_index(*a, **kw)

    monkeypatch.setattr(pulse_page, "resolve_events", spy_resolve)
    monkeypatch.setattr(pulse_data, "resolve_events", spy_resolve)
    monkeypatch.setattr(pulse_data, "_project_index", spy_index)
    monkeypatch.setattr(edge_data, "_project_index", spy_index)
    r = await _get(client_factory, mint_session, await seed_user(is_admin=True))
    assert r.status_code == 200
    assert calls == {"resolve": 1, "index": 1}


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_decisions_only_for_admins(
        client_factory, seed_user, mint_session, pool, seed_node, seed_edge, seed_event):
    await _project(seed_node, seed_edge, seed_event, "Mit Vorschlag", 1)
    target = await seed_node(title="Ziel")
    async with pool.acquire() as conn:
        await conn.execute(_PROPOSAL_SQL, target)
    admin = await _get(client_factory, mint_session, await seed_user(is_admin=True))
    member = await _get(client_factory, mint_session, await seed_user())
    # Decision 06b17bf7: "Review" in the action colour while something waits.
    for needle in ("Zu prüfen", "Vorschläge prüfen", 'href="/proposals"', "ctr-action"):
        assert needle in admin.text
        assert needle not in member.text
    assert "1 Merge" in admin.text


@pytest.mark.asyncio
async def test_page_has_no_inline_style_or_handler(
        client_factory, seed_user, mint_session, pool, seed_node, seed_edge, seed_event):
    a = await _project(seed_node, seed_edge, seed_event, "CSP A", 3)
    b = await _project(seed_node, seed_edge, seed_event, "CSP B", 1)
    await seed_edge(a, b, label="mentions")
    async with pool.acquire() as conn:
        await conn.execute(_PROPOSAL_SQL, a)
    r = await _get(client_factory, mint_session, await seed_user(is_admin=True))
    assert r.status_code == 200
    assert "style=" not in r.text
    assert not re.search(r"\son[a-z]+=", r.text)
    assert "<script>" not in r.text


@pytest.mark.asyncio
async def test_header_names_the_previous_visit_or_last_14_days(
        client_factory, seed_user, mint_session, pool, seed_node, seed_edge, seed_event):
    await _project(seed_node, seed_edge, seed_event, "Marker", 1)
    uid = await seed_user()
    async with client_factory(cookies={"ocellio_session": await mint_session(uid), "ocellio_lang": "de"}) as c:
        first = await c.get("/pulse")                        # first visit: no marker
        async with pool.acquire() as conn:
            prev = await conn.fetchval(
                "UPDATE users SET pulse_seen_last = now() - interval '2 hours', "
                "pulse_seen_prev = NULL WHERE id = $1::uuid RETURNING pulse_seen_last", uid)
            now = await conn.fetchval("SELECT now()")
        second = await c.get("/pulse")
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE users SET pulse_seen_last = now() - interval '20 days', "
                "pulse_seen_prev = NULL WHERE id = $1::uuid", uid)
        stale = await c.get("/pulse")
    assert "Letzte 14 Tage" in first.text and "Seit deinem letzten Besuch" not in first.text
    assert second.text.count("Seit deinem letzten Besuch") == 1
    assert f"<b>{timefmt.fmt_when(prev, now=now)}</b>" in second.text
    assert "Letzte 14 Tage" in stale.text


@pytest.mark.asyncio
async def test_new_dot_only_after_the_marker(
        client_factory, seed_user, mint_session, pool, seed_node, seed_edge, seed_event):
    proj = await seed_node(kind="project", title="Punkte")
    old = await seed_node(kind="document", title="Vorher")
    new = await seed_node(kind="document", title="Nachher")
    for d in (old, new):
        await seed_edge(d, proj, label="part_of")
    now = datetime.now(timezone.utc)
    await seed_event(old, actor="alt", created_at=now - timedelta(hours=5))
    await seed_event(new, actor="neu", created_at=now - timedelta(minutes=5))
    uid = await seed_user()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET pulse_seen_last = now() - interval '1 hour' "
                           "WHERE id = $1::uuid", uid)
    r = await _get(client_factory, mint_session, uid)
    rows = re.findall(r'<summary class="fx-row">(.*?)</summary>', r.text, re.S)
    assert len(rows) == 2
    newest, older = rows
    assert 'class="new-dot"' in newest and "neu" in newest
    assert 'class="new-dot"' not in older


@pytest.mark.asyncio
async def test_secret_never_reaches_the_page(
        client_factory, seed_user, mint_session, pool, seed_node, seed_edge, seed_event):
    proj = await _project(seed_node, seed_edge, seed_event, "Tresor", 2)
    other = await _project(seed_node, seed_edge, seed_event, "Nachbar", 1)
    secret = await seed_node(kind="secret", title="Geheimer Schluessel")
    await seed_edge(secret, proj, label="part_of")
    await seed_event(secret, event_type="node_created", actor="a1")
    doc = await seed_node(kind="document", title="Tresor Notiz")
    await seed_edge(doc, proj, label="part_of")
    await seed_event(doc, event_type="node_updated", actor="a1")
    await seed_edge(doc, secret, label="depends_on")
    await seed_edge(secret, other, label="mentions")
    async with pool.acquire() as conn:
        await conn.execute(_PROPOSAL_SQL, secret)
    r = await _get(client_factory, mint_session, await seed_user(is_admin=True),
                   f"/pulse?projekt={proj}&alle=1")
    assert r.status_code == 200
    assert "Geheimer" not in r.text and secret not in r.text
    # The edge count of the note does not count the secret (only part_of onto the project).
    m = re.search(r'Tresor Notiz</a>.*?<span class="fx-edges">([^<]+)</span>', r.text, re.S)
    assert m and m.group(1) == "1 Kante"


@pytest.mark.asyncio
async def test_feed_rows_expand_with_lazy_neighbour_slots(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    proj = await seed_node(kind="project", title="Aufklapper")
    doc = await seed_node(kind="decision", title="ADR Eins")
    await seed_edge(doc, proj, label="part_of")
    await seed_event(doc, event_type="node_created", actor="a1")
    r = await _get(client_factory, mint_session, await seed_user())
    assert re.search(r'<details class="feed-x pjb-[0-4]">', r.text)
    assert f'data-nb-for="{doc}"' in r.text
    assert f'<a href="/entities/{doc}">ADR Eins</a>' in r.text
    assert f'href="/projects/{proj}">Kanten-Explorer öffnen' in r.text
    assert f'href="/graph?focus={doc}&amp;depth=2"' in r.text
    assert "/feedx.js" in r.text and "/pulse.js" not in r.text


@pytest.mark.asyncio
async def test_v2_elements_are_gone(
        client_factory, seed_user, mint_session, pool, seed_node, seed_edge, seed_event):
    await _project(seed_node, seed_edge, seed_event, "Alt", 2)
    target = await seed_node(title="Ziel")
    async with pool.acquire() as conn:
        await conn.execute(_PROPOSAL_SQL, target)
    r = await _get(client_factory, mint_session, await seed_user(is_admin=True))
    for gone in ('data-menu="projekt"', "pls-band", 'class="inbox', "feed-summary",
                 ">Ereignis-Typ<", 'class="chip', "Alles</span>", "segbar-seg bd-"):
        assert gone not in r.text, gone


@pytest.mark.asyncio
async def test_older_days_hide_behind_alle(
        client_factory, seed_user, mint_session, pool, seed_node, seed_edge, seed_event):
    proj = await seed_node(kind="project", title="Zeitreise")
    now = datetime.now(timezone.utc)
    for title, age in (("Frisch", timedelta(minutes=10)), ("Alt", timedelta(days=6))):
        d = await seed_node(kind="document", title=title)
        await seed_edge(d, proj, label="part_of")
        await seed_event(d, actor=title, created_at=now - age)
    uid = await seed_user()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET pulse_seen_last = now() - interval '1 hour' "
                           "WHERE id = $1::uuid", uid)
    r = await _get(client_factory, mint_session, uid)
    feed = r.text.split('id="verlauf"', 1)[1]
    assert "Frisch" in feed and ">Alt<" not in feed
    assert "Ältere Tage ausgeblendet" in feed
    assert f'href="/pulse?projekt={proj}&amp;alle=1#verlauf"' in feed
    r = await _get(client_factory, mint_session, uid, f"/pulse?projekt={proj}&alle=1")
    assert "Ältere Tage ausgeblendet" not in r.text


@pytest.mark.asyncio
async def test_counters_and_between_block_share_the_cross_source(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    a = await seed_node(kind="project", title="Ost")
    b = await seed_node(kind="project", title="West")
    da = await seed_node(kind="document", title="Brücke Ost")
    db = await seed_node(kind="document", title="Brücke West")
    await seed_edge(da, a, label="part_of")
    await seed_edge(db, b, label="part_of")
    await seed_event(da, event_type="node_created", actor="a1")
    await seed_edge(da, db, label="mentions")
    r = await _get(client_factory, mint_session, await seed_user())
    assert "Verbindungen zwischen Projekten" in r.text
    assert "Ost ⇄ West" in r.text
    between = r.text.split("Zwischen Projekten</p>", 1)[1]
    assert f'<a href="/entities/{da}">Brücke Ost</a>' in between
    assert 'href="/entities?seit=besuch"' in r.text


@pytest.mark.asyncio
async def test_stats_footer_and_empty_workspace(client_factory, seed_user, mint_session):
    r = await _get(client_factory, mint_session, await seed_user())
    assert r.status_code == 200
    assert "Noch keine Aktivität" in r.text and 'href="/settings/agents"' in r.text
    assert re.search(r"\d+ Entitäten · \d+ Verbindungen · \d+ Arten · Kurator: \d+ offen",
                     re.sub(r"<[^>]+>", "", r.text))       # one span per metric


@pytest.mark.asyncio
async def test_edge_entries_carry_no_edge_count(
        client_factory, seed_user, mint_session, pool, seed_node, seed_edge, seed_event):
    """Link entries show the pair, not an edge count — even if their
    source appears in the same view as a node entry with an edge count."""
    proj = await seed_node(kind="project", title="Paare")
    a = await seed_node(kind="document", title="Quelle A")
    b = await seed_node(kind="document", title="Ziel B")
    for n in (a, b):
        await seed_edge(n, proj, label="part_of")
    await seed_event(a, event_type="node_created", actor="a1")
    eid = await seed_edge(a, b, label="mentions")
    await seed_event(eid, event_type="edge_created", target="edge", actor="a2")
    r = await _get(client_factory, mint_session, await seed_user())
    pair = re.search(r"Quelle A ↔ Ziel B</a></span>(.*?)</div>", r.text, re.S)
    assert pair and "fx-edges" not in pair.group(1)
    node = re.search(r">Quelle A</a>.*?</span></span>(.*?)</div>", r.text, re.S)
    assert node and 'class="fx-edges">2 Kanten<' in node.group(1)


def test_older_days_link_is_underlined():
    """axe link-in-text-block (German UI, 2026-12-08): the "load the last 14 days"
    link sits in muted text, so it carries an underline, not only a colour."""
    css = (Path(__file__).resolve().parents[2] / "src" / "ocellio" / "web" / "static"
           / "pulse.css").read_text()
    assert ".fx-older a { text-decoration: underline; }" in css
