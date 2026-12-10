"""S5-A: /pulse page — gate, feed, marker, decision gating, filters, redirects.

Puls v3 (a41) replaced the v2.x anatomy (inbox, project selector, chip
rows, activity band, daily summaries — ADR N1). The tests here have been updated
to the v3 page, marker and gating semantics remain; the v3 building blocks
themselves are tested by test_puls_page_v3.py."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest
from uuid_extensions import uuid7

_PROPOSAL_SQL = (
    "INSERT INTO proposals (id, action_type, payload, confidence, rationale, "
    "proposed_by, target_refs, context) "
    "VALUES (gen_random_uuid(),'merge','{}'::jsonb,0.9,'dup','curator', "
    "ARRAY[$1::uuid],'dev')")


@pytest.mark.asyncio
async def test_root_and_dashboard_redirect_to_pulse(client_factory, seed_user, mint_session):
    uid = await seed_user()
    sid = await mint_session(uid)
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        assert (await c.get("/")).headers["location"] == "/pulse"
        assert (await c.get("/dashboard")).headers["location"] == "/pulse"


@pytest.mark.asyncio
async def test_pulse_requires_session(client_factory):
    async with client_factory() as c:
        r = await c.get("/pulse")
    assert r.status_code == 302 and r.headers["location"].startswith("/login")


@pytest.mark.asyncio
async def test_pulse_renders_feed_group_german(client_factory, seed_user, mint_session,
                                               seed_node, seed_event):
    uid = await seed_user()
    sid = await mint_session(uid)
    for i in range(3):                      # three entities (acceptance a43, question 9)
        n = await seed_node(title=f"Konzept v0.{3 - i}")
        await seed_event(n, event_type="node_created", actor="laptop-agent")
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
    assert r.status_code == 200
    assert "laptop-agent" in r.text
    assert "legte 3 Entitäten an" in r.text
    assert "Konzept v0.3" in r.text


@pytest.mark.asyncio
async def test_pulse_feed_renders_actor_name_not_uuid(
        client_factory, seed_user, mint_session, seed_node, seed_event):
    """Real MCP-written events carry the acting user's UUID in `actor` — the
    feed row must render the resolved name, not the raw UUID. (The actor
    dropdown href still carries the raw UUID by design — the filtering contract
    is unchanged — so this checks the feed row's actor label specifically,
    not the whole page.)"""
    uid = await seed_user()
    sid = await mint_session(uid)
    n = await seed_node(title="Von Mensch")
    await seed_event(n, event_type="node_created", actor=str(uid))
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
    assert r.status_code == 200
    actor_labels = re.findall(r"<b>(.*?)</b>", r.text)
    assert "Human" in actor_labels
    assert not any(str(uid) in label for label in actor_labels)


@pytest.mark.asyncio
async def test_pulse_inbox_admin_only(client_factory, seed_user, mint_session, pool,
                                      seed_node):
    n = await seed_node(title="Ziel")
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO proposals (id, action_type, payload, confidence,
                                      rationale, proposed_by, target_refs, context)
               VALUES (gen_random_uuid(),'merge','{}'::jsonb,0.9,'dup',
                       'curator', ARRAY[$1::uuid],'dev')""", n)
    admin = await seed_user(is_admin=True)
    member = await seed_user(is_admin=False)
    async with client_factory(cookies={"ocellio_session": await mint_session(admin), "ocellio_lang": "de"}) as c:
        assert "Zu prüfen" in (await c.get("/pulse")).text
    async with client_factory(cookies={"ocellio_session": await mint_session(member), "ocellio_lang": "de"}) as c:
        assert "Zu prüfen" not in (await c.get("/pulse")).text


@pytest.mark.asyncio
async def test_pulse_empty_state_german(client_factory, seed_user, mint_session):
    uid = await seed_user()
    sid = await mint_session(uid)
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
    assert "Noch keine Aktivität" in r.text
    # S5-D: the empty-state link to token management has moved to the
    # consolidated page (_feed.html).
    assert 'href="/settings/agents"' in r.text


@pytest.mark.asyncio
async def test_projekte_serves_new_project_list(client_factory, seed_user, mint_session):
    """/projects serves the S5-B project card list (interim dashboard replaced)."""
    uid = await seed_user()
    sid = await mint_session(uid)
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/projects")
    assert r.status_code == 200 and "Projekte" in r.text
    assert 'class="chips px-sort"' in r.text


@pytest.mark.asyncio
async def test_proposal_decide_redirects_back_to_pulse(
        client_factory, seed_user, mint_session, pool, seed_node):
    n = await seed_node(title="Ziel")
    async with pool.acquire() as conn:
        pid = await conn.fetchval(
            """INSERT INTO proposals (id, action_type, payload, confidence,
                                      rationale, proposed_by, target_refs, context)
               VALUES (gen_random_uuid(),'merge','{}'::jsonb,0.9,'dup',
                       'curator', ARRAY[$1::uuid],'dev') RETURNING id""", n)
    admin = await seed_user(is_admin=True)
    sid = await mint_session(admin)
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        await c.get("/pulse")
        csrf = c.cookies.get("ocellio_csrf")
        r = await c.post(f"/proposals/{pid}/reject",
                         data={"csrf_token": csrf, "next": "/pulse"})
    assert r.status_code == 303 and r.headers["location"] == "/pulse"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_next", ["https://evil.example", "//evil.example"])
async def test_proposal_decide_rejects_offsite_next(
        client_factory, seed_user, mint_session, pool, seed_node, bad_next):
    """Off-origin ?next must never redirect off-site — fall back to /proposals."""
    n = await seed_node(title="Ziel")
    async with pool.acquire() as conn:
        pid = await conn.fetchval(_PROPOSAL_SQL + " RETURNING id", n)
    admin = await seed_user(is_admin=True)
    sid = await mint_session(admin)
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        await c.get("/pulse")
        csrf = c.cookies.get("ocellio_csrf")
        r = await c.post(f"/proposals/{pid}/reject",
                         data={"csrf_token": csrf, "next": bad_next})
    assert r.status_code == 303 and r.headers["location"] == "/proposals"


@pytest.mark.asyncio
async def test_pulse_feed_row_shows_relative_time(
        client_factory, seed_user, mint_session, seed_node, seed_event):
    uid = await seed_user()
    sid = await mint_session(uid)
    n = await seed_node(title="Frisch")
    await seed_event(n, event_type="node_created", actor="laptop-agent",
                     created_at=datetime.now(timezone.utc) - timedelta(minutes=5))
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
    assert r.status_code == 200
    assert re.search(r'class="fx-rel">vor \d+ Min', r.text)


@pytest.mark.asyncio
async def test_pulse_type_filter_chip_active_and_filters(
        client_factory, seed_user, mint_session, pool, seed_node, seed_event):
    uid = await seed_user()
    sid = await mint_session(uid)
    node = await seed_node(title="AngelegtesDing")
    await seed_event(node, event_type="node_created", actor="a1")
    a = await seed_node(title="EdgeLinks")
    b = await seed_node(title="EdgeRechts")
    eid = str(uuid7())
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO events (id, event_type, target, target_id, payload,
                                   context, actor, source)
               VALUES ($1::uuid,'edge_created','edge',$1::uuid,
                       jsonb_build_object('src_id',$2::text,'dst_id',$3::text),
                       'dev','curator','curator')""", eid, a, b)
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse?typ=created")
    assert r.status_code == 200
    assert re.search(r'class="pv-dd-item is-active" href="/pulse\?projekt=ohne&amp;'
                     r'typ=created#verlauf">Angelegt<', r.text)
    assert "AngelegtesDing" in r.text                 # node_created stays
    assert "EdgeLinks ↔ EdgeRechts" not in r.text     # edge (linked) filtered out


@pytest.mark.asyncio
async def test_pulse_inbox_empty_state_for_admin(client_factory, seed_user, mint_session):
    admin = await seed_user(is_admin=True)
    sid = await mint_session(admin)
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
    assert "Nichts zu prüfen." in r.text


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_pulse_inbox_total_and_link(
        client_factory, seed_user, mint_session, pool, seed_node):
    nodes = [await seed_node(title=f"Ziel {i}") for i in range(6)]
    async with pool.acquire() as conn:
        for nid in nodes:  # distinct target_refs → bypasses proposals_pending_uniq
            await conn.execute(_PROPOSAL_SQL, nid)
    admin = await seed_user(is_admin=True)
    sid = await mint_session(admin)
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
    assert "Zu prüfen · 6" in r.text
    assert "6 Merge" in r.text                       # counter sub-line
    assert "Vorschläge prüfen" in r.text


_MERGE_CONF_SQL = (
    "INSERT INTO proposals (id, action_type, payload, confidence, rationale, "
    "proposed_by, target_refs, context) "
    "VALUES (gen_random_uuid(),'merge','{}'::jsonb,$3,'dup','curator', "
    "ARRAY[$1::uuid,$2::uuid],'dev')")  # target_refs=[into, from]
_PROMOTE_SQL = (
    "INSERT INTO proposals (id, action_type, payload, confidence, rationale, "
    "proposed_by, target_refs, context) "
    "VALUES (gen_random_uuid(),'promote',"
    "'{\"name\":\"widget\",\"observed_count\":5}'::jsonb,$2,'neu','curator', "
    "ARRAY[$1::uuid],'dev')")


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_pulse_inbox_counts_and_top3_order(
        client_factory, seed_user, mint_session, pool, seed_node):
    """Review (Puls v3, right column; "Decisions" before 06b17bf7): the counter names the types, the
    top 3 are in the order merge before promote, within merge by
    confidence desc (0.9 before 0.6), as short text „Merge: A ⇥ B"."""
    ai, af = await seed_node(title="AlphaInto"), await seed_node(title="AlphaFrom")
    bi, bf = await seed_node(title="BetaInto"), await seed_node(title="BetaFrom")
    pn = await seed_node(title="ArtKnoten")
    async with pool.acquire() as conn:
        await conn.execute(_MERGE_CONF_SQL, ai, af, 0.9)
        await conn.execute(_MERGE_CONF_SQL, bi, bf, 0.6)
        await conn.execute(_PROMOTE_SQL, pn, 0.5)
    admin = await seed_user(is_admin=True)
    sid = await mint_session(admin)
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
    assert r.status_code == 200
    assert "Zu prüfen · 3" in r.text
    assert "2 Merge · 1 Promotion" in r.text
    assert "Vorschläge prüfen" in r.text
    i_high = r.text.index("Merge: AlphaFrom ⇥ AlphaInto")    # merge conf 0.9
    i_low = r.text.index("Merge: BetaFrom ⇥ BetaInto")       # merge conf 0.6
    i_promote = r.text.index("Promotion: widget")
    assert i_high < i_low < i_promote


@pytest.mark.asyncio
@pytest.mark.german_ui
async def test_pulse_feed_source_badge(
        client_factory, seed_user, mint_session, seed_node, seed_event):
    """The expander names the source (spec §5.1); source='curator' → ‚Curator'."""
    uid = await seed_user()
    sid = await mint_session(uid)
    n = await seed_node(title="Kuratiert")
    await seed_event(n, event_type="node_created", actor="laptop-agent", source="curator")
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
    assert r.status_code == 200
    assert '<p class="fx-src">Quelle: Kurator</p>' in r.text


@pytest.mark.asyncio
async def test_pulse_feed_linked_group_lists_both_pairs(
        client_factory, seed_user, mint_session, pool, seed_node):
    """Two edge events condense into ONE linked group (count 2): the row
    names the first pair + „+1", the expander both pairs (Puls v3)."""
    uid = await seed_user()
    sid = await mint_session(uid)
    a, b = await seed_node(title="Aatom"), await seed_node(title="Batom")
    cc, d = await seed_node(title="Catom"), await seed_node(title="Datom")
    async with pool.acquire() as conn:
        for src, dst in ((a, b), (cc, d)):
            eid = str(uuid7())
            await conn.execute(
                """INSERT INTO events (id, event_type, target, target_id, payload,
                                       context, actor, source)
                   VALUES ($1::uuid,'edge_created','edge',$1::uuid,
                           jsonb_build_object('src_id',$2::text,'dst_id',$3::text),
                           'dev','laptop-agent','agent')""", eid, src, dst)
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
    assert r.status_code == 200
    assert "änderte 2 Verknüpfungen" in r.text
    assert '<span class="fx-more"> +1</span>' in r.text
    panel = r.text.split('<div class="fx-panel">', 1)[1]
    assert "Aatom ↔ Batom" in panel and "Catom ↔ Datom" in panel


@pytest.mark.asyncio
async def test_pulse_feed_linked_inline_title_is_anchor(
        client_factory, seed_user, mint_session, pool, seed_node):
    """Final review MINOR: the pair title of a linked group is an anchor to
    /entities/{src_id} (navigation regression vs. v2.0.0a19 fixed) — since
    Puls v3 in the expander."""
    uid = await seed_user()
    sid = await mint_session(uid)
    a, b = await seed_node(title="Aanchor"), await seed_node(title="Banchor")
    eid = str(uuid7())
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO events (id, event_type, target, target_id, payload,
                                   context, actor, source)
               VALUES ($1::uuid,'edge_created','edge',$1::uuid,
                       jsonb_build_object('src_id',$2::text,'dst_id',$3::text),
                       'dev','laptop-agent','agent')""", eid, a, b)
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
    assert r.status_code == 200
    assert f'<a href="/entities/{a}">Aanchor ↔ Banchor</a>' in r.text


@pytest.mark.asyncio
async def test_pulse_inbox_top3_cards_show_confidence_bar(
        client_factory, seed_user, mint_session, pool, seed_node):
    """The top 3 decisions carry a confidence bar with the same
    width classes as the triage (.conf-N, components.css)."""
    ai, af = await seed_node(title="AlphaInto"), await seed_node(title="AlphaFrom")
    async with pool.acquire() as conn:
        await conn.execute(_MERGE_CONF_SQL, ai, af, 0.9)   # conf 0.9 → conf-90
    admin = await seed_user(is_admin=True)
    sid = await mint_session(admin)
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
    assert r.status_code == 200
    assert 'class="dec-fill conf-90"' in r.text
    assert 'style="' not in r.text                          # CSP: width via class, not inline


@pytest.mark.asyncio
async def test_pulse_marker_renders_exactly_once(
        client_factory, seed_user, mint_session, pool, seed_node, seed_event):
    uid = await seed_user()
    sid = await mint_session(uid)
    n = await seed_node(title="M")
    now = datetime.now(timezone.utc)
    await seed_event(n, event_type="node_created", actor="heute", created_at=now)
    await seed_event(n, event_type="node_created", actor="gestern",
                     created_at=now - timedelta(hours=3))
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        await c.get("/pulse")  # first visit: marker None
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE users SET pulse_seen_last = now() - interval '2 hours', "
                "pulse_seen_prev = NULL WHERE id = $1::uuid", uid)
        r = await c.get("/pulse")  # second visit: marker = 2 h ago
    assert r.text.count("Seit deinem letzten Besuch") == 1


@pytest.mark.asyncio
async def test_pulse_project_filter(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    uid = await seed_user()
    sid = await mint_session(uid)
    pa = await seed_node(kind="project", title="ProjektAlpha")
    pb = await seed_node(kind="project", title="ProjektBeta")
    da = await seed_node(kind="document", title="DocInAlpha")
    db = await seed_node(kind="document", title="DocInBeta")
    await seed_edge(da, pa, label="part_of")
    await seed_edge(db, pb, label="part_of")
    await seed_event(da, event_type="node_created", actor="a1")
    await seed_event(db, event_type="node_created", actor="a1")
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/pulse?projekt={pa}")
    assert r.status_code == 200
    assert "DocInAlpha" in r.text and "DocInBeta" not in r.text
    # Both projects are there as tiles (selector replaced, Puls v3).
    assert f'href="/pulse?projekt={pa}#verlauf"' in r.text
    assert f'href="/pulse?projekt={pb}#verlauf"' in r.text


@pytest.mark.asyncio
async def test_pulse_count_group_details_and_statsfoot(
        client_factory, seed_user, mint_session, seed_node, seed_event):
    uid = await seed_user()
    sid = await mint_session(uid)
    for i in range(3):
        n = await seed_node(kind="concept", title=f"Ding {i}")
        await seed_event(n, event_type="node_created", actor="laptop-agent")
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
    assert "legte 3 Entitäten an" in r.text
    assert '<details class="feed-x">' in r.text          # orphans: without project colour
    assert '<span class="fx-more"> +2</span>' in r.text
    assert '<span class="pv-stat">3 Entitäten</span> ·' in r.text   # stats footer


# ---- Combinable filters (dropdowns since Puls v3) ----------------------

@pytest.mark.asyncio
async def test_pulse_projekt_ohne_filters_to_orphans(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    """`?projekt=ohne` shows only events without a project assignment; project events out."""
    uid = await seed_user()
    sid = await mint_session(uid)
    proj = await seed_node(kind="project", title="MitProjekt")
    inproj = await seed_node(kind="document", title="ImProjekt")
    await seed_edge(inproj, proj, label="part_of")
    await seed_event(inproj, event_type="node_created", actor="a1")
    free = await seed_node(kind="concept", title="OhneZuordnung")
    await seed_event(free, event_type="node_created", actor="a1")
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse?projekt=ohne")
    assert r.status_code == 200
    assert "OhneZuordnung" in r.text
    assert "ImProjekt" not in r.text


@pytest.mark.asyncio
async def test_pulse_combined_projekt_and_typ_filter_and_actor_hrefs(
        client_factory, seed_user, mint_session, pool, seed_node, seed_edge, seed_event):
    """Combinability: projekt+typ take effect simultaneously server-side, and the
    actor entries of the dropdown carry both active params along."""
    uid = await seed_user()
    sid = await mint_session(uid)
    proj = await seed_node(kind="project", title="Zielprojekt")
    other = await seed_node(kind="project", title="Anderes")
    # created in the target project → visible (projekt+created)
    d_created = await seed_node(kind="document", title="AngelegtDrin")
    await seed_edge(d_created, proj, label="part_of")
    await seed_event(d_created, event_type="node_created", actor="a1")
    # linked in the target project → invisible (typ=created filters)
    la = await seed_node(kind="document", title="LinkA")
    await seed_edge(la, proj, label="part_of")
    lb = await seed_node(kind="document", title="LinkB")
    eid = str(uuid7())
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO events (id, event_type, target, target_id, payload,
                                   context, actor, source)
               VALUES ($1::uuid,'edge_created','edge',$1::uuid,
                       jsonb_build_object('src_id',$2::text,'dst_id',$3::text),
                       'dev','a1','agent')""", eid, la, lb)
    # created in the other project → invisible (projekt filters)
    d_other = await seed_node(kind="document", title="AngelegtWoanders")
    await seed_edge(d_other, other, label="part_of")
    await seed_event(d_other, event_type="node_created", actor="a1")
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/pulse?projekt={proj}&typ=created")
    assert r.status_code == 200
    assert "AngelegtDrin" in r.text                 # projekt+created visible
    assert "LinkA ↔ LinkB" not in r.text            # projekt but linked → out
    assert "AngelegtWoanders" not in r.text         # created but other project → out
    # Actor href carries projekt+typ along (Jinja escapes & → &amp;).
    assert re.search(
        rf'href="/pulse\?projekt={proj}&amp;akteur=a1&amp;typ=created#verlauf"', r.text)


@pytest.mark.asyncio
async def test_pulse_active_filters_named_and_reset_keeps_others(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    """The selected project appears with its full title above the history; „Alle" in the
    actor dropdown removes ONLY akteur and keeps projekt+typ."""
    uid = await seed_user()
    sid = await mint_session(uid)
    proj = await seed_node(kind="project", title="Agent-Workbench Vollständig")
    d = await seed_node(kind="document", title="Doc")
    await seed_edge(d, proj, label="part_of")
    await seed_event(d, event_type="node_created", actor="a1")
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get(f"/pulse?projekt={proj}&akteur=a1&typ=created")
    assert r.status_code == 200
    assert "Agent-Workbench Vollständig · Verlauf" in r.text    # full title
    assert "Akteur: a1" in r.text and "Typ: Angelegt" in r.text
    assert re.search(rf'href="/pulse\?projekt={proj}&amp;typ=created#verlauf">Alle<',
                     r.text)


# ---- Project colour + CSP -------------------------------------------------------

@pytest.mark.asyncio
async def test_pulse_feed_project_color_follows_the_project(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    """A project's feed row carries the stable project colour class (pjb-N,
    expander edge), tile and history label the same colour dot (pj-pt)."""
    uid = await seed_user()
    sid = await mint_session(uid)
    proj = await seed_node(kind="project", title="FarbProjekt")
    d = await seed_node(kind="document", title="FarbDoc")
    await seed_edge(d, proj, label="part_of")
    await seed_event(d, event_type="node_created", actor="laptop-agent")
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
    assert r.status_code == 200
    m = re.search(r'<details class="feed-x (pjb-[0-4])">', r.text)
    assert m                                                      # colour edge follows the project
    assert (f'<span class="pj-pt {m.group(1)}" aria-hidden="true"></span>FarbProjekt'
            in r.text)
    assert re.search(rf'<a class="tile is-sel {m.group(1)}"', r.text)


@pytest.mark.asyncio
async def test_pulse_no_inline_style_css_regression(
        client_factory, seed_user, mint_session, seed_node, seed_edge, seed_event):
    """CSP regression: the entire /pulse page (tiles, sparklines, bars) must
    carry NO style= attribute — all sizes run via classes."""
    uid = await seed_user()
    sid = await mint_session(uid)
    proj = await seed_node(kind="project", title="CspProjekt")
    for i in range(3):
        d = await seed_node(kind="document", title=f"CspDoc {i}")
        await seed_edge(d, proj, label="part_of")
        await seed_event(d, event_type="node_created", actor="laptop-agent")
    async with client_factory(cookies={"ocellio_session": sid, "ocellio_lang": "de"}) as c:
        r = await c.get("/pulse")
    assert r.status_code == 200
    assert 'style="' not in r.text          # no inline style
    assert "onclick" not in r.text          # no inline handler
